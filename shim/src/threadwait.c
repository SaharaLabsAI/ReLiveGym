/* libvtime thread waits: pthread_cond_timedwait,
 * pthread_cond_clockwait, cnd_timedwait, sem_timedwait, sem_clockwait and the
 * SYS_futex handler of the syscall() wrapper.
 *
 * glibc hands the absolute deadline of these waits to the kernel through an
 * inline futex call, so a virtual deadline must never reach it. None of the
 * primitives can wait on the clock connection, so each wait is registered
 * and then run as a loop of short real waits (the slice loop of conn.c):
 *
 *     WAIT{kind, id, T}
 *     loop: real primitive with a real deadline of now + slice (1 to 10 ms)
 *           anything but the slice timeout  -> that is the caller's result
 *           WAKE{id} read, or V >= T        -> the wait timed out
 *     CANCEL{id}
 *
 * A semaphore keeps its count and a futex wait re-checks the futex word in
 * the kernel, so nothing is lost between two slices. A condition variable
 * has no such state: a signal that arrives while the waiter is between two
 * slices, or that glibc hands to a waiter whose slice has just timed out,
 * would be swallowed, and the caller, who re-checks its predicate after
 * every return, would never get the chance. So pthread_cond_signal,
 * pthread_cond_broadcast, cnd_signal and cnd_broadcast are interposed as
 * well, only to count: each bumps a counter chosen by the address of the
 * condition variable, and a slice loop that sees the counter changed since
 * it started returns 0. That is a spurious wake-up, which POSIX allows and
 * every correct caller handles by re-checking its predicate.
 *
 * The counters live in this process. A process-shared condition variable
 * can be signalled from another process, whose counter this one cannot see,
 * so its timed wait is not sliced: it is translation-only (translate.c), one real
 * wait until the real instant of the virtual deadline, not registered.
 *
 * pthread_cond_* and sem_* are cancellation points: a cleanup handler ends
 * the registration when the thread is cancelled inside a slice. */
#define _GNU_SOURCE
#include "vtime_internal.h"

#include <gnu/libc-version.h>
#include <linux/futex.h>
#include <pthread.h>
#include <semaphore.h>
#include <string.h>
#include <threads.h>

VT_REAL_DEF(pthread_cond_timedwait)
VT_REAL_DEF(pthread_cond_clockwait)
VT_REAL_DEF(pthread_cond_signal)
VT_REAL_DEF(pthread_cond_broadcast)
VT_REAL_DEF(cnd_timedwait)
VT_REAL_DEF(cnd_signal)
VT_REAL_DEF(cnd_broadcast)
VT_REAL_DEF(sem_timedwait)
VT_REAL_DEF(sem_clockwait)

/* cleanup handler of a cancelled slice loop */
static void slice_cancelled(void *w) { vt_slice_end(w); }

/* glibc accepts exactly these two clocks for timed thread waits; any other
 * id gets its EINVAL from the real function. */
static int clock_supported(clockid_t clk) { return clk == CLOCK_REALTIME || clk == CLOCK_MONOTONIC; }

/* ---- condition variables ------------------------------------------------------------- */
/* Signal counters, chosen by the address of the condition variable. Two
 * variables that share a counter only cause spurious wake-ups. */
#define COND_GEN_BITS 10
static uint32_t g_cond_gen[1 << COND_GEN_BITS];

static inline uint32_t *cond_gen(const void *cond)
{
    uint64_t h = ((uint64_t)(uintptr_t)cond >> 4) * 0x9E3779B97F4A7C15ULL;
    return &g_cond_gen[h >> (64 - COND_GEN_BITS)];
}
static inline void cond_gen_bump(const void *cond) { __atomic_fetch_add(cond_gen(cond), 1, __ATOMIC_SEQ_CST); }

VT_EXPORT int pthread_cond_signal(pthread_cond_t *cond)
{
    cond_gen_bump(cond);
    return VT_REAL(pthread_cond_signal)(cond);
}

