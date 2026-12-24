/* Group fd waits: every wrapped fd wait times out at its virtual deadline (by a
 * jump, rate 1/1000000); timeout 0 and "infinite" make no registration; the
 * select conventions; the syscall() forwards; a poll array above 64 KiB. */
#include "vt_test.h"

#include <poll.h>
#include <pthread.h>
#include <sys/epoll.h>
#include <sys/resource.h>
#include <sys/select.h>

static int g_pipe[2];

static void *write_later(void *arg)
{
    t_real_sleep_ms((long)arg);
    if (write(g_pipe[1], "x", 1) != 1) perror("write");
    return NULL;
}
static void drain(void) { char c; if (read(g_pipe[0], &c, 1) != 1) perror("read"); }

int main(void)
{
    T_BEGIN("fd wait timeouts");
    struct t_span sp;
    struct timespec ts;
    struct pollfd p;
    fd_set rs;
    struct epoll_event ev, out[4];
    if (pipe(g_pipe) != 0) { perror("pipe"); return 2; }
    int rd = g_pipe[0];
    int ep = epoll_create1(EPOLL_CLOEXEC);
    ev.events = EPOLLIN; ev.data.fd = rd;
    epoll_ctl(ep, EPOLL_CTL_ADD, rd, &ev);
    uint64_t w0 = t_stats()->waits;
    /* user-mode emulators may lack the epoll_pwait2 system call; a zero timeout goes to the real one */
    ts = t_ts(0);
    int have_pwait2 = !(epoll_pwait2(ep, out, 4, &ts, NULL) == -1 && errno == ENOSYS);
    if (!have_pwait2) printf("     the kernel has no epoll_pwait2: its zero-timeout form is not checked\n");

    /* ---- timeouts ---- */
    sp = t_start(); p = (struct pollfd){ rd, POLLIN, 0x7fff };
    CHECK(poll(&p, 1, 30000) == 0 && p.revents == 0, "poll timeout");
    T_CHECK_SPAN(sp, 30 * T_S, 1, "poll 30 s");

    sp = t_start(); p = (struct pollfd){ rd, POLLIN, 0 }; ts = t_ts(30 * T_S);
    CHECK(ppoll(&p, 1, &ts, NULL) == 0, "ppoll timeout");
    T_CHECK_SPAN(sp, 30 * T_S, 1, "ppoll 30 s");

    sp = t_start();
    CHECK(poll(NULL, 0, 1500) == 0, "poll(NULL, 0)");
    T_CHECK_SPAN(sp, 1500 * T_MS, 1, "poll(NULL, 0, 1500)");

    sp = t_start(); FD_ZERO(&rs); FD_SET(rd, &rs);
    struct timeval tv = { 30, 250000 };
    CHECK(select(rd + 1, &rs, NULL, NULL, &tv) == 0, "select timeout");
    CHECK(!FD_ISSET(rd, &rs), "select left a bit set on timeout");
    CHECK(tv.tv_sec == 0 && tv.tv_usec == 0, "select remaining %ld.%06ld on timeout", (long)tv.tv_sec, (long)tv.tv_usec);
    T_CHECK_SPAN(sp, 30250 * T_MS, 1, "select 30.25 s");

    sp = t_start(); FD_ZERO(&rs); FD_SET(rd, &rs); ts = t_ts(30 * T_S);
    CHECK(pselect(rd + 1, &rs, NULL, NULL, &ts, NULL) == 0 && !FD_ISSET(rd, &rs), "pselect timeout");
    CHECK(ts.tv_sec == 30, "pselect changed its timeout");
    T_CHECK_SPAN(sp, 30 * T_S, 1, "pselect 30 s");

    sp = t_start();
    CHECK(epoll_wait(ep, out, 4, 30000) == 0, "epoll_wait timeout");
    T_CHECK_SPAN(sp, 30 * T_S, 1, "epoll_wait 30 s");

    sp = t_start();
    CHECK(epoll_pwait(ep, out, 4, 30000, NULL) == 0, "epoll_pwait timeout");
    T_CHECK_SPAN(sp, 30 * T_S, 1, "epoll_pwait 30 s");

    sp = t_start(); ts = t_ts(30 * T_S);
    CHECK(epoll_pwait2(ep, out, 4, &ts, NULL) == 0, "epoll_pwait2 timeout");
    T_CHECK_SPAN(sp, 30 * T_S, 1, "epoll_pwait2 30 s");
    CHECK(t_stats()->waits == w0 + 8, "8 timed waits made %llu registrations", (unsigned long long)(t_stats()->waits - w0));

    /* ---- the syscall() forwards ---- */
    sp = t_start(); p = (struct pollfd){ rd, POLLIN, 0 }; ts = t_ts(10 * T_S);
    CHECK(syscall(SYS_ppoll, &p, 1, &ts, NULL, 0) == 0, "syscall(SYS_ppoll)");
    T_CHECK_SPAN(sp, 10 * T_S, 1, "syscall(SYS_ppoll)");
    sp = t_start(); FD_ZERO(&rs); FD_SET(rd, &rs); ts = t_ts(10 * T_S);
    CHECK(syscall(SYS_pselect6, rd + 1, &rs, NULL, NULL, &ts, NULL) == 0, "syscall(SYS_pselect6)");
    T_CHECK_SPAN(sp, 10 * T_S, 1, "syscall(SYS_pselect6)");
    sp = t_start();
    CHECK(syscall(SYS_epoll_pwait, ep, out, 4, 10000, NULL, 0) == 0, "syscall(SYS_epoll_pwait)");
    T_CHECK_SPAN(sp, 10 * T_S, 1, "syscall(SYS_epoll_pwait)");
#ifdef SYS_epoll_pwait2
    sp = t_start(); ts = t_ts(10 * T_S);
    CHECK(syscall(SYS_epoll_pwait2, ep, out, 4, &ts, NULL, 0) == 0, "syscall(SYS_epoll_pwait2)");
    T_CHECK_SPAN(sp, 10 * T_S, 1, "syscall(SYS_epoll_pwait2)");
#endif
#ifdef SYS_poll
    sp = t_start(); p = (struct pollfd){ rd, POLLIN, 0 };
    CHECK(syscall(SYS_poll, &p, 1, 10000) == 0, "syscall(SYS_poll)");
    T_CHECK_SPAN(sp, 10 * T_S, 1, "syscall(SYS_poll)");
#endif
#ifdef SYS_select
    sp = t_start(); FD_ZERO(&rs); FD_SET(rd, &rs); tv = (struct timeval){ 10, 0 };
    CHECK(syscall(SYS_select, rd + 1, &rs, NULL, NULL, &tv) == 0, "syscall(SYS_select)");
    T_CHECK_SPAN(sp, 10 * T_S, 1, "syscall(SYS_select)");
#endif
#ifdef SYS_epoll_wait
    sp = t_start();
    CHECK(syscall(SYS_epoll_wait, ep, out, 4, 10000) == 0, "syscall(SYS_epoll_wait)");
    T_CHECK_SPAN(sp, 10 * T_S, 1, "syscall(SYS_epoll_wait)");
#endif

    /* ---- timeout 0: the real call, no registration ---- */
    w0 = t_stats()->waits;
    int64_t v0 = t_virt_ns(CLOCK_MONOTONIC);
    p = (struct pollfd){ rd, POLLIN, 0 }; ts = t_ts(0); tv = (struct timeval){ 0, 0 };
    CHECK(poll(&p, 1, 0) == 0, "poll 0");
    CHECK(ppoll(&p, 1, &ts, NULL) == 0, "ppoll 0");
    FD_ZERO(&rs); FD_SET(rd, &rs);
    CHECK(select(rd + 1, &rs, NULL, NULL, &tv) == 0, "select 0");
    FD_ZERO(&rs); FD_SET(rd, &rs);
    CHECK(pselect(rd + 1, &rs, NULL, NULL, &ts, NULL) == 0, "pselect 0");
    CHECK(epoll_wait(ep, out, 4, 0) == 0 && epoll_pwait(ep, out, 4, 0, NULL) == 0, "epoll 0");
    if (have_pwait2) CHECK(epoll_pwait2(ep, out, 4, &ts, NULL) == 0, "epoll_pwait2 0");
    /* invalid arguments reach the real call */
    errno = 0; ts.tv_sec = 0; ts.tv_nsec = -1;
    CHECK(ppoll(&p, 1, &ts, NULL) == -1 && errno == EINVAL, "ppoll invalid timeout: errno %d", errno);
    errno = 0;
    CHECK(epoll_wait(ep, out, 0, 1000) == -1 && errno == EINVAL, "epoll_wait maxevents 0: errno %d", errno);
    errno = 0; tv = (struct timeval){ -1, 0 };
    CHECK(select(0, NULL, NULL, NULL, &tv) == -1 && errno == EINVAL, "select negative timeout: errno %d", errno);
    /* a closed fd in a select set */
    int dead = dup(rd);
    close(dead);
    errno = 0; FD_ZERO(&rs); FD_SET(dead, &rs); tv = (struct timeval){ 5, 0 };
    CHECK(select(dead + 1, &rs, NULL, NULL, &tv) == -1 && errno == EBADF, "select EBADF: errno %d", errno);
    CHECK(t_virt_ns(CLOCK_MONOTONIC) - v0 < T_S, "a non-blocking form advanced virtual time");

    /* ---- infinite: the real call, no registration; ends when the fd is ready ---- */
    pthread_t th;
    pthread_create(&th, NULL, write_later, (void *)30L);
    p = (struct pollfd){ rd, POLLIN, 0 };
    CHECK(poll(&p, 1, -1) == 1 && (p.revents & POLLIN), "poll infinite");
    pthread_join(th, NULL);
    /* ready on entry with a timeout: returns at once, no registration either */
    CHECK(poll(&p, 1, 60000) == 1, "poll with a ready fd");
    FD_ZERO(&rs); FD_SET(rd, &rs); tv = (struct timeval){ 60, 0 };
    CHECK(select(rd + 1, &rs, NULL, NULL, &tv) == 1 && FD_ISSET(rd, &rs), "select with a ready fd");
    CHECK(tv.tv_sec >= 59, "select remaining time %ld s with a ready fd", (long)tv.tv_sec);
    CHECK(epoll_wait(ep, out, 4, 60000) == 1 && out[0].data.fd == rd, "epoll_wait with a ready fd");
    drain();
    pthread_create(&th, NULL, write_later, (void *)30L);
    CHECK(epoll_wait(ep, out, 4, -1) == 1, "epoll_wait infinite");
    pthread_join(th, NULL);
    drain();
    CHECK(t_stats()->waits == w0, "calls that must not register made %llu registrations",
          (unsigned long long)(t_stats()->waits - w0));

    /* ---- select: count of bits over two sets ---- */
    int wr = g_pipe[1];
    if (write(wr, "y", 1) != 1) perror("write");
    fd_set ws;
    FD_ZERO(&rs); FD_SET(rd, &rs); FD_ZERO(&ws); FD_SET(wr, &ws);
    tv = (struct timeval){ 60, 0 };
    int maxfd = (rd > wr ? rd : wr) + 1;
    CHECK(select(maxfd, &rs, &ws, NULL, &tv) == 2 && FD_ISSET(rd, &rs) && FD_ISSET(wr, &ws), "select counts bits");
    drain();

    /* ---- a poll array above 64 KiB (per-thread mapping instead of the stack) ---- */
    struct rlimit rl;
    enum { BIG = 9000 };
    if (getrlimit(RLIMIT_NOFILE, &rl) == 0 && rl.rlim_cur > BIG + 1) {
        struct pollfd *big = calloc(BIG, sizeof *big);
        for (int i = 0; i < BIG; i++) big[i].fd = -1;
        big[BIG - 1] = (struct pollfd){ rd, POLLIN, 0 };
        sp = t_start();
        CHECK(poll(big, BIG, 3000) == 0, "poll with %d entries: errno %d", BIG, errno);
        T_CHECK_SPAN(sp, 3 * T_S, 1, "poll with 9000 entries");
        free(big);
    } else {
        printf("     skipped the 9000-entry poll: RLIMIT_NOFILE is %ld\n", (long)rl.rlim_cur);
    }

    CHECK(t_stats()->fallback_waits == 0, "fallback_waits %llu", (unsigned long long)t_stats()->fallback_waits);
    return T_END();
}
