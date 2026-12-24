/* libvtime core: init, bypass, the page and segment mappings, the seqlock
 * reader, clock and deadline arithmetic, real-symbol resolution, stats and
 * the fork hooks. */
#define _GNU_SOURCE
#include "vtime_internal.h"

#include <dlfcn.h>
#include <fcntl.h>
#include <pthread.h>
#include <string.h>
#include <sys/auxv.h>
#include <sys/mman.h>
#include <sys/stat.h>

int vt_state;
struct vtime_stats vt_stats = { .p2b = VT_P2B };

static const struct vt_page *g_page;
static const struct vt_seg *g_segs;
static uint32_t g_seg_mapped;                  /* records of the table this process has mapped */
static int64_t g_tai_off;                      /* real TAI - real REALTIME at init, whole seconds */
static uint32_t g_fork_gen;
static void (*g_fork_hooks[VT_FORK_HOOKS_MAX])(void);
static int g_nhooks;

void vt_conn_fork_child(void) VT_HIDDEN;       /* conn.c */

/* ---- failure: one line on fd 2, then _exit(127) ----------------------------------- */
static char *put_str(char *p, const char *s) { while (*s) *p++ = *s++; return p; }
static char *put_int(char *p, long v)
{
    char tmp[24]; int n = 0;
    unsigned long u = v < 0 ? (unsigned long)-v : (unsigned long)v;
    if (v < 0) *p++ = '-';
    do { tmp[n++] = (char)('0' + u % 10); u /= 10; } while (u);
    while (n) *p++ = tmp[--n];
    return p;
}
static void __attribute__((noreturn)) vt_die(const char *what, long err)
{
    char buf[200], *p = buf;
    p = put_str(p, "libvtime: ");
    p = put_str(p, what);
    p = put_str(p, " (errno ");
    p = put_int(p, err);
    p = put_str(p, ")\n");
    vt_sc(SYS_write, 2, buf, p - buf);
    for (;;) vt_sc(SYS_exit_group, 127);
}

/* ---- bypass -------------------------------------------------------------------------- */
extern char **environ;
static int bypass_requested(void)
{
    char **e = environ;
    if (!e) return 0;
    for (; *e; e++)
        if (strcmp(*e, "VTIME_BYPASS=1") == 0)
            return vt_sc(SYS_getuid) == 0 && vt_sc(SYS_geteuid) == 0 && getauxval(AT_SECURE) == 0;
    return 0;
}

/* ---- mappings ------------------------------------------------------------------------- */
static void __attribute__((noreturn)) die_path(const char *what, const char *path, long err)
{
    char msg[96], *p = put_str(msg, what);
    p = put_str(p, path); *p = 0;
    vt_die(msg, err);
}

/* The file, open read-only and at least `len` bytes long. Any failure is fatal. */
static long open_file(const char *path, size_t len)
{
    long fd = vt_sc(SYS_openat, AT_FDCWD, path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) die_path("cannot open ", path, -fd);
    struct stat st;
    long r = vt_sc(SYS_fstat, fd, &st);
    if (r == 0 && (uint64_t)st.st_size < len) r = -EINVAL;
    if (r != 0) die_path("cannot map ", path, -r);
    return fd;
}

static long map_fd(long fd, size_t len) { return vt_sc(SYS_mmap, 0, len, PROT_READ, MAP_SHARED, fd, 0); }

/* Give the process an fd table with room for the descriptors the library
 * keeps at 512 and above (vt_fd_move_high), now, while it has one thread. The kernel
 * grows the table at the first descriptor that does not fit, and when the
 * table is shared between threads that growth waits for an RCU grace period:
 * the first timed wait of a threaded process then stalled 10 to 35 ms inside
 * conn_open. `fd` is any open descriptor; a refusal (RLIMIT_NOFILE at or
 * below 512) changes nothing, vt_fd_move_high falls back the same way. */
static void fd_table_pregrow(long fd)
{
    long hi = vt_sc(SYS_fcntl, fd, F_DUPFD_CLOEXEC, 512);
    if (hi >= 0) vt_sc(SYS_close, hi);
}

static const struct vt_page *map_page(void)
{
    long fd = open_file(VT_PAGE_PATH, VT_PAGE_SIZE);
    long m = map_fd(fd, VT_PAGE_SIZE);
    if (vt_sys_err(m)) die_path("cannot map ", VT_PAGE_PATH, -m);
    const struct vt_page *pg = (const struct vt_page *)m;
    if (pg->magic != VT_MAGIC || pg->version != VT_VERSION || pg->mode != VT_MODE_VIRTUAL)
        vt_die("invalid page " VT_PAGE_PATH, 0);
    fd_table_pregrow(fd);
    vt_sc(SYS_close, fd);
    return pg;
}

