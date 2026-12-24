/* Group fd waits: EPOLLET and EPOLLONESHOT are not disturbed by the shim's
 * poll of the epoll fd, and two threads on one epfd: one event wakes exactly
 * one of them, the other keeps waiting until its deadline. A timed wait the
 * kernel refuses (an fd that is not an epoll instance, a maxevents above its
 * limit) fails with EINVAL at once instead of timing out. */
#include "vt_test.h"

#include <limits.h>
#include <pthread.h>
#include <sys/epoll.h>

static int g_ep;
struct waiter { pthread_t th; int result; int64_t v_el; };

static void *wait_100s(void *arg)
{
    struct waiter *w = arg;
    struct epoll_event out[4];
    int64_t v0 = t_virt_ns(CLOCK_MONOTONIC);
    w->result = epoll_wait(g_ep, out, 4, 100000);
    w->v_el = t_virt_ns(CLOCK_MONOTONIC) - v0;
    return NULL;
}

int main(void)
{
    T_BEGIN("epoll");
    int p[2];
    if (pipe(p) != 0) { perror("pipe"); return 2; }
    struct epoll_event ev, out[4];
    struct t_span sp;
    char c;

    /* edge-triggered: one write is reported once */
    int ep = epoll_create1(EPOLL_CLOEXEC);
    ev.events = EPOLLIN | EPOLLET; ev.data.fd = p[0];
    epoll_ctl(ep, EPOLL_CTL_ADD, p[0], &ev);
    if (write(p[1], "a", 1) != 1) perror("write");
    CHECK(epoll_wait(ep, out, 4, 10000) == 1, "EPOLLET first report");
    sp = t_start();
    CHECK(epoll_wait(ep, out, 4, 10000) == 0, "EPOLLET reported the same edge twice");
    T_CHECK_SPAN(sp, 10 * T_S, 1, "EPOLLET second wait");
    if (read(p[0], &c, 1) != 1) perror("read");
    close(ep);

    /* one-shot: disarmed after the first report, re-armed with EPOLL_CTL_MOD */
    ep = epoll_create1(EPOLL_CLOEXEC);
    ev.events = EPOLLIN | EPOLLONESHOT; ev.data.fd = p[0];
    epoll_ctl(ep, EPOLL_CTL_ADD, p[0], &ev);
    if (write(p[1], "b", 1) != 1) perror("write");
    CHECK(epoll_wait(ep, out, 4, 10000) == 1, "EPOLLONESHOT first report");
    sp = t_start();
    CHECK(epoll_wait(ep, out, 4, 10000) == 0, "EPOLLONESHOT reported twice");
    T_CHECK_SPAN(sp, 10 * T_S, 1, "EPOLLONESHOT second wait");
    epoll_ctl(ep, EPOLL_CTL_MOD, p[0], &ev);
    CHECK(epoll_wait(ep, out, 4, 10000) == 1, "EPOLLONESHOT after re-arming");
    if (read(p[0], &c, 1) != 1) perror("read");
    close(ep);

    /* what the kernel refuses before it waits is refused at once, with no registration */
    {
        int q[2], r;
        if (pipe(q) != 0) { perror("pipe"); return 2; }
        ep = epoll_create1(EPOLL_CLOEXEC);
        struct timespec ts = { 50, 0 };
        uint64_t w0 = t_stats()->waits;
        int64_t r0 = t_real_ns(), v0 = t_virt_ns(CLOCK_MONOTONIC);
        errno = 0; r = epoll_wait(q[0], out, 4, 40000);
        CHECK(r == -1 && errno == EINVAL, "epoll_wait on a pipe: %d, errno %d", r, errno);
        errno = 0; r = epoll_pwait(q[0], out, 4, 40000, NULL);
        CHECK(r == -1 && errno == EINVAL, "epoll_pwait on a pipe: %d, errno %d", r, errno);
        volatile int huge = INT_MAX;            /* not a constant: the compiler would object to the size it implies */
        errno = 0; r = epoll_wait(ep, out, huge, 50000);
        CHECK(r == -1 && errno == EINVAL, "epoll_wait with maxevents INT_MAX: %d, errno %d", r, errno);
        huge = INT_MAX / (int)sizeof(struct epoll_event) + 1;
        errno = 0; r = epoll_wait(ep, out, huge, 50000);
        CHECK(r == -1 && errno == EINVAL, "epoll_wait with maxevents one above the limit: %d, errno %d", r, errno);
        errno = 0; r = (int)syscall(SYS_epoll_pwait, q[0], out, 4, 40000, NULL, 8);
        CHECK(r == -1 && errno == EINVAL, "syscall(SYS_epoll_pwait) on a pipe: %d, errno %d", r, errno);
        errno = 0; r = epoll_pwait2(q[0], out, 4, &ts, NULL);
        CHECK(r == -1 && (errno == EINVAL || errno == ENOSYS), "epoll_pwait2 on a pipe: %d, errno %d", r, errno);
        errno = 0; r = epoll_wait(999, out, 4, 40000);
        CHECK(r == -1 && errno == EBADF, "epoll_wait on a closed fd: %d, errno %d", r, errno);
        CHECK(t_stats()->waits == w0, "refused calls made %llu registrations", (unsigned long long)(t_stats()->waits - w0));
        CHECK(t_virt_ns(CLOCK_MONOTONIC) - v0 < T_S, "refused calls let %lld ms of virtual time pass",
              (long long)((t_virt_ns(CLOCK_MONOTONIC) - v0) / T_MS));
        CHECK(t_real_ns() - r0 < 500 * T_MS * t_slack(), "refused calls blocked");
        /* an event that is already there is returned by the same first look */
        ev.events = EPOLLIN; ev.data.fd = q[0];
        epoll_ctl(ep, EPOLL_CTL_ADD, q[0], &ev);
        if (write(q[1], "r", 1) != 1) perror("write");
        CHECK(epoll_wait(ep, out, 4, 10000) == 1 && out[0].data.fd == q[0] && t_stats()->waits == w0, "a ready event");
        close(ep); close(q[0]); close(q[1]);
    }

    /* two threads on one epfd, one edge-triggered event */
    g_ep = epoll_create1(EPOLL_CLOEXEC);
    ev.events = EPOLLIN | EPOLLET; ev.data.fd = p[0];
    epoll_ctl(g_ep, EPOLL_CTL_ADD, p[0], &ev);
    CHECK(t_clockctl("hold", "epoll") == 0, "clockctl hold");
    struct waiter w[2] = { { .result = -2 }, { .result = -2 } };
    uint64_t base = t_stats()->waits;
    pthread_create(&w[0].th, NULL, wait_100s, &w[0]);
    pthread_create(&w[1].th, NULL, wait_100s, &w[1]);
    t_wait_registered(base, 2);                 /* both are registered and blocked */
    t_real_sleep_ms(50);
    if (write(p[1], "c", 1) != 1) perror("write");
    t_real_sleep_ms(100);
    int got = (__atomic_load_n(&w[0].result, __ATOMIC_ACQUIRE) == 1) + (__atomic_load_n(&w[1].result, __ATOMIC_ACQUIRE) == 1);
    int pending = (__atomic_load_n(&w[0].result, __ATOMIC_ACQUIRE) == -2) + (__atomic_load_n(&w[1].result, __ATOMIC_ACQUIRE) == -2);
    CHECK(got == 1 && pending == 1, "after one event: %d got it, %d still waiting", got, pending);
    CHECK(t_clockctl("release", "epoll") == 0, "clockctl release");
    pthread_join(w[0].th, NULL);
    pthread_join(w[1].th, NULL);
    struct waiter *loser = w[0].result == 1 ? &w[1] : &w[0];
    CHECK(loser->result == 0, "the other thread returned %d", loser->result);
    CHECK(loser->v_el >= 100 * T_S && loser->v_el <= 100 * T_S + 50 * T_MS,
          "the other thread waited %lld ns of virtual time", (long long)loser->v_el);
    return T_END();
}
