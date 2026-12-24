/* libvtime internal API. Everything a wrapper file needs.
 *
 * Layout of the library
 *   core.c       init, bypass, page + segment mappings, seqlock reader, clock
 *                arithmetic helpers, real-symbol resolution, stats, fork hooks
 *   conn.c       per-thread clock connection, fd table, vt_block, slice helpers
 *   clock.c      clock reads              sleep.c      sleeps
 *   fdwait.c     poll / select / epoll    translate.c  translation-only waits
 *   syscall.c    the variadic syscall() wrapper and its dispatch table
 * An extension group (thread waits, kernel timers, file times) adds its own
 * source file under src/; the Makefile compiles every .c file there, so no
 * other file changes.
 *
 * Rules for every source file
 *   - `#define _GNU_SOURCE` first, then include this header.
 *   - Exported interposers are marked VT_EXPORT; everything else is hidden
 *     (-fvisibility=hidden).
 *   - Never call a wrapped libc name from inside the library: the library is
 *     linked -Bsymbolic-functions, so `nanosleep(...)` here is OUR nanosleep.
 *     Use VT_REAL(name)(...) for the real libc function and vt_sc(SYS_x, ...)
 *     for a raw system call.
 *   - Wrappers of async-signal-safe functions take no lock and allocate nothing.
 *
 * Wrapper template
 *     VT_REAL_DEF(foo)
 *     VT_EXPORT int foo(args, const struct timespec *abs) {
 *         if (!vt_enter()) return VT_REAL(foo)(args, abs);          // 1. bypass (or init in progress)
 *         int saved = errno;                                        // 2.
 *         struct vt_snap s; int64_t T;
 *         vt_snapshot(&s);
 *         switch (vt_deadline_abs(&s, clk, abs, &T)) {              // 3.-4. (vt_deadline_rel for relative)
 *         case VT_DL_TIMED:   break;
 *         case VT_DL_UNTIMED: ... the untimed form of the same wait, not registered
 *         default:            return VT_REAL(foo)(args, abs);       // zero, invalid, real clock: untouched
 *         }
 *         if (T <= s.vmono) ... non-blocking form, report the timeout          // 5.
 *         ... vt_block(kind, T, fds, n, mask, 0, NULL), or the slice loop      // 6.
 *         ... translate to foo's convention; errno = saved on success          // 7.
 *     }
 * Test programs include this header too (through tests/lib/vt_test.h) for the
 * raw-syscall helpers and the arithmetic; the hidden functions are then just
 * declarations.
 */
#ifndef VTIME_INTERNAL_H
#define VTIME_INTERNAL_H

#ifndef _GNU_SOURCE
#error "#define _GNU_SOURCE before including vtime_internal.h"
#endif

#include <errno.h>
#include <poll.h>
#include <stddef.h>
#include <stdint.h>
#include <sys/syscall.h>
#include <sys/types.h>
#include <time.h>

#include "vtime_proto.h"
#include "vtime_stats.h"

#ifndef VT_P2B
#define VT_P2B 1            /* explicit file times (files.c); the Makefile passes -DVT_P2B=<0|1> */
#endif

#define VT_EXPORT __attribute__((visibility("default")))
#define VT_HIDDEN __attribute__((visibility("hidden")))

#define VT_NS_PER_S   1000000000LL
#define VT_DAY_NS     (86400LL * VT_NS_PER_S)

/* ------------------------------------------------------------------------
 * 1. Raw system calls. Return the kernel's value: >= 0, or -errno in
 *    [-4095, -1]. They never touch `errno` and never enter a wrapper.
 * ------------------------------------------------------------------------ */
#if defined(__aarch64__)
static inline long vt_raw_syscall(long nr, long a0, long a1, long a2, long a3, long a4, long a5)
{
    register long x8 __asm__("x8") = nr;
    register long x0 __asm__("x0") = a0;
    register long x1 __asm__("x1") = a1;
    register long x2 __asm__("x2") = a2;
    register long x3 __asm__("x3") = a3;
    register long x4 __asm__("x4") = a4;
    register long x5 __asm__("x5") = a5;
    __asm__ volatile("svc 0" : "+r"(x0) : "r"(x8), "r"(x1), "r"(x2), "r"(x3), "r"(x4), "r"(x5) : "memory", "cc");
    return x0;
}
#elif defined(__x86_64__)
static inline long vt_raw_syscall(long nr, long a0, long a1, long a2, long a3, long a4, long a5)
{
    long ret;
    register long r10 __asm__("r10") = a3;
    register long r8 __asm__("r8") = a4;
    register long r9 __asm__("r9") = a5;
    __asm__ volatile("syscall" : "=a"(ret) : "a"(nr), "D"(a0), "S"(a1), "d"(a2), "r"(r10), "r"(r8), "r"(r9)
                     : "rcx", "r11", "memory", "cc");
    return ret;
}
#else
#error "libvtime supports aarch64 and x86_64 only"
#endif

