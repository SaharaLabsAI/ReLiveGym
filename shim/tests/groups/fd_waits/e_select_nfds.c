/* Group fd waits: select() and pselect() with an nfds larger than the fd
 * table. The kernel clamps nfds to the size of the table (core_sys_select)
 * and neither reads nor writes the bits beyond it, so the old idiom
 *     select(getdtablesize(), &an_ordinary_fd_set, NULL, NULL, &tv)
 * is safe however large RLIMIT_NOFILE is (1048576 in a container: 128 KiB of
 * bits for a 128-byte set). The shim must clamp the same way before it
 * touches the sets: each set here ends at an inaccessible page, so a read or
 * a zero-fill past it is a SIGSEGV. */
#include "vt_test.h"

#include <sys/resource.h>
#include <sys/select.h>

/* an fd_set whose last byte is the last byte of a mapping, with a PROT_NONE page behind it */
static fd_set *guarded_set(void)
{
    long pg = sysconf(_SC_PAGESIZE);
    char *m = mmap(NULL, (size_t)(2 * pg), PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (m == MAP_FAILED || mprotect(m + pg, (size_t)pg, PROT_NONE) != 0) { perror("mmap"); exit(2); }
    return (fd_set *)(m + pg - sizeof(fd_set));
}

int main(void)
{
    T_BEGIN("select with nfds above the fd table");
    struct rlimit rl;
    if (getrlimit(RLIMIT_NOFILE, &rl) == 0 && rl.rlim_cur < 65536 && rl.rlim_max >= 65536) {
        rl.rlim_cur = 65536;                    /* getdtablesize() must name more bits than an fd_set has */
        setrlimit(RLIMIT_NOFILE, &rl);
    }
    int big = getdtablesize(), p[2], r;
    if (pipe(p) != 0) { perror("pipe"); return 2; }
    fd_set *rd = guarded_set(), *wr = guarded_set(), *ex = guarded_set();
    printf("     getdtablesize() = %d, FD_SETSIZE = %d\n", big, FD_SETSIZE);
    if (big <= FD_SETSIZE) {                    /* a small hard limit: the kernel's clamp does not depend on it */
        printf("     the fd limit is not above FD_SETSIZE: using 1048576 for the getdtablesize() row\n");
        big = 1048576;
    }
    int sizes[] = { big, 65536, FD_SETSIZE + 1 };

    for (unsigned i = 0; i < sizeof sizes / sizeof sizes[0]; i++) {
        int nfds = sizes[i];
        struct t_span sp;
        struct timeval tv;
        struct timespec ts;

        /* timeout: 0, the three sets zeroed up to the clamp, the remaining time written back */
        FD_ZERO(rd); FD_ZERO(wr); FD_ZERO(ex);
        FD_SET(p[0], rd); FD_SET(p[0], ex);
        tv.tv_sec = 10; tv.tv_usec = 0;
        sp = t_start();
        errno = 0; r = select(nfds, rd, wr, ex, &tv);
        CHECK(r == 0, "select(%d) timeout: returned %d, errno %d", nfds, r, errno);
        T_CHECK_SPAN(sp, 10 * T_S, 1, "select timeout");
        CHECK(!FD_ISSET(p[0], rd) && !FD_ISSET(p[0], ex), "select(%d) timeout left bits set", nfds);
        CHECK(tv.tv_sec == 0 && tv.tv_usec == 0, "select(%d): %ld.%06ld s written back", nfds, (long)tv.tv_sec, (long)tv.tv_usec);

        /* a ready fd: 1, its bit set, the others clear */
        if (write(p[1], "x", 1) != 1) perror("write");
        FD_ZERO(rd); FD_ZERO(wr); FD_ZERO(ex);
        FD_SET(p[0], rd); FD_SET(p[0], ex);
        tv.tv_sec = 10; tv.tv_usec = 0;
        errno = 0; r = select(nfds, rd, NULL, ex, &tv);
        CHECK(r == 1 && FD_ISSET(p[0], rd) && !FD_ISSET(p[0], ex), "select(%d) with a readable pipe: returned %d, errno %d", nfds, r, errno);
        char c;
        if (read(p[0], &c, 1) != 1) perror("read");

        /* pselect, and the raw form */
        FD_ZERO(rd);
        FD_SET(p[0], rd);
        ts.tv_sec = 5; ts.tv_nsec = 0;
        sp = t_start();
        errno = 0; r = pselect(nfds, rd, NULL, NULL, &ts, NULL);
        CHECK(r == 0 && !FD_ISSET(p[0], rd), "pselect(%d) timeout: returned %d, errno %d", nfds, r, errno);
        T_CHECK_SPAN(sp, 5 * T_S, 1, "pselect timeout");
        FD_ZERO(rd);
        FD_SET(p[0], rd);
        ts.tv_sec = 5; ts.tv_nsec = 0;
        sp = t_start();
        errno = 0; r = (int)syscall(SYS_pselect6, nfds, rd, NULL, NULL, &ts, NULL);
        CHECK(r == 0 && !FD_ISSET(p[0], rd), "syscall(SYS_pselect6, %d) timeout: returned %d, errno %d", nfds, r, errno);
        T_CHECK_SPAN(sp, 5 * T_S, 1, "raw pselect6 timeout");
    }

    /* bits beyond the fd table are not looked at: a set bit there names no open fd, and is no EBADF */
    {
        size_t bytes = 65536 / 8;
        unsigned long *wide = calloc(1, bytes);
        struct timeval tv = { 3, 0 };
        struct t_span sp = t_start();
        char buf[256] = "";
        int fdsize = 0;
        FILE *f = fopen("/proc/thread-self/status", "r");
        while (f && fgets(buf, sizeof buf, f)) if (sscanf(buf, "FDSize: %d", &fdsize) == 1) break;
        if (f) fclose(f);
        CHECK(fdsize >= 64 && fdsize < 65536 - 64, "FDSize %d", fdsize);
        wide[(fdsize + 40) / (8 * sizeof(unsigned long))] |= 1UL << ((fdsize + 40) % (8 * sizeof(unsigned long)));
        errno = 0; r = select(65536, (fd_set *)wide, NULL, NULL, &tv);
        CHECK(r == 0, "select with a bit beyond the fd table (FDSize %d): returned %d, errno %d", fdsize, r, errno);
        T_CHECK_SPAN(sp, 3 * T_S, 1, "select with a bit beyond the fd table");
        /* below the table size a closed fd is still EBADF */
        memset(wide, 0, bytes);
        int closed = dup(p[0]);
        close(closed);
        wide[closed / (8 * sizeof(unsigned long))] |= 1UL << (closed % (8 * sizeof(unsigned long)));
        tv.tv_sec = 3; tv.tv_usec = 0;
        errno = 0; r = select(65536, (fd_set *)wide, NULL, NULL, &tv);
        CHECK(r == -1 && errno == EBADF, "select naming a closed fd inside the table: returned %d, errno %d", r, errno);
        free(wide);
    }
    CHECK(t_stats()->fallback_waits == 0, "fallback_waits");
    return T_END();
}
