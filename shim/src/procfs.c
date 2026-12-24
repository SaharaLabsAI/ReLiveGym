/* libvtime: process times in /proc follow the virtual clock.
 *
 * What the kernel reports
 *   /proc/stat                 `btime`: the boot instant, seconds of CLOCK_REALTIME
 *   /proc/uptime               first field: CLOCK_BOOTTIME
 *   /proc/<pid>/stat,
 *   /proc/<pid>/task/<tid>/stat   field 22: start of the task, clock ticks of CLOCK_BOOTTIME
 *   sysinfo()                  uptime
 * all on the real clocks, so `ps` showed start times on the real date while
 * `date` showed the virtual one, and elapsed times did not grow across a
 * virtual sleep.
 *
 * What a program under the shim reads instead. With
 *   B    the real boot instant (real CLOCK_REALTIME - real CLOCK_BOOTTIME),
 *   map  the file-time mapping of files.c (vt_file_r2v: real stamp -> virtual),
 *   B'   the virtual boot instant (below),
 *   btime        = floor(B' / 1 s)
 *   uptime       = virtual CLOCK_REALTIME now - B'
 *   field 22     = floor((map(real start of the task) - B') / tick)
 * so boot time + start ticks is the virtual instant the task started at, and
 * uptime - start ticks is its virtual age.
 *
 * B' is the page's rt_offset: the instant at which the virtual CLOCK_BOOTTIME
 * (= virtual MONOTONIC) reads zero. /proc/uptime is then the same
 * number as clock_gettime(CLOCK_BOOTTIME), as on any Linux, and B' is
 * constant for the episode. When rt_offset and map(B) agree to 1 ms, map(B)
 * is used: that is the case in `real` (identity mapping, no suspend), where
 * btime and field 22 then are the kernel's own values, digit for digit. In
 * `sim` map(B) is B - D with D a whole number of seconds (file times keep
 * their fractions), so it lies up to a second off the instant the page
 * counts from; using it would put /proc/uptime that far from CLOCK_BOOTTIME.
 * Same code path in both modes.
 *
 * The start of a task is only known to one tick (10 ms): the kernel's field
 * 22 is floor(start / tick). The tick's first instant is mapped, except when
 * a jump of the clock lies inside the tick: then the task is taken to have
 * started after the jump (a process forked right after a virtual sleep ended
 * is the common case; before a jump the system was quiescent for longer than
 * a tick), and the value is the landing instant of the jump. The mapped
 * instant is then limited to the virtual clock, read after the mapping, so
 * the reported start is never later than "now" whatever the host's clocks
 * and the estimate of B do; it is the kernel's own number where the mapping
 * is the identity.
 *
 * All of it is whole-number arithmetic on nanoseconds and ticks, the same on
 * every architecture, and every division rounds down (vt_proc_uptime_ns,
 * vt_proc_start_ticks and vt_proc_btime in vtime_internal.h): a reader that
 * takes the three texts as they are gets start ticks <= uptime in ticks and
 * btime + start ticks / HZ <= the date. What a reader's own arithmetic adds
 * is the reader's: procps before 4.0.5 multiplies the uptime text by HZ in
 * double precision and cuts the product, one tick short for some values, so
 * `ps -o etime` of a task as old as the tick it is asked in can show a
 * wrapped age there, with this library or without it.
 *
 * How. The open family is interposed. A successful read-only open whose
 * path ends in `stat` or `uptime` is looked at (everything else returns the
 * real descriptor at once: one strlen and two compares). If the descriptor
 * is on procfs and its canonical name (readlink of /proc/thread-self/fd/N,
 * so relative paths, dirfd forms, `self`, `thread-self` and symlinks into
 * /proc are all covered) is one of the four files above, the real content is
 * read, rewritten into an anonymous in-memory file (memfd), and that file,
 * re-opened read-only, is installed over the same descriptor number with
 * dup3. The caller keeps the number, the close-on-exec flag and the status
 * flags the kernel gave it; errors are the real open's. If any step fails
 * (no memfd, descriptor table full, the task died) the real descriptor is
 * returned untouched.
 *
 * A descriptor that is kept open and read again from the start gets fresh
 * content at that moment, as a /proc file does: procps keeps /proc/stat open
 * (3.x: lseek(fd, 0, SEEK_SET) and read; 4.x: fflush, rewind, fread), and
 * with a frozen copy `top` and `vmstat` would show an idle machine. So the
 * ways back to offset 0 are interposed too: lseek, lseek64, rewind, fseek,
 * fseeko, fseeko64, fsetpos, fsetpos64 to position 0, and pread, pread64 at
 * offset 0. A small table (descriptor, inode of the memfd, canonical path)
 * says which descriptors are ours; an entry is validated with fstat before
 * use, so a closed or reused descriptor number is never touched. Without a
 * tracked descriptor in the process each of these wrappers costs one load.
 * A stdio stream that would answer the seek from its own buffer (no fflush
 * before the rewind) keeps its copy, which is also what it does on a real
 * /proc file.
 *
 * Everything here uses raw system calls for its own work (it would otherwise
 * re-enter the wrappers), takes no lock and allocates nothing: open, openat,
 * lseek and pread stay async-signal-safe. Stack use is about 5 KiB.
 *
 * Not covered: static, Go and musl binaries and raw `syscall` instructions
 * (the library cannot reach them); a symlink outside /proc whose own name is not `stat` or
 * `uptime`; a descriptor read again without any of the calls above (readv
 * after dup, the fortified __pread_chk). The content is that of the moment
 * of the open or of the last rewind, not of the first read. fstatfs() and
 * readlink(/proc/self/fd/N) on the descriptor show an in-memory file, and
 * fstat its size.
 *
 * Build switch: -DVT_PROCFS=0 compiles this file to nothing (default 1). */
