/* Group clock reads: 8 threads x 10^6 reads never decrease, also while
 * clockctl toggles a hold every millisecond (1/1 <-> 0/1 page rewrites). */
#include "vt_test.h"

#include <pthread.h>

#define THREADS 8
#define READS 1000000

static int64_t g_max;                   /* highest value any thread has returned */
static int g_stop, g_bad;

static void *reader(void *arg)
{
    clockid_t clk = (clockid_t)(long)arg;
    int64_t last = 0;
    for (long i = 0; i < READS || !__atomic_load_n(&g_stop, __ATOMIC_RELAXED); i++) {
        /* a value returned before this read started must not exceed what the read returns */
        int64_t seen = clk == CLOCK_MONOTONIC ? __atomic_load_n(&g_max, __ATOMIC_ACQUIRE) : 0;
        int64_t v = t_virt_ns(clk);
        if (v < last || v < seen) { __atomic_fetch_add(&g_bad, 1, __ATOMIC_RELAXED); last = v; continue; }
        last = v;
        if (clk == CLOCK_MONOTONIC) {
            int64_t m = __atomic_load_n(&g_max, __ATOMIC_RELAXED);
            while (m < v && !__atomic_compare_exchange_n(&g_max, &m, v, 1, __ATOMIC_RELEASE, __ATOMIC_RELAXED)) { }
        }
    }
    return NULL;
}

static void run(const char *what)
{
    pthread_t th[THREADS];
    g_bad = 0;
    for (long i = 0; i < THREADS; i++)
        pthread_create(&th[i], NULL, reader, (void *)(long)(i % 2 ? CLOCK_REALTIME : CLOCK_MONOTONIC));
    for (int i = 0; i < THREADS; i++) pthread_join(th[i], NULL);
    CHECK(g_bad == 0, "%s: %d reads went backwards", what, g_bad);
}

int main(void)
{
    T_BEGIN("monotonic reads");
    __atomic_store_n(&g_stop, 1, __ATOMIC_RELAXED);
    run("flowing clock");

    /* the same while the hold is toggled every millisecond */
    __atomic_store_n(&g_stop, 0, __ATOMIC_RELAXED);
    uint32_t epoch0 = t_page()->epoch;
    pid_t pid = fork();
    if (pid == 0) {
        unsetenv("LD_PRELOAD");
        const char *dir = getenv("VT_TESTS");
        char path[512];
        snprintf(path, sizeof path, "%s/clockctl", dir ? dir : "/src/shim/tests");
        execl(path, path, "toggle", "stress", "--period-ms", "1", "--seconds", "2", (char *)NULL);
        _exit(127);
    }
    pthread_t th[THREADS];
    g_bad = 0;
    for (long i = 0; i < THREADS; i++)
        pthread_create(&th[i], NULL, reader, (void *)(long)(i % 2 ? CLOCK_REALTIME : CLOCK_MONOTONIC));
    int st = 0;
    while (waitpid(pid, &st, 0) < 0) { }
    __atomic_store_n(&g_stop, 1, __ATOMIC_RELAXED);
    for (int i = 0; i < THREADS; i++) pthread_join(th[i], NULL);
    CHECK(WIFEXITED(st) && WEXITSTATUS(st) == 0, "clockctl toggle failed (status %d)", st);
    CHECK(g_bad == 0, "toggled hold: %d reads went backwards", g_bad);
    uint32_t rewrites = t_page()->epoch - epoch0;
    CHECK(rewrites >= 10, "the hold was toggled only %u times", rewrites);
    printf("     %u page rewrites during the toggled run\n", rewrites);
    return T_END();
}