/* The segment table: the whole reservation (VT_SEG_CAP records, 32 MiB of
 * address space). A shared file mapping counts against RLIMIT_AS, so under a
 * modest `ulimit -v` that mapping fails where the program itself would run:
 * then map only the records in use plus room for 4096 more. A process that
 * outlives those appends maps later stamps through its last mapped record
 * and the page record (vt_segments). */
#define VT_SEG_SHORT_SPARE 4096u
static const struct vt_seg *map_segments(const struct vt_page *pg)
{
    size_t full = (size_t)VT_SEG_CAP * VT_SEG_SIZE;
    long fd = open_file(VT_SEG_PATH, full);
    long m = map_fd(fd, full);
    uint32_t mapped = VT_SEG_CAP;
    if (m == -ENOMEM) {
        uint32_t n = __atomic_load_n((uint32_t *)&pg->nsegments, __ATOMIC_ACQUIRE);
        if (n > VT_SEG_CAP) n = VT_SEG_CAP;
        size_t len = (((size_t)n + VT_SEG_SHORT_SPARE) * VT_SEG_SIZE + 4095) & ~(size_t)4095;
        if (len < full) {
            m = map_fd(fd, len);
            mapped = (uint32_t)(len / VT_SEG_SIZE);
        }
    }
    vt_sc(SYS_close, fd);
    if (vt_sys_err(m)) die_path("cannot map ", VT_SEG_PATH, -m);
    g_seg_mapped = mapped;
    return (const struct vt_seg *)m;
}

/* ---- last good snapshot (stuck-writer fallback) ------------------------------------------ */
static struct {
    uint32_t seq;                              /* local seqlock */
    uint32_t page_seq;                         /* page seq the copy was taken at */
    int64_t v_base, real_anchor, rt_offset, short_wait_ns, a_real, a_virt;
    uint32_t k_num, k_den, epoch, nsegments;
} g_last;

static void last_good_store(const struct vt_snap *s, uint32_t page_seq)
{
    uint32_t q = __atomic_load_n(&g_last.seq, __ATOMIC_RELAXED);
    if ((q & 1) || !__atomic_compare_exchange_n(&g_last.seq, &q, q + 1, 0, __ATOMIC_ACQUIRE, __ATOMIC_RELAXED))
        return;                                /* another thread is storing: skip */
    g_last.v_base = s->v_base; g_last.real_anchor = s->real_anchor;
    g_last.rt_offset = s->rt_offset; g_last.short_wait_ns = s->short_wait_ns;
    g_last.k_num = s->k_num; g_last.k_den = s->k_den;
    g_last.epoch = s->epoch; g_last.nsegments = s->nsegments;
    g_last.a_real = s->a_real; g_last.a_virt = s->a_virt;
    __atomic_store_n(&g_last.page_seq, page_seq, __ATOMIC_RELAXED);
    __atomic_store_n(&g_last.seq, q + 2, __ATOMIC_RELEASE);
}

/* 1 when a consistent copy was loaded. Bounded: the storer may be the very
 * thread a signal handler interrupted. */
static int last_good_load(struct vt_snap *s)
{
    for (int i = 0; i < 4096; i++) {
        uint32_t q = __atomic_load_n(&g_last.seq, __ATOMIC_ACQUIRE);
        if (!(q & 1)) {
            s->v_base = g_last.v_base; s->real_anchor = g_last.real_anchor;
            s->rt_offset = g_last.rt_offset; s->short_wait_ns = g_last.short_wait_ns;
            s->k_num = g_last.k_num; s->k_den = g_last.k_den;
            s->epoch = g_last.epoch; s->nsegments = g_last.nsegments;
            s->a_real = g_last.a_real; s->a_virt = g_last.a_virt;
            __atomic_thread_fence(__ATOMIC_ACQUIRE);
            if (__atomic_load_n(&g_last.seq, __ATOMIC_ACQUIRE) == q) return 1;
        }
        vt_sc(SYS_sched_yield);
    }
    return 0;
}