#define _GNU_SOURCE
#include "vtime_internal.h"

#ifndef VT_PROCFS
#define VT_PROCFS 1
#endif

#if VT_PROCFS

#include <fcntl.h>
#include <stdarg.h>
#include <stdio.h>
#include <string.h>
#include <sys/auxv.h>
#include <sys/stat.h>
#include <sys/sysinfo.h>
#include <sys/uio.h>
#include <sys/vfs.h>
#include <unistd.h>

#define PF_PROC_MAGIC   0x9fa0L                 /* PROC_SUPER_MAGIC */
#define PF_MFD_CLOEXEC  1U                      /* MFD_CLOEXEC */
#define PF_BUF          2048                    /* one read of a /proc file; a task's stat line is under 1 KiB */
#define PF_PATH         48                      /* "/proc/<pid>/task/<tid>/stat" is at most 38 bytes */
#define PF_SLOTS        32
/* status flags of the caller's open that the replacement keeps */
#define PF_STATUS       (O_NONBLOCK | O_NOATIME | O_APPEND)
#define PF_NEEDS_MODE(f) (((f) & O_CREAT) != 0 || ((f) & __O_TMPFILE) == __O_TMPFILE)
/* 1 once the constructor resolved the real symbol; before that (an allocator
 * or another preloaded library opening files while the process starts) the
 * wrappers make the system call themselves instead of calling dlsym */
#define PF_RESOLVED(name) (__atomic_load_n(&vt_real_slot_##name, __ATOMIC_ACQUIRE) != NULL)

enum { PF_NONE = 0, PF_STAT, PF_UPTIME, PF_PIDSTAT };

/* ---- formatting ------------------------------------------------------------------------ */
static char *pf_u64(char *p, uint64_t v)
{
    char tmp[24];
    int n = 0;
    do { tmp[n++] = (char)('0' + v % 10); v /= 10; } while (v);
    while (n) *p++ = tmp[--n];
    return p;
}

static void pf_fd_path(char *p, long fd)        /* room for 40 bytes */
{
    static const char pre[] = "/proc/thread-self/fd/";
    memcpy(p, pre, sizeof pre - 1);
    *pf_u64(p + sizeof pre - 1, (uint64_t)fd) = 0;
}

static int pf_write_all(long fd, const char *b, size_t n)
{
    while (n) {
        long w = vt_sc(SYS_write, fd, b, n);
        if (w <= 0) return -1;
        b += w;
        n -= (size_t)w;
    }
    return 0;
}

/* ---- which file ------------------------------------------------------------------------- */
/* The last component is `stat` or `uptime`: the only test on the fast path. */
static inline int pf_name_hit(const char *path)
{
    size_t n = strlen(path);
    if (n >= 4 && memcmp(path + n - 4, "stat", 4) == 0) return n == 4 || path[n - 5] == '/';
    if (n >= 6 && memcmp(path + n - 6, "uptime", 6) == 0) return n == 6 || path[n - 7] == '/';
    return 0;
}

/* A successful open with these flags of this path may be one of ours. Only
 * called after the kernel accepted `path`, so the pointer is readable. */
static inline int pf_wanted(const char *path, int flags)
{
    if ((flags & (O_ACCMODE | O_PATH | O_DIRECTORY)) != O_RDONLY) return 0;
    return pf_name_hit(path) && vt_enter();
}

static const char *pf_skip_digits(const char *p, const char *e)
{
    while (p < e && *p >= '0' && *p <= '9') p++;
    return p;
}

/* Canonical name of a procfs file -> kind. */
static int pf_classify(const char *s, size_t n)
{
    const char *e = s + n, *p = s + 6, *q;
    if (n < 10 || memcmp(s, "/proc/", 6) != 0) return PF_NONE;
    if (n == 10 && memcmp(p, "stat", 4) == 0) return PF_STAT;
    if (n == 12 && memcmp(p, "uptime", 6) == 0) return PF_UPTIME;
    q = pf_skip_digits(p, e);
    if (q == p) return PF_NONE;
    if (e - q == 5 && memcmp(q, "/stat", 5) == 0) return PF_PIDSTAT;
    if (e - q > 6 && memcmp(q, "/task/", 6) == 0) {
        p = q + 6;
        q = pf_skip_digits(p, e);
        if (q > p && e - q == 5 && memcmp(q, "/stat", 5) == 0) return PF_PIDSTAT;
    }
    return PF_NONE;
}

