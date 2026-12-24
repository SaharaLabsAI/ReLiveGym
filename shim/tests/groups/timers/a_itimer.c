/* Group timers: ITIMER_REAL through alarm, setitimer, getitimer and ualarm.
 * The process is single-threaded until its first alarm(); the expiry is
 * delivered by the kernel after the shim's helper thread saw the deadline. */
#include "timers.h"

static volatile int g_n;
static int64_t g_at[8];
static int g_rearm;

static void on_alrm(int sig)
{
    (void)sig;
    int i = g_n;
    if (i < 8) g_at[i] = t_virt_ns(CLOCK_MONOTONIC);
    g_n = i + 1;
    if (g_rearm && i + 1 < 3) alarm(1);         /* re-arm inside the handler */
}

int main(int argc, char **argv)
{
    tm_args(argc, argv);
    T_BEGIN(g_flow ? "itimer (flow)" : "itimer (jump)");
    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = on_alrm;
    sigaction(SIGALRM, &sa, NULL);
    struct itimerval it, old;
    int64_t tol = tm_tol(), v0, r0;
    int helper = 0;

    /* ---- alarm(N); pause() ends at +N s --------------------------------------- */
    int N = g_flow ? 1 : 60;
    CHECK(tm_threads(NULL) == 1, "%d threads before the first alarm", tm_threads(NULL));
    CHECK(getitimer(ITIMER_REAL, &it) == 0 && tv_ns(&it.it_value) == 0, "getitimer before any alarm");
    CHECK(alarm(0) == 0 && tm_threads(NULL) == 1, "alarm(0) with nothing armed needs no helper");
    struct t_span sp = t_start();
    CHECK(alarm(N) == 0, "alarm");
    CHECK(tm_threads(&helper) == 2, "%d threads after the first alarm", tm_threads(NULL));
    CHECK(getitimer(ITIMER_REAL, &it) == 0 && tv_ns(&it.it_value) > (N - 1) * T_S && tv_ns(&it.it_value) <= N * T_S
          && tv_ns(&it.it_interval) == 0, "getitimer: %lld us left", (long long)(tv_ns(&it.it_value) / 1000));
    errno = 0;
    CHECK(pause() == -1 && errno == EINTR && g_n == 1, "pause: errno %d, %d signals", errno, g_n);
    TM_CHECK_AT(g_at[0] - sp.v0, N * T_S, tol, "alarm; pause");
    CHECK(t_real_ns() - sp.r0 < (g_flow ? N * T_S : 0) + 2 * T_S * t_slack(), "alarm; pause: real %lld ms",
          (long long)((t_real_ns() - sp.r0) / T_MS));
    if (!g_flow) CHECK(t_log_wakes(sp.mark, helper, "jump") == 1, "no jump row woke the helper (tid %d)", helper);
    CHECK(t_stats()->fallback_waits == 0, "the helper's wait fell back to real time");
    CHECK(getitimer(ITIMER_REAL, &it) == 0 && tv_ns(&it.it_value) == 0 && alarm(0) == 0, "still armed after the expiry");

    /* ---- what alarm, setitimer and ualarm return (a hold keeps the jump clock still) ---- */
    CHECK(t_clockctl("hold", "timers") == 0, "clockctl hold");
    /* an alarm further ahead than a registered wait can be (2^53 ns, 104 days) never fires,
     * but it reports what is left of the time it was set for, not of 292 years */
    {
        struct itimerval far;
        CHECK(alarm(10000000) == 0, "alarm(10000000)");
        CHECK(getitimer(ITIMER_REAL, &far) == 0 && tv_ns(&far.it_value) > 9999999 * T_S && tv_ns(&far.it_value) <= 10000000 * T_S,
              "getitimer after alarm(10000000): %lld s left", (long long)(tv_ns(&far.it_value) / T_S));
        unsigned was = alarm(0);
        CHECK(was == 10000000, "alarm(0) after alarm(10000000) returned %u", was);
        CHECK(getitimer(ITIMER_REAL, &far) == 0 && tv_ns(&far.it_value) == 0, "still armed after alarm(0)");
    }
    CHECK(alarm(100) == 0, "alarm(100)");
    CHECK(alarm(50) == 100, "alarm(50) after alarm(100)");
    memset(&it, 0, sizeof it);
    it.it_value.tv_sec = 1; it.it_value.tv_usec = 400000;
    CHECK(setitimer(ITIMER_REAL, &it, &old) == 0 && tv_ns(&old.it_value) > 49 * T_S && tv_ns(&old.it_value) <= 50 * T_S,
          "setitimer: old value %lld us", (long long)(tv_ns(&old.it_value) / 1000));
    CHECK(alarm(0) == 1, "1.4 s left rounds to 1");
    it.it_value.tv_usec = 600000;
    setitimer(ITIMER_REAL, &it, NULL);
    CHECK(alarm(0) == 2, "1.6 s left rounds to 2");
    it.it_value.tv_sec = 0; it.it_value.tv_usec = 300000;
    setitimer(ITIMER_REAL, &it, NULL);
    CHECK(alarm(0) == 1, "0.3 s left is 1, not 0");
    CHECK(alarm(0) == 0, "nothing left");
    CHECK(ualarm(800000, 0) == 0, "ualarm");
    useconds_t left = ualarm(0, 0);
    CHECK(left > 700000 && left <= 800000, "ualarm returned %u", (unsigned)left);
    it.it_value.tv_usec = 1000000;
    errno = 0;
    CHECK(setitimer(ITIMER_REAL, &it, NULL) == -1 && errno == EINVAL, "tv_usec out of range: errno %d", errno);
    CHECK(t_clockctl("release", "timers") == 0, "clockctl release");
    CHECK(g_n == 1, "%d signals so far", g_n);

    /* ---- an interval timer fires at +1, +2, +3 units ---------------------------------- */
    int64_t U = g_flow ? 100 * T_MS : T_S;
    tm_block(SIGALRM);
    g_n = 0;
    it.it_value.tv_sec = it.it_interval.tv_sec = U / T_S;
    it.it_value.tv_usec = it.it_interval.tv_usec = (U % T_S) / 1000;
    v0 = t_virt_ns(CLOCK_MONOTONIC); r0 = t_real_ns();
    CHECK(setitimer(ITIMER_REAL, &it, NULL) == 0, "setitimer interval");
    tm_wait(&g_n, 3);
    memset(&it, 0, sizeof it);
    CHECK(setitimer(ITIMER_REAL, &it, &old) == 0 && tv_ns(&old.it_interval) == U && tv_ns(&old.it_value) > 0
          && tv_ns(&old.it_value) <= U, "disarm: old interval %lld us, value %lld us",
          (long long)(tv_ns(&old.it_interval) / 1000), (long long)(tv_ns(&old.it_value) / 1000));
    for (int i = 0; i < 3; i++) TM_CHECK_AT(g_at[i] - v0, (i + 1) * U, tol, "interval timer");
    CHECK(t_real_ns() - r0 < (g_flow ? 3 * U : 0) + 2 * T_S * t_slack(), "interval timer: real %lld ms",
          (long long)((t_real_ns() - r0) / T_MS));

    /* ---- a handler that calls alarm(1) fires at +1, +2, +3 s --------------------------- */
    g_n = 0; g_rearm = 1;
    v0 = t_virt_ns(CLOCK_MONOTONIC);
    alarm(1);
    tm_wait(&g_n, 3);
    g_rearm = 0;
    for (int i = 0; i < 3; i++) TM_CHECK_AT(g_at[i] - v0, (i + 1) * T_S, (i + 1) * tol, "alarm(1) in the handler");
    CHECK(alarm(0) == 0, "armed after the third expiry");

    /* ---- ualarm ---------------------------------------------------------------------------- */
    g_n = 0;
    v0 = t_virt_ns(CLOCK_MONOTONIC);
    ualarm(500000, 0);
    tm_wait(&g_n, 1);
    TM_CHECK_AT(g_at[0] - v0, 500 * T_MS, tol, "ualarm");

    /* ---- alarm(1); setuid(getuid()) returns: the helper does not block glibc's SIGSETXID,
     *      and it restarts its wait after the handler ran ---------------------------------- */
    g_n = 0;
    v0 = t_virt_ns(CLOCK_MONOTONIC); r0 = t_real_ns();
    alarm(1);
    CHECK(setuid(getuid()) == 0, "setuid: errno %d", errno);
    CHECK(t_real_ns() - r0 < 2 * T_S * t_slack(), "setuid took %lld ms", (long long)((t_real_ns() - r0) / T_MS));
    tm_wait(&g_n, 1);
    TM_CHECK_AT(g_at[0] - v0, T_S, tol, "alarm after setuid");

    /* ---- the program closes every high fd (the helper's pipe and connection among them,
     *      as a close_range(3, ~0) would): the next alarm still fires on time ------------ */
    for (int fd = 512; fd < 1024; fd++) close(fd);
    g_n = 0;
    v0 = t_virt_ns(CLOCK_MONOTONIC);
    alarm(1);
    tm_wait(&g_n, 1);
    TM_CHECK_AT(g_at[0] - v0, T_S, tol, "alarm after the helper's fds were closed");
    CHECK(tm_threads(NULL) == 2, "%d threads at the end", tm_threads(NULL));
    return T_END();
}
