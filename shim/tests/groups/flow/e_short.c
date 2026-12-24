/* Group flow, rate 1/1000000: the real timeout of a short wait.
 *
 * A wait of 1 ms registered at the creep (or under a rate of 0) has a real
 * deadline computed at that rate: a day away, or none. The clock answers it
 * with near-deadline flow, rate 1/1, which is on the page within a fraction
 * of a millisecond, but nothing tells the waiter, so the wait ended only by
 * the clock's WAKE and was as late as the clock was busy (2 ms for a 1 ms
 * timer in a sim stack, 1.05 ms in real mode). A short wait therefore also
 * bounds its real wait by the instant its deadline falls on at rate 1/1 and
 * reads the page again then.
 *
 *   e_short            against the group's clock: never early; real times are printed
 *   e_short LATE_MS    against `miniclock --late-flow-wake-ms LATE_MS`, whose WAKE for a wait
 *                      that ends by flow comes LATE_MS after the page reached the deadline:
 *                      every short wait must end long before that WAKE
 *
 * Durations stay below 10 ms: after 10 ms without a protocol event the test
 * clock jumps to the deadline and wakes the waiter itself. */
#include "vt_test.h"

#include <poll.h>
#include <semaphore.h>
#include <sys/epoll.h>
#include <sys/select.h>

static long g_late_ms;

/* the page is back at the creep (near-deadline flow of the previous wait has ended) */
static void wait_for_creep(void)
{
    for (int i = 0; i < 3000 * t_slack(); i++) {
        if (t_page()->k_num * 1000ULL < t_page()->k_den) return;
        t_real_sleep_ms(1);
    }
    CHECK(0, "the page rate stays at %u/%u", t_page()->k_num, t_page()->k_den);
}

static int64_t g_r0, g_v0;
static void begin(void)
{
    wait_for_creep();
    g_r0 = t_real_ns();
    g_v0 = t_virt_ns(CLOCK_MONOTONIC);
}
/* returns the real time the wait took */
static int64_t end(const char *what, int64_t d)
{
    int64_t r_el = t_real_ns() - g_r0, v_el = t_virt_ns(CLOCK_MONOTONIC) - g_v0;
    CHECK(v_el >= d, "%s: returned after %lld us of virtual time, wanted %lld", what, (long long)(v_el / 1000), (long long)(d / 1000));
    CHECK(r_el >= d, "%s: returned after %lld us of real time: virtual time cannot run faster than 1/1 here", what,
          (long long)(r_el / 1000));
    if (g_late_ms)
        CHECK(r_el < d + g_late_ms * T_MS / 2, "%s (%lld ms): took %lld ms of real time: it ended by the clock's late WAKE, not by its own timeout",
              what, (long long)(d / T_MS), (long long)(r_el / T_MS));
    return r_el;
}

static int cmp(const void *a, const void *b)
{
    int64_t x = *(const int64_t *)a, y = *(const int64_t *)b;
    return x < y ? -1 : x > y;
}

int main(int argc, char **argv)
{
    g_late_ms = argc > 1 ? atol(argv[1]) : 0;
    T_BEGIN(g_late_ms ? "short waits end by their own timeout (the clock's WAKE comes late)" : "short waits");
    CHECK(t_page()->short_wait_ns >= 10 * T_MS, "short_wait_ns is %lld", (long long)t_page()->short_wait_ns);
    struct timespec ts = { 0, 2 * T_MS };
    nanosleep(&ts, NULL);                       /* the connection exists from here on */
    uint64_t w0 = t_stats()->waits;
    int ep = epoll_create1(EPOLL_CLOEXEC), waits = 0;
    struct epoll_event ev;
    sem_t sem;
    sem_init(&sem, 0, 0);

    static const int64_t D[] = { 1 * T_MS, 2 * T_MS, 5 * T_MS };
    for (unsigned i = 0; i < sizeof D / sizeof D[0]; i++) {
        int64_t d = D[i];
        struct timeval tv = { 0, d / 1000 };
        ts = t_ts(d);
        begin(); CHECK(nanosleep(&ts, NULL) == 0, "nanosleep"); end("nanosleep", d);
        begin(); CHECK(usleep((useconds_t)(d / 1000)) == 0, "usleep"); end("usleep", d);
        begin(); CHECK(clock_nanosleep(CLOCK_MONOTONIC, 0, &ts, NULL) == 0, "clock_nanosleep"); end("clock_nanosleep", d);
        begin(); CHECK(poll(NULL, 0, (int)(d / T_MS)) == 0, "poll"); end("poll", d);
        begin(); CHECK(select(0, NULL, NULL, NULL, &tv) == 0, "select"); end("select", d);
        begin(); CHECK(epoll_wait(ep, &ev, 1, (int)(d / T_MS)) == 0, "epoll_wait"); end("epoll_wait", d);
        waits += 6;
        /* a sliced wait looks at the page after every slice; its first slice is no longer than the wait */
        begin();
        struct timespec abs = t_ts(t_virt_ns(CLOCK_REALTIME) + d);
        CHECK(sem_timedwait(&sem, &abs) == -1 && errno == ETIMEDOUT, "sem_timedwait: errno %d", errno);
        end("sem_timedwait", d);
        waits += 1;
    }
    CHECK(t_stats()->waits == w0 + (uint64_t)waits, "%d short waits made %llu registrations", waits,
          (unsigned long long)(t_stats()->waits - w0));
    CHECK(t_stats()->fallback_waits == 0, "fallback_waits");

    /* for the record: 1 ms sleeps, each started at the creep */
    enum { N = 21 };
    int64_t el[N];
    ts = t_ts(1 * T_MS);
    for (int i = 0; i < N; i++) {
        begin();
        nanosleep(&ts, NULL);
        el[i] = end("nanosleep(1 ms)", 1 * T_MS);
    }
    qsort(el, N, sizeof el[0], cmp);
    printf("     nanosleep(1 ms) started at the creep: real min %lld, median %lld, max %lld us\n",
           (long long)(el[0] / 1000), (long long)(el[N / 2] / 1000), (long long)(el[N - 1] / 1000));
    return T_END();
}