/* ---- the times ---------------------------------------------------------------------------- */
struct pf_times {
    int64_t boot;           /* B: real boot instant, real CLOCK_REALTIME ns */
    int64_t boot_v;         /* B': virtual boot instant */
    int64_t now_v;          /* virtual CLOCK_REALTIME now, never below boot_v */
    int64_t up_real;        /* real CLOCK_BOOTTIME now: no task started later than this */
    int64_t tick;           /* ns per clock tick of field 22 */
};
#define PF_SNAP_NS 1000000  /* rt_offset and map(B) this close: one instant, take map(B) */

/* B is constant between steps of the host's wall clock (slewing moves both
 * clocks alike), but each sample of the pair is off by the time between the
 * two reads. The process keeps its first estimate while later ones agree to
 * 1 ms, so the values it computes do not flicker between two opens. */
static int64_t g_boot;

static int64_t pf_boot(int64_t *up_real)
{
    int64_t b1, r, b2;
    for (int i = 0; ; i++) {
        b1 = vt_real_clock_ns(CLOCK_BOOTTIME);
        r = vt_real_clock_ns(CLOCK_REALTIME);
        b2 = vt_real_clock_ns(CLOCK_BOOTTIME);
        if (b2 - b1 < 50000 || i == 2) break;   /* preempted between the reads: sample again */
    }
    int64_t b = r - (b1 + (b2 - b1) / 2), old = __atomic_load_n(&g_boot, __ATOMIC_RELAXED), d = b - old;
    if (old != 0 && d > -PF_SNAP_NS && d < PF_SNAP_NS) b = old;
    else __atomic_store_n(&g_boot, b, __ATOMIC_RELAXED);
    *up_real = b2;
    return b;
}

/* `btime_s`: the kernel's own btime when the caller has it (it is
 * floor(B / 1 s) exactly; the estimate is brought into that second), else -1. */
static void pf_times(struct pf_times *t, int64_t btime_s)
{
    static long clk_tck;
    long hz = __atomic_load_n(&clk_tck, __ATOMIC_RELAXED);
    if (hz == 0) {
        hz = (long)getauxval(AT_CLKTCK);
        if (hz <= 0 || hz > 1000000) hz = 100;
        __atomic_store_n(&clk_tck, hz, __ATOMIC_RELAXED);
    }
    t->tick = VT_NS_PER_S / hz;
    t->boot = pf_boot(&t->up_real);
    if (btime_s >= 0 && btime_s < INT64_MAX / VT_NS_PER_S - 1) {
        int64_t lo = btime_s * VT_NS_PER_S;
        if (t->boot < lo) t->boot = lo;
        else if (t->boot > lo + VT_NS_PER_S - 1) t->boot = lo + VT_NS_PER_S - 1;
    }
    struct vt_snap s;
    vt_snapshot(&s);
    int64_t mapped = vt_file_r2v(t->boot), d = s.rt_offset - mapped;
    t->boot_v = (d > -PF_SNAP_NS && d < PF_SNAP_NS) ? mapped : s.rt_offset;
    t->now_v = s.vmono + s.rt_offset;
    if (t->now_v < t->boot_v) t->now_v = t->boot_v;
}

/* Field 22: kernel ticks since the real boot -> ticks since B' (see the head
 * comment). The mapping is only known through vt_file_r2v, so a jump inside
 * the tick is looked for by halving towards the half that gains more virtual
 * time: a jump dominates its half, plain flow (at any rate) ends in a step of
 * a few nanoseconds and counts as no jump. */
static uint64_t pf_start_ticks(const struct pf_times *t, uint64_t ticks)
{
    const int64_t tick = t->tick;
    if (ticks > (uint64_t)(t->up_real / tick) + 8640000) return ticks;     /* later than now + a day: not a start time */
    int64_t lo = (int64_t)ticks * tick, hi = lo + tick - 1;                 /* the task started in [lo, hi] */
    if (hi > t->up_real) hi = t->up_real;
    int64_t v = vt_file_r2v(t->boot + lo);
    if (hi > lo) {
        int64_t vl = v, vh = vt_file_r2v(t->boot + hi);
        if (vh - vl > 2 * tick) {                                           /* more than flow at rate 1 or 2 */
            while (hi - lo > 1) {
                int64_t mid = lo + (hi - lo) / 2, vm = vt_file_r2v(t->boot + mid);
                if (vm - vl >= vh - vm) { hi = mid; vh = vm; } else { lo = mid; vl = vm; }
            }
            if (vh - vl > tick) v = vh;                                     /* a jump: its landing instant */
        }
    }
    /* Limited to "now", read after the mapping: a jump the mapping saw is in it, so the limit only holds a
     * start back where the mapping itself runs ahead of the clock. */
    return vt_proc_start_ticks(v, vt_now_realtime(), t->boot_v, tick);
}

/* ---- the rewritten copies -------------------------------------------------------------------- */
/* The new btime for the kernel's `old`, written at `p`. */
static char *pf_btime(char *p, uint64_t old)
{
    struct pf_times t;
    pf_times(&t, old <= (uint64_t)INT64_MAX ? (int64_t)old : -1);
    return pf_u64(p, vt_proc_btime(t.boot_v));
}

/* /proc/stat, read in pieces from `src` (`in` holds the first `n` bytes):
 * every byte is copied except the digits after "btime " at the start of a
 * line. Returns the memfd or -1. */
