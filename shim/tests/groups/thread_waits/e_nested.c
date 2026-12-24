/* Group thread_waits, lifecycle rows that need the thread waits: a signal
 * handler that sleeps while its thread is inside a sliced wait, and a thread
 * cancelled inside one.
 *  - cond: pthread_cond_timedwait never returns EINTR. The nested sleep takes
 *    over the registration, completes, and the outer wait still ends at its
 *    own deadline.
 *  - sem: the nested sleep completes and sem_timedwait returns EINTR. */
#include "tw.h"

#include <pthread.h>
#include <semaphore.h>

static pthread_mutex_t g_mu = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t g_cv = PTHREAD_COND_INITIALIZER;
static sem_t g_sem;
static pthread_t g_main;
static uint64_t g_base;
static int g_nested_rc;
static int64_t g_nested_virt;


static void on_usr1(int sig)
{
    (void)sig;
    int64_t v0 = t_virt_ns(CLOCK_MONOTONIC);
    struct timespec ts = { 1, 0 };
    g_nested_rc = nanosleep(&ts, NULL);
    g_nested_virt = t_virt_ns(CLOCK_MONOTONIC) - v0;
}

/* The signal has to land while the outer wait is inside its real primitive.
 * A handler that runs between two slices does not interrupt sem_timedwait
 * (no more than a signal that arrives just before the system call would
 * without the shim), and the outer wait then runs on to its deadline. The
 * slices are 10 ms long under the hold and timers on the test hosts are a
 * jiffy or two late, so the usual "poll every millisecond, then 5 ms more"
 * put the signal right at the end of the first slice every few dozen runs.
 * Here: see the registration at once, then 2 ms. */
static void *kicker(void *arg)
{
    (void)arg;
    int64_t r0 = t_real_ns();
    while (t_stats()->waits < g_base + 1 && t_real_ns() - r0 < 5 * T_S * t_slack()) vt_sc(SYS_sched_yield);
    t_real_sleep_ms(2);                         /* the outer wait is registered and in its first slice */
    pthread_kill(g_main, SIGUSR1);
    t_wait_registered(g_base, 2);               /* the handler is in its nested sleep */
    t_clockctl("release", "tw");
    return NULL;
}

static void unlock_mu(void *arg) { pthread_mutex_unlock(arg); }

static void *cancel_cond(void *arg)
{
    (void)arg;
    struct timespec abs = abs_in(CLOCK_REALTIME, 1000 * T_S);
    pthread_mutex_lock(&g_mu);
    pthread_cleanup_push(unlock_mu, &g_mu);
    for (;;) pthread_cond_timedwait(&g_cv, &g_mu, &abs);
    pthread_cleanup_pop(1);
    return NULL;
}

static void *cancel_sem(void *arg)
{
    (void)arg;
    struct timespec abs = abs_in(CLOCK_REALTIME, 1000 * T_S);
    for (;;) sem_timedwait(&g_sem, &abs);
    return NULL;
}

int main(void)
{
    T_BEGIN("sliced waits: nested handler sleep, cancellation");
    g_main = pthread_self();
    sem_init(&g_sem, 0, 0);
    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = on_usr1;
    sigaction(SIGUSR1, &sa, NULL);
    pthread_t th;
    struct t_span sp;
    struct timespec abs;

    /* ---- cond ---- */
    CHECK(t_clockctl("hold", "tw") == 0, "clockctl hold");
    g_nested_rc = -2;
    g_base = t_stats()->waits;
    pthread_create(&th, NULL, kicker, NULL);
    pthread_mutex_lock(&g_mu);
    sp = t_start(); abs = abs_in(CLOCK_REALTIME, 100 * T_S);
    int r = pthread_cond_timedwait(&g_cv, &g_mu, &abs);
    pthread_mutex_unlock(&g_mu);
    pthread_join(th, NULL);
    CHECK(r == ETIMEDOUT, "cond: outer wait returned %d", r);
    CHECK(g_nested_rc == 0 && g_nested_virt >= T_S && g_nested_virt <= T_S + 50 * T_MS,
          "cond: nested sleep rc %d, %lld ms of virtual time", g_nested_rc, (long long)(g_nested_virt / T_MS));
    TW_CHECK_SPAN(sp, 100 * T_S, "cond: outer wait of 100 s around a nested 1 s sleep");

    /* ---- sem ---- */
    CHECK(t_clockctl("hold", "tw") == 0, "clockctl hold");
    g_nested_rc = -2;
    g_base = t_stats()->waits;
    pthread_create(&th, NULL, kicker, NULL);
    sp = t_start(); abs = abs_in(CLOCK_REALTIME, 100 * T_S); errno = 0;
    r = sem_timedwait(&g_sem, &abs);
    int e = errno;
    pthread_join(th, NULL);
    CHECK(r == -1 && e == EINTR, "sem: outer wait returned %d, errno %d", r, e);
    CHECK(g_nested_rc == 0 && g_nested_virt >= T_S && g_nested_virt <= T_S + 50 * T_MS,
          "sem: nested sleep rc %d, %lld ms of virtual time", g_nested_rc, (long long)(g_nested_virt / T_MS));
    TW_CHECK_SPAN(sp, T_S, "sem: outer wait interrupted after the nested 1 s sleep");

    /* ---- cancellation inside a slice ---- */
    CHECK(t_clockctl("hold", "tw") == 0, "clockctl hold");
    void *(*fns[2])(void *) = { cancel_cond, cancel_sem };
    for (int i = 0; i < 2; i++) {
        void *res = NULL;
        int64_t r0 = t_real_ns();
        g_base = t_stats()->waits;
        pthread_create(&th, NULL, fns[i], NULL);
        t_wait_registered(g_base, 1);
        pthread_cancel(th);
        pthread_join(th, &res);
        CHECK(res == PTHREAD_CANCELED, "cancel (%d): the thread was not cancelled", i);
        CHECK(t_real_ns() - r0 < 2 * T_S * t_slack(), "cancel (%d): %lld ms of real time", i, (long long)((t_real_ns() - r0) / T_MS));
    }
    CHECK(pthread_mutex_trylock(&g_mu) == 0, "the cancelled waiter left the mutex locked");
    pthread_mutex_unlock(&g_mu);
    CHECK(t_clockctl("release", "tw") == 0, "clockctl release");

    /* everything is in a clean state: the next wait is ordinary */
    sp = t_start(); abs = abs_in(CLOCK_REALTIME, 3 * T_S);
    CHECK(sem_timedwait(&g_sem, &abs) == -1 && errno == ETIMEDOUT, "wait after the cancellations");
    TW_CHECK_SPAN(sp, 3 * T_S, "sem_timedwait 3 s after the cancellations");
    CHECK(t_stats()->fallback_waits == 0, "fallback_waits %llu", (unsigned long long)t_stats()->fallback_waits);
    return T_END();
}
