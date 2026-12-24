/* Group timers: timer_delete racing the expiry. Each round arms a timer and
 * deletes it about when it expires; the delay follows the outcome of the
 * previous round, so both orders occur. Nothing may crash, and no signal of
 * a timer may be delivered after its timer_delete returned. */
#include "timers.h"

static volatile int g_deleted = -1, g_fired, g_late;

static void on_usr1(int sig, siginfo_t *si, void *uc)
{
    (void)sig; (void)uc;
    if (si->si_value.sival_int <= g_deleted) g_late++;
    g_fired++;
}

int main(int argc, char **argv)
{
    tm_args(argc, argv);
    T_BEGIN(g_flow ? "timer_delete race (flow)" : "timer_delete race (jump)");
    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_sigaction = on_usr1;
    sa.sa_flags = SA_SIGINFO;
    sigaction(SIGUSR1, &sa, NULL);

    /* flow: the timer is due after 200 us of real time. jump: it is due 1 s
     * ahead (beyond the near-deadline threshold) and expires when the clock
     * jumps, some 10 ms after the helper registered. */
    int rounds = argc > 2 ? atoi(argv[2]) : (g_flow ? 1000 : 150);
    int64_t due = g_flow ? 200000 : T_S;
    int64_t delay = g_flow ? 250000 : 10 * T_MS, step = g_flow ? 10000 : 200000;
    unsigned seed = 12345;
    int errors = 0;

    for (int i = 0; i < rounds; i++) {
        struct sigevent sev;
        struct itimerspec its;
        timer_t t;
        memset(&sev, 0, sizeof sev);
        sev.sigev_notify = SIGEV_SIGNAL;
        sev.sigev_signo = SIGUSR1;
        sev.sigev_value.sival_int = i;
        memset(&its, 0, sizeof its);
        its.it_value = t_ts(due);
        int before = g_fired;
        if (timer_create(CLOCK_MONOTONIC, &sev, &t) != 0 || timer_settime(t, 0, &its, NULL) != 0) { errors++; break; }
        int64_t until = t_real_ns() + delay + (int64_t)(rand_r(&seed) % 5 - 2) * step;
        while (t_real_ns() < until) { }
        if (timer_delete(t) != 0) errors++;
        g_deleted = i;
        delay += g_fired != before ? -step : step;          /* aim at the expiry */
        if (delay < step) delay = step;
    }
    t_real_sleep_ms(50);
    CHECK(errors == 0, "%d timer calls failed", errors);
    CHECK(g_late == 0, "%d signals arrived after their timer_delete returned", g_late);
    CHECK(g_fired > 0 && g_fired < rounds, "%d of %d timers fired: the race was not exercised", g_fired, rounds);
    printf("     %d of %d timers fired before their delete\n", g_fired, rounds);
    return T_END();
}
