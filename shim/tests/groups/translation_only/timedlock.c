/* Group translation-only: timed locks and joins take their remaining virtual
 * duration in real time. Under a hold virtual time stands still, so a
 * deadline 200 ms ahead on the virtual clock must expire after about 200 ms
 * of real time (150-600 ms): not at once, and not after (virtual - real).
 *
 * A deadline further ahead than a registered wait can be (2^53 ns, 104 days)
 * is translated like any other: these waits are never registered. Passed
 * through untranslated, a virtual time 105 days ahead is a real time in the
 * past as soon as the virtual clock started more than that before the real
 * date, and the call returned ETIMEDOUT at once where real mode blocks. */
#include "vt_test.h"

#include <pthread.h>
#include <threads.h>

static pthread_rwlock_t rw = PTHREAD_RWLOCK_INITIALIZER;
static int g_locked;

/* holds the rwlock for 3 s of real time (glibc reports EDEADLK to a thread that waits on its own write lock) */
static void *sleeper(void *arg)
{
    (void)arg;
    pthread_rwlock_wrlock(&rw);
    __atomic_store_n(&g_locked, 1, __ATOMIC_RELEASE);
    t_real_sleep_ms(3000);
    pthread_rwlock_unlock(&rw);
    return NULL;
}

static pthread_mutex_t g_far = PTHREAD_MUTEX_INITIALIZER;
static int g_far_held;

/* holds g_far for 400 ms of real time */
static void *holder(void *arg)
{
    (void)arg;
    pthread_mutex_lock(&g_far);
    __atomic_store_n(&g_far_held, 1, __ATOMIC_RELEASE);
    t_real_sleep_ms(400);
    pthread_mutex_unlock(&g_far);
    return NULL;
}

/* `call` on g_far while another thread holds it for 400 ms: it must block and then take the lock */
#define FAR(what, call) do { \
        pthread_t h_; \
        __atomic_store_n(&g_far_held, 0, __ATOMIC_RELEASE); \
        pthread_create(&h_, NULL, holder, NULL); \
        while (!__atomic_load_n(&g_far_held, __ATOMIC_ACQUIRE)) t_real_sleep_ms(1); \
        int64_t r0_ = t_real_ns(); \
        int rc_ = (call); \
        int64_t el_ = (t_real_ns() - r0_) / T_MS; \
        CHECK(rc_ == 0, "%s returned %d after %lld ms: the far deadline was not translated", (what), rc_, (long long)el_); \
        CHECK(el_ >= 300 && el_ <= 400 + 600 * t_slack(), "%s took %lld ms of real time", (what), (long long)el_); \
        if (rc_ == 0) pthread_mutex_unlock(&g_far); \
        pthread_join(h_, NULL); \
    } while (0)

#define TIMED(what, call) do { \
        int64_t r0_ = t_real_ns(); \
        int rc_ = (call); \
        int64_t el_ = (t_real_ns() - r0_) / T_MS; \
        CHECK(rc_ == ETIMEDOUT, "%s returned %d", (what), rc_); \
        CHECK(el_ >= 150 && el_ <= 600 * t_slack(), "%s took %lld ms of real time", (what), (long long)el_); \
    } while (0)