VT_EXPORT int pthread_cond_broadcast(pthread_cond_t *cond)
{
    cond_gen_bump(cond);
    return VT_REAL(pthread_cond_broadcast)(cond);
}

/* glibc's cnd_signal and cnd_broadcast call the hidden pthread functions */
VT_EXPORT int cnd_signal(cnd_t *cond)
{
    cond_gen_bump(cond);
    return VT_REAL(cnd_signal)(cond);
}

VT_EXPORT int cnd_broadcast(cnd_t *cond)
{
    cond_gen_bump(cond);
    return VT_REAL(cnd_broadcast)(cond);
}

/* The clock of a condition variable is bit 1 (value 2) of the private field
 * __wrefs, in glibc 2.25 to 2.41, and bit 0 (value 1) says that the variable
 * is process-shared. The field's place inside the structure is not fixed: it
 * moved in 2.41, and in a Debian 12 update that kept the version 2.36. So the
 * headers this library was compiled with are never asked. The running glibc
 * is, once: of three fresh variables (default, CLOCK_MONOTONIC, process-shared)
 * exactly one 32-bit word may hold 0, 2 and 1 in its two low bits, and that
 * word is __wrefs. Without such a word pthread_cond_timedwait assumes
 * CLOCK_REALTIME and counts cond_clock_guess. */
typedef uint32_t __attribute__((may_alias)) cond_word;
#define COND_WORDS ((int)(sizeof(pthread_cond_t) / sizeof(cond_word)))
static int g_cond_layout;                       /* 0 not checked, n > 0: __wrefs is word n - 1, -1 unknown */

static inline uint32_t cond_flags(const pthread_cond_t *cond)
{
    const cond_word *w = (const cond_word *)cond;
    return __atomic_load_n(&w[__atomic_load_n(&g_cond_layout, __ATOMIC_RELAXED) - 1], __ATOMIC_RELAXED);
}

static int cond_layout_known(void)
{
    int st = __atomic_load_n(&g_cond_layout, __ATOMIC_RELAXED);
    if (__builtin_expect(st != 0, 1)) return st > 0;

    const char *v = gnu_get_libc_version();
    int major = 0, minor = 0;
    while (*v >= '0' && *v <= '9') major = major * 10 + (*v++ - '0');
    if (*v == '.') v++;
    while (*v >= '0' && *v <= '9') minor = minor * 10 + (*v++ - '0');
    st = -1;
    if (major == 2 && minor >= 25 && minor <= 41) {
        pthread_condattr_t mono_attr, shared_attr;
        pthread_cond_t dflt, mono, shared;      /* a fresh variable owns nothing: none needs a destroy */
        memset(&dflt, 0, sizeof dflt);
        memset(&mono, 0, sizeof mono);
        memset(&shared, 0, sizeof shared);
        if (pthread_condattr_init(&mono_attr) == 0 && pthread_condattr_init(&shared_attr) == 0
            && pthread_condattr_setclock(&mono_attr, CLOCK_MONOTONIC) == 0
            && pthread_condattr_setpshared(&shared_attr, PTHREAD_PROCESS_SHARED) == 0
            && pthread_cond_init(&dflt, NULL) == 0 && pthread_cond_init(&mono, &mono_attr) == 0
            && pthread_cond_init(&shared, &shared_attr) == 0) {
            const cond_word *d = (const cond_word *)&dflt, *m = (const cond_word *)&mono, *p = (const cond_word *)&shared;
            for (int i = 0; i < COND_WORDS; i++) {
                if ((d[i] & 3) != 0 || (m[i] & 3) != 2 || (p[i] & 3) != 1) continue;
                if (st > 0) { st = -1; break; }  /* two such words: neither can be trusted */
                st = i + 1;
            }
        }
    }
    __atomic_store_n(&g_cond_layout, st, __ATOMIC_RELAXED);
    return st > 0;
}