static long pf_build_stat(long src, char *in, long n)
{
    static const char key[] = "btime ";
    char out[PF_BUF + 32];
    size_t o = 0;
    int64_t off = 0;
    uint64_t old = 0;
    int m = 0, digits = 0;      /* m: bytes of `key` matched on this line, -1 = not this line */
    long mfd = vt_sc(SYS_memfd_create, "stat", PF_MFD_CLOEXEC);
    if (vt_sys_err(mfd)) return -1;
    while (n > 0) {
        for (long i = 0; i < n; i++) {
            char c = in[i];
            if (digits) {
                if (c >= '0' && c <= '9') { old = old * 10 + (uint64_t)(c - '0'); continue; }
                o = (size_t)(pf_btime(out + o, old) - out);
                digits = 0;
            }
            out[o++] = c;
            if (m >= 0) {
                if (c != key[m]) m = -1;
                else if (++m == (int)sizeof key - 1) { digits = 1; old = 0; m = -1; }
            }
            if (c == '\n') m = 0;
            if (o >= PF_BUF) {
                if (pf_write_all(mfd, out, o) != 0) goto fail;
                o = 0;
            }
        }
        off += n;
        n = vt_sc(SYS_pread64, src, in, PF_BUF, off);
    }
    if (n < 0) goto fail;
    if (digits) o = (size_t)(pf_btime(out + o, old) - out);
    if (pf_write_all(mfd, out, o) != 0) goto fail;
    return mfd;
fail:
    vt_sc(SYS_close, mfd);
    return -1;
}

/* A memfd (read-write, close-on-exec) holding the content of the procfs
 * file `src` with its time fields rewritten, or -1 (the caller then keeps
 * the real file). `src` is read with pread, its offset does not move. */
static long pf_build(int kind, long src)
{
    char in[PF_BUF], num[32], *e;
    struct iovec iov[3];
    struct pf_times t;
    int niov;
    long n = vt_sc(SYS_pread64, src, in, sizeof in, 0);
    if (n <= 0) return -1;                              /* e.g. ESRCH: the task is gone */
    if (kind == PF_STAT) return pf_build_stat(src, in, n);
    if (n >= (long)sizeof in) return -1;
    const char *end = in + n;

    if (kind == PF_UPTIME) {                            /* "<uptime> <idle>\n", two decimals, truncated like the kernel's */
        const char *sp = memchr(in, ' ', (size_t)n);
        if (!sp) return -1;
        pf_times(&t, -1);
        int64_t up = vt_proc_uptime_ns(t.now_v, t.boot_v), cs = (up % VT_NS_PER_S) / 10000000;
        e = pf_u64(num, (uint64_t)(up / VT_NS_PER_S));
        *e++ = '.';
        *e++ = (char)('0' + cs / 10);
        *e++ = (char)('0' + cs % 10);
        iov[0] = (struct iovec){ num, (size_t)(e - num) };
        iov[1] = (struct iovec){ (void *)sp, (size_t)(end - sp) };
        niov = 2;
    } else {                                            /* "pid (comm) S f4 ... f22 ...": comm may hold anything, */
        const char *rp = NULL, *p, *a;                  /* so the fields are counted from the last ')'            */
        for (p = end; p > in; p--)
            if (p[-1] == ')') { rp = p - 1; break; }
        if (!rp || end - rp < 3 || rp[1] != ' ') return -1;
        p = rp + 2;                                     /* field 3 */
        for (int f = 3; f < 22; f++) {
            p = memchr(p, ' ', (size_t)(end - p));
            if (!p) return -1;
            p++;
        }
        a = p;
        uint64_t old = 0;
        for (; p < end && *p >= '0' && *p <= '9'; p++) old = old * 10 + (uint64_t)(*p - '0');
        if (p == a || p - a > 19 || (p < end && *p != ' ' && *p != '\n')) return -1;
        pf_times(&t, -1);
        e = pf_u64(num, pf_start_ticks(&t, old));
        iov[0] = (struct iovec){ in, (size_t)(a - in) };
        iov[1] = (struct iovec){ num, (size_t)(e - num) };
        iov[2] = (struct iovec){ (void *)p, (size_t)(end - p) };
        niov = 3;
    }

    size_t total = 0;
    for (int i = 0; i < niov; i++) total += iov[i].iov_len;
    long mfd = vt_sc(SYS_memfd_create, kind == PF_UPTIME ? "uptime" : "stat", PF_MFD_CLOEXEC);
    if (vt_sys_err(mfd)) return -1;
    if (vt_sc(SYS_writev, mfd, iov, niov) != (long)total) {
        vt_sc(SYS_close, mfd);
        return -1;
    }
    return mfd;
}

/* Put the rewritten copy of `src` behind descriptor number `fd` (which may
 * be `src` itself): a read-only description of the memfd with status flags
 * `status`, installed with dup3 and close-on-exec flag `cloexec` (0 or
 * O_CLOEXEC). 0 and the memfd's identity, or -1 with `fd` untouched. */
