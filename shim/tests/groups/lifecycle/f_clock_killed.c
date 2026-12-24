/* Group lifecycle: the clock process dies in the middle of a wait. The wait
 * falls back to real time for max(0, T - V) and reports a timeout;
 * fallback_waits counts it. Later waits fall back at once. */
#include "lifecycle.h"

#include <pthread.h>

static int64_t g_done_at;
static int g_rc = -2;

static void *sleeper(void *arg)
{
    (void)arg;
    struct timespec ts = { 0, 300000000 };
    g_rc = nanosleep(&ts, NULL);
    g_done_at = t_real_ns();
    return NULL;
}

int main(void)
{
    T_BEGIN("clock killed mid-wait");
    FILE *f = fopen("/tmp/vt_clock.pid", "r");
    int clock_pid = 0;
    if (!f || fscanf(f, "%d", &clock_pid) != 1 || clock_pid <= 1) { fprintf(stderr, "no clock pid\n"); return 2; }
    fclose(f);

    CHECK(t_clockctl("hold", "killed") == 0, "clockctl hold");      /* V stands still: T - V stays 300 ms */
    pthread_t th;
    pthread_create(&th, NULL, sleeper, NULL);
    for (int i = 0; i < 2000 && high_fds(NULL) < 1; i++) t_real_sleep_ms(1);
    t_real_sleep_ms(100);
    CHECK(g_rc == -2, "the sleep returned under the hold");
    int64_t killed_at = t_real_ns();
    kill(clock_pid, SIGKILL);
    pthread_join(th, NULL);
    int64_t el = (g_done_at - killed_at) / T_MS;
    CHECK(g_rc == 0, "the sleep returned %d", g_rc);
    CHECK(el >= 290 && el <= 300 + 700 * t_slack(), "the fallback wait took %lld ms of real time", (long long)el);
    CHECK(t_stats()->fallback_waits == 1, "fallback_waits %llu", (unsigned long long)t_stats()->fallback_waits);

    /* no clock to connect to: the next wait is a real-time wait from the start */
    int64_t r0 = t_real_ns();
    struct timespec ts = { 0, 100000000 };
    CHECK(nanosleep(&ts, NULL) == 0, "nanosleep without a clock");
    el = (t_real_ns() - r0) / T_MS;
    CHECK(el >= 95 && el <= 100 + 500 * t_slack(), "the second wait took %lld ms", (long long)el);
    CHECK(t_stats()->fallback_waits == 2, "fallback_waits %llu after the second wait", (unsigned long long)t_stats()->fallback_waits);
    return T_END();
}
