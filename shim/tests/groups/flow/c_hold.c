/* Group flow: a 200 ms sleep under a hold does not return within 1 s of
 * real time and returns after the release. Neither does a 20 ms sleep: a
 * short wait has a real timeout of its own (its deadline at rate 1/1), but
 * that only makes it look at the page again, which has not moved. */
#include "vt_test.h"

#include <pthread.h>

static int g_done, g_short_done;
static int64_t g_virt, g_short_virt;

static void *sleeper(void *arg)
{
    (void)arg;
    int64_t v0 = t_virt_ns(CLOCK_MONOTONIC);
    struct timespec ts = { 0, 200000000 };
    nanosleep(&ts, NULL);
    g_virt = t_virt_ns(CLOCK_MONOTONIC) - v0;
    __atomic_store_n(&g_done, 1, __ATOMIC_RELEASE);
    return NULL;
}

static void *short_sleeper(void *arg)
{
    (void)arg;
    int64_t v0 = t_virt_ns(CLOCK_MONOTONIC);
    struct timespec ts = { 0, 20000000 };
    nanosleep(&ts, NULL);
    g_short_virt = t_virt_ns(CLOCK_MONOTONIC) - v0;
    __atomic_store_n(&g_short_done, 1, __ATOMIC_RELEASE);
    return NULL;
}

int main(void)
{
    T_BEGIN("sleep under a hold");
    CHECK(t_clockctl("hold", "flow") == 0, "clockctl hold");
    CHECK(t_page()->k_num == 0, "the page rate is %u/%u under a hold", t_page()->k_num, t_page()->k_den);
    pthread_t th, th2;
    pthread_create(&th, NULL, sleeper, NULL);
    pthread_create(&th2, NULL, short_sleeper, NULL);
    t_real_sleep_ms(1000);
    CHECK(!__atomic_load_n(&g_done, __ATOMIC_ACQUIRE), "the sleep returned under the hold");
    CHECK(!__atomic_load_n(&g_short_done, __ATOMIC_ACQUIRE), "the 20 ms sleep returned under the hold");
    int64_t r0 = t_real_ns();
    CHECK(t_clockctl("release", "flow") == 0, "clockctl release");
    pthread_join(th, NULL);
    pthread_join(th2, NULL);
    CHECK(t_real_ns() - r0 < 2 * T_S * t_slack(), "the sleep did not return after the release");
    CHECK(g_virt >= 200 * T_MS && g_virt <= 250 * T_MS, "virtual elapsed %lld ms", (long long)(g_virt / T_MS));
    CHECK(g_short_virt >= 20 * T_MS && g_short_virt <= 250 * T_MS, "the 20 ms sleep saw %lld ms of virtual time",
          (long long)(g_short_virt / T_MS));
    return T_END();
}
