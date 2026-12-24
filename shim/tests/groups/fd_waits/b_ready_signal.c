/* Group fd waits: an fd that becomes ready ends the wait early; a signal
 * ends it with EINTR (never restarted); ppoll, pselect and epoll_pwait keep
 * their atomic unmask-and-wait. The clock is held: only the fd or the signal
 * can end a wait, and virtual time must not move. */
#include "vt_test.h"

#include <poll.h>
#include <pthread.h>
#include <sys/epoll.h>
#include <sys/select.h>

static int g_pipe[2];
static pthread_t g_main;
static volatile int g_hits;
static uint64_t g_base;
static int g_done;

static void on_usr1(int sig) { (void)sig; g_hits++; }
/* both helpers act once the main thread's wait is registered */
static void *write_later(void *arg)
{
    (void)arg;
    t_wait_registered(g_base, 1);
    if (write(g_pipe[1], "x", 1) != 1) perror("write");
    return NULL;
}
static void *kick_later(void *arg)
{
    (void)arg;
    t_wait_registered(g_base, 1);
    while (!__atomic_load_n(&g_done, __ATOMIC_ACQUIRE)) {      /* repeated: see sleeps/b_eintr.c */
        pthread_kill(g_main, SIGUSR1);
        t_real_sleep_ms(30);
    }
    return NULL;
}
static pthread_t later(void *(*fn)(void *))
{
    pthread_t th;
    g_base = t_stats()->waits;
    __atomic_store_n(&g_done, 0, __ATOMIC_RELEASE);
    pthread_create(&th, NULL, fn, NULL);
    return th;
}
static void done(pthread_t th)
{
    __atomic_store_n(&g_done, 1, __ATOMIC_RELEASE);
    pthread_join(th, NULL);
}
static void drain(void) { char c; if (read(g_pipe[0], &c, 1) != 1) perror("read"); }