/* ---- seqlock reader ------------------------------------------------------------------------ */
/* The odd page seq of a writer that stayed in its section past the 100 ms bound (0: none; a
 * latched value is always odd). While the page still shows it, a read takes the last good
 * snapshot at once instead of spinning another 100 ms: a stuck page costs the bound once per
 * process, not once per read. The first read that finds an even seq clears it. */
static uint32_t g_stuck_seq;

/* `clock` 0: page fields only, no clock sample (real_mono and vmono are 0). */
static inline __attribute__((always_inline)) void snapshot(struct vt_snap *s, int clock)
{
    const volatile struct vt_page *p = g_page;
    uint32_t *seqp = (uint32_t *)&g_page->seq;
    unsigned tries = 0;
    int64_t t0 = 0;

    for (;;) {
        uint32_t s1 = __atomic_load_n(seqp, __ATOMIC_ACQUIRE);
        if (__builtin_expect(s1 & 1, 0) && s1 == __atomic_load_n(&g_stuck_seq, __ATOMIC_RELAXED)
            && last_good_load(s)) {
            s->real_mono = clock ? vt_real_mono_ns() : 0;
            VT_STAT_INC(seq_stuck);
            break;
        }
        if (!(s1 & 1)) {
            s->v_base = p->v_base_ns;
            s->real_anchor = p->real_anchor_ns;
            s->rt_offset = p->rt_offset_ns;
            s->k_num = p->k_num;
            s->k_den = p->k_den;
            s->epoch = p->epoch;
            s->nsegments = p->nsegments;
            s->short_wait_ns = p->short_wait_ns;
            s->a_real = p->anchor_realtime_coarse_ns;  /* the page record: same section as rate and nsegments */
            s->a_virt = p->anchor_virt_realtime_ns;
            s->real_mono = clock ? vt_real_mono_ns() : 0;   /* inside the retry loop, after the copy */
            __atomic_thread_fence(__ATOMIC_ACQUIRE);
            if (__atomic_load_n(seqp, __ATOMIC_ACQUIRE) == s1) {
                if (__builtin_expect(__atomic_load_n(&g_stuck_seq, __ATOMIC_RELAXED) != 0, 0))
                    __atomic_store_n(&g_stuck_seq, 0, __ATOMIC_RELAXED);   /* the page is readable again */
                if (__builtin_expect(s1 != __atomic_load_n(&g_last.page_seq, __ATOMIC_RELAXED), 0))
                    last_good_store(s, s1);
                break;
            }
        }
        if (++tries > 128) {
            int64_t now = vt_real_mono_ns();
            if (t0 == 0) {
                t0 = now;
            } else if (now - t0 > 100000000LL) {       /* writer stuck for 100 ms */
                if (last_good_load(s)) {
                    uint32_t s2 = __atomic_load_n(seqp, __ATOMIC_ACQUIRE);
                    if (s2 & 1) __atomic_store_n(&g_stuck_seq, s2, __ATOMIC_RELAXED);
                    s->real_mono = clock ? now : 0;
                    VT_STAT_INC(seq_stuck);
                    break;
                }
                t0 = now;
            }
            vt_sc(SYS_sched_yield);
        }
    }
    if (__builtin_expect(s->k_den == 0, 0)) s->k_den = 1;
    s->vmono = clock ? vt_vmono(s->v_base, s->real_anchor, s->k_num, s->k_den, s->real_mono) : 0;
}

void vt_snapshot(struct vt_snap *s) { snapshot(s, 1); }
void vt_snapshot_fields(struct vt_snap *s) { snapshot(s, 0); }

