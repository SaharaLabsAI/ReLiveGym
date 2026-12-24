/* libvtime translation-only waits: timed locks, timed joins
 * and timed message-queue calls. glibc hands their absolute deadline to the
 * kernel, so a virtual deadline would block for (virtual - real) or expire
 * at once. Each wrapper converts it:
 *     real_abs = real_now(clock) + max(0, T_abs - V_now(clock))
 * and calls the real function. No registration: the wait lasts its remaining
 * virtual duration in real time. */
#define _GNU_SOURCE
#include "vtime_internal.h"

#include <mqueue.h>
#include <pthread.h>
#include <threads.h>

VT_REAL_DEF(pthread_mutex_timedlock)
VT_REAL_DEF(pthread_mutex_clocklock)
VT_REAL_DEF(mtx_timedlock)
VT_REAL_DEF(pthread_rwlock_timedrdlock)
VT_REAL_DEF(pthread_rwlock_timedwrlock)
VT_REAL_DEF(pthread_rwlock_clockrdlock)
VT_REAL_DEF(pthread_rwlock_clockwrlock)
VT_REAL_DEF(pthread_timedjoin_np)
VT_REAL_DEF(pthread_clockjoin_np)
VT_REAL_DEF(mq_timedsend)
VT_REAL_DEF(mq_timedreceive)

/* `abs` translated into `buf`, or `abs` itself when it must pass through. */
static const struct timespec *tr(clockid_t clk, const struct timespec *abs, struct timespec *buf)
{
    if (abs != NULL && vt_enter() && vt_translate_abs(clk, abs, buf) == 0) return buf;
    return abs;
}

VT_EXPORT int pthread_mutex_timedlock(pthread_mutex_t *restrict m, const struct timespec *restrict abs)
{
    struct timespec b;
    return VT_REAL(pthread_mutex_timedlock)(m, tr(CLOCK_REALTIME, abs, &b));
}

VT_EXPORT int pthread_mutex_clocklock(pthread_mutex_t *restrict m, clockid_t clk, const struct timespec *restrict abs)
{
    struct timespec b;
    return VT_REAL(pthread_mutex_clocklock)(m, clk, tr(clk, abs, &b));
}

VT_EXPORT int mtx_timedlock(mtx_t *restrict m, const struct timespec *restrict abs)
{
    struct timespec b;
    return VT_REAL(mtx_timedlock)(m, tr(CLOCK_REALTIME, abs, &b));
}

VT_EXPORT int pthread_rwlock_timedrdlock(pthread_rwlock_t *restrict l, const struct timespec *restrict abs)
{
    struct timespec b;
    return VT_REAL(pthread_rwlock_timedrdlock)(l, tr(CLOCK_REALTIME, abs, &b));
}

VT_EXPORT int pthread_rwlock_timedwrlock(pthread_rwlock_t *restrict l, const struct timespec *restrict abs)
{
    struct timespec b;
    return VT_REAL(pthread_rwlock_timedwrlock)(l, tr(CLOCK_REALTIME, abs, &b));
}

VT_EXPORT int pthread_rwlock_clockrdlock(pthread_rwlock_t *restrict l, clockid_t clk, const struct timespec *restrict abs)
{
    struct timespec b;
    return VT_REAL(pthread_rwlock_clockrdlock)(l, clk, tr(clk, abs, &b));
}

VT_EXPORT int pthread_rwlock_clockwrlock(pthread_rwlock_t *restrict l, clockid_t clk, const struct timespec *restrict abs)
{
    struct timespec b;
    return VT_REAL(pthread_rwlock_clockwrlock)(l, clk, tr(clk, abs, &b));
}

VT_EXPORT int pthread_timedjoin_np(pthread_t th, void **ret, const struct timespec *abs)
{
    struct timespec b;
    return VT_REAL(pthread_timedjoin_np)(th, ret, tr(CLOCK_REALTIME, abs, &b));
}

VT_EXPORT int pthread_clockjoin_np(pthread_t th, void **ret, clockid_t clk, const struct timespec *abs)
{
    struct timespec b;
    return VT_REAL(pthread_clockjoin_np)(th, ret, clk, tr(clk, abs, &b));
}

VT_EXPORT int mq_timedsend(mqd_t q, const char *msg, size_t len, unsigned int prio, const struct timespec *abs)
{
    struct timespec b;
    return VT_REAL(mq_timedsend)(q, msg, len, prio, tr(CLOCK_REALTIME, abs, &b));
}

VT_EXPORT ssize_t mq_timedreceive(mqd_t q, char *restrict msg, size_t len, unsigned int *restrict prio,
                                  const struct timespec *restrict abs)
{
    struct timespec b;
    return VT_REAL(mq_timedreceive)(q, msg, len, prio, tr(CLOCK_REALTIME, abs, &b));
}