/* The wait until the virtual deadline `abs` on clock `clk`. Returns the
 * result of the wait (0, ETIMEDOUT, or an error number of the real
 * function), or -1 when the real function must be called untouched. */
static int cond_wait_until(pthread_cond_t *cond, pthread_mutex_t *mutex, clockid_t clk, const struct timespec *abs)
{
    struct vt_snap s;
    struct timespec ts;
    int64_t T;

    vt_snapshot(&s);
    switch (vt_deadline_abs(&s, clk, abs, &T)) {
    case VT_DL_TIMED:
        break;
    case VT_DL_UNTIMED:
        return pthread_cond_wait(cond, mutex);
    default:
        return -1;
    }
    if (T <= s.vmono) {
        /* the non-blocking form: a real deadline that has passed. The mutex
         * is released and taken again, as in glibc. */
        vt_ns_to_ts(s.real_mono, &ts);
        return VT_REAL(pthread_cond_clockwait)(cond, mutex, CLOCK_MONOTONIC, &ts);
    }

    /* A process-shared variable can be signalled from a process whose counter
     * this one cannot see: a signal that falls between two slices would be
     * lost and the wait would run to its deadline. No slices then: the
     * deadline is translated and glibc waits once (translation-only, translate.c).
     * With an unknown layout the bit cannot be read and the wait is sliced. */
    if (cond_layout_known() && (cond_flags(cond) & 1)) {
        vt_ns_to_ts(s.real_mono + (T - s.vmono), &ts);
        return VT_REAL(pthread_cond_clockwait)(cond, mutex, CLOCK_MONOTONIC, &ts);
    }

    /* The caller holds the mutex and has just found its predicate false:
     * every signal meant for this wait bumps the counter after this read. */
    uint32_t *gen = cond_gen(cond);
    uint32_t gen0 = __atomic_load_n(gen, __ATOMIC_SEQ_CST);
    struct vt_wait w;
    int r;

    vt_slice_begin(&w, VT_KIND_COND, T);
    pthread_cleanup_push(slice_cancelled, &w);
    for (;;) {
        vt_slice_deadline(&w, CLOCK_MONOTONIC, &ts);
        r = VT_REAL(pthread_cond_clockwait)(cond, mutex, CLOCK_MONOTONIC, &ts);
        if (r != ETIMEDOUT) break;                              /* signalled, or an error */
        if (vt_slice_expired(&w)) break;                        /* the virtual deadline */
        if (__atomic_load_n(gen, __ATOMIC_SEQ_CST) != gen0) {   /* a signal this loop may have swallowed */
            r = 0;
            break;
        }
    }
    pthread_cleanup_pop(1);
    return r;
}

VT_EXPORT int pthread_cond_timedwait(pthread_cond_t *restrict cond, pthread_mutex_t *restrict mutex,
                                     const struct timespec *restrict abs)
{
    if (!vt_enter() || abs == NULL) return VT_REAL(pthread_cond_timedwait)(cond, mutex, abs);
    int saved = errno;
    clockid_t clk = CLOCK_REALTIME;
    if (!cond_layout_known()) VT_STAT_INC(cond_clock_guess);
    else if (cond_flags(cond) & 2) clk = CLOCK_MONOTONIC;
    int r = cond_wait_until(cond, mutex, clk, abs);
    if (r < 0) return VT_REAL(pthread_cond_timedwait)(cond, mutex, abs);
    errno = saved;
    return r;
}

VT_EXPORT int pthread_cond_clockwait(pthread_cond_t *restrict cond, pthread_mutex_t *restrict mutex,
                                     clockid_t clk, const struct timespec *restrict abs)
{
    if (!vt_enter() || abs == NULL || !clock_supported(clk))
        return VT_REAL(pthread_cond_clockwait)(cond, mutex, clk, abs);
    int saved = errno;
    int r = cond_wait_until(cond, mutex, clk, abs);
    if (r < 0) return VT_REAL(pthread_cond_clockwait)(cond, mutex, clk, abs);
    errno = saved;
    return r;
}

