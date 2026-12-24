/* Group flow, rate 1/1000000: near-deadline flow. Thread A loops
 * nanosleep(2 ms) 500 times; its protocol events keep `registered-only`
 * quiescence from ever settling, so nothing can jump. Thread B's
 * nanosleep(50 ms) must still end, by flow: 45-500 ms of real time, virtual
 * time advanced by at least 50 ms, and A finishes within 5 s (no livelock). */
#include "vt_test.h"

#include <pthread.h>

static int64_t g_a_real, g_b_real, g_b_virt;

static void *thread_a(void *arg)
{
    (void)arg;
    int64_t r0 = t_real_ns();
    struct timespec ts = { 0, 2000000 };
    for (int i = 0; i < 500; i++) nanosleep(&ts, NULL);
    g_a_real = t_real_ns() - r0;
    return NULL;
}

static void *thread_b(void *arg)
{
    (void)arg;
    int64_t r0 = t_real_ns(), v0 = t_virt_ns(CLOCK_MONOTONIC);
    struct timespec ts = { 0, 50000000 };
    nanosleep(&ts, NULL);
    g_b_real = t_real_ns() - r0;
    g_b_virt = t_virt_ns(CLOCK_MONOTONIC) - v0;
    return NULL;
}

int main(void)
{
    T_BEGIN("near-deadline flow");
    pthread_t a, b;
    pthread_create(&a, NULL, thread_a, NULL);
    t_real_sleep_ms(20);
    pthread_create(&b, NULL, thread_b, NULL);
    pthread_join(b, NULL);
    pthread_join(a, NULL);
    CHECK(g_b_real >= 45 * T_MS && g_b_real <= 500 * T_MS * t_slack(), "B took %lld ms of real time", (long long)(g_b_real / T_MS));
    CHECK(g_b_virt >= 50 * T_MS, "B saw %lld us of virtual time", (long long)(g_b_virt / 1000));
    CHECK(g_a_real <= 5 * T_S * t_slack(), "A took %lld ms", (long long)(g_a_real / T_MS));
    printf("     B: %lld ms real, %lld ms virtual; A: %lld ms real for 500 x 2 ms\n",
           (long long)(g_b_real / T_MS), (long long)(g_b_virt / T_MS), (long long)(g_a_real / T_MS));
    return T_END();
}