/* vt_sc(SYS_close, fd): raw syscall with 0..6 arguments (missing ones are 0). */
#define VT_SC_PAD_(nr, a0, a1, a2, a3, a4, a5, ...) \
    vt_raw_syscall((long)(nr), (long)(a0), (long)(a1), (long)(a2), (long)(a3), (long)(a4), (long)(a5))
#define vt_sc(...) VT_SC_PAD_(__VA_ARGS__, 0, 0, 0, 0, 0, 0, 0)

static inline int vt_sys_err(long r) { return (unsigned long)r >= (unsigned long)-4095L; }

/* Kernel result -> libc convention: value, or -1 with errno set. */
static inline long vt_syscall_ret(long r)
{
    if (vt_sys_err(r)) { errno = (int)-r; return -1; }
    return r;
}

/* Real (kernel) clocks, raw. */
static inline int64_t vt_real_clock_ns(clockid_t id)
{
    struct timespec ts;
    if (vt_sc(SYS_clock_gettime, id, &ts) != 0) return 0;
    return (int64_t)ts.tv_sec * VT_NS_PER_S + ts.tv_nsec;
}
static inline int64_t vt_real_mono_ns(void) { return vt_real_clock_ns(CLOCK_MONOTONIC); }

/* pid / tid as seen inside the container (never the values glibc caches). */
static inline int vt_getpid(void) { return (int)vt_sc(SYS_getpid); }
static inline int vt_gettid(void) { return (int)vt_sc(SYS_gettid); }

/* Kernel sigset size for ppoll / pselect6 / epoll_pwait. A glibc sigset_t
 * starts with the kernel's 8 bytes, so a `const sigset_t *` can be passed. */
#define VT_KSIGSET 8
/* Raw ppoll. `ts` is modified by the kernel (remaining time). `mask` may be NULL. */
static inline long vt_raw_ppoll(struct pollfd *fds, unsigned long n, struct timespec *ts, const void *mask)
{
    return vt_sc(SYS_ppoll, fds, n, ts, mask, VT_KSIGSET);
}
/* Real-time sleep that is invisible to the clock (tests, yields). */
static inline void vt_real_sleep_ns(int64_t ns)
{
    struct timespec ts = { ns / VT_NS_PER_S, ns % VT_NS_PER_S };
    while (vt_sc(SYS_clock_nanosleep, CLOCK_MONOTONIC, 0, &ts, &ts) == -EINTR) { }
}

static inline void vt_ns_to_ts(int64_t ns, struct timespec *ts)
{
    ts->tv_sec = ns / VT_NS_PER_S;
    ts->tv_nsec = ns % VT_NS_PER_S;
    if (ts->tv_nsec < 0) { ts->tv_nsec += VT_NS_PER_S; ts->tv_sec -= 1; }
}
/* 1 and *ns on success, 0 when seconds * 1e9 + nsec does not fit i64. */
static inline int vt_ts_to_ns(const struct timespec *ts, int64_t *ns)
{
    int64_t v;
    if (__builtin_mul_overflow((int64_t)ts->tv_sec, VT_NS_PER_S, &v)) return 0;
    if (__builtin_add_overflow(v, (int64_t)ts->tv_nsec, &v)) return 0;
    *ns = v;
    return 1;
}
static inline int vt_ts_valid(const struct timespec *ts)
{
    return ts->tv_sec >= 0 && (unsigned long)ts->tv_nsec < 1000000000UL;
}

/* ------------------------------------------------------------------------
 * 2. Arithmetic and the segment mapping, the same as the clock's Python side
 *    (src/rgym/clock/page.py: vt_vmono, vt_real_deadline, rate_span, real_to_virtual),
 *    and the process times of /proc.
 *    Pure functions; the `vectors` test group compiles them from this header.
 * ------------------------------------------------------------------------ */
/* all operands non-negative; u64 intermediates; k_den > 0 */
static inline int64_t vt_vmono(int64_t v_base, int64_t real_anchor, uint32_t k_num, uint32_t k_den, int64_t real_mono) {
    uint64_t d = real_mono > real_anchor ? (uint64_t)(real_mono - real_anchor) : 0;
    return v_base + (int64_t)((d / k_den) * k_num + ((d % k_den) * k_num) / k_den);
}
/* real CLOCK_MONOTONIC at which the page reaches T (k_num > 0). Saturates at real_now + 86400 s;
   the quotient is compared with the cap before it is narrowed to 64 bits */