/* cnd_t and mtx_t are the pthread objects under another name; the deadline is TIME_UTC */
VT_EXPORT int cnd_timedwait(cnd_t *restrict cond, mtx_t *restrict mutex, const struct timespec *restrict abs)
{
    if (!vt_enter() || abs == NULL) return VT_REAL(cnd_timedwait)(cond, mutex, abs);
    int saved = errno;
    int r = cond_wait_until((pthread_cond_t *)cond, (pthread_mutex_t *)mutex, CLOCK_REALTIME, abs);
    if (r < 0) return VT_REAL(cnd_timedwait)(cond, mutex, abs);
    errno = saved;
    switch (r) {
    case 0:         return thrd_success;
    case ETIMEDOUT: return thrd_timedout;
    case ENOMEM:    return thrd_nomem;
    case EBUSY:     return thrd_busy;
    default:        return thrd_error;
    }
}

/* ---- semaphores --------------------------------------------------------------------------- */
/* One slice of a registered semaphore wait: 0 when the semaphore was taken,
 * else the error number of the real primitive (ETIMEDOUT = the slice ended).
 *
 * The slice deadline is on real CLOCK_MONOTONIC, through sem_clockwait: a
 * step of the host's wall clock then neither stretches nor cuts a slice.
 * sem_clockwait exists from glibc 2.30 on. Where libc lacks it the symbol
 * resolves to the ENOSYS stub (VT_REAL_DEF); that is remembered and the
 * slices run on real CLOCK_REALTIME through sem_timedwait instead. */
static int g_sem_no_clockwait;

static int sem_slice(sem_t *sem, struct vt_wait *w)
{
    struct timespec ts;
    if (!__atomic_load_n(&g_sem_no_clockwait, __ATOMIC_RELAXED)) {
        vt_slice_deadline(w, CLOCK_MONOTONIC, &ts);
        if (VT_REAL(sem_clockwait)(sem, CLOCK_MONOTONIC, &ts) == 0) return 0;
        if (errno != ENOSYS) return errno;
        __atomic_store_n(&g_sem_no_clockwait, 1, __ATOMIC_RELAXED);
    }
    vt_slice_deadline(w, CLOCK_REALTIME, &ts);
    return VT_REAL(sem_timedwait)(sem, &ts) == 0 ? 0 : errno;
}

/* 0, an error number (ETIMEDOUT, EINTR, ...), or -1 for "real function untouched". */
static int sem_wait_until(sem_t *sem, clockid_t clk, const struct timespec *abs)
{
    struct vt_snap s;
    int64_t T;

    vt_snapshot(&s);
    switch (vt_deadline_abs(&s, clk, abs, &T)) {
    case VT_DL_TIMED:
        break;
    case VT_DL_UNTIMED:
        return sem_wait(sem) == 0 ? 0 : errno;
    default:
        return -1;
    }
    if (sem_trywait(sem) == 0) return 0;
    if (errno != EAGAIN) return errno;
    if (T <= s.vmono) return ETIMEDOUT;

    struct vt_wait w;
    int r;
    vt_slice_begin(&w, VT_KIND_SEM, T);
    pthread_cleanup_push(slice_cancelled, &w);
    for (;;) {
        r = sem_slice(sem, &w);
        if (r != ETIMEDOUT) break;                  /* taken; or EINTR after a handler ran: the caller's, as in glibc */
        if (vt_slice_expired(&w)) break;
    }
    pthread_cleanup_pop(1);
    return r;
}

VT_EXPORT int sem_timedwait(sem_t *restrict sem, const struct timespec *restrict abs)
{
    if (!vt_enter() || abs == NULL) return VT_REAL(sem_timedwait)(sem, abs);
    int saved = errno;
    int r = sem_wait_until(sem, CLOCK_REALTIME, abs);
    if (r < 0) { errno = saved; return VT_REAL(sem_timedwait)(sem, abs); }
    errno = r ? r : saved;
    return r ? -1 : 0;
}

