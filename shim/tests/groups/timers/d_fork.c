/* Group timers: fork. Timers and itimers are not inherited; the child of a
 * process with a timer helper gets its own helper at its first alarm; the
 * same holds for a child made with a raw clone(), which runs no fork handler;
 * a vfork() child cannot touch the parent's timers.
 *
 * Against a clock that advances by jumps, a timer that is armed while its
 * process is not in a registered wait is 10 ms of real time away from firing
 * (registered-only quiescence), however far its deadline lies. So in the
 * jump run every row asserts an outcome (the alarm fired once, at its
 * deadline, never early), not what is left on a timer a moment later. */
#include "timers.h"

static volatile int g_n;
static int64_t g_at;

static void on_alrm(int sig)
{
    (void)sig;
    g_at = t_virt_ns(CLOCK_MONOTONIC);
    g_n++;
}

/* child: arm alarm(1), wait for it; exit status 0 when it fired on time.
 * By jump only "never early" is asserted: until this alarm is registered the
 * clock may jump to the parent's deadline, and v0 was read before that. */
static int child_alarm(int64_t tol)
{
    struct itimerval it;
    tm_block(SIGALRM);
    if (getitimer(ITIMER_REAL, &it) != 0 || tv_ns(&it.it_value) != 0) return 10;       /* nothing inherited */
    if (tm_threads(NULL) != 1) return 11;
    g_n = 0;
    int64_t v0 = t_virt_ns(CLOCK_MONOTONIC);
    if (alarm(1) != 0) return 12;
    if (tm_threads(NULL) != 2) return 13;                                              /* its own helper */
    tm_wait(&g_n, 1);
    if (g_at - v0 < T_S || (g_flow && g_at - v0 > T_S + tol)) return 14;
    return 0;
}

static int reap(pid_t pid)
{
    int st = -1;
    while (waitpid(pid, &st, 0) < 0 && errno == EINTR) { }
    return WIFEXITED(st) ? WEXITSTATUS(st) : 100 + WTERMSIG(st);
}

int main(int argc, char **argv)
{
    tm_args(argc, argv);
    T_BEGIN(g_flow ? "timers and fork (flow)" : "timers and fork (jump)");
    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = on_alrm;
    sigaction(SIGALRM, &sa, NULL);
    tm_block(SIGALRM);
    int64_t tol = tm_tol(), v0;
    int N = g_flow ? 1 : 50, st;
    pid_t pid;

    /* ---- fork without exec does not inherit an armed alarm ------------------------------------ */
    v0 = t_virt_ns(CLOCK_MONOTONIC);
    alarm(N);
    pid = fork();
    if (pid == 0) {
        struct itimerval it;
        struct timespec ts = t_ts(2 * N * T_S);
        sigset_t none;
        sigemptyset(&none);
        sigprocmask(SIG_SETMASK, &none, NULL);
        if (getitimer(ITIMER_REAL, &it) != 0 || tv_ns(&it.it_value) != 0) _exit(10);
        if (alarm(0) != 0) _exit(11);
        if (tm_threads(NULL) != 1) _exit(12);
        if (nanosleep(&ts, NULL) != 0) _exit(13);          /* sleeps through the parent's deadline undisturbed */
        _exit(g_n == 0 ? 0 : 14);
    }
    tm_wait(&g_n, 1);
    TM_CHECK_AT(g_at - v0, N * T_S, tol, "the parent's alarm");
    st = reap(pid);
    CHECK(st == 0, "the child inherited the alarm (exit %d)", st);

    /* ---- parent with an idle helper forks; the child arms alarm(1), the parent alarm(2) --------- */
    CHECK(tm_threads(NULL) == 2, "%d threads in the parent", tm_threads(NULL));
    g_n = 0;
    pid = fork();
    if (pid == 0) _exit(child_alarm(tol));
    v0 = t_virt_ns(CLOCK_MONOTONIC);
    alarm(2);
    tm_wait(&g_n, 1);
    TM_CHECK_AT(g_at - v0, 2 * T_S, tol, "the parent's alarm(2)");
    st = reap(pid);
    CHECK(st == 0, "the child's alarm(1) (exit %d)", st);

    /* ---- raw clone(): no fork handler runs; the child notices by its pid ---------------------------- */
    unsigned left;
    g_n = 0;
    if (!g_flow) tm_unblock(SIGALRM);                       /* by jump: the handler notes the instant of the expiry itself */
    v0 = t_virt_ns(CLOCK_MONOTONIC);
    alarm(1000);                                            /* armed in the parent across the clone */
    pid = (pid_t)syscall(SYS_clone, SIGCHLD, 0, 0, 0, 0);
    if (pid == 0) _exit(child_alarm(tol));
    st = reap(pid);
    CHECK(st == 0, "alarm(1) in a raw-clone child (exit %d)", st);
    if (g_flow) {                                           /* nothing can reach a deadline 1000 s away */
        left = alarm(50);
        CHECK(left > 990 && left <= 1000 && g_n == 0, "the parent's alarm after the clone: %u s left, %d signals", left, g_n);
    } else {                                                /* it survived the clone and fires once, on time */
        tm_block(SIGALRM);
        tm_wait(&g_n, 1);
        TM_CHECK_AT(g_at - v0, 1000 * T_S, tol, "the parent's alarm after the clone");
        CHECK(g_n == 1, "the parent's alarm after the clone: %d signals", g_n);
    }

    /* ---- a vfork() child shares the parent's memory: its alarm(0) must not disarm the parent ------- */
    if (g_flow) {
        pid = vfork();
        if (pid == 0) _exit(alarm(0) == 0 ? 0 : 20);
        st = reap(pid);
        left = alarm(0);
        CHECK(st == 0 && left > 40 && left <= 50, "after alarm(0) in a vfork child (exit %d): %u s left in the parent", st, left);
    } else {
        g_n = 0;
        v0 = t_virt_ns(CLOCK_MONOTONIC);
        alarm(50);
        pid = vfork();
        if (pid == 0) _exit(alarm(0) == 0 ? 0 : 20);
        st = reap(pid);
        tm_wait(&g_n, 1);                                   /* still armed: it fires, once and on time */
        TM_CHECK_AT(g_at - v0, 50 * T_S, tol, "the parent's alarm after alarm(0) in a vfork child");
        CHECK(st == 0 && g_n == 1 && alarm(0) == 0, "after alarm(0) in a vfork child (exit %d): %d signals", st, g_n);
    }
    return T_END();
}
