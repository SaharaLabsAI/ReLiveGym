// CFLAGS: -U_FORTIFY_SOURCE -D_FORTIFY_SOURCE=2
/* Group fd waits: a _FORTIFY_SOURCE=2 build calls __poll_chk / __ppoll_chk
 * (run.sh checks that the binary really references them). */
#include "vt_test.h"

#include <poll.h>

int main(void)
{
    T_BEGIN("fortified poll");
    int p[2];
    if (pipe(p) != 0) { perror("pipe"); return 2; }
    struct pollfd fds[2] = { { p[0], POLLIN, 0 }, { -1, 0, 0 } };
    volatile nfds_t n = 2;                      /* not a constant: the fortified header must call the _chk form */
    struct t_span sp;

    sp = t_start();
    CHECK(poll(fds, n, 20000) == 0, "__poll_chk timeout");
    T_CHECK_SPAN(sp, 20 * T_S, 1, "__poll_chk 20 s");

    sp = t_start();
    struct timespec ts = t_ts(20 * T_S);
    CHECK(ppoll(fds, n, &ts, NULL) == 0, "__ppoll_chk timeout");
    T_CHECK_SPAN(sp, 20 * T_S, 1, "__ppoll_chk 20 s");

    if (write(p[1], "x", 1) != 1) perror("write");
    CHECK(poll(fds, n, 20000) == 1 && (fds[0].revents & POLLIN), "__poll_chk ready");
    return T_END();
}
