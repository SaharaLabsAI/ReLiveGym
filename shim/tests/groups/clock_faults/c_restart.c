/* Group clock_faults: the clock is killed and restarted under a live process
 * (run.sh does the kill and the restart; real mode). A thread stats a file in
 * a tight loop the whole time: every stat maps its times through the segment
 * table, so a table truncated under it would raise SIGBUS. A sleep that spans
 * the restart keeps its real duration. Afterwards this process, which mapped
 * the page before the restart, reads the time the restarted clock publishes,
 * and its next wait registers with the new clock.
 *
 *   c_restart READY_FILE GO_FILE */
#include "vt_test.h"

#include <pthread.h>

static int g_stop;
static long g_stats;
static int64_t g_sleep_el;

static void *statter(void *arg)
{
    (void)arg;
    struct stat st;
    while (!__atomic_load_n(&g_stop, __ATOMIC_RELAXED)) {
        if (stat("/etc/hostname", &st) == 0) g_stats++;
    }
    return NULL;
}

static void *sleeper(void *arg)
{
    (void)arg;
    struct timespec ts = { 1, 500000000 };
    int64_t a = t_real_ns();
    nanosleep(&ts, NULL);
    g_sleep_el = t_real_ns() - a;
    return NULL;
}

int main(int argc, char **argv)
{
    T_BEGIN("clock restart under a live process");
    if (argc < 3) { fprintf(stderr, "usage: c_restart READY GO\n"); return 2; }
    const struct vt_page *pg = t_page();
    uint32_t epoch0 = pg->epoch;
    pthread_t st, sl;
    pthread_create(&st, NULL, statter, NULL);
    uint64_t w0 = t_stats()->waits;
    pthread_create(&sl, NULL, sleeper, NULL);
    t_wait_registered(w0, 1);
    FILE *f = fopen(argv[1], "w");
    if (f) fclose(f);
    struct stat gs;
    int i;
    for (i = 0; i < 30000 && stat(argv[2], &gs) != 0; i++) t_real_sleep_ms(1);
    CHECK(i < 30000, "no restart within 30 s");
    pthread_join(sl, NULL);
    __atomic_store_n(&g_stop, 1, __ATOMIC_RELAXED);
    pthread_join(st, NULL);

    CHECK(g_sleep_el >= 1500 * T_MS && g_sleep_el <= (1500 + 500 * t_slack()) * T_MS,
          "the sleep across the restart took %lld ms", (long long)(g_sleep_el / T_MS));
    CHECK(t_stats()->reconnects + t_stats()->fallback_waits >= 1, "the sleep never saw the clock go");
    CHECK(pg->epoch != epoch0, "the page this process mapped was not rewritten by the new clock");
    int64_t v = t_virt_ns(CLOCK_REALTIME), r = vt_real_clock_ns(CLOCK_REALTIME);
    CHECK(v - r < 50 * T_MS && r - v < 50 * T_MS, "realtime %lld ms off the wall clock", (long long)((v - r) / T_MS));
    uint64_t w1 = t_stats()->waits, f1 = t_stats()->fallback_waits;
    struct timespec ts = { 0, 50000000 };
    nanosleep(&ts, NULL);
    CHECK(t_stats()->waits == w1 + 1 && t_stats()->fallback_waits == f1, "the next wait did not register with the new clock");
    printf("     %ld stats across the restart, reconnects %llu, fallback waits %llu\n", g_stats,
           (unsigned long long)t_stats()->reconnects, (unsigned long long)t_stats()->fallback_waits);
    return T_END();
}
