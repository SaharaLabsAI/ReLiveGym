/* Group flow, rate 1/1000000: a thread in nanosleep(4 h) has a real deadline
 * beyond the one-day cap (4 h x 10^6). It must block, not spin: less than
 * 50 ms of CPU time over 1 s of wall time. A second thread keeps the clock
 * busy with a registration every few milliseconds (deadline 200 ms away:
 * not near, and if the clock does settle and jump to it, the 4 h sleeper is
 * no closer to waking), so the sleeper sits on its saturated deadline for
 * the whole second. */
#include "vt_test.h"

#include <poll.h>
#include <pthread.h>

static int g_pipe[2], g_stop;

static void *long_sleeper(void *arg)
{
    (void)arg;
    struct timespec ts = { 4 * 3600, 0 };
    nanosleep(&ts, NULL);
    return NULL;
}

/* registers a 200 ms wait, is released by the fd after 3 ms: protocol events without flow */
static void *churn(void *arg)
{
    (void)arg;
    char c;
    while (!__atomic_load_n(&g_stop, __ATOMIC_RELAXED)) {
        struct pollfd p = { g_pipe[0], POLLIN, 0 };
        if (poll(&p, 1, 200) == 1 && read(g_pipe[0], &c, 1) != 1) perror("read");
    }
    return NULL;
}
static void *feeder(void *arg)
{
    (void)arg;
    while (!__atomic_load_n(&g_stop, __ATOMIC_RELAXED)) {
        t_real_sleep_ms(3);
        if (write(g_pipe[1], "x", 1) != 1) perror("write");
    }
    return NULL;
}

int main(void)
{
    T_BEGIN("no spin on a saturated deadline");
    if (pipe(g_pipe) != 0) { perror("pipe"); return 2; }
    pthread_t sl, ch, fe;
    pthread_create(&ch, NULL, churn, NULL);
    pthread_create(&fe, NULL, feeder, NULL);
    t_real_sleep_ms(50);
    int64_t v0 = t_virt_ns(CLOCK_MONOTONIC);
    pthread_create(&sl, NULL, long_sleeper, NULL);
    clockid_t cpu;
    pthread_getcpuclockid(sl, &cpu);
    t_real_sleep_ms(1000);
    struct timespec ts;
    clock_gettime(cpu, &ts);                    /* CPU-time clocks are real */
    int64_t used = (int64_t)ts.tv_sec * T_S + ts.tv_nsec;
    int64_t v_el = t_virt_ns(CLOCK_MONOTONIC) - v0;
    CHECK(used < 50 * T_MS, "the sleeper used %lld ms of CPU in 1 s", (long long)(used / T_MS));
    CHECK(v_el < 3600 * T_S, "virtual time moved %lld s: the sleeper was not far from its deadline", (long long)(v_el / T_S));
    CHECK(pthread_tryjoin_np(sl, NULL) == EBUSY, "the 4 h sleeper returned");
    printf("     sleeper CPU %lld us, virtual time moved %lld us\n", (long long)(used / 1000), (long long)(v_el / 1000));
    __atomic_store_n(&g_stop, 1, __ATOMIC_RELAXED);
    return T_END();                             /* exit ends the sleeper */
}
