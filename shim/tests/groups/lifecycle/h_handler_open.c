/* Group lifecycle: a signal whose handler sleeps, delivered while its thread
 * is opening its clock connection (the first timed wait of the thread).
 *
 * The handler's wait finds no connection yet and opens one. The interrupted
 * open must then use that one, not overwrite it: the overwritten connection
 * was never closed (one fd per occurrence) and carried the outer wait's
 * registration, which nobody cancelled, so the clock later woke a wait nobody
 * was in and waited a whole ack timeout for the answer.
 *
 * Each round starts a thread whose first act is a short sleep and sends it
 * SIGUSR1 a few microseconds later, at a delay that sweeps the window of the
 * open. Checked every round: the thread ends up with exactly one connection,
 * and none is left when it has exited. run.sh checks the clock log for
 * ack_timeout rows. */
#include "lifecycle.h"

#include <pthread.h>

static int g_ready, g_in_thread, g_handled;

static void on_usr1(int sig)
{
    (void)sig;
    struct timespec ts = { 0, 1 * T_MS };
    nanosleep(&ts, NULL);
    g_handled++;
}

static void *worker(void *arg)
{
    (void)arg;
    struct timespec ts = { 0, 3 * T_MS };
    __atomic_store_n(&g_ready, 1, __ATOMIC_RELEASE);
    while (nanosleep(&ts, &ts) != 0) { }        /* the thread's first timed wait opens its connection */
    g_in_thread = high_fds(NULL);
    return NULL;
}

int main(void)
{
    T_BEGIN("handler that sleeps during the connection open");
    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = on_usr1;
    sigaction(SIGUSR1, &sa, NULL);
    int rounds = t_slack() > 1 ? 80 : 300, two = 0, left = 0;

    CHECK(high_fds(NULL) == 0, "the main thread has a connection");
    for (int i = 0; i < rounds; i++) {
        pthread_t th;
        __atomic_store_n(&g_ready, 0, __ATOMIC_RELEASE);
        g_in_thread = -1;
        pthread_create(&th, NULL, worker, NULL);
        while (!__atomic_load_n(&g_ready, __ATOMIC_ACQUIRE)) { }
        int64_t until = t_real_ns() + (int64_t)(i % 60) * 2500;      /* 0 .. 147.5 us after the thread said "now" */
        while (t_real_ns() < until) { }
        pthread_kill(th, SIGUSR1);
        pthread_join(th, NULL);
        if (g_in_thread != 1) two++;
        if (high_fds(NULL) != 0) left++;
    }
    CHECK(two == 0, "%d of %d threads did not have exactly one connection after their sleep", two, rounds);
    CHECK(left == 0, "%d of %d rounds left a connection behind after the thread had exited (now %d)", left, rounds, high_fds(NULL));
    CHECK(g_handled >= rounds / 2, "only %d of %d signals were handled", g_handled, rounds);
    CHECK(t_stats()->fallback_waits == 0, "fallback_waits %llu", (unsigned long long)t_stats()->fallback_waits);
    printf("     %d rounds, %d signals handled\n", rounds, g_handled);
    return T_END();
}
