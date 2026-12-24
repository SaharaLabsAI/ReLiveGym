/* Group timers: the alarm + sigsetjmp timeout idiom,
 *
 *     if (sigsetjmp(jb, 1) == 0) { alarm(1); sleep(100); }
 *
 * with a SIGALRM handler that calls siglongjmp. The sleep is left without
 * reaching its end inside the shim. Its registration must go with it: the
 * clock would otherwise jump to +100 s while the program does something
 * else, and once that deadline has passed it would wake a wait nobody is in
 * after every later wait of the thread and stall for an ack timeout each
 * time. Flow run: the same idiom with sleep(3) on a clock in real mode.
 *
 * (The deterministic version of these checks, with the signal sent under a
 * hold, is lifecycle/g_longjmp. Here the signal is the alarm itself, and the
 * test clock, which cannot see a running thread, is free to jump to the
 * sleep's own deadline in the instant between the alarm's delivery and the
 * handler's jump: that outcome is accepted, and nothing here counts WAKEs.) */
#include "timers.h"

#include <pthread.h>
#include <setjmp.h>

static sigjmp_buf g_jb;
static volatile sig_atomic_t g_armed;

static void on_alrm(int sig)
{
    (void)sig;
    if (!g_armed) return;
    g_armed = 0;
    siglongjmp(g_jb, 1);
}

static void *sleep_30s(void *arg)
{
    struct t_span sp = t_start();
    (void)arg;
    CHECK(sleep(30) == 0, "sleep on the second thread");
    T_CHECK_SPAN(sp, 30 * T_S, 1, "a sleeper on another thread after the abandoned deadline passed");
    return NULL;
}

int main(int argc, char **argv)
{
    tm_args(argc, argv);
    T_BEGIN(g_flow ? "alarm + siglongjmp (flow)" : "alarm + siglongjmp (jump)");
    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = on_alrm;
    sigaction(SIGALRM, &sa, NULL);
    int64_t tol = tm_tol();
    unsigned N = g_flow ? 3 : 100;
    volatile int jumped = 0;

    int64_t v0 = t_virt_ns(CLOCK_MONOTONIC), r0 = t_real_ns();
    g_armed = 1;
    if (sigsetjmp(g_jb, 1) == 0) {
        alarm(1);
        unsigned left = sleep(N);
        CHECK(0, "sleep(%u) returned %u: the handler did not jump", N, left);
    } else {
        jumped = 1;
    }
    int64_t at = t_virt_ns(CLOCK_MONOTONIC) - v0;
    CHECK(jumped, "no jump");
    if (!g_flow && at >= N * T_S && at <= N * T_S + tol)
        printf("     the clock jumped to the sleep's own deadline before the handler ran\n");
    else
        TM_CHECK_AT(at, T_S, tol, "the alarm that ends the sleep");
    CHECK(t_real_ns() - r0 < (g_flow ? T_S : 0) + 2 * T_S * t_slack(), "real %lld ms", (long long)((t_real_ns() - r0) / T_MS));
    int type = -1;
    pthread_setcanceltype(PTHREAD_CANCEL_DEFERRED, &type);
    CHECK(type == PTHREAD_CANCEL_DEFERRED, "the thread was left asynchronously cancellable");

    if (g_flow) {
        /* past the abandoned deadline (+3 s) in three sleeps, each of its own length */
        for (int i = 0; i < 3; i++) {
            int64_t s0 = t_virt_ns(CLOCK_MONOTONIC);
            CHECK(sleep(1) == 0, "sleep(1)");
            int64_t el = t_virt_ns(CLOCK_MONOTONIC) - s0;
            CHECK(el >= T_S && el <= T_S + tol, "sleep(1) after the jump took %lld ms", (long long)(el / T_MS));
        }
        CHECK(t_stats()->fallback_waits == 0, "fallback_waits %llu", (unsigned long long)t_stats()->fallback_waits);
        return T_END();
    }

    /* idle (nothing registered): virtual time must not move to the abandoned deadline */
    int64_t v1 = t_virt_ns(CLOCK_MONOTONIC);
    t_real_sleep_ms(300);
    int64_t moved = t_virt_ns(CLOCK_MONOTONIC) - v1;
    CHECK(moved < T_S, "idle after the jump: virtual time moved %lld ms (the abandoned sleep is still registered)",
          (long long)(moved / T_MS));

    /* past the abandoned deadline; then a sleeper on another thread while this one is idle */
    struct t_span sp = t_start();
    CHECK(sleep(200) == 0, "sleep(200)");
    T_CHECK_SPAN(sp, 200 * T_S, 1, "sleep past the abandoned deadline");
    pthread_t th;
    pthread_create(&th, NULL, sleep_30s, NULL);
    pthread_join(th, NULL);
    sp = t_start();
    CHECK(sleep(1) == 0, "sleep(1)");
    T_CHECK_SPAN(sp, T_S, 1, "last sleep");
    CHECK(t_stats()->fallback_waits == 0, "fallback_waits %llu", (unsigned long long)t_stats()->fallback_waits);
    return T_END();
}
