/* Group timers: POSIX timers. SIGEV_SIGNAL with si_value, an interval timer,
 * TIMER_ABSTIME on REALTIME and MONOTONIC, SIGEV_THREAD, timer_delete while
 * armed, and a CPU-time timer (not virtualised: it passes through). */
#include "timers.h"

#include <pthread.h>

static volatile int g_n;
static int64_t g_at[8], g_at_rt[8];
static int g_code[8], g_val[8];

static void on_rt(int sig, siginfo_t *si, void *uc)
{
    (void)sig; (void)uc;
    int i = g_n;
    if (i < 8) {
        g_at[i] = t_virt_ns(CLOCK_MONOTONIC);
        g_at_rt[i] = t_virt_ns(CLOCK_REALTIME);
        g_code[i] = si->si_code;
        g_val[i] = si->si_value.sival_int;
    }
    g_n = i + 1;
}

static int g_pipe[2];
static int64_t g_th_at;
static int g_th_val, g_th_tid;

static void on_thread(union sigval v)
{
    g_th_at = t_virt_ns(CLOCK_MONOTONIC);
    g_th_val = v.sival_int;
    g_th_tid = tm_tid();
    if (write(g_pipe[1], "x", 1) != 1) g_th_val = -1;
}

int main(int argc, char **argv)
{
    tm_args(argc, argv);
    T_BEGIN(g_flow ? "posix timers (flow)" : "posix timers (jump)");
    int SIG = SIGRTMIN;
    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_sigaction = on_rt;
    sa.sa_flags = SA_SIGINFO;
    sigaction(SIG, &sa, NULL);
    tm_block(SIG);

    /* unit and long unit: 1 s and 10 s by jump, 100 ms under flow (waited out in real time) */
    int64_t U = g_flow ? 100 * T_MS : T_S, L = g_flow ? U : 10 * U, tol = tm_tol(), v0;
    struct itimerspec its, cur, zero;
    struct sigevent sev;
    timer_t t1, t2, t3, t4;
    int helper = 0;
    memset(&zero, 0, sizeof zero);

    /* ---- SIGEV_SIGNAL with si_value, relative, CLOCK_MONOTONIC ------------------------------ */
    memset(&sev, 0, sizeof sev);
    sev.sigev_notify = SIGEV_SIGNAL;
    sev.sigev_signo = SIG;
    sev.sigev_value.sival_int = 4242;
    CHECK(tm_threads(NULL) == 1, "%d threads before timer_create", tm_threads(NULL));
    CHECK(timer_create(CLOCK_MONOTONIC, &sev, &t1) == 0, "timer_create: errno %d", errno);
    CHECK(tm_threads(&helper) == 2, "%d threads after timer_create", tm_threads(NULL));
    CHECK(timer_gettime(t1, &cur) == 0 && ts_ns(&cur.it_value) == 0, "a new timer is disarmed");
    memset(&its, 0, sizeof its);
    its.it_value = t_ts(3 * L);
    struct t_span sp = t_start();
    CHECK(timer_settime(t1, 0, &its, &cur) == 0 && ts_ns(&cur.it_value) == 0, "timer_settime");
    CHECK(timer_gettime(t1, &cur) == 0 && ts_ns(&cur.it_value) > 3 * L - U && ts_ns(&cur.it_value) <= 3 * L
          && ts_ns(&cur.it_interval) == 0, "timer_gettime: %lld us left", (long long)(ts_ns(&cur.it_value) / 1000));
    tm_wait(&g_n, 1);
    TM_CHECK_AT(g_at[0] - sp.v0, 3 * L, tol, "SIGEV_SIGNAL");
    CHECK(g_code[0] == SI_TIMER && g_val[0] == 4242, "si_code %d si_value %d", g_code[0], g_val[0]);
    CHECK(t_real_ns() - sp.r0 < (g_flow ? 3 * L : 0) + 2 * T_S * t_slack(), "real %lld ms", (long long)((t_real_ns() - sp.r0) / T_MS));
    if (!g_flow) CHECK(t_log_wakes(sp.mark, helper, "jump") == 1, "no jump row woke the helper (tid %d)", helper);
    CHECK(timer_gettime(t1, &cur) == 0 && ts_ns(&cur.it_value) == 0, "a one-shot timer is disarmed after its expiry");

    /* ---- a timer set further ahead than a registered wait can be (2^53 ns, 104 days) never fires,
     *      but timer_gettime and the old value of timer_settime show the time it was set for ------- */
    {
        const int64_t DAY = 86400 * T_S;
        memset(&its, 0, sizeof its);
        its.it_value = t_ts(200 * DAY);
        CHECK(timer_settime(t1, 0, &its, NULL) == 0, "timer_settime 200 days ahead");
        CHECK(timer_gettime(t1, &cur) == 0 && ts_ns(&cur.it_value) > 200 * DAY - 10 * T_S && ts_ns(&cur.it_value) <= 200 * DAY,
              "timer_gettime 200 days ahead: %lld s left", (long long)(ts_ns(&cur.it_value) / T_S));
        its.it_value = t_ts(t_virt_ns(CLOCK_MONOTONIC) + 300 * DAY);
        CHECK(timer_settime(t1, TIMER_ABSTIME, &its, &cur) == 0 && ts_ns(&cur.it_value) > 200 * DAY - 10 * T_S
              && ts_ns(&cur.it_value) <= 200 * DAY, "old value of a timer 200 days ahead: %lld s", (long long)(ts_ns(&cur.it_value) / T_S));
        CHECK(timer_settime(t1, 0, &zero, &cur) == 0 && ts_ns(&cur.it_value) > 300 * DAY - 10 * T_S
              && ts_ns(&cur.it_value) <= 300 * DAY, "old value of an absolute time 300 days ahead: %lld s",
              (long long)(ts_ns(&cur.it_value) / T_S));
        CHECK(timer_gettime(t1, &cur) == 0 && ts_ns(&cur.it_value) == 0 && g_n == 1, "disarmed again, %d signals", g_n);
    }

    /* ---- an interval timer on CLOCK_REALTIME fires at +1, +2, +3 units ------------------------- */
    sev.sigev_value.sival_int = 7;
    CHECK(timer_create(CLOCK_REALTIME, &sev, &t2) == 0, "timer_create REALTIME");
    g_n = 0;
    its.it_value = its.it_interval = t_ts(U);
    v0 = t_virt_ns(CLOCK_MONOTONIC);
    CHECK(timer_settime(t2, 0, &its, NULL) == 0, "timer_settime interval");
    tm_wait(&g_n, 3);
    CHECK(timer_settime(t2, 0, &zero, &cur) == 0 && ts_ns(&cur.it_interval) == U && ts_ns(&cur.it_value) > 0
          && ts_ns(&cur.it_value) <= U, "disarm: old interval %lld us, value %lld us",
          (long long)(ts_ns(&cur.it_interval) / 1000), (long long)(ts_ns(&cur.it_value) / 1000));
    for (int i = 0; i < 3; i++) {
        TM_CHECK_AT(g_at[i] - v0, (i + 1) * U, tol, "interval timer");
        CHECK(g_code[i] == SI_TIMER && g_val[i] == 7, "interval: si_code %d si_value %d", g_code[i], g_val[i]);
    }

    /* ---- TIMER_ABSTIME: on REALTIME, on MONOTONIC, and a time in the past ------------------------ */
    g_n = 0;
    memset(&its, 0, sizeof its);
    int64_t due = t_virt_ns(CLOCK_REALTIME) + 2 * L;
    its.it_value = t_ts(due);
    CHECK(timer_settime(t2, TIMER_ABSTIME, &its, NULL) == 0, "TIMER_ABSTIME REALTIME");
    tm_wait(&g_n, 1);
    TM_CHECK_AT(g_at_rt[0], due, tol, "absolute REALTIME");
    due = t_virt_ns(CLOCK_MONOTONIC) + 2 * L;
    its.it_value = t_ts(due);
    CHECK(timer_settime(t1, TIMER_ABSTIME, &its, NULL) == 0, "TIMER_ABSTIME MONOTONIC");
    tm_wait(&g_n, 2);
    TM_CHECK_AT(g_at[1], due, tol, "absolute MONOTONIC");
    v0 = t_virt_ns(CLOCK_MONOTONIC);
    its.it_value = t_ts(t_virt_ns(CLOCK_REALTIME) - 5 * T_S);
    CHECK(timer_settime(t2, TIMER_ABSTIME, &its, NULL) == 0, "TIMER_ABSTIME in the past");
    tm_wait(&g_n, 3);
    TM_CHECK_AT(g_at[2] - v0, 0, tol, "absolute time in the past");

    /* ---- SIGEV_THREAD ---------------------------------------------------------------------------- */
    char c;
    CHECK(pipe(g_pipe) == 0, "pipe");
    memset(&sev, 0, sizeof sev);
    sev.sigev_notify = SIGEV_THREAD;
    sev.sigev_notify_function = on_thread;
    sev.sigev_value.sival_int = 99;
    CHECK(timer_create(CLOCK_MONOTONIC, &sev, &t3) == 0, "timer_create SIGEV_THREAD: errno %d", errno);
    its.it_value = t_ts(L);
    v0 = t_virt_ns(CLOCK_MONOTONIC);
    CHECK(timer_settime(t3, 0, &its, NULL) == 0, "timer_settime SIGEV_THREAD");
    CHECK(read(g_pipe[0], &c, 1) == 1, "the notification thread never ran");
    TM_CHECK_AT(g_th_at - v0, L, tol, "SIGEV_THREAD");
    CHECK(g_th_val == 99 && g_th_tid != tm_tid(), "SIGEV_THREAD: value %d on tid %d", g_th_val, g_th_tid);
    CHECK(timer_delete(t3) == 0, "timer_delete SIGEV_THREAD");

    /* ---- timer_delete while armed: no signal, and the clock does not stop at its deadline --------- */
    g_n = 0;
    its.it_value = t_ts(3 * L);
    CHECK(timer_settime(t1, 0, &its, NULL) == 0, "arm before delete");
    CHECK(timer_delete(t1) == 0, "timer_delete while armed");
    errno = 0;
    CHECK(timer_gettime(t1, &cur) == -1 && errno == EINVAL, "timer_gettime after delete: errno %d", errno);
    sp = t_start();
    struct timespec ts = t_ts(6 * L);
    CHECK(nanosleep(&ts, NULL) == 0, "nanosleep past the deleted timer: errno %d", errno);
    CHECK(t_virt_ns(CLOCK_MONOTONIC) - sp.v0 >= 6 * L && g_n == 0, "%d signals from a deleted timer", g_n);
    if (!g_flow) CHECK(t_log_wakes(sp.mark, helper, NULL) == 0, "the helper was woken for a deleted timer");

    /* ---- a CPU-time timer is the kernel's own: it fires on CPU time ----------------------------------- */
    memset(&sev, 0, sizeof sev);
    sev.sigev_notify = SIGEV_SIGNAL;
    sev.sigev_signo = SIG;
    sev.sigev_value.sival_int = 55;
    CHECK(timer_create(CLOCK_PROCESS_CPUTIME_ID, &sev, &t4) == 0, "timer_create CPUTIME: errno %d", errno);
    its.it_value = t_ts(20 * T_MS);
    CHECK(timer_settime(t4, 0, &its, NULL) == 0, "timer_settime CPUTIME");
    CHECK(timer_gettime(t4, &cur) == 0 && ts_ns(&cur.it_value) > 0, "a CPU-time timer is armed in the kernel");
    sigset_t pend;
    int64_t r0 = t_real_ns();
    do sigpending(&pend); while (!sigismember(&pend, SIG) && t_real_ns() - r0 < 5 * T_S * t_slack());
    tm_wait(&g_n, 1);
    CHECK(g_val[0] == 55, "CPU-time timer: si_value %d", g_val[0]);
    CHECK(timer_delete(t4) == 0 && timer_delete(t2) == 0, "timer_delete");
    CHECK(t_stats()->fallback_waits == 0, "a helper wait fell back to real time");
    return T_END();
}