static int pf_replace(long src, int fd, int kind, int cloexec, int status, uint64_t *dev, uint64_t *ino)
{
    char link[40];
    struct stat st;
    long mfd = pf_build(kind, src), ro, r = -1;
    if (mfd < 0) return -1;
    pf_fd_path(link, mfd);
    ro = vt_sc(SYS_openat, AT_FDCWD, link, O_RDONLY | O_CLOEXEC | (status & PF_STATUS));
    if (!vt_sys_err(ro)) {
        if (vt_sc(SYS_fstat, ro, &st) == 0) {
            vt_sc(SYS_fchmod, mfd, 0444);               /* what fstat shows for a /proc file */
            r = vt_sc(SYS_dup3, ro, fd, cloexec);
        }
        vt_sc(SYS_close, ro);
    }
    vt_sc(SYS_close, mfd);
    if (r != fd) return -1;
    *dev = (uint64_t)st.st_dev;
    *ino = (uint64_t)st.st_ino;
    return 0;
}

/* ---- descriptors of ours (for the rewind) ------------------------------------------------------ */
enum { PF_FREE = 0, PF_BUSY = 1, PF_USED = 2 };
struct pf_slot {
    int state;                  /* PF_BUSY: one context owns the other fields */
    int fd, kind;
    uint64_t dev, ino;          /* the memfd behind fd */
    char path[PF_PATH];         /* canonical name of the real file */
};
static struct pf_slot g_slot[PF_SLOTS];
static int g_tracked;           /* slots not PF_FREE; the rewind wrappers do nothing while it is 0 */

static inline int pf_claim(struct pf_slot *s, int from)
{
    int exp = from;
    return __atomic_load_n(&s->state, __ATOMIC_ACQUIRE) == from
        && __atomic_compare_exchange_n(&s->state, &exp, PF_BUSY, 0, __ATOMIC_ACQ_REL, __ATOMIC_RELAXED);
}
static inline void pf_release(struct pf_slot *s, int to) { __atomic_store_n(&s->state, to, __ATOMIC_RELEASE); }

/* (slot claimed) does its descriptor still show its memfd? */
static int pf_live(const struct pf_slot *s)
{
    struct stat st;
    return vt_sc(SYS_fstat, s->fd, &st) == 0 && (uint64_t)st.st_dev == s->dev && (uint64_t)st.st_ino == s->ino;
}

static void pf_track(int fd, int kind, const char *path, size_t n, uint64_t dev, uint64_t ino)
{
    struct pf_slot *s = NULL;
    int i;
    for (i = 0; i < PF_SLOTS && !s; i++)                /* the same number again (the usual open/close loop) */
        if (__atomic_load_n(&g_slot[i].fd, __ATOMIC_RELAXED) == fd && pf_claim(&g_slot[i], PF_USED)) {
            if (g_slot[i].fd == fd) s = &g_slot[i];
            else pf_release(&g_slot[i], PF_USED);
        }
    for (i = 0; i < PF_SLOTS && !s; i++)
        if (pf_claim(&g_slot[i], PF_FREE)) {
            s = &g_slot[i];
            __atomic_fetch_add(&g_tracked, 1, __ATOMIC_RELAXED);
        }
    for (i = 0; i < PF_SLOTS && !s; i++)                /* full: take the place of a descriptor that was closed */
        if (pf_claim(&g_slot[i], PF_USED)) {
            if (!pf_live(&g_slot[i])) s = &g_slot[i];
            else pf_release(&g_slot[i], PF_USED);
        }
    if (!s) return;                                     /* 32 live ones: this descriptor is a plain snapshot */
    s->fd = fd;
    s->kind = kind;
    s->dev = dev;
    s->ino = ino;
    memcpy(s->path, path, n + 1);
    pf_release(s, PF_USED);
}

/* The caller goes back to the start of `fd` (lseek to 0, rewind, pread at
 * 0): if `fd` is one of ours, give it the file's content of now. The file
 * offset stays where it was. */
static void pf_rewind(int fd)
{
    for (int i = 0; i < PF_SLOTS; i++) {
        struct pf_slot *s = &g_slot[i];
        if (__atomic_load_n(&s->fd, __ATOMIC_RELAXED) != fd || !pf_claim(s, PF_USED)) continue;
        if (s->fd != fd) { pf_release(s, PF_USED); continue; }
        if (!pf_live(s)) {                              /* closed, or the number now names another file */
            __atomic_fetch_sub(&g_tracked, 1, __ATOMIC_RELAXED);
            pf_release(s, PF_FREE);
            return;
        }
        long src = vt_sc(SYS_openat, AT_FDCWD, s->path, O_RDONLY | O_CLOEXEC);
        if (!vt_sys_err(src)) {
            long fdfl = vt_sc(SYS_fcntl, fd, F_GETFD), fl = vt_sc(SYS_fcntl, fd, F_GETFL);
            long pos = vt_sc(SYS_lseek, fd, 0, SEEK_CUR);       /* the caller's call decides the offset, not this */
            uint64_t dev, ino;
            if (pf_replace(src, fd, s->kind, (!vt_sys_err(fdfl) && (fdfl & FD_CLOEXEC)) ? O_CLOEXEC : 0,
                           vt_sys_err(fl) ? 0 : (int)fl, &dev, &ino) == 0) {
                s->dev = dev;
                s->ino = ino;
                if (pos > 0) vt_sc(SYS_lseek, fd, pos, SEEK_SET);
            }
            vt_sc(SYS_close, src);
        }
        pf_release(s, PF_USED);
        return;
    }
}

