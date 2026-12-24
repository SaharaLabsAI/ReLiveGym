/* Group sleeps: a signal ends a sleep with EINTR and the correct remainder.
 * The clock is held, so the sleeper stays blocked until the signal and the
 * remainder is exactly the requested time. sleep() returns the unslept whole
 * seconds, truncated as glibc 2.36 does: the last part lets 300 ms of virtual
 * time pass inside the signal handler (a nested sleep) and expects 2 from an
 * interrupted sleep(3), where rounding to the nearest second gave 3 and a
 * `while ((n = sleep(n)))` loop never ended. */
#include "vt_test.h"

#include <pthread.h>
#include <threads.h>

static pthread_t g_main;
static volatile int g_hits;
static uint64_t g_base;
static int g_done;

static void on_usr1(int sig) { (void)sig; g_hits++; }

static int g_nested_rc = -2;
/* a handler that sleeps 300 ms of virtual time before it returns */
static void on_usr2(int sig)
{
    (void)sig;
    struct timespec ts = { 0, 300 * T_MS };
    g_nested_rc = nanosleep(&ts, NULL);
}

/* SIGUSR2 once the outer sleep is registered; the hold is released once the handler's sleep is */
static void *kicker2(void *arg)
{
    (void)arg;
    t_wait_registered(g_base, 1);
    pthread_kill(g_main, SIGUSR2);
    t_wait_registered(g_base, 2);
    t_clockctl("release", "eintr");
    return NULL;
}

/* Send SIGUSR1 to the main thread once its sleep is registered, and again
 * every 30 ms until the sleep has returned (a signal that lands just before
 * the blocking call would otherwise be lost and the sleeper stay blocked). */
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
static pthread_t kick(void)
{
    pthread_t th;
    g_base = t_stats()->waits;
    __atomic_store_n(&g_done, 0, __ATOMIC_RELEASE);
    pthread_create(&th, NULL, kicker, NULL);
    return th;
}
static void kicked(pthread_t th)
{
    __atomic_store_n(&g_done, 1, __ATOMIC_RELEASE);
    pthread_join(th, NULL);
}

static int64_t ns(const struct timespec *ts) { return (int64_t)ts->tv_sec * T_S + ts->tv_nsec; }

int main(void)
{
    T_BEGIN("sleep EINTR");
    g_main = pthread_self();
    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = on_usr1;
    sa.sa_flags = SA_RESTART;                   /* sleeps are never restarted, even so */
    sigaction(SIGUSR1, &sa, NULL);
    CHECK(t_clockctl("hold", "eintr") == 0, "clockctl hold");

    struct timespec ts = t_ts(1000 * T_S), rem = { -1, -1 };
    pthread_t th = kick();
    errno = 0;
    CHECK(nanosleep(&ts, &rem) == -1 && errno == EINTR, "nanosleep: errno %d", errno);
    CHECK(ns(&rem) > 999 * T_S && ns(&rem) <= 1000 * T_S, "nanosleep rem %lld ns", (long long)ns(&rem));
    kicked(th);

    th = kick();
    unsigned left = sleep(1000);
    /* whole seconds, truncated: 1000 only while not one virtual nanosecond has passed */
    CHECK(left == 999 || left == 1000, "sleep returned %u", left);
    kicked(th);

    th = kick();
    errno = 0;
    CHECK(usleep(900000) == -1 && errno == EINTR, "usleep: errno %d", errno);
    kicked(th);

    th = kick(); rem.tv_sec = -1;
    CHECK(thrd_sleep(&ts, &rem) == -1, "thrd_sleep");
    CHECK(ns(&rem) > 999 * T_S && ns(&rem) <= 1000 * T_S, "thrd_sleep rem %lld ns", (long long)ns(&rem));
    kicked(th);

    th = kick(); rem.tv_sec = -1; errno = 55;
    CHECK(clock_nanosleep(CLOCK_MONOTONIC, 0, &ts, &rem) == EINTR && errno == 55, "clock_nanosleep relative");
    CHECK(ns(&rem) > 999 * T_S && ns(&rem) <= 1000 * T_S, "clock_nanosleep rem %lld ns", (long long)ns(&rem));
    kicked(th);

    th = kick(); rem.tv_sec = -7; rem.tv_nsec = -7;
    struct timespec abs = t_ts(t_virt_ns(CLOCK_REALTIME) + 1000 * T_S);
    CHECK(clock_nanosleep(CLOCK_REALTIME, TIMER_ABSTIME, &abs, &rem) == EINTR, "clock_nanosleep absolute");
    CHECK(rem.tv_sec == -7 && rem.tv_nsec == -7, "TIMER_ABSTIME wrote rem");
    kicked(th);

    CHECK(g_hits >= 6, "%d signals handled", g_hits);

    /* sleep(3), interrupted once 300 ms of it have passed: 2.7 s are left, and that is 2 */
    sa.sa_handler = on_usr2;
    sa.sa_flags = 0;
    sigaction(SIGUSR2, &sa, NULL);
    g_base = t_stats()->waits;
    pthread_create(&th, NULL, kicker2, NULL);
    int64_t v0 = t_virt_ns(CLOCK_MONOTONIC);
    left = sleep(3);
    int64_t v_el = t_virt_ns(CLOCK_MONOTONIC) - v0;
    pthread_join(th, NULL);
    CHECK(g_nested_rc == 0, "the handler's sleep returned %d", g_nested_rc);
    CHECK(v_el >= 300 * T_MS && v_el < 500 * T_MS, "sleep(3) interrupted after %lld ms of virtual time", (long long)(v_el / T_MS));
    CHECK(left == 2, "sleep(3) interrupted with 2.7 s left returned %u, glibc returns 2", left);

    CHECK(t_clockctl("release", "eintr") == 0, "clockctl release");
    return T_END();
}