int main(void)
{
    T_BEGIN("fd ready / signal");
    g_main = pthread_self();
    if (pipe(g_pipe) != 0) { perror("pipe"); return 2; }
    int rd = g_pipe[0];
    int ep = epoll_create1(EPOLL_CLOEXEC);
    struct epoll_event ev = { .events = EPOLLIN, .data.fd = rd }, out[4];
    epoll_ctl(ep, EPOLL_CTL_ADD, rd, &ev);
    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = on_usr1;
    sa.sa_flags = SA_RESTART;
    sigaction(SIGUSR1, &sa, NULL);

    CHECK(t_clockctl("hold", "fdwaits") == 0, "clockctl hold");
    int64_t v0 = t_virt_ns(CLOCK_MONOTONIC), r0 = t_real_ns();
    uint64_t w0 = t_stats()->waits;
    struct pollfd p;
    struct timespec ts = t_ts(1000 * T_S);
    struct timeval tv;
    fd_set rs;
    pthread_t th;

    /* ---- ready early ---- */
    th = later(write_later); p = (struct pollfd){ rd, POLLIN, 0 };
    CHECK(poll(&p, 1, 1000000) == 1 && (p.revents & POLLIN), "poll ready early");
    done(th); drain();

    th = later(write_later); p = (struct pollfd){ rd, POLLIN, 0 };
    CHECK(ppoll(&p, 1, &ts, NULL) == 1 && (p.revents & POLLIN), "ppoll ready early");
    done(th); drain();

    th = later(write_later); FD_ZERO(&rs); FD_SET(rd, &rs); tv = (struct timeval){ 1000, 0 };
    CHECK(select(rd + 1, &rs, NULL, NULL, &tv) == 1 && FD_ISSET(rd, &rs), "select ready early");
    CHECK(tv.tv_sec == 1000 || (tv.tv_sec == 999 && tv.tv_usec > 990000), "select remaining %ld.%06ld under a hold",
          (long)tv.tv_sec, (long)tv.tv_usec);
    done(th); drain();

    th = later(write_later); FD_ZERO(&rs); FD_SET(rd, &rs);
    CHECK(pselect(rd + 1, &rs, NULL, NULL, &ts, NULL) == 1 && FD_ISSET(rd, &rs), "pselect ready early");
    done(th); drain();

    th = later(write_later);
    CHECK(epoll_wait(ep, out, 4, 1000000) == 1 && out[0].data.fd == rd, "epoll_wait ready early");
    done(th); drain();

    th = later(write_later);
    CHECK(epoll_pwait(ep, out, 4, 1000000, NULL) == 1, "epoll_pwait ready early");
    done(th); drain();

    th = later(write_later);
    CHECK(epoll_pwait2(ep, out, 4, &ts, NULL) == 1, "epoll_pwait2 ready early");
    done(th); drain();
    CHECK(t_stats()->waits == w0 + 7, "7 waits made %llu registrations", (unsigned long long)(t_stats()->waits - w0));

    /* ---- a signal: EINTR ---- */
    th = later(kick_later); p = (struct pollfd){ rd, POLLIN, 0 }; errno = 0;
    CHECK(poll(&p, 1, 1000000) == -1 && errno == EINTR, "poll EINTR: errno %d", errno);
    done(th);

    th = later(kick_later); FD_ZERO(&rs); FD_SET(rd, &rs); tv = (struct timeval){ 1000, 0 }; errno = 0;
    CHECK(select(rd + 1, &rs, NULL, NULL, &tv) == -1 && errno == EINTR, "select EINTR: errno %d", errno);
    done(th);

    th = later(kick_later); errno = 0;
    CHECK(epoll_wait(ep, out, 4, 1000000) == -1 && errno == EINTR, "epoll_wait EINTR: errno %d", errno);
    done(th);
    CHECK(g_hits >= 3, "%d signals handled", g_hits);
    int h = g_hits;                             /* the kickers may have sent more than one each */

    /* ---- atomic unmask-and-wait: the signal is blocked, pending, and only the
     *      mask given to the call lets it in ---- */
    sigset_t block, old, none;
    sigemptyset(&block); sigaddset(&block, SIGUSR1);
    sigemptyset(&none);
    pthread_sigmask(SIG_BLOCK, &block, &old);

    pthread_kill(g_main, SIGUSR1);              /* pending */
    p = (struct pollfd){ rd, POLLIN, 0 }; errno = 0;
    CHECK(ppoll(&p, 1, &ts, &none) == -1 && errno == EINTR && g_hits == h + 1, "ppoll with mask: errno %d hits %d", errno, g_hits);

    pthread_kill(g_main, SIGUSR1);
    FD_ZERO(&rs); FD_SET(rd, &rs); errno = 0;
    CHECK(pselect(rd + 1, &rs, NULL, NULL, &ts, &none) == -1 && errno == EINTR && g_hits == h + 2, "pselect with mask: errno %d", errno);

    pthread_kill(g_main, SIGUSR1); errno = 0;
    CHECK(epoll_pwait(ep, out, 4, 1000000, &none) == -1 && errno == EINTR && g_hits == h + 3, "epoll_pwait with mask: errno %d", errno);

    pthread_kill(g_main, SIGUSR1); errno = 0;
    CHECK(epoll_pwait2(ep, out, 4, &ts, &none) == -1 && errno == EINTR && g_hits == h + 4, "epoll_pwait2 with mask: errno %d", errno);

    /* with the signal still blocked by the call's mask, the wait is not interrupted: the fd ends it */
    pthread_kill(g_main, SIGUSR1);
    th = later(write_later); p = (struct pollfd){ rd, POLLIN, 0 };
    CHECK(ppoll(&p, 1, &ts, &block) == 1 && g_hits == h + 4, "ppoll with a blocking mask: hits %d", g_hits);
    done(th); drain();
    pthread_sigmask(SIG_SETMASK, &old, NULL);   /* the pending signal is delivered here */
    CHECK(g_hits == h + 5, "pending signal after unblocking: hits %d", g_hits);

    int64_t v_el = t_virt_ns(CLOCK_MONOTONIC) - v0, r_el = t_real_ns() - r0;
    CHECK(v_el < 5 * T_MS, "virtual time moved %lld ns under the hold", (long long)v_el);
    CHECK(r_el < 5 * T_S * t_slack(), "real elapsed %lld ms", (long long)(r_el / T_MS));
    CHECK(t_clockctl("release", "fdwaits") == 0, "clockctl release");
    return T_END();
}