static inline int64_t vt_real_deadline(int64_t v_base, int64_t real_anchor, uint32_t k_num, uint32_t k_den, int64_t T, int64_t real_now) {
    const int64_t cap = real_now + 86400LL * 1000000000LL;
    if (T <= v_base) return real_anchor < cap ? real_anchor : cap;
    unsigned __int128 q = ((unsigned __int128)(uint64_t)(T - v_base) * k_den + (k_num - 1)) / k_num;
    if (real_anchor >= cap || q >= (unsigned __int128)(uint64_t)(cap - real_anchor)) return cap;
    return real_anchor + (int64_t)q;
}

#define VT_EXPLICIT_GAP_NS   ((int64_t)VT_EXPLICIT_GAP_S * VT_NS_PER_S)
#define VT_EXPLICIT_MAX_SEC  15032385535LL          /* ext4 maximum tv_sec */

/* floor(d * k_num / k_den) in the split form of vt_vmono (d >= 0; a k_den of 0 counts as 1) */
static inline int64_t vt_rate_span(uint64_t d, uint32_t k_num, uint32_t k_den)
{
    if (k_den == 0) k_den = 1;
    return (int64_t)((d / k_den) * k_num + ((d % k_den) * k_num) / k_den);
}

/* Real -> virtual for a kernel timestamp `t` (ns): these rules, in this order
 * (D = real_start_0 - virt_start_0, G the explicit gap):
 *   1. t == 0                                   -> 0
 *   2. explicit_ and t >= real_start_0 + G       -> t - D - G
 *   3. t <= real_start_0                        -> t - D
 *   4. a page record {A, AV, k} and t >= A      -> AV + floor((t - A) * k)
 *   5. else record i, the last table record with real_start_i <= t:
 *        v = virt_start_i + floor((t - real_start_i) * k_i), and never past the
 *        start of the record that follows it (record i + 1, or the page record
 *        after the last table record).
 * `rec` are the table records 0..n-1 (n >= 1). `pr` is the page record
 * {anchor_realtime_coarse_ns, anchor_virt_realtime_ns, k_num, k_den}: the
 * segment record of the page state, read in the SAME seqlock snapshot as `n`
 * (NULL, or a real_start of 0: the page carries none, map with the table
 * alone). When `n` is smaller than the page's nsegments (a short mapping,
 * see core.c) the page record still bounds the last record from above. */
static inline int64_t vt_seg_r2v(const struct vt_seg *rec, uint32_t n, const struct vt_seg *pr, int64_t t, int explicit_)
{
    if (t == 0 || n == 0) return t;
    int64_t real0 = rec[0].real_realtime_start_ns, D = real0 - rec[0].virt_realtime_start_ns;
    if (explicit_ && t >= real0 + VT_EXPLICIT_GAP_NS) return t - D - VT_EXPLICIT_GAP_NS;
    if (t <= real0) return t - D;
    int has_pr = pr != NULL && pr->real_realtime_start_ns != 0;
    if (has_pr && t >= pr->real_realtime_start_ns)
        return pr->virt_realtime_start_ns + vt_rate_span((uint64_t)(t - pr->real_realtime_start_ns), pr->k_num, pr->k_den);
    uint32_t lo = 0, hi = n;                        /* last record with real_start <= t */
    while (hi - lo > 1) {
        uint32_t mid = lo + (hi - lo) / 2;
        if (rec[mid].real_realtime_start_ns <= t) lo = mid; else hi = mid;
    }
    int64_t v = rec[lo].virt_realtime_start_ns
                + vt_rate_span((uint64_t)(t - rec[lo].real_realtime_start_ns), rec[lo].k_num, rec[lo].k_den);
    if (lo + 1 < n) {
        if (v > rec[lo + 1].virt_realtime_start_ns) v = rec[lo + 1].virt_realtime_start_ns;
    } else if (has_pr && v > pr->virt_realtime_start_ns) {
        v = pr->virt_realtime_start_ns;
    }
    return v;
}
/* Explicit times: a caller's virtual time `v` -> the timestamp stored on disk. */
static inline int64_t vt_seg_explicit(const struct vt_seg *rec, int64_t v)
{
    int64_t D = rec[0].real_realtime_start_ns - rec[0].virt_realtime_start_ns;
    if (v <= rec[0].virt_realtime_start_ns) return v + D;
    int64_t t = v + D + VT_EXPLICIT_GAP_NS, sec = t / VT_NS_PER_S, nsec = t % VT_NS_PER_S;
    if (sec > VT_EXPLICIT_MAX_SEC) sec = VT_EXPLICIT_MAX_SEC;
    return sec * VT_NS_PER_S + nsec;
}

