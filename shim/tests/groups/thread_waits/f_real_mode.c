/* Group thread_waits, clock in real mode: the same slice loops with an
 * identity page. A timed wait is registered, takes its timeout in real time,
 * and a wait that is ended early returns at once. */
#include "tw.h"

#include <linux/futex.h>
#include <pthread.h>
#include <semaphore.h>

static sem_t g_sem;
static uint64_t g_base;

static void *poster(void *arg)
{
    (void)arg;
    t_wait_registered(g_base, 1);
    t_real_sleep_ms(50);
    sem_post(&g_sem);
    return NULL;
}

#define CHECK_REAL(r0, ms, what) do { \
        int64_t el_ = t_real_ns() - (r0); \
        CHECK(el_ >= (ms) * T_MS && el_ <= ((ms) + 100) * T_MS * t_slack(), "%s: %lld ms of real time", (what), (long long)(el_ / T_MS)); \
    } while (0)

int main(void)
{
    T_BEGIN("thread waits, real mode");
    pthread_mutex_t mu = PTHREAD_MUTEX_INITIALIZER;
    pthread_cond_t cv = PTHREAD_COND_INITIALIZER;
    uint32_t word = 0;
    sem_init(&g_sem, 0, 0);
    CHECK(t_page()->k_num == 1 && t_page()->k_den == 1, "not a real-mode page");
    uint64_t w0 = t_stats()->waits;

    pthread_mutex_lock(&mu);
    int64_t r0 = t_real_ns();
    struct timespec abs = abs_in(CLOCK_REALTIME, 300 * T_MS);
    CHECK(pthread_cond_timedwait(&cv, &mu, &abs) == ETIMEDOUT, "pthread_cond_timedwait");
    CHECK_REAL(r0, 300, "pthread_cond_timedwait 300 ms");
    pthread_mutex_unlock(&mu);

    r0 = t_real_ns(); abs = abs_in(CLOCK_MONOTONIC, 200 * T_MS);
    CHECK(sem_clockwait(&g_sem, CLOCK_MONOTONIC, &abs) == -1 && errno == ETIMEDOUT, "sem_clockwait");
    CHECK_REAL(r0, 200, "sem_clockwait 200 ms");

    r0 = t_real_ns(); abs = t_ts(100 * T_MS);
    CHECK(syscall(SYS_futex, &word, FUTEX_WAIT_PRIVATE, 0, &abs, NULL, 0) == -1 && errno == ETIMEDOUT, "FUTEX_WAIT");
    CHECK_REAL(r0, 100, "FUTEX_WAIT 100 ms");
    CHECK(t_stats()->waits == w0 + 3, "3 waits made %llu registrations", (unsigned long long)(t_stats()->waits - w0));

    pthread_t th;
    g_base = t_stats()->waits;
    pthread_create(&th, NULL, poster, NULL);
    r0 = t_real_ns(); abs = abs_in(CLOCK_REALTIME, 1000 * T_S);
    CHECK(sem_timedwait(&g_sem, &abs) == 0, "sem_timedwait, posted after 50 ms");
    CHECK_REAL(r0, 50, "sem_timedwait, posted after 50 ms");
    pthread_join(th, NULL);

    CHECK(t_stats()->fallback_waits == 0, "fallback_waits %llu", (unsigned long long)t_stats()->fallback_waits);
    return T_END();
}