/* ---- init ------------------------------------------------------------------------------------ */
int vt_init_slow(void)
{
    int st = __atomic_load_n(&vt_state, __ATOMIC_ACQUIRE);
    if (st == VT_ST_READY) return 1;
    if (st != VT_ST_UNINIT) return 0;                  /* bypass, or init in progress elsewhere */
    if (!__atomic_compare_exchange_n(&vt_state, &st, VT_ST_INITING, 0, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE))
        return st == VT_ST_READY;

    if (bypass_requested()) {
        __atomic_store_n(&vt_state, VT_ST_BYPASS, __ATOMIC_RELEASE);
        return 0;
    }

    const struct vt_page *pg = map_page();
    g_segs = map_segments(pg);
    g_page = pg;

    /* TAI - UTC is a whole number of seconds; rounding removes the sampling jitter */
    int64_t d = vt_real_clock_ns(CLOCK_TAI) - vt_real_clock_ns(CLOCK_REALTIME);
    g_tai_off = ((d + (d >= 0 ? VT_NS_PER_S / 2 : -VT_NS_PER_S / 2)) / VT_NS_PER_S) * VT_NS_PER_S;

    /* First good snapshot. A page left mid-write (a clock killed inside its write section) is
     * waited for, up to 5 s, for a restarted clock to repair it. After that the process starts
     * on the real-mode time function (V_mono = CLOCK_MONOTONIC, V_realtime = CLOCK_REALTIME,
     * file times identity) as its last good snapshot, latched to the stuck seq: it runs on the
     * wall clock until the page changes, instead of exiting 127. */
    uint32_t *seqp = (uint32_t *)&pg->seq;
    int64_t t0 = vt_real_mono_ns(), el;
    uint32_t s1;
    while ((s1 = __atomic_load_n(seqp, __ATOMIC_ACQUIRE)) & 1) {
        el = vt_real_mono_ns() - t0;
        if (el > 5 * VT_NS_PER_S) break;
        if (el > 100000000LL) vt_real_sleep_ns(1000000LL);   /* a normal write takes microseconds */
        else vt_sc(SYS_sched_yield);
    }
    struct vt_snap s;
    if (s1 & 1) {
        int64_t m = vt_real_mono_ns(), rt = vt_real_clock_ns(CLOCK_REALTIME);
        s.v_base = s.real_anchor = m;
        s.rt_offset = rt - m;
        s.k_num = s.k_den = 1;
        s.short_wait_ns = pg->short_wait_ns;
        s.epoch = pg->epoch;
        s.nsegments = 1;                       /* record 0 and an identity page record from now on */
        s.a_real = s.a_virt = rt;
        last_good_store(&s, s1);
        __atomic_store_n(&g_stuck_seq, s1, __ATOMIC_RELAXED);
        VT_STAT_INC(seq_stuck);
    } else {
        vt_snapshot(&s);
        last_good_store(&s, __atomic_load_n(seqp, __ATOMIC_ACQUIRE));
    }

    __atomic_store_n(&vt_state, VT_ST_READY, __ATOMIC_RELEASE);
    return 1;
}

/* ---- fork -------------------------------------------------------------------------------------- */
static void fork_child(void)
{
    __atomic_fetch_add(&g_fork_gen, 1, __ATOMIC_RELAXED);
    vt_conn_fork_child();
    int n = __atomic_load_n(&g_nhooks, __ATOMIC_ACQUIRE);
    for (int i = 0; i < n && i < VT_FORK_HOOKS_MAX; i++)
        if (g_fork_hooks[i]) g_fork_hooks[i]();
}

void vt_atfork_child(void (*fn)(void))
{
    int i = __atomic_fetch_add(&g_nhooks, 1, __ATOMIC_ACQ_REL);
    if (i < VT_FORK_HOOKS_MAX) g_fork_hooks[i] = fn;
    else __atomic_store_n(&g_nhooks, VT_FORK_HOOKS_MAX, __ATOMIC_RELEASE);
}

uint32_t vt_fork_generation(void) { return __atomic_load_n(&g_fork_gen, __ATOMIC_RELAXED); }

__attribute__((constructor)) static void vt_ctor(void)
{
    if (vt_enter()) pthread_atfork(NULL, NULL, fork_child);
}

/* ---- real symbols --------------------------------------------------------------------------------- */
static long vt_missing(void) { errno = ENOSYS; return -1; }

void *vt_resolve(void **slot, const char *name)
{
    void *p = __atomic_load_n(slot, __ATOMIC_ACQUIRE);
    if (p) return p;
    p = dlsym(RTLD_NEXT, name);
    if (!p) p = (void *)vt_missing;
    __atomic_store_n(slot, p, __ATOMIC_RELEASE);
    return p;
}

/* ---- stats ------------------------------------------------------------------------------------------ */
VT_EXPORT const struct vtime_stats *vtime_stats(void) { return &vt_stats; }

/* ---- clocks and deadlines ----------------------------------------------------------------------------- */
int64_t vt_clock_offset(const struct vt_snap *s, int cls)
{
    switch (cls) {
    case VT_CLK_REALTIME: return s->rt_offset;
    case VT_CLK_TAI:      return s->rt_offset + g_tai_off;
    default:              return 0;
    }
}

int vt_clock_now(clockid_t id, int64_t *out_ns)
{
    int cls = vt_clock_class(id);
    if (cls == VT_CLK_NONE) return -1;
    struct vt_snap s;
    vt_snapshot(&s);
    *out_ns = s.vmono + vt_clock_offset(&s, cls);
    return 0;
}

