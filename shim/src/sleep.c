/* libvtime sleeps: nanosleep, __nanosleep,
 * clock_nanosleep, sleep, usleep, thrd_sleep. Each public entry point is
 * wrapped on its own because glibc chains them through hidden aliases. */
#define _GNU_SOURCE
#include "vtime_internal.h"

#include <threads.h>
#include <unistd.h>

VT_REAL_DEF(nanosleep)
VT_REAL_DEF(clock_nanosleep)
VT_REAL_DEF(sleep)
VT_REAL_DEF(usleep)
VT_REAL_DEF(thrd_sleep)

/* Sleep until virtual time T. 0, or the error number (EINTR). */
static int sleep_until(uint32_t kind, int64_t T)
{
    struct pollfd p[1];
    int r = vt_block(kind, T, p, 0, NULL, 0, NULL);
    return r < 0 ? -r : 0;
}

/* The untimed form of a sleep (deadline beyond 2^53 ns): wait for a signal. */
static int sleep_forever(void)
{
    long r;
    do r = vt_ppoll_cancellable(NULL, 0, NULL, NULL); while (r >= 0);
    return (int)-r;
}

static void remaining(int64_t T, struct timespec *rem)
{
    int64_t left = T - vt_now_mono();
    vt_ns_to_ts(left > 0 ? left : 0, rem);
}

/* Relative sleep. 0, an error number, or -1 for "real function untouched". */
static int sleep_rel(uint32_t kind, const struct timespec *req, struct timespec *rem)
{
    struct vt_snap s;
    int64_t T;
    vt_snapshot(&s);
    switch (vt_deadline_rel(&s, req, &T)) {
    case VT_DL_TIMED:
        break;
    case VT_DL_UNTIMED: {
        int e = sleep_forever();
        if (e == EINTR && rem) *rem = *req;
        return e;
    }
    default:
        return -1;
    }
    int e = sleep_until(kind, T);
    if (e == EINTR && rem) remaining(T, rem);
    return e;
}

VT_EXPORT int nanosleep(const struct timespec *req, struct timespec *rem)
{
    if (!vt_enter() || req == NULL) return VT_REAL(nanosleep)(req, rem);
    int saved = errno;
    int e = sleep_rel(VT_KIND_SLEEP, req, rem);
    if (e < 0) return VT_REAL(nanosleep)(req, rem);
    errno = e ? e : saved;
    return e ? -1 : 0;
}
int __nanosleep(const struct timespec *req, struct timespec *rem)
    __attribute__((alias("nanosleep"), visibility("default")));

/* Returns the error number and never sets errno. */
VT_EXPORT int clock_nanosleep(clockid_t clk, int flags, const struct timespec *req, struct timespec *rem)
{
    if (!vt_enter()) return VT_REAL(clock_nanosleep)(clk, flags, req, rem);
    if (clk == CLOCK_THREAD_CPUTIME_ID) return EINVAL;
    if (req == NULL || vt_clock_class(clk) == VT_CLK_NONE || (flags & ~TIMER_ABSTIME))
        return VT_REAL(clock_nanosleep)(clk, flags, req, rem);

    int saved = errno, e;
    if (flags & TIMER_ABSTIME) {
        struct vt_snap s;
        int64_t T;
        vt_snapshot(&s);
        switch (vt_deadline_abs(&s, clk, req, &T)) {
        case VT_DL_TIMED:
            e = T <= s.vmono ? 0 : sleep_until(VT_KIND_CLOCK_NANOSLEEP, T);
            break;
        case VT_DL_UNTIMED:
            e = sleep_forever();
            break;
        default:
            return VT_REAL(clock_nanosleep)(clk, flags, req, rem);
        }
    } else {
        e = sleep_rel(VT_KIND_CLOCK_NANOSLEEP, req, rem);
        if (e < 0) return VT_REAL(clock_nanosleep)(clk, flags, req, rem);
    }
    errno = saved;
    return e;
}

/* Returns the unslept whole seconds, truncated as glibc does (2.36: 2.97 s
 * left is 2). Rounding to the nearest second would hand an interrupted
 * `while ((n = sleep(n)))` loop its own argument back whenever a signal
 * arrives in the first half second, and the loop would never end. */
VT_EXPORT unsigned int sleep(unsigned int seconds)
{
    if (!vt_enter() || seconds == 0) return VT_REAL(sleep)(seconds);
    int saved = errno;
    struct timespec req = { (time_t)seconds, 0 }, rem = { 0, 0 };
    int e = sleep_rel(VT_KIND_SLEEP, &req, &rem);
    if (e == 0) { errno = saved; return 0; }
    if (e != EINTR) rem = req;
    errno = e;
    return (unsigned int)rem.tv_sec;
}

VT_EXPORT int usleep(useconds_t usec)
{
    if (!vt_enter() || usec == 0) return VT_REAL(usleep)(usec);
    int saved = errno;
    struct timespec req = { (time_t)(usec / 1000000), (long)(usec % 1000000) * 1000 };
    int e = sleep_rel(VT_KIND_SLEEP, &req, NULL);
    errno = e ? e : saved;
    return e ? -1 : 0;
}

/* 0, -1 after a signal (with the remaining time), another negative value on error. */
VT_EXPORT int thrd_sleep(const struct timespec *duration, struct timespec *remaining_out)
{
    if (!vt_enter() || duration == NULL) return VT_REAL(thrd_sleep)(duration, remaining_out);
    int saved = errno;
    int e = sleep_rel(VT_KIND_SLEEP, duration, remaining_out);
    if (e < 0) return VT_REAL(thrd_sleep)(duration, remaining_out);
    errno = saved;
    return e == 0 ? 0 : (e == EINTR ? -1 : -2);
}
