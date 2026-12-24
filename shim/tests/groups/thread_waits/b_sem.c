/* Group thread_waits: sem_timedwait and sem_clockwait. Timeout at the
 * virtual deadline, posted early, a count that is already there, EINTR. */
#include "tw.h"

#include <pthread.h>
#include <semaphore.h>

static sem_t g_sem;
static pthread_t g_main;
static uint64_t g_base;
static int g_done;
static volatile int g_hits;


static void on_usr1(int sig) { (void)sig; g_hits++; }

static void *poster(void *arg)
{
    (void)arg;
    t_wait_registered(g_base, 1);
    sem_post(&g_sem);
    return NULL;
}

static void *late_poster(void *arg)
{
    (void)arg;
    t_real_sleep_ms(30);
    sem_post(&g_sem);
    return NULL;
}

/* SIGUSR1 to the main thread once its wait is registered, repeated until the
 * wait has returned (a signal just before the blocking call would be lost) */
static void *kicker(void *arg)
{
    (void)arg;
    t_wait_registered(g_base, 1);
    while (!__atomic_load_n(&g_done, __ATOMIC_ACQUIRE)) {
        pthread_kill(g_main, SIGUSR1);
        t_real_sleep_ms(30);
    }
    return NULL;
}

int main(void)
{
    T_BEGIN("sem waits");
    g_main = pthread_self();
    sem_init(&g_sem, 0, 0);
    struct t_span sp;
    struct timespec abs;
    uint64_t w0 = t_stats()->waits;

    /* ---- timeout path ---- */
    sp = t_start(); abs = abs_in(CLOCK_REALTIME, 60 * T_S); errno = 0;
    CHECK(sem_timedwait(&g_sem, &abs) == -1 && errno == ETIMEDOUT, "sem_timedwait: errno %d", errno);
    CHECK(t_virt_ns(CLOCK_REALTIME) >= ns_of(&abs), "sem_timedwait returned before its deadline");
    TW_CHECK_SPAN(sp, 60 * T_S, "sem_timedwait 60 s");

    sp = t_start(); abs = abs_in(CLOCK_MONOTONIC, 30 * T_S); errno = 0;
    CHECK(sem_clockwait(&g_sem, CLOCK_MONOTONIC, &abs) == -1 && errno == ETIMEDOUT, "sem_clockwait MONOTONIC: errno %d", errno);
    CHECK(t_virt_ns(CLOCK_MONOTONIC) >= ns_of(&abs), "sem_clockwait MONOTONIC returned before its deadline");
    TW_CHECK_SPAN(sp, 30 * T_S, "sem_clockwait MONOTONIC 30 s");

    sp = t_start(); abs = abs_in(CLOCK_REALTIME, 10 * T_S); errno = 0;
    CHECK(sem_clockwait(&g_sem, CLOCK_REALTIME, &abs) == -1 && errno == ETIMEDOUT, "sem_clockwait REALTIME: errno %d", errno);
    TW_CHECK_SPAN(sp, 10 * T_S, "sem_clockwait REALTIME 10 s");
    CHECK(t_stats()->waits == w0 + 3, "3 waits made %llu registrations", (unsigned long long)(t_stats()->waits - w0));

    sp = t_start(); abs = abs_in(CLOCK_MONOTONIC, 20 * T_MS);
    CHECK(sem_clockwait(&g_sem, CLOCK_MONOTONIC, &abs) == -1 && errno == ETIMEDOUT, "20 ms wait");
    T_CHECK_SPAN(sp, 20 * T_MS, 0, "sem_clockwait 20 ms");

    /* ---- no registration ---- */
    w0 = t_stats()->waits;
    int64_t r0 = t_real_ns();
    sem_post(&g_sem);
    abs = abs_in(CLOCK_REALTIME, 1000 * T_S); errno = 4242;
    CHECK(sem_timedwait(&g_sem, &abs) == 0 && errno == 4242, "a count that is there: errno %d", errno);
    sem_post(&g_sem);
    abs = abs_in(CLOCK_MONOTONIC, -5 * T_S);
    CHECK(sem_clockwait(&g_sem, CLOCK_MONOTONIC, &abs) == 0, "a count that is there wins over a deadline in the past");
    errno = 0;
    CHECK(sem_clockwait(&g_sem, CLOCK_MONOTONIC, &abs) == -1 && errno == ETIMEDOUT, "deadline in the past: errno %d", errno);
    abs = abs_in(CLOCK_REALTIME, 5 * T_S); abs.tv_nsec = 1000000000L; errno = 0;
    CHECK(sem_timedwait(&g_sem, &abs) == -1 && errno == EINVAL, "invalid tv_nsec: errno %d", errno);
    abs = abs_in(CLOCK_REALTIME, 5 * T_S); errno = 0;
    CHECK(sem_clockwait(&g_sem, CLOCK_PROCESS_CPUTIME_ID, &abs) == -1 && errno == EINVAL, "CPU clock: errno %d", errno);
    CHECK(t_stats()->waits == w0, "calls that must not register made %llu registrations",
          (unsigned long long)(t_stats()->waits - w0));
    CHECK(t_real_ns() - r0 < 500 * T_MS * t_slack(), "non-blocking forms blocked");

    /* ---- under a hold: posted early, then EINTR ---- */
    CHECK(t_clockctl("hold", "tw") == 0, "clockctl hold");
    pthread_t th;
    int64_t v0 = t_virt_ns(CLOCK_MONOTONIC);
    for (int i = 0; i < 2; i++) {
        g_base = t_stats()->waits;
        r0 = t_real_ns();
        pthread_create(&th, NULL, poster, NULL);
        errno = 4242;
        int r;
        if (i == 0) { abs = abs_in(CLOCK_REALTIME, 1000 * T_S); r = sem_timedwait(&g_sem, &abs); }
        else { abs = abs_in(CLOCK_MONOTONIC, 1000 * T_S); r = sem_clockwait(&g_sem, CLOCK_MONOTONIC, &abs); }
        CHECK(r == 0 && errno == 4242, "posted early (%d): r %d errno %d", i, r, errno);
        CHECK(t_real_ns() - r0 < 2 * T_S * t_slack(), "posted early (%d): %lld ms of real time", i, (long long)((t_real_ns() - r0) / T_MS));
        pthread_join(th, NULL);
    }

    /* a deadline more than 2^53 ns (104 days) ahead runs as the untimed wait, not registered */
    g_base = t_stats()->waits;
    pthread_create(&th, NULL, late_poster, NULL);
    abs = abs_in(CLOCK_REALTIME, 200 * 86400 * T_S);
    CHECK(sem_timedwait(&g_sem, &abs) == 0, "deadline 200 days ahead, posted: errno %d", errno);
    CHECK(t_stats()->waits == g_base, "a wait 200 days long was registered");
    pthread_join(th, NULL);

    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = on_usr1;
    sa.sa_flags = SA_RESTART;                   /* a timed sem wait is not restarted, even so */
    sigaction(SIGUSR1, &sa, NULL);
    g_base = t_stats()->waits;
    __atomic_store_n(&g_done, 0, __ATOMIC_RELEASE);
    pthread_create(&th, NULL, kicker, NULL);
    abs = abs_in(CLOCK_REALTIME, 1000 * T_S); errno = 0;
    CHECK(sem_timedwait(&g_sem, &abs) == -1 && errno == EINTR, "sem_timedwait under a signal: errno %d", errno);
    __atomic_store_n(&g_done, 1, __ATOMIC_RELEASE);
    pthread_join(th, NULL);
    CHECK(g_hits >= 1, "no signal handled");
    CHECK(t_virt_ns(CLOCK_MONOTONIC) - v0 < T_S, "virtual time moved under the hold");
    CHECK(t_clockctl("release", "tw") == 0, "clockctl release");

    CHECK(t_stats()->fallback_waits == 0, "fallback_waits %llu", (unsigned long long)t_stats()->fallback_waits);
    return T_END();
}