/* VT_DL_UNTIMED also sets *T: the deadline itself, saturated at INT64_MAX.
 * A valid timespec is never negative, so every overflow here is upwards. */
int vt_deadline_rel_ns(const struct vt_snap *s, int64_t rel_ns, int64_t *T)
{
    if (rel_ns < 0) return VT_DL_INVALID;
    if (rel_ns == 0) return VT_DL_ZERO;
    if (__builtin_add_overflow(s->vmono, rel_ns, T)) { *T = INT64_MAX; return VT_DL_UNTIMED; }
    return rel_ns > VT_MAX_AHEAD_NS ? VT_DL_UNTIMED : VT_DL_TIMED;
}

int vt_deadline_rel(const struct vt_snap *s, const struct timespec *rel, int64_t *T)
{
    int64_t d;
    if (!vt_ts_valid(rel)) return VT_DL_INVALID;
    if (!vt_ts_to_ns(rel, &d)) { *T = INT64_MAX; return VT_DL_UNTIMED; }
    return vt_deadline_rel_ns(s, d, T);
}

int vt_deadline_abs(const struct vt_snap *s, clockid_t clk, const struct timespec *abs, int64_t *T)
{
    int cls = vt_clock_class(clk);
    int64_t a, t;
    if (cls == VT_CLK_NONE) return VT_DL_REALCLOCK;
    if (!vt_ts_valid(abs)) return VT_DL_INVALID;
    if (!vt_ts_to_ns(abs, &a) || __builtin_sub_overflow(a, vt_clock_offset(s, cls), &t)) {
        *T = INT64_MAX;
        return VT_DL_UNTIMED;
    }
    *T = t;
    return t > s->vmono && t - s->vmono > VT_MAX_AHEAD_NS ? VT_DL_UNTIMED : VT_DL_TIMED;
}

int vt_translate_abs(clockid_t clk, const struct timespec *abs, struct timespec *real_abs)
{
    struct vt_snap s;
    int64_t T, r;
    vt_snapshot(&s);
    /* a translation-only wait is never registered, so the 2^53 ns limit of the wait protocol
     * does not apply: a deadline further ahead is translated like any other, saturating */
    int dl = vt_deadline_abs(&s, clk, abs, &T);
    if (dl != VT_DL_TIMED && dl != VT_DL_UNTIMED) return -1;
    int64_t rem = T > s.vmono ? T - s.vmono : 0;
    if (__builtin_add_overflow(vt_real_clock_ns(clk), rem, &r)) r = INT64_MAX;
    vt_ns_to_ts(r, real_abs);
    return 0;
}

int64_t vt_real_wait_ns(const struct vt_snap *s, int64_t T, int staged)
{
    if (s->k_num == 0) return -1;
    int64_t rem = vt_real_deadline(s->v_base, s->real_anchor, s->k_num, s->k_den, T, s->real_mono) - s->real_mono;
    if (rem < 0) rem = 0;
    if (staged && rem > 100000000LL) rem -= rem / 512;
    return rem;
}

/* ---- segments ------------------------------------------------------------------------------------------ */
const struct vt_seg *vt_segments(uint32_t *n, struct vt_seg *pr)
{
    struct vt_snap s;
    vt_snapshot_fields(&s);                    /* page record, rate and nsegments of one page write */
    *n = s.nsegments > g_seg_mapped ? g_seg_mapped : s.nsegments;
    if (pr) {
        pr->real_realtime_start_ns = s.a_real;
        pr->virt_realtime_start_ns = s.a_virt;
        pr->k_num = s.k_num;
        pr->k_den = s.k_den;
        pr->reserved = 0;
    }
    return g_segs;
}

int64_t vt_file_r2v(int64_t t_ns)
{
    uint32_t n;
    struct vt_seg pr;
    const struct vt_seg *rec = vt_segments(&n, &pr);
    return vt_seg_r2v(rec, n, &pr, t_ns, VT_P2B);
}

void vt_file_r2v_ts(struct timespec *ts)
{
    int64_t t;
    if ((ts->tv_sec == 0 && ts->tv_nsec == 0) || !vt_ts_to_ns(ts, &t)) return;
    vt_ns_to_ts(vt_file_r2v(t), ts);
}

int64_t vt_file_explicit(int64_t v_ns) { return vt_seg_explicit(g_segs, v_ns); }