VT_EXPORT int sem_clockwait(sem_t *restrict sem, clockid_t clk, const struct timespec *restrict abs)
{
    if (!vt_enter() || abs == NULL || !clock_supported(clk)) return VT_REAL(sem_clockwait)(sem, clk, abs);
    int saved = errno;
    int r = sem_wait_until(sem, clk, abs);
    if (r < 0) { errno = saved; return VT_REAL(sem_clockwait)(sem, clk, abs); }
    errno = r ? r : saved;
    return r ? -1 : 0;
}

/* ---- syscall(SYS_futex, ...) ---------------------------------------------------------------- */
/* FUTEX_WAIT (relative timeout) and FUTEX_WAIT_BITSET (absolute, on
 * MONOTONIC or with FUTEX_CLOCK_REALTIME on REALTIME) with a timeout are
 * waits; every other futex call, and a wait without a timeout, goes to the
 * kernel as it is. Rust std, parking_lot and libstdc++ park this way. */
static long sys_futex(long a0, long a1, long a2, long a3, long a4, long a5)
{
    int op = (int)a1, cmd = op & FUTEX_CMD_MASK;
    const struct timespec *tmo = (const struct timespec *)a3;
    if ((cmd != FUTEX_WAIT && cmd != FUTEX_WAIT_BITSET) || tmo == NULL)
        return vt_syscall_raw(SYS_futex, a0, a1, a2, a3, a4, a5);

    int saved = errno, dl;
    struct vt_snap s;
    int64_t T;
    vt_snapshot(&s);
    if (cmd == FUTEX_WAIT) dl = vt_deadline_rel(&s, tmo, &T);
    else dl = vt_deadline_abs(&s, (op & FUTEX_CLOCK_REALTIME) ? CLOCK_REALTIME : CLOCK_MONOTONIC, tmo, &T);
    if (dl == VT_DL_UNTIMED) return vt_syscall_raw(SYS_futex, a0, a1, a2, 0, a4, a5);
    if (dl != VT_DL_TIMED) return vt_syscall_raw(SYS_futex, a0, a1, a2, a3, a4, a5);

    /* Every real wait is FUTEX_WAIT_BITSET with a real absolute MONOTONIC
     * deadline, the caller's private flag and bitset (all bits for FUTEX_WAIT). */
    long rop = FUTEX_WAIT_BITSET | (op & FUTEX_PRIVATE_FLAG);
    uint32_t val = (uint32_t)a2, bitset = cmd == FUTEX_WAIT ? FUTEX_BITSET_MATCH_ANY : (uint32_t)a5;
    struct timespec ts = { 0, 0 };

    /* The non-blocking form first (a deadline that has passed): EAGAIN,
     * EFAULT and EINVAL need no registration, and ETIMEDOUT here means the
     * word matches. */
    long r = vt_sc(SYS_futex, a0, rop, val, &ts, 0, bitset);
    if (r == -ETIMEDOUT && T > s.vmono) {
        struct vt_wait w;
        vt_slice_begin(&w, VT_KIND_FUTEX, T);
        for (;;) {
            vt_slice_deadline(&w, CLOCK_MONOTONIC, &ts);
            r = vt_sc(SYS_futex, a0, rop, val, &ts, 0, bitset);
            if (r != -ETIMEDOUT) break;             /* 0, EAGAIN, EINTR: the caller's */
            if (vt_slice_expired(&w)) break;
        }
        vt_slice_end(&w);
    }
    if (r < 0) { errno = (int)-r; return -1; }
    errno = saved;
    return r;
}

__attribute__((constructor)) static void threadwait_ctor(void)
{
    vt_syscall_register(SYS_futex, sys_futex);
}
