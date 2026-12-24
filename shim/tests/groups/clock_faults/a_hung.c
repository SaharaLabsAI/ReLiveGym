/* Group clock_faults: a clock that lives but does not read (SIGSTOP), real
 * mode. The library never blocks on it: a thread looping on 1 ms sleeps fills
 * its connection's send buffer, the send that finds it full gives the
 * connection up after its short bound, and that wait is timed in real time
 * (fallback_waits). A long sleep beside it keeps its real duration. After
 * SIGCONT a wait registers again. */
#include "vt_test.h"

#include <pthread.h>

#define N_FAST 1500

static int g_done, g_thawed;
static int64_t g_fast_max, g_fast_total, g_long_el;
static uint64_t g_after_waits, g_after_fb;

static void *fast(void *arg)
{
    (void)arg;
    struct timespec ts = { 0, 1000000 };
    int64_t t0 = t_real_ns();
    for (int i = 0; i < N_FAST; i++) {
        int64_t a = t_real_ns();
        nanosleep(&ts, NULL);
        int64_t d = t_real_ns() - a;
        if (d > g_fast_max) g_fast_max = d;
    }
    g_fast_total = t_real_ns() - t0;
    __atomic_fetch_add(&g_done, 1, __ATOMIC_SEQ_CST);
    while (!__atomic_load_n(&g_thawed, __ATOMIC_SEQ_CST)) t_real_sleep_ms(1);
    uint64_t w0 = t_stats()->waits, f0 = t_stats()->fallback_waits;
    struct timespec again = { 0, 50000000 };
    nanosleep(&again, NULL);                      /* the clock reads again: registered, no fallback */
    g_after_waits = t_stats()->waits - w0;
    g_after_fb = t_stats()->fallback_waits - f0;
    return NULL;
}

static void *slow(void *arg)
{
    (void)arg;
    struct timespec ts = { 0, 800000000 };
    int64_t a = t_real_ns();
    nanosleep(&ts, NULL);
    g_long_el = t_real_ns() - a;
    __atomic_fetch_add(&g_done, 1, __ATOMIC_SEQ_CST);
    return NULL;
}

int main(void)
{
    T_BEGIN("stopped clock: waits never block on it");
    if (t_clock_freeze() != 0) { fprintf(stderr, "cannot stop the clock process\n"); return 2; }
    pthread_t a, b;
    pthread_create(&a, NULL, fast, NULL);
    pthread_create(&b, NULL, slow, NULL);
    int i;
    for (i = 0; i < 30000 && __atomic_load_n(&g_done, __ATOMIC_SEQ_CST) < 2; i++) t_real_sleep_ms(1);
    int finished = __atomic_load_n(&g_done, __ATOMIC_SEQ_CST) == 2;
    uint64_t fb = t_stats()->fallback_waits;
    t_clock_thaw();
    t_real_sleep_ms(50);                          /* the clock accepts its backlog */
    __atomic_store_n(&g_thawed, 1, __ATOMIC_SEQ_CST);
    pthread_join(a, NULL);
    pthread_join(b, NULL);

    CHECK(finished, "the waits were still blocked after 30 s of a stopped clock");
    CHECK(g_long_el >= 800 * T_MS && g_long_el <= (800 + 300 * t_slack()) * T_MS,
          "the 800 ms sleep took %lld ms", (long long)(g_long_el / T_MS));
    CHECK(g_fast_max < 200 * T_MS * t_slack(), "the longest 1 ms sleep took %lld ms", (long long)(g_fast_max / T_MS));
    CHECK(g_fast_total < (4 * N_FAST + 2000) * T_MS * t_slack(), "%d sleeps of 1 ms took %lld ms", N_FAST,
          (long long)(g_fast_total / T_MS));
    CHECK(fb >= 1, "no wait fell back while the clock was stopped");
    CHECK(g_after_waits == 1 && g_after_fb == 0, "after SIGCONT: %llu registered, %llu fallbacks",
          (unsigned long long)g_after_waits, (unsigned long long)g_after_fb);
    printf("     %d sleeps of 1 ms in %lld ms (longest %.1f ms), %llu fallback waits\n", N_FAST,
           (long long)(g_fast_total / T_MS), g_fast_max / 1e6, (unsigned long long)fb);
    return T_END();
}