/* ---- after a successful open --------------------------------------------------------------------- */
/* `fd` was just opened read-only on a path ending in `stat` or `uptime`.
 * `flags`: the caller's open flags, or -1 when only the descriptor is known
 * (stdio). Returns `fd`, whatever happens. */
static int pf_fix(int fd, int flags)
{
    struct statfs sf;
    char link[40], path[PF_PATH];
    if (vt_sc(SYS_fstatfs, fd, &sf) != 0 || (long)sf.f_type != PF_PROC_MAGIC) return fd;
    pf_fd_path(link, fd);
    long n = vt_sc(SYS_readlinkat, AT_FDCWD, link, path, sizeof path);
    if (n <= 0 || n >= (long)sizeof path) return fd;
    path[n] = 0;
    int kind = pf_classify(path, (size_t)n);
    if (kind == PF_NONE) return fd;
    int cloexec, status = 0;
    if (flags == -1) {
        long fdfl = vt_sc(SYS_fcntl, fd, F_GETFD);
        cloexec = (!vt_sys_err(fdfl) && (fdfl & FD_CLOEXEC)) ? O_CLOEXEC : 0;
    } else {
        cloexec = flags & O_CLOEXEC;
        status = flags;
    }
    uint64_t dev, ino;
    if (pf_replace(fd, fd, kind, cloexec, status, &dev, &ino) == 0) pf_track(fd, kind, path, (size_t)n, dev, ino);
    return fd;
}

/* ---- the open family ----------------------------------------------------------------------------------- */
int __open_2(const char *path, int flags);
int __open64_2(const char *path, int flags);
int __openat_2(int dirfd, const char *path, int flags);
int __openat64_2(int dirfd, const char *path, int flags);

VT_REAL_DEF(open)
VT_REAL_DEF(open64)
VT_REAL_DEF(openat)
VT_REAL_DEF(openat64)
VT_REAL_DEF(__open_2)
VT_REAL_DEF(__open64_2)
VT_REAL_DEF(__openat_2)
VT_REAL_DEF(__openat64_2)
VT_REAL_DEF(fopen)
VT_REAL_DEF(fopen64)
VT_REAL_DEF(freopen)
VT_REAL_DEF(freopen64)
VT_REAL_DEF(lseek)
VT_REAL_DEF(lseek64)
VT_REAL_DEF(pread)
VT_REAL_DEF(pread64)
VT_REAL_DEF(rewind)
VT_REAL_DEF(fseek)
VT_REAL_DEF(fseeko)
VT_REAL_DEF(fseeko64)
VT_REAL_DEF(fsetpos)
VT_REAL_DEF(fsetpos64)
VT_REAL_DEF(sysinfo)

#define PF_MODE(flags, mode) do { \
        if (PF_NEEDS_MODE(flags)) { va_list ap_; va_start(ap_, flags); (mode) = va_arg(ap_, mode_t); va_end(ap_); } \
    } while (0)
#define PF_RAW_OPENAT(dirfd, path, flags, mode) \
    ((int)vt_syscall_ret(vt_sc(SYS_openat, (dirfd), (path), (flags), (mode))))
#define PF_DONE(fd, path, flags) return ((fd) >= 0 && pf_wanted((path), (flags))) ? pf_fix((fd), (flags)) : (fd)

VT_EXPORT int open(const char *path, int flags, ...)
{
    mode_t mode = 0;
    PF_MODE(flags, mode);
    int fd = PF_RESOLVED(open) ? VT_REAL(open)(path, flags, mode) : PF_RAW_OPENAT(AT_FDCWD, path, flags, mode);
    PF_DONE(fd, path, flags);
}
VT_EXPORT int open64(const char *path, int flags, ...)
{
    mode_t mode = 0;
    PF_MODE(flags, mode);
    int fd = PF_RESOLVED(open64) ? VT_REAL(open64)(path, flags, mode) : PF_RAW_OPENAT(AT_FDCWD, path, flags, mode);
    PF_DONE(fd, path, flags);
}
VT_EXPORT int openat(int dirfd, const char *path, int flags, ...)
{
    mode_t mode = 0;
    PF_MODE(flags, mode);
    int fd = PF_RESOLVED(openat) ? VT_REAL(openat)(dirfd, path, flags, mode) : PF_RAW_OPENAT(dirfd, path, flags, mode);
    PF_DONE(fd, path, flags);
}
VT_EXPORT int openat64(int dirfd, const char *path, int flags, ...)
{
    mode_t mode = 0;
    PF_MODE(flags, mode);
    int fd = PF_RESOLVED(openat64) ? VT_REAL(openat64)(dirfd, path, flags, mode) : PF_RAW_OPENAT(dirfd, path, flags, mode);
    PF_DONE(fd, path, flags);
}

/* The targets of open() and openat() compiled with _FORTIFY_SOURCE and flags
 * the compiler could not see: libc's versions abort when the flags need a
 * mode, then open. */