int main(void)
{
    T_BEGIN("translation-only");
    pthread_mutex_t m = PTHREAD_MUTEX_INITIALIZER;
    mtx_t cm;
    mtx_init(&cm, mtx_timed);
    pthread_mutex_lock(&m);
    mtx_lock(&cm);
    pthread_t th;
    pthread_create(&th, NULL, sleeper, NULL);
    while (!__atomic_load_n(&g_locked, __ATOMIC_ACQUIRE)) t_real_sleep_ms(1);

    CHECK(t_clockctl("hold", "translate") == 0, "clockctl hold");
    uint64_t w0 = t_stats()->waits;
    struct timespec ts;

    ts = t_ts(t_virt_ns(CLOCK_REALTIME) + 200 * T_MS);
    TIMED("pthread_mutex_timedlock", pthread_mutex_timedlock(&m, &ts));
    ts = t_ts(t_virt_ns(CLOCK_MONOTONIC) + 200 * T_MS);
    TIMED("pthread_mutex_clocklock(MONOTONIC)", pthread_mutex_clocklock(&m, CLOCK_MONOTONIC, &ts));
    ts = t_ts(t_virt_ns(CLOCK_REALTIME) + 200 * T_MS);
    {
        int64_t r0 = t_real_ns();
        int rc = mtx_timedlock(&cm, &ts);
        int64_t el = (t_real_ns() - r0) / T_MS;
        CHECK(rc == thrd_timedout, "mtx_timedlock returned %d", rc);
        CHECK(el >= 150 && el <= 600 * t_slack(), "mtx_timedlock took %lld ms of real time", (long long)el);
    }
    ts = t_ts(t_virt_ns(CLOCK_REALTIME) + 200 * T_MS);
    TIMED("pthread_rwlock_timedrdlock", pthread_rwlock_timedrdlock(&rw, &ts));
    ts = t_ts(t_virt_ns(CLOCK_MONOTONIC) + 200 * T_MS);
    TIMED("pthread_rwlock_clockwrlock(MONOTONIC)", pthread_rwlock_clockwrlock(&rw, CLOCK_MONOTONIC, &ts));
    ts = t_ts(t_virt_ns(CLOCK_REALTIME) + 200 * T_MS);
    TIMED("pthread_timedjoin_np", pthread_timedjoin_np(th, NULL, &ts));
    ts = t_ts(t_virt_ns(CLOCK_MONOTONIC) + 200 * T_MS);
    TIMED("pthread_clockjoin_np(MONOTONIC)", pthread_clockjoin_np(th, NULL, CLOCK_MONOTONIC, &ts));

    /* deadlines more than 2^53 ns ahead, and one that does not fit 64-bit nanoseconds at all */
    {
        const int64_t far = (1LL << 53) + 86400 * T_S;     /* 105 days and a bit */
        int64_t ahead = vt_real_clock_ns(CLOCK_REALTIME) - t_virt_ns(CLOCK_REALTIME);
        if (ahead < far + 86400 * T_S)
            printf("     note: the virtual clock is only %lld days behind the real one; an untranslated deadline would not show\n",
                   (long long)(ahead / (86400 * T_S)));
        ts = t_ts(t_virt_ns(CLOCK_REALTIME) + far);
        FAR("pthread_mutex_timedlock, 105 days ahead", pthread_mutex_timedlock(&g_far, &ts));
        ts = t_ts(t_virt_ns(CLOCK_MONOTONIC) + far);
        FAR("pthread_mutex_clocklock(MONOTONIC), 105 days ahead", pthread_mutex_clocklock(&g_far, CLOCK_MONOTONIC, &ts));
        ts.tv_sec = 9300000000LL; ts.tv_nsec = 0;           /* year 2264: beyond INT64_MAX nanoseconds */
        FAR("pthread_mutex_timedlock, year 2264", pthread_mutex_timedlock(&g_far, &ts));
    }

    /* an invalid deadline reaches the real function unchanged */
    ts.tv_sec = 1; ts.tv_nsec = 2000000000L;
    CHECK(pthread_mutex_timedlock(&m, &ts) == EINVAL, "invalid deadline");
    /* a free lock is taken whatever the deadline says */
    pthread_mutex_unlock(&m);
    ts = t_ts(0);
    CHECK(pthread_mutex_timedlock(&m, &ts) == 0, "free mutex with a past deadline");

    CHECK(t_stats()->waits == w0, "translation-only waits registered %llu times", (unsigned long long)(t_stats()->waits - w0));
    CHECK(t_clockctl("release", "translate") == 0, "clockctl release");
    pthread_join(th, NULL);
    return T_END();
}
