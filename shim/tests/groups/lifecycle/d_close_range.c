/* Group lifecycle: a program that closes every fd, or reuses the number of
 * the shim's connection for a file of its own, keeps sleeping correctly and
 * keeps its file; the connection is close-on-exec. */
#include "lifecycle.h"

#include <linux/close_range.h>

/* close_range(3, ~0), or the closefrom loop of older programs where the call is missing */
static void close_all(void)
{
    if (syscall(SYS_close_range, 3, ~0U, 0) == 0) return;
    for (int fd = 3; fd < 4096; fd++) close(fd);
}

int main(void)
{
    T_BEGIN("close_range and fd reuse");
    struct timespec one = { 1, 0 };
    struct t_span sp;
    int fd = -1;

    sp = t_start();
    CHECK(nanosleep(&one, NULL) == 0, "nanosleep");
    T_CHECK_SPAN(sp, T_S, 1, "first sleep");
    CHECK(high_fds(&fd) == 1 && fd >= 512, "no connection at fd >= 512");
    CHECK(fcntl(fd, F_GETFD) & FD_CLOEXEC, "the connection is not close-on-exec");

    /* closefrom / close_range(3, ~0): the shim's fd is gone */
    close_all();
    CHECK(high_fds(NULL) == 0, "the connection survived close_range");
    sp = t_start();
    CHECK(nanosleep(&one, NULL) == 0, "nanosleep after close_range");
    T_CHECK_SPAN(sp, T_S, 1, "sleep after close_range");

    /* the program reuses the connection's number for its own pipe */
    int cfd = -1, p[2];
    CHECK(high_fds(&cfd) == 1, "no connection after the reconnect");
    close_all();
    if (pipe(p) != 0) { perror("pipe"); return 2; }
    CHECK(dup2(p[0], cfd) == cfd, "dup2 onto fd %d", cfd);
    sp = t_start();
    CHECK(nanosleep(&one, NULL) == 0, "nanosleep after the number was reused");
    T_CHECK_SPAN(sp, T_S, 1, "sleep after fd reuse");
    char c = 0;
    CHECK(write(p[1], "k", 1) == 1 && read(cfd, &c, 1) == 1 && c == 'k', "the program's fd %d was closed or replaced", cfd);
    CHECK(high_fds(NULL) == 2, "expected the program's fd and a new connection, found %d high fds", high_fds(NULL));

    CHECK(t_stats()->fallback_waits == 0, "fallback_waits %llu", (unsigned long long)t_stats()->fallback_waits);
    return T_END();
}
