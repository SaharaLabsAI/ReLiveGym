/* Group lifecycle: a WAKE whose id is not the wait in progress is discarded.
 *
 *   a_protocol            a sleep right after an fd-ready poll never ends
 *                           early, whatever crossed on the socket (40 rounds
 *                           with the fd racing the jump; when the jump to the
 *                           cancelled poll's deadline wins, the sleep sees
 *                           more virtual time, never less).
 *   a_protocol inject     against `miniclock --stale-wake`, which answers
 *                           every WAIT with a foreign WAKE at once: the wait
 *                           continues, and stale_wakes counts each one.
 *   a_protocol drop       against `miniclock --drop-first-wait`, which
 *                           closes the connection of the first WAIT: the
 *                           shim reconnects once and sends the same WAIT. */
#include "lifecycle.h"

#include <poll.h>
#include <pthread.h>

static int g_pipe[2];

static void *write_later(void *arg)
{
    vt_real_sleep_ns((int64_t)(long)arg * 1000);
    if (write(g_pipe[1], "x", 1) != 1) perror("write");
    return NULL;
}

int main(int argc, char **argv)
{
    int inject = argc > 1 && strcmp(argv[1], "inject") == 0;
    int drop = argc > 1 && strcmp(argv[1], "drop") == 0;
    T_BEGIN(inject ? "stale WAKE (injected)" : drop ? "connection dropped mid-wait" : "sleep after an fd-ready poll");
    struct timespec five = { 5, 0 };

    if (drop) {
        struct t_span sp = t_start();
        CHECK(nanosleep(&five, NULL) == 0, "nanosleep");
        T_CHECK_SPAN(sp, 5 * T_S, 1, "sleep across a dropped connection");
        CHECK(t_stats()->reconnects == 1 && t_stats()->fallback_waits == 0 && t_stats()->waits == 1,
              "reconnects %llu, fallback_waits %llu, waits %llu", (unsigned long long)t_stats()->reconnects,
              (unsigned long long)t_stats()->fallback_waits, (unsigned long long)t_stats()->waits);
        CHECK(high_fds(NULL) == 1, "%d connections after the reconnect", high_fds(NULL));
        return T_END();
    }

    if (inject) {
        uint64_t s0 = t_stats()->stale_wakes;
        for (int i = 0; i < 3; i++) {
            struct t_span sp = t_start();
            CHECK(nanosleep(&five, NULL) == 0, "nanosleep");
            T_CHECK_SPAN(sp, 5 * T_S, 1, "sleep with a foreign WAKE in the socket");
        }
        CHECK(t_stats()->stale_wakes == s0 + 3, "stale_wakes %llu, wanted 3", (unsigned long long)(t_stats()->stale_wakes - s0));
        return T_END();
    }

    if (pipe(g_pipe) != 0) { perror("pipe"); return 2; }
    int ready = 0, timed_out = 0;
    for (int i = 0; i < 40; i++) {
        pthread_t th;
        /* the clock jumps about 10 ms after the registration: write around that instant */
        pthread_create(&th, NULL, write_later, (void *)(long)(8000 + i * 150));
        struct pollfd p = { g_pipe[0], POLLIN, 0 };
        int r = poll(&p, 1, 60000);
        if (r == 1) ready++; else timed_out++;
        int64_t v0 = t_virt_ns(CLOCK_MONOTONIC);
        CHECK(nanosleep(&five, NULL) == 0, "nanosleep");
        int64_t el = t_virt_ns(CLOCK_MONOTONIC) - v0;
        CHECK(el >= 5 * T_S, "round %d: the sleep lasted %lld ms of virtual time", i, (long long)(el / T_MS));
        pthread_join(th, NULL);
        char c;
        if (read(g_pipe[0], &c, 1) != 1) perror("read");
    }
    printf("     40 rounds: %d fd-ready, %d timed out, %llu stale WAKEs discarded\n", ready, timed_out,
           (unsigned long long)t_stats()->stale_wakes);
    CHECK(t_stats()->fallback_waits == 0, "fallback_waits");
    return T_END();
}
