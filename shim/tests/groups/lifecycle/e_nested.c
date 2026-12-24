/* Group lifecycle: a signal handler that sleeps while its thread is inside a
 * sleep. The nested wait takes over the registration and completes; the
 * outer sleep ends with EINTR and the right remainder. */
#include "lifecycle.h"

#include <pthread.h>

static pthread_t g_main;
static int g_nested_rc = -2;
static int64_t g_nested_virt;

static void on_usr1(int sig)
{
    (void)sig;
    int64_t v0 = t_virt_ns(CLOCK_MONOTONIC);
    struct timespec ts = { 1, 0 };
    g_nested_rc = nanosleep(&ts, NULL);
    g_nested_virt = t_virt_ns(CLOCK_MONOTONIC) - v0;
}

static uint64_t g_base;

static void *kicker(void *arg)
{
    (void)arg;
    t_wait_registered(g_base, 1);               /* the outer sleep is registered */
    pthread_kill(g_main, SIGUSR1);
    t_wait_registered(g_base, 2);               /* the handler is in its nested sleep */
    t_clockctl("release", "nested");
    return NULL;
}

int main(void)
{
    T_BEGIN("nested wait in a signal handler");
    g_main = pthread_self();
    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = on_usr1;
    sigaction(SIGUSR1, &sa, NULL);
    CHECK(t_clockctl("hold", "nested") == 0, "clockctl hold");

    pthread_t th;
    g_base = t_stats()->waits;
    pthread_create(&th, NULL, kicker, NULL);
    struct timespec ts = { 100, 0 }, rem = { 0, 0 };
    int64_t v0 = t_virt_ns(CLOCK_MONOTONIC), r0 = t_real_ns();
    errno = 0;
    int rc = nanosleep(&ts, &rem);
    int64_t v_el = t_virt_ns(CLOCK_MONOTONIC) - v0, r_el = t_real_ns() - r0;
    pthread_join(th, NULL);

    CHECK(g_nested_rc == 0 && g_nested_virt >= T_S && g_nested_virt <= T_S + 50 * T_MS,
          "nested sleep: rc %d, %lld ms of virtual time", g_nested_rc, (long long)(g_nested_virt / T_MS));
    CHECK(rc == -1 && errno == EINTR, "outer sleep: rc %d errno %d", rc, errno);
    int64_t left = (int64_t)rem.tv_sec * T_S + rem.tv_nsec;
    CHECK(left > 98900 * T_MS && left <= 99 * T_S, "outer remainder %lld ms", (long long)(left / T_MS));
    CHECK(v_el >= T_S && v_el < 2 * T_S, "virtual elapsed %lld ms", (long long)(v_el / T_MS));
    CHECK(r_el < 3 * T_S * t_slack(), "real elapsed %lld ms", (long long)(r_el / T_MS));

    /* the connection is in a clean state: the next sleep is ordinary */
    struct t_span sp = t_start();
    ts.tv_sec = 3;
    CHECK(nanosleep(&ts, NULL) == 0, "sleep after the nested wait");
    T_CHECK_SPAN(sp, 3 * T_S, 1, "sleep after the nested wait");
    return T_END();
}