VT_EXPORT int __open_2(const char *path, int flags)
{
    int fd = PF_RESOLVED(__open_2) ? VT_REAL(__open_2)(path, flags) : PF_RAW_OPENAT(AT_FDCWD, path, flags, 0);
    PF_DONE(fd, path, flags);
}
VT_EXPORT int __open64_2(const char *path, int flags)
{
    int fd = PF_RESOLVED(__open64_2) ? VT_REAL(__open64_2)(path, flags) : PF_RAW_OPENAT(AT_FDCWD, path, flags, 0);
    PF_DONE(fd, path, flags);
}
VT_EXPORT int __openat_2(int dirfd, const char *path, int flags)
{
    int fd = PF_RESOLVED(__openat_2) ? VT_REAL(__openat_2)(dirfd, path, flags) : PF_RAW_OPENAT(dirfd, path, flags, 0);
    PF_DONE(fd, path, flags);
}
VT_EXPORT int __openat64_2(int dirfd, const char *path, int flags)
{
    int fd = PF_RESOLVED(__openat64_2) ? VT_REAL(__openat64_2)(dirfd, path, flags) : PF_RAW_OPENAT(dirfd, path, flags, 0);
    PF_DONE(fd, path, flags);
}

/* stdio. libc's fopen opens the file from inside libc, out of reach, so the
 * stream is opened by the real function and the file behind its descriptor
 * is replaced before anything was read through it. Read-only modes only. */
static inline int pf_stdio_wanted(const char *path, const char *mode)
{
    if (!path || !mode || mode[0] != 'r') return 0;
    for (const char *m = mode + 1; *m && *m != ','; m++)
        if (*m == '+') return 0;
    return pf_name_hit(path) && vt_enter();
}

VT_EXPORT FILE *fopen(const char *restrict path, const char *restrict mode)
{
    FILE *fp = VT_REAL(fopen)(path, mode);
    if (fp && pf_stdio_wanted(path, mode)) pf_fix(fileno_unlocked(fp), -1);
    return fp;
}
VT_EXPORT FILE *fopen64(const char *restrict path, const char *restrict mode)
{
    FILE *fp = VT_REAL(fopen64)(path, mode);
    if (fp && pf_stdio_wanted(path, mode)) pf_fix(fileno_unlocked(fp), -1);
    return fp;
}
VT_EXPORT FILE *freopen(const char *restrict path, const char *restrict mode, FILE *restrict stream)
{
    FILE *fp = VT_REAL(freopen)(path, mode, stream);
    if (fp && pf_stdio_wanted(path, mode)) pf_fix(fileno_unlocked(fp), -1);
    return fp;
}
VT_EXPORT FILE *freopen64(const char *restrict path, const char *restrict mode, FILE *restrict stream)
{
    FILE *fp = VT_REAL(freopen64)(path, mode, stream);
    if (fp && pf_stdio_wanted(path, mode)) pf_fix(fileno_unlocked(fp), -1);
    return fp;
}

/* ---- back to the start ----------------------------------------------------------------------------------------- */
#define PF_TRACKED() __builtin_expect(__atomic_load_n(&g_tracked, __ATOMIC_RELAXED) != 0, 0)

VT_EXPORT off_t lseek(int fd, off_t offset, int whence)
{
    if (PF_TRACKED() && offset == 0 && whence == SEEK_SET) pf_rewind(fd);
    if (!PF_RESOLVED(lseek)) return (off_t)vt_syscall_ret(vt_sc(SYS_lseek, fd, offset, whence));
    return VT_REAL(lseek)(fd, offset, whence);
}
VT_EXPORT off64_t lseek64(int fd, off64_t offset, int whence)
{
    if (PF_TRACKED() && offset == 0 && whence == SEEK_SET) pf_rewind(fd);
    if (!PF_RESOLVED(lseek64)) return (off64_t)vt_syscall_ret(vt_sc(SYS_lseek, fd, offset, whence));
    return VT_REAL(lseek64)(fd, offset, whence);
}
VT_EXPORT ssize_t pread(int fd, void *buf, size_t n, off_t offset)
{
    if (PF_TRACKED() && offset == 0) pf_rewind(fd);
    if (!PF_RESOLVED(pread)) return (ssize_t)vt_syscall_ret(vt_sc(SYS_pread64, fd, buf, n, offset));
    return VT_REAL(pread)(fd, buf, n, offset);
}
VT_EXPORT ssize_t pread64(int fd, void *buf, size_t n, off64_t offset)
{
    if (PF_TRACKED() && offset == 0) pf_rewind(fd);
    if (!PF_RESOLVED(pread64)) return (ssize_t)vt_syscall_ret(vt_sc(SYS_pread64, fd, buf, n, offset));
    return VT_REAL(pread64)(fd, buf, n, offset);
}

/* stdio. libc seeks from inside itself, so the descriptor gets its fresh
 * content before the real function runs. Not when libc will answer the seek
 * to 0 from the stream's buffer without a system call (glibc's
 * _IO_new_file_seekoff: the buffer starts at file offset 0 and the stream
 * knows its offset, i.e. no fflush came first): the stream then goes on with
 * the copy it has, as it would on a real /proc file, and a later read at the
 * old offset must find the end of that same copy. */
static void pf_stdio_rewind(FILE *fp)
{
    if (!fp) return;
    if (fp->_mode <= 0 && fp->_offset != -1 && fp->_IO_read_base != NULL && fp->_offset > 0
        && fp->_offset - (fp->_IO_read_end - fp->_IO_buf_base) <= 0)
        return;
    pf_rewind(fileno_unlocked(fp));
}