/* Process times in /proc (procfs.c): the uptime, a task's start in clock ticks
 * and btime, from three instants in ns: `boot_v` the virtual boot instant,
 * `now_v` the virtual CLOCK_REALTIME, `start_v` the instant the task's start
 * maps to; `tick` is the ns of one clock tick. The start is first limited to
 * [boot_v, now_v] and every division rounds a non-negative count down, so
 *     vt_proc_start_ticks * tick <= vt_proc_uptime_ns                whatever the three instants are
 *     vt_proc_btime * 1 s + vt_proc_start_ticks * tick <= now_v      for 0 <= boot_v <= now_v
 * in whole numbers: no task starts after "now" or after the date. */
static inline int64_t vt_proc_uptime_ns(int64_t now_v, int64_t boot_v) { return now_v > boot_v ? now_v - boot_v : 0; }
static inline uint64_t vt_proc_start_ticks(int64_t start_v, int64_t now_v, int64_t boot_v, int64_t tick)
{
    if (start_v > now_v) start_v = now_v;
    return start_v > boot_v ? (uint64_t)((start_v - boot_v) / tick) : 0;
}
static inline uint64_t vt_proc_btime(int64_t boot_v) { return boot_v > 0 ? (uint64_t)(boot_v / VT_NS_PER_S) : 0; }

/* ------------------------------------------------------------------------
 * 3. Init, readiness, bypass.
 *
 *    vt_enter() is the first statement of every wrapper:
 *      1  the library is ready: run the virtual path;
 *      0  call the real function for this call. That is the case under
 *         VTIME_BYPASS (root only) and in the instant another context is
 *         inside init (state 1). Init itself uses raw syscalls only, never
 *         dlsym or malloc, so it cannot recurse into a wrapper.
 *    A missing or invalid page makes init print one line and _exit(127).
 * ------------------------------------------------------------------------ */
enum { VT_ST_UNINIT = 0, VT_ST_INITING = 1, VT_ST_READY = 2, VT_ST_BYPASS = 3 };
extern int vt_state VT_HIDDEN;
int vt_init_slow(void) VT_HIDDEN;
static inline int vt_enter(void)
{
    if (__builtin_expect(__atomic_load_n(&vt_state, __ATOMIC_ACQUIRE) == VT_ST_READY, 1)) return 1;
    return vt_init_slow();
}
static inline int vt_bypassed(void) { return __atomic_load_n(&vt_state, __ATOMIC_ACQUIRE) == VT_ST_BYPASS; }

/* ------------------------------------------------------------------------
 * 4. Real libc symbols.
 *
 *      VT_REAL_DEF(nanosleep)                     file scope, once per symbol
 *      VT_REAL(nanosleep)(req, rem)               call the real function
 *
 *    VT_REAL_DEF resolves the symbol with dlsym(RTLD_NEXT) from a
 *    constructor (so async-signal-safe wrappers normally never call dlsym);
 *    VT_REAL resolves lazily if a wrapper runs before that constructor. The
 *    pointer has the type of the wrapper being defined, so the wrapper (or a
 *    prototype) must be visible. A symbol libc does not have resolves to a
 *    stub returning -1 with errno ENOSYS, never NULL.
 * ------------------------------------------------------------------------ */
void *vt_resolve(void **slot, const char *name) VT_HIDDEN;
#define VT_REAL_DEF(name) \
    static void *vt_real_slot_##name; \
    __attribute__((constructor)) static void vt_real_ctor_##name(void) { vt_resolve(&vt_real_slot_##name, #name); }
