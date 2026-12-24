/* libvtime clock reads: clock_gettime, gettimeofday,
 * __gettimeofday, time, timespec_get, ftime.
 *
 * The virtual path needs no real libc function and no allocation: one page
 * read (a raw CLOCK_MONOTONIC inside it) and arithmetic. errno is never
 * touched on success. Clock ids that are not virtualised (CPU-time, dynamic)
 * go to the kernel by raw syscall. */
#define _GNU_SOURCE
#include "vtime_internal.h"

#include <sys/time.h>
#include <sys/timeb.h>

VT_REAL_DEF(clock_gettime)
VT_REAL_DEF(gettimeofday)
VT_REAL_DEF(time)
VT_REAL_DEF(timespec_get)
VT_REAL_DEF(ftime)

VT_EXPORT int clock_gettime(clockid_t clk, struct timespec *tp)
{
    int st = __atomic_load_n(&vt_state, __ATOMIC_ACQUIRE);
    if (__builtin_expect(st != VT_ST_READY, 0)) {
        if (!vt_init_slow()) {
            if (vt_bypassed()) return VT_REAL(clock_gettime)(clk, tp);
            return (int)vt_syscall_ret(vt_sc(SYS_clock_gettime, clk, tp));   /* init in progress: raw */
        }
    }
    int64_t v;
    if (tp == NULL || vt_clock_now(clk, &v) != 0)
        return (int)vt_syscall_ret(vt_sc(SYS_clock_gettime, clk, tp));
    vt_ns_to_ts(v, tp);
    return 0;
}

VT_EXPORT int gettimeofday(struct timeval *restrict tv, void *restrict tz)
{
    if (!vt_enter()) return VT_REAL(gettimeofday)(tv, tz);
    if (tv) {
        int64_t v = vt_now_realtime();
        tv->tv_sec = v / VT_NS_PER_S;
        tv->tv_usec = (v % VT_NS_PER_S) / 1000;
    }
    if (tz) {                                   /* obsolete; glibc reports zeroes */
        struct timezone *z = tz;
        z->tz_minuteswest = 0;
        z->tz_dsttime = 0;
    }
    return 0;
}
int __gettimeofday(struct timeval *restrict tv, void *restrict tz)
    __attribute__((alias("gettimeofday"), copy(gettimeofday), visibility("default")));

VT_EXPORT time_t time(time_t *tloc)
{
    if (!vt_enter()) return VT_REAL(time)(tloc);
    time_t t = (time_t)(vt_now_realtime() / VT_NS_PER_S);
    if (tloc) *tloc = t;
    return t;
}

VT_EXPORT int timespec_get(struct timespec *ts, int base)
{
    if (!vt_enter() || base != TIME_UTC || ts == NULL) return VT_REAL(timespec_get)(ts, base);
    vt_ns_to_ts(vt_now_realtime(), ts);
    return base;
}

#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wdeprecated-declarations"
VT_EXPORT int ftime(struct timeb *tb)
{
    if (!vt_enter()) return VT_REAL(ftime)(tb);
    int64_t v = vt_now_realtime();
    tb->time = v / VT_NS_PER_S;
    tb->millitm = (unsigned short)((v % VT_NS_PER_S) / 1000000);
    tb->timezone = 0;
    tb->dstflag = 0;
    return 0;
}
#pragma GCC diagnostic pop