VT_EXPORT void rewind(FILE *stream)
{
    if (PF_TRACKED()) pf_stdio_rewind(stream);
    VT_REAL(rewind)(stream);
}
VT_EXPORT int fseek(FILE *stream, long offset, int whence)
{
    if (PF_TRACKED() && offset == 0 && whence == SEEK_SET) pf_stdio_rewind(stream);
    return VT_REAL(fseek)(stream, offset, whence);
}
VT_EXPORT int fseeko(FILE *stream, off_t offset, int whence)
{
    if (PF_TRACKED() && offset == 0 && whence == SEEK_SET) pf_stdio_rewind(stream);
    return VT_REAL(fseeko)(stream, offset, whence);
}
VT_EXPORT int fseeko64(FILE *stream, off64_t offset, int whence)
{
    if (PF_TRACKED() && offset == 0 && whence == SEEK_SET) pf_stdio_rewind(stream);
    return VT_REAL(fseeko64)(stream, offset, whence);
}
VT_EXPORT int fsetpos(FILE *stream, const fpos_t *pos)
{
    if (PF_TRACKED() && pos && pos->__pos == 0) pf_stdio_rewind(stream);
    return VT_REAL(fsetpos)(stream, pos);
}
VT_EXPORT int fsetpos64(FILE *stream, const fpos64_t *pos)
{
    if (PF_TRACKED() && pos && pos->__pos == 0) pf_stdio_rewind(stream);
    return VT_REAL(fsetpos64)(stream, pos);
}

/* ---- sysinfo ------------------------------------------------------------------------------------------------- */
static void pf_sysinfo(struct sysinfo *info)            /* the kernel rounds up */
{
    struct pf_times t;
    pf_times(&t, -1);
    int64_t up = vt_proc_uptime_ns(t.now_v, t.boot_v);
    info->uptime = (__typeof__(info->uptime))(up / VT_NS_PER_S + (up % VT_NS_PER_S != 0));
}

VT_EXPORT int sysinfo(struct sysinfo *info)
{
    int r = PF_RESOLVED(sysinfo) ? VT_REAL(sysinfo)(info) : (int)vt_syscall_ret(vt_sc(SYS_sysinfo, info));
    if (r == 0 && vt_enter()) pf_sysinfo(info);
    return r;
}

/* ---- syscall() forms (the handlers run only when the library is ready) ----------------------------------------- */
static long pf_sys_openat(long a0, long a1, long a2, long a3, long a4, long a5)
{
    long r = vt_syscall_raw(SYS_openat, a0, a1, a2, a3, a4, a5);
    if (r >= 0 && pf_wanted((const char *)a1, (int)a2)) pf_fix((int)r, (int)a2);
    return r;
}
#ifdef SYS_open
static long pf_sys_open(long a0, long a1, long a2, long a3, long a4, long a5)
{
    long r = vt_syscall_raw(SYS_open, a0, a1, a2, a3, a4, a5);
    if (r >= 0 && pf_wanted((const char *)a0, (int)a1)) pf_fix((int)r, (int)a1);
    return r;
}
#endif
#ifdef SYS_openat2
static long pf_sys_openat2(long a0, long a1, long a2, long a3, long a4, long a5)
{
    long r = vt_syscall_raw(SYS_openat2, a0, a1, a2, a3, a4, a5);
    if (r >= 0 && a2 != 0) {                            /* struct open_how starts with u64 flags */
        int flags = (int)*(const uint64_t *)a2;
        if (pf_wanted((const char *)a1, flags)) pf_fix((int)r, flags);
    }
    return r;
}
#endif
static long pf_sys_sysinfo(long a0, long a1, long a2, long a3, long a4, long a5)
{
    long r = vt_syscall_raw(SYS_sysinfo, a0, a1, a2, a3, a4, a5);
    if (r == 0 && a0 != 0) pf_sysinfo((struct sysinfo *)a0);
    return r;
}
static long pf_sys_lseek(long a0, long a1, long a2, long a3, long a4, long a5)
{
    if (PF_TRACKED() && a1 == 0 && (int)a2 == SEEK_SET) pf_rewind((int)a0);
    return vt_syscall_raw(SYS_lseek, a0, a1, a2, a3, a4, a5);
}
static long pf_sys_pread64(long a0, long a1, long a2, long a3, long a4, long a5)
{
    if (PF_TRACKED() && a3 == 0) pf_rewind((int)a0);
    return vt_syscall_raw(SYS_pread64, a0, a1, a2, a3, a4, a5);
}

__attribute__((constructor)) static void procfs_ctor(void)
{
    vt_syscall_register(SYS_openat, pf_sys_openat);
#ifdef SYS_open
    vt_syscall_register(SYS_open, pf_sys_open);
#endif
#ifdef SYS_openat2
    vt_syscall_register(SYS_openat2, pf_sys_openat2);
#endif
    vt_syscall_register(SYS_sysinfo, pf_sys_sysinfo);
    vt_syscall_register(SYS_lseek, pf_sys_lseek);
    vt_syscall_register(SYS_pread64, pf_sys_pread64);
}

#endif /* VT_PROCFS */