#define VT_REAL(name) \
    ((__typeof__(&name))(__builtin_expect(vt_real_slot_##name != NULL, 1) \
                             ? vt_real_slot_##name : vt_resolve(&vt_real_slot_##name, #name)))

/* ------------------------------------------------------------------------
 * 5. The page: snapshot and virtual clocks.
 * ------------------------------------------------------------------------ */
struct vt_snap {
    int64_t  v_base, real_anchor, rt_offset, short_wait_ns;
    uint32_t k_num, k_den, epoch, nsegments;
    int64_t  a_real, a_virt; /* the page record: anchor_realtime_coarse_ns, anchor_virt_realtime_ns (a_real 0 = none) */
    int64_t  real_mono;     /* real CLOCK_MONOTONIC sampled inside the stable seqlock section */
    int64_t  vmono;         /* virtual CLOCK_MONOTONIC at real_mono */
};
/* One consistent read of the page plus V at that instant (seqlock reader of
 * core.c, with the yield / 100 ms stuck-writer fallback). Async-signal-safe.
 * Only valid after vt_enter() returned 1. */
void vt_snapshot(struct vt_snap *s) VT_HIDDEN;
/* The same consistent read without the clock sample: real_mono and vmono are
 * 0. No system call unless the writer is stuck. For code that needs page
 * fields only (the file-time mapping). */
void vt_snapshot_fields(struct vt_snap *s) VT_HIDDEN;
static inline int64_t vt_now_mono(void) { struct vt_snap s; vt_snapshot(&s); return s.vmono; }
static inline int64_t vt_now_realtime(void) { struct vt_snap s; vt_snapshot(&s); return s.vmono + s.rt_offset; }

/* Clock ids: one virtual timeline. */
enum {
    VT_CLK_NONE = 0,        /* not virtualised: CPU-time clocks, dynamic ids, unknown ids */
    VT_CLK_MONO,            /* MONOTONIC, _RAW, _COARSE, BOOTTIME (and BOOTTIME_ALARM) */
    VT_CLK_REALTIME,        /* REALTIME, _COARSE (and REALTIME_ALARM) */
    VT_CLK_TAI,             /* virtual realtime + (real TAI - real REALTIME at init) */
};
static inline int vt_clock_class(clockid_t id)
{
    switch (id) {
    case CLOCK_MONOTONIC: case CLOCK_MONOTONIC_RAW: case CLOCK_MONOTONIC_COARSE:
    case CLOCK_BOOTTIME: case CLOCK_BOOTTIME_ALARM:
        return VT_CLK_MONO;
    case CLOCK_REALTIME: case CLOCK_REALTIME_COARSE: case CLOCK_REALTIME_ALARM:
        return VT_CLK_REALTIME;
    case CLOCK_TAI:
        return VT_CLK_TAI;
    default:
        return VT_CLK_NONE;
    }
}
/* Offset of a virtual clock class over virtual MONOTONIC (0 for VT_CLK_MONO). */
int64_t vt_clock_offset(const struct vt_snap *s, int cls) VT_HIDDEN;
/* Virtual now of clock `id` in ns: 0 on success, -1 when the id is not virtualised. */
int vt_clock_now(clockid_t id, int64_t *out_ns) VT_HIDDEN;

/* ------------------------------------------------------------------------
 * 6. Deadlines (template steps 3-4). T is always on virtual MONOTONIC.
 * ------------------------------------------------------------------------ */
enum {
    VT_DL_TIMED = 0,        /* *T is set; if *T <= s->vmono the wait has already timed out */
    VT_DL_ZERO,             /* relative timeout of zero: real function untouched */
    VT_DL_INVALID,          /* negative, or tv_nsec out of range: real function untouched (it reports the error) */
    VT_DL_UNTIMED,          /* more than 2^53 ns ahead, or overflows i64: run the untimed form, do not register.
                               *T is the deadline all the same, saturated at INT64_MAX (for reporting and for
                               translation; never hand it to the clock) */
    VT_DL_REALCLOCK,        /* absolute time on a clock that is not virtualised: real function untouched */
};
#define VT_MAX_AHEAD_NS (1LL << 53)
int vt_deadline_rel_ns(const struct vt_snap *s, int64_t rel_ns, int64_t *T) VT_HIDDEN;
int vt_deadline_rel(const struct vt_snap *s, const struct timespec *rel, int64_t *T) VT_HIDDEN;
int vt_deadline_abs(const struct vt_snap *s, clockid_t clk, const struct timespec *abs, int64_t *T) VT_HIDDEN;

/* Translation-only waits: real_abs = real_now(clk) + max(0, abs - V_now(clk)),
 * saturated at INT64_MAX ns. These waits are never registered, so a deadline
 * more than 2^53 ns ahead is translated like any other. 0 and *real_abs on
 * success; -1 when `abs` must be passed through unchanged (invalid, or not a
 * virtual clock). */
int vt_translate_abs(clockid_t clk, const struct timespec *abs, struct timespec *real_abs) VT_HIDDEN;

/* The shim's own real timeout: real ns, counted from s->real_mono, until
 * the page rate reaches T. -1 when the page rate is 0 (untimed). With `staged`
 * a remainder above 100 ms is shortened by 1/512 (the caller loops). */
int64_t vt_real_wait_ns(const struct vt_snap *s, int64_t T, int staged) VT_HIDDEN;

/* ------------------------------------------------------------------------
 * 7. Registered waits.
 *
 *    One clock connection per thread, opened at the thread's first timed
 *    wait, validated before every use (cached tid against raw gettid, the
 *    fd's fstat dev/ino against the record), closed by a pthread_key
 *    destructor and by the fork child handler. If the clock cannot be
 *    reached, or is lost twice during one wait, the wait runs in real time
 *    for max(0, T - V) and `fallback_waits` is bumped.
 *
 *    A wait started from a signal handler while its thread is inside
 *    another wait takes over the connection and, when it ends, re-registers
 *    the interrupted wait (WAIT with the outer id), so neither vt_block nor
 *    a slice loop loses its registration.
 *
 *    A wait left by longjmp / siglongjmp (the alarm + sigsetjmp timeout
 *    idiom) never reaches its end: the library interposes longjmp, _longjmp,
 *    siglongjmp and __longjmp_chk, and each withdraws the thread's wait in
 *    progress (CANCEL) before jumping. If the jump stays inside the handler
 *    the wait is still live: a block-style wait then ends with EINTR as
 *    after any handler, a slice loop registers again at its next slice.
 * ------------------------------------------------------------------------ */

/* --- block style: sleeps, fd waits, the timer helper ---------------------
 * Waits until one of fds[0..n-1] is ready, virtual time reaches T, or a
 * signal handler runs.
 *   fds      array with room for n + 1 entries; entry n is scratch for the
 *            connection. n may be 0 (a pure sleep). On a return >= 0 the
 *            revents of entries 0..n-1 are valid.
 *   sigmask  NULL, or the caller's mask for an atomic unmask-and-wait
 *            (pointer to at least VT_KSIGSET bytes, e.g. a const sigset_t *).
 *   flags    VT_BLOCK_DEFER_ACK: on a return of 0 the CANCEL (which is also
 *            the acknowledgement of the WAKE) has not been sent; the caller
 *            sends it with vt_ack(*id_out) when its work is done, and the
 *            clock does not jump before that. Returns other than 0 have
 *            already cancelled the registration.
 *            VT_BLOCK_TICK: no real wait lasts longer than VT_BLOCK_TICK_NS;
 *            each time such a bounded wait ends with nothing ready and
 *            V < T, vt_tick_fn is called and the wait goes on, still
 *            registered. For a caller that has something to re-check in
 *            real time (the timer helper once the main thread is gone).
 *   id_out   NULL, or receives the id of the wait; 0 when no registration
 *            was made (see below).
 * Returns  > 0  number of ready entries;
 *            0  the deadline was reached (V >= T);
 *          < 0  -errno of the real ppoll: -EINTR after a signal handler ran
 *               (never restarted), -EFAULT, -EINVAL, -ENOMEM.
 * No registration is made when the fds are ready on entry or T <= V on
 * entry (the non-blocking real form decides). Otherwise: WAIT, then a real
 * ppoll on fds + the connection bounded by the shim's own real timeout,
 * until WAKE{id}, V >= T by the page, a ready fd or a signal.
 * A short wait (T - V <= short_wait_ns at registration) also bounds its real
 * wait by the real instant it would end at rate 1/1: the clock answers
 * such a wait with near-deadline flow, which nothing announces to a waiter
 * whose own timeout was computed at the creep or under a rate of 0. At that
 * instant the page is read again. If V < T still (the clock put 1/1 on the
 * page late, or not yet), the next look comes after the time the deadline
 * needs at 1/1 from there, and so on until max(4 x the wait's duration,
 * 20 ms) of real time have passed; from then on only the page rate counts.
 * The blocking system call is a cancellation point, like the libc functions
 * it stands in for. Async-signal-safe. */
#define VT_BLOCK_DEFER_ACK 1
#define VT_BLOCK_TICK      2
#define VT_BLOCK_TICK_NS   50000000LL
extern void (*vt_tick_fn)(void) VT_HIDDEN;      /* set once, from a constructor (timers.c) */
int vt_block(uint32_t kind, int64_t T, struct pollfd *fds, nfds_t n, const void *sigmask,
             int flags, uint64_t *id_out) VT_HIDDEN;
/* Deferred acknowledgement of a wait that ended with VT_BLOCK_DEFER_ACK
 * (id 0, i.e. no registration was made, is ignored). */
void vt_ack(uint64_t id) VT_HIDDEN;
/* Raw ppoll as a pthread cancellation point (asynchronous cancellation is
 * enabled around the system call only). For blocking in a wrapper outside
 * vt_block; `ts` NULL = untimed. Returns like vt_raw_ppoll. */
long vt_ppoll_cancellable(struct pollfd *fds, unsigned long n, struct timespec *ts, const void *mask) VT_HIDDEN;

/* --- slice style: primitives that cannot wait on the connection fd -------
 * (kinds VT_KIND_COND, VT_KIND_SEM, VT_KIND_FUTEX; the detector exempts
 * these registrations.) Check T <= V and try the non-blocking form before
 * registering; then:
 *     struct vt_wait w;
 *     vt_slice_begin(&w, VT_KIND_COND, T);
 *     for (;;) {
 *         struct timespec ts;
 *         vt_slice_deadline(&w, CLOCK_MONOTONIC, &ts);      // real now + slice
 *         r = VT_REAL(pthread_cond_clockwait)(c, m, CLOCK_MONOTONIC, &ts);
 *         if (r != ETIMEDOUT) break;                         // not the slice timeout
 *         if (vt_slice_expired(&w)) break;                   // virtual deadline: report ETIMEDOUT
 *     }
 *     vt_slice_end(&w);                                      // always, exactly once
 * A result of the real primitive other than its slice timeout (success,
 * EINTR, EAGAIN, ...) is the caller's result. Reconnects and the real-time
 * fallback happen inside these calls; `struct vt_wait` is opaque to
 * the caller and lives on its stack.
 */
struct vt_wait {
    uint64_t id;            /* id of this wait (per-thread counter from 1) */
    int64_t  T;             /* deadline, virtual MONOTONIC ns */
    uint32_t kind;          /* VT_KIND_* class, plus VT_KIND_SHORT when near at registration */
    int      fallback;      /* 1: no clock connection, the wait is timed in real time */
    int      reconnected;   /* the one reconnect of this wait has been used */
    int64_t  fb_deadline;   /* fallback only: real CLOCK_MONOTONIC deadline */
    int64_t  opt_deadline;  /* short waits: real CLOCK_MONOTONIC of the next look at the page "as if the rate were 1/1" (0 = none) */
    int64_t  opt_until;     /* short waits: no such look after this real instant */
    uint64_t o_id;          /* interrupted outer wait of this thread (0 = none) */
    int64_t  o_T;
    uint32_t o_kind;
};
/* Register: connection (or fallback), drain, new id, WAIT{kind, id, T, pid, tid}. */
void vt_slice_begin(struct vt_wait *w, uint32_t kind, int64_t T) VT_HIDDEN;
/* Length of the next slice in real ns: clamp(real time to T at the page rate,
 * 1 ms, 10 ms); 10 ms while the page rate is 0. A short wait's slices also
 * end no later than its next 1/1 look (see vt_block). */
int64_t vt_slice_ns(struct vt_wait *w) VT_HIDDEN;
/* *abs = real now on `real_clock` (CLOCK_MONOTONIC or CLOCK_REALTIME) + vt_slice_ns(w). */
void vt_slice_deadline(struct vt_wait *w, clockid_t real_clock, struct timespec *abs) VT_HIDDEN;
/* After the real primitive returned its slice timeout: 1 when the virtual
 * deadline is reached (WAKE{id} read, or V >= T by the page), else 0 after
 * making sure the registration is still in place. */
int vt_slice_expired(struct vt_wait *w) VT_HIDDEN;
/* Finish: CANCEL{id} (cancel or acknowledgement). */
void vt_slice_end(struct vt_wait *w) VT_HIDDEN;

/* --- fd table ------------------------------------------------------------
 * Process-global, lock-free, 4096 slots: fds the shim owns, with dev/ino and
 * owner tid. Clock connections are recorded automatically; the timer helper
 * records its wake pipe. The fork child handler closes every recorded fd
 * that still is the recorded file and clears the table. */
int  vt_fd_move_high(int fd) VT_HIDDEN;   /* fcntl(F_DUPFD_CLOEXEC, 512) and close the original; the original fd on failure */
int  vt_fd_register(int fd) VT_HIDDEN;    /* 0, or -1 (fstat failed or table full) */
int  vt_fd_valid(int fd) VT_HIDDEN;       /* 1 when fd is recorded and still the recorded file */
void vt_fd_close(int fd) VT_HIDDEN;       /* close it if it still is the recorded file; drop the record */

/* Per-thread scratch mapping for arrays above 64 KiB (freed at thread exit).
 * NULL when the mapping fails. One buffer per thread: a second call
 * invalidates the first. */
void *vt_scratch(size_t bytes) VT_HIDDEN;

/* ------------------------------------------------------------------------
 * 8. Fork. The core registers one pthread_atfork child handler. In the
 *    child it bumps the fork generation, closes the inherited shim fds,
 *    clears the fd table and the forking thread's connection, then calls
 *    the hooks in registration order. Register from a constructor; hooks
 *    run in the (single-threaded) child and must not allocate.
 *    A raw clone() bypasses atfork handlers: code with process-global state
 *    should also store vt_getpid() and compare it before use (as timers.c does).
 * ------------------------------------------------------------------------ */
#define VT_FORK_HOOKS_MAX 8
void vt_atfork_child(void (*fn)(void)) VT_HIDDEN;
uint32_t vt_fork_generation(void) VT_HIDDEN;      /* 0 in the first process, +1 per fork */

/* ------------------------------------------------------------------------
 * 9. Segment table (file times; the layout is in vtime_proto.h).
 * ------------------------------------------------------------------------ */
/* The mapped table, the number of valid records in it (>= 1) and, in *pr,
 * the page record, all of ONE page snapshot (pr->real_realtime_start_ns == 0:
 * the page carries no page record). Records below the count never change.
 * `pr` may be NULL for a caller that only wants record 0. The count is also
 * limited to what this process has mapped (the whole reservation, unless the
 * address-space limit forced a short mapping at init). No clock read,
 * async-signal-safe. Pass all three to vt_seg_r2v. */
const struct vt_seg *vt_segments(uint32_t *n, struct vt_seg *pr) VT_HIDDEN;
/* Real -> virtual for a kernel timestamp in ns, through one page snapshot
 * (0 stays 0; the explicit decode branch is applied when built with
 * VT_P2B=1). */
int64_t vt_file_r2v(int64_t t_ns) VT_HIDDEN;
/* The same on a timespec, in place. */
void vt_file_r2v_ts(struct timespec *ts) VT_HIDDEN;
/* Explicit times: virtual -> stored timestamp (encode). */
int64_t vt_file_explicit(int64_t v_ns) VT_HIDDEN;

/* ------------------------------------------------------------------------
 * 10. syscall() dispatch (syscall.c).
 *
 *     The exported `syscall` looks the number up in a table. A handler gets
 *     the six arguments as the raw 64-bit register values (narrow int
 *     arguments yourself: `(int)a1`) and returns in the libc convention
 *     (value, or -1 with errno set). It is only called when the library is ready (not
 *     under bypass). A handler that does not want a particular call returns
 *     vt_syscall_raw(nr, a0..a5). Numbers without a handler go to the real
 *     syscall(). Register from a constructor in the file that owns the
 *     wrapper, e.g.
 *         __attribute__((constructor)) static void reg(void) { vt_syscall_register(SYS_futex, sys_futex); }
 *     The core registers the clock, sleep and fd-wait numbers; SYS_futex,
 *     SYS_statx, SYS_newfstatat and SYS_fstat are left to the extension
 *     files. Registering a number again replaces the handler.
 * ------------------------------------------------------------------------ */
#define VT_SYS_MAX 512
typedef long (*vt_syscall_fn)(long a0, long a1, long a2, long a3, long a4, long a5);
void vt_syscall_register(long nr, vt_syscall_fn fn) VT_HIDDEN;
static inline long vt_syscall_raw(long nr, long a0, long a1, long a2, long a3, long a4, long a5)
{
    return vt_syscall_ret(vt_raw_syscall(nr, a0, a1, a2, a3, a4, a5));
}

/* ------------------------------------------------------------------------
 * 11. Stats (vtime_stats.h): VT_STAT_INC(stale_wakes);
 * ------------------------------------------------------------------------ */
extern struct vtime_stats vt_stats VT_HIDDEN;
#define VT_STAT_INC(field) ((void)__atomic_fetch_add(&vt_stats.field, 1, __ATOMIC_RELAXED))

/* ------------------------------------------------------------------------
 * 12. Entry points the core fd-wait wrappers share with the syscall()
 *     forwards. Libc semantics (result or -1 with errno; the timeout is
 *     not written back). `tmo` NULL = infinite; `mask` is NULL or points to
 *     at least VT_KSIGSET bytes.
 * ------------------------------------------------------------------------ */
int vt_do_ppoll(struct pollfd *fds, nfds_t nfds, const struct timespec *tmo, const void *mask) VT_HIDDEN;
int vt_do_pselect(int nfds, void *rd, void *wr, void *ex, const struct timespec *tmo, const void *mask) VT_HIDDEN;
int vt_do_epoll(int epfd, void *events, int maxevents, const struct timespec *tmo, const void *mask) VT_HIDDEN;

#endif /* VTIME_INTERNAL_H */
