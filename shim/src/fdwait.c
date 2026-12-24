/* libvtime fd waits: poll, __poll, __poll_chk, ppoll,
 * __ppoll_chk, select, __select, pselect, epoll_wait, epoll_pwait,
 * epoll_pwait2.
 *
 * Timeout zero, infinite or invalid: the real function, untouched. Otherwise
 * the wait is registered and blocks in one real ppoll on the caller's fds
 * plus the clock connection (vt_block), with the caller's signal mask. */
#define _GNU_SOURCE
#include "vtime_internal.h"

#include <alloca.h>
#include <fcntl.h>
#include <signal.h>
#include <string.h>
#include <sys/epoll.h>
#include <sys/select.h>

VT_REAL_DEF(poll)
VT_REAL_DEF(ppoll)
VT_REAL_DEF(select)
VT_REAL_DEF(pselect)
VT_REAL_DEF(epoll_wait)
VT_REAL_DEF(epoll_pwait)
VT_REAL_DEF(epoll_pwait2)

extern void __chk_fail(void) __attribute__((noreturn));

#define STACK_MAX 65536                         /* bytes of pollfd kept on the stack */

static void rem_out(int64_t T, struct timespec *rem)
{
    int64_t left = T - vt_now_mono();
    vt_ns_to_ts(left > 0 ? left : 0, rem);
}

/* Deadline of a relative timespec. VT_DL_* */
static int rel_deadline(const struct timespec *tmo, int64_t *T)
{
    struct vt_snap s;
    vt_snapshot(&s);
    return vt_deadline_rel(&s, tmo, T);
}

/* ---- poll family ------------------------------------------------------------------- */
static int poll_until(struct pollfd *fds, nfds_t nfds, int64_t T, const void *mask)
{
    size_t bytes = ((size_t)nfds + 1) * sizeof(struct pollfd);
    struct pollfd *buf = bytes <= STACK_MAX ? alloca(bytes) : vt_scratch(bytes);
    if (buf == NULL) { errno = ENOMEM; return -1; }
    if (nfds) memcpy(buf, fds, (size_t)nfds * sizeof(struct pollfd));
    int r = vt_block(VT_KIND_POLL, T, buf, nfds, mask, 0, NULL);
    if (r < 0) { errno = -r; return -1; }
    for (nfds_t i = 0; i < nfds; i++) fds[i].revents = buf[i].revents;
    return r;
}

/* ppoll with a relative timespec; `tmo` NULL = infinite. */
int vt_do_ppoll(struct pollfd *fds, nfds_t nfds, const struct timespec *tmo, const void *mask)
{
    int64_t T;
    int saved = errno;
    if (tmo == NULL || (nfds > 0 && fds == NULL) || nfds > (1UL << 24)) goto real;
    switch (rel_deadline(tmo, &T)) {
    case VT_DL_TIMED:
        break;
    case VT_DL_UNTIMED:
        tmo = NULL;
        goto real;
    default:
        goto real;
    }
    int r = poll_until(fds, nfds, T, mask);
    if (r >= 0) errno = saved;
    return r;
real:
    return VT_REAL(ppoll)(fds, nfds, tmo, mask);
}

VT_EXPORT int poll(struct pollfd *fds, nfds_t nfds, int timeout)
{
    if (!vt_enter() || timeout <= 0) return VT_REAL(poll)(fds, nfds, timeout);
    struct timespec ts = { timeout / 1000, (long)(timeout % 1000) * 1000000L };
    return vt_do_ppoll(fds, nfds, &ts, NULL);
}
int __poll(struct pollfd *fds, nfds_t nfds, int timeout)
    __attribute__((alias("poll"), visibility("default")));

VT_EXPORT int __poll_chk(struct pollfd *fds, nfds_t nfds, int timeout, size_t fdslen)
{
    if (fdslen / sizeof(*fds) < nfds) __chk_fail();
    return poll(fds, nfds, timeout);
}

VT_EXPORT int ppoll(struct pollfd *fds, nfds_t nfds, const struct timespec *tmo, const sigset_t *mask)
{
    if (!vt_enter()) return VT_REAL(ppoll)(fds, nfds, tmo, mask);
    return vt_do_ppoll(fds, nfds, tmo, mask);
}

VT_EXPORT int __ppoll_chk(struct pollfd *fds, nfds_t nfds, const struct timespec *tmo, const sigset_t *mask,
                          size_t fdslen)
{
    if (fdslen / sizeof(*fds) < nfds) __chk_fail();
    return ppoll(fds, nfds, tmo, mask);
}

/* ---- select family ------------------------------------------------------------------- */
/* What the kernel's select reports per set (fs/select.c). */
#define SEL_IN  (POLLIN | POLLRDNORM | POLLRDBAND)
#define SEL_OUT (POLLOUT | POLLWRNORM | POLLWRBAND)
#define SEL_EX  (POLLPRI)
#define SEL_IN_HIT  (SEL_IN | POLLHUP | POLLERR)
#define SEL_OUT_HIT (SEL_OUT | POLLERR)
#define SEL_EX_HIT  (POLLPRI)

#define BITS (8 * sizeof(unsigned long))
static inline int bit_get(const unsigned long *set, int fd) { return set && ((set[fd / BITS] >> (fd % BITS)) & 1); }
static inline void bit_set(unsigned long *set, int fd) { set[fd / BITS] |= 1UL << (fd % BITS); }
static void set_zero(unsigned long *set, int nfds)
{
    if (set) memset(set, 0, ((size_t)nfds + BITS - 1) / BITS * sizeof(unsigned long));
}

/* The size of this thread's fd table (the kernel's files_fdtable()->max_fds,
 * "FDSize" in /proc/thread-self/status; thread-self, because a thread cloned
 * without CLONE_FILES has a table of its own). -1 when it cannot be read.
 * Raw system calls only: no wrapper, async-signal-safe. */
static int fd_table_size(void)
{
    char buf[1024];
    long fd = vt_sc(SYS_openat, AT_FDCWD, "/proc/thread-self/status", O_RDONLY | O_CLOEXEC);
    if (fd < 0) return -1;
    long len = 0;
    while (len < (long)sizeof buf - 1) {
        long r = vt_sc(SYS_read, fd, buf + len, sizeof buf - 1 - (size_t)len);
        if (r == -EINTR) continue;
        if (r <= 0) break;
        len += r;
    }
    vt_sc(SYS_close, fd);
    buf[len] = 0;
    const char *p = strstr(buf, "\nFDSize:");
    if (p == NULL) return -1;
    p += 8;
    while (*p == ' ' || *p == '\t') p++;
    long v = 0;
    int digits = 0;
    for (; *p >= '0' && *p <= '9'; p++, digits++) {
        v = v * 10 + (*p - '0');
        if (v > (1L << 30)) return -1;
    }
    return digits ? (int)v : -1;
}

/* select's nfds, clamped the way the kernel clamps it (core_sys_select: bits
 * at and beyond the size of the fd table are neither read nor written). The
 * idiom select(getdtablesize(), &an_ordinary_fd_set, ...) depends on that:
 * with RLIMIT_NOFILE at 1048576 it names 128 KiB of bits in a 128-byte set.
 * Only an nfds above FD_SETSIZE costs the look into /proc. 0, or -1 when the
 * table size is unknown (the caller then leaves the call to the kernel). */
static int clamp_nfds(int *nfds)
{
    if (*nfds <= FD_SETSIZE) return 0;
    int size = fd_table_size();
    if (size < 0) return -1;
    if (*nfds > size) *nfds = size;
    return 0;
}

/* The registered part of select / pselect: 0 on timeout (sets zeroed), the
 * number of set bits, or -1 with errno. */
static int select_until(int nfds, unsigned long *rd, unsigned long *wr, unsigned long *ex, int64_t T,
                        const void *mask)
{
    int count = 0;
    for (int fd = 0; fd < nfds; fd++)
        if (bit_get(rd, fd) || bit_get(wr, fd) || bit_get(ex, fd)) count++;

    size_t bytes = ((size_t)count + 1) * sizeof(struct pollfd);
    struct pollfd *p = bytes <= STACK_MAX ? alloca(bytes) : vt_scratch(bytes);
    if (p == NULL) { errno = ENOMEM; return -1; }
    int n = 0;
    for (int fd = 0; fd < nfds; fd++) {
        short ev = (short)((bit_get(rd, fd) ? SEL_IN : 0) | (bit_get(wr, fd) ? SEL_OUT : 0) | (bit_get(ex, fd) ? SEL_EX : 0));
        if (ev) { p[n].fd = fd; p[n].events = ev; p[n].revents = 0; n++; }
    }

    for (;;) {
        int r = vt_block(VT_KIND_SELECT, T, p, (nfds_t)n, mask, 0, NULL);
        if (r < 0) { errno = -r; return -1; }
        if (r == 0) {
            set_zero(rd, nfds); set_zero(wr, nfds); set_zero(ex, nfds);
            return 0;
        }
        int bits = 0, dropped = 0;
        for (int i = 0; i < n; i++)
            if (p[i].fd >= 0 && (p[i].revents & POLLNVAL)) { errno = EBADF; return -1; }
        for (int i = 0; i < n; i++) {
            short ev = p[i].events, re = p[i].revents;
            if (p[i].fd < 0 || re == 0) continue;
            int hit = ((ev & SEL_IN) && (re & SEL_IN_HIT)) + ((ev & SEL_OUT) && (re & SEL_OUT_HIT))
                    + ((ev & SEL_EX) && (re & SEL_EX_HIT));
            if (hit) bits += hit;
            else { p[i].fd = -1 - p[i].fd; dropped++; }   /* e.g. HUP on a write-only fd: select ignores it */
        }
        if (bits == 0 && dropped) continue;                /* poll woke for something select does not report */
        set_zero(rd, nfds); set_zero(wr, nfds); set_zero(ex, nfds);
        for (int i = 0; i < n; i++) {
            short ev = p[i].events, re = p[i].revents;
            int fd = p[i].fd;
            if (fd < 0 || re == 0) continue;
            if ((ev & SEL_IN) && (re & SEL_IN_HIT)) bit_set(rd, fd);
            if ((ev & SEL_OUT) && (re & SEL_OUT_HIT)) bit_set(wr, fd);
            if ((ev & SEL_EX) && (re & SEL_EX_HIT)) bit_set(ex, fd);
        }
        return bits;
    }
}

int vt_do_pselect(int nfds, void *rd, void *wr, void *ex, const struct timespec *tmo, const void *mask)
{
    int64_t T;
    int saved = errno;
    sigset_t full;
    const sigset_t *m = NULL;
    if (mask) {                                 /* the real pselect wants a whole sigset_t */
        memset(&full, 0, sizeof full);
        memcpy(&full, mask, VT_KSIGSET);
        m = &full;
    }
    if (tmo == NULL || nfds < 0 || nfds > (1 << 24)) goto real;
    switch (rel_deadline(tmo, &T)) {
    case VT_DL_TIMED:
        break;
    case VT_DL_UNTIMED:
        tmo = NULL;
        goto real;
    default:
        goto real;
    }
    int cn = nfds;
    if (clamp_nfds(&cn) < 0) goto real;
    int r = select_until(cn, rd, wr, ex, T, mask);
    if (r >= 0) errno = saved;
    return r;
real:
    return VT_REAL(pselect)(nfds, rd, wr, ex, tmo, m);
}

VT_EXPORT int select(int nfds, fd_set *rd, fd_set *wr, fd_set *ex, struct timeval *tv)
{
    if (!vt_enter() || tv == NULL || tv->tv_sec < 0 || tv->tv_usec < 0 || (tv->tv_sec == 0 && tv->tv_usec == 0))
        return VT_REAL(select)(nfds, rd, wr, ex, tv);
    /* Linux normalises tv_usec >= 1e6 instead of rejecting it */
    struct timespec ts, rem;
    int64_t sec;
    if (__builtin_add_overflow((int64_t)tv->tv_sec, (int64_t)(tv->tv_usec / 1000000), &sec))
        return VT_REAL(select)(nfds, rd, wr, ex, NULL);
    ts.tv_sec = sec;
    ts.tv_nsec = (long)(tv->tv_usec % 1000000) * 1000;
    if (nfds < 0 || nfds > (1 << 24)) return VT_REAL(select)(nfds, rd, wr, ex, tv);
    struct vt_snap s;
    int64_t T;
    vt_snapshot(&s);
    switch (vt_deadline_rel(&s, &ts, &T)) {
    case VT_DL_TIMED:
        break;
    case VT_DL_UNTIMED:
        return VT_REAL(select)(nfds, rd, wr, ex, NULL);
    default:
        return VT_REAL(select)(nfds, rd, wr, ex, tv);
    }
    int cn = nfds;
    if (clamp_nfds(&cn) < 0) return VT_REAL(select)(nfds, rd, wr, ex, tv);
    int saved = errno;
    int r = select_until(cn, (unsigned long *)rd, (unsigned long *)wr, (unsigned long *)ex, T, NULL);
    rem_out(T, &rem);                           /* select writes the remaining time back */
    tv->tv_sec = rem.tv_sec;
    tv->tv_usec = rem.tv_nsec / 1000;
    if (r >= 0) errno = saved;
    return r;
}
int __select(int nfds, fd_set *rd, fd_set *wr, fd_set *ex, struct timeval *tv)
    __attribute__((alias("select"), visibility("default")));

VT_EXPORT int pselect(int nfds, fd_set *rd, fd_set *wr, fd_set *ex, const struct timespec *tmo,
                      const sigset_t *mask)
{
    if (!vt_enter()) return VT_REAL(pselect)(nfds, rd, wr, ex, tmo, mask);
    return vt_do_pselect(nfds, rd, wr, ex, tmo, mask);
}

/* ---- epoll family --------------------------------------------------------------------- */
/* `tmo` NULL = infinite. */
int vt_do_epoll(int epfd, void *events, int maxevents, const struct timespec *tmo, const void *mask)
{
    int64_t T;
    int saved = errno;
    sigset_t full;
    const sigset_t *m = NULL;
    if (mask) {
        memset(&full, 0, sizeof full);
        memcpy(&full, mask, VT_KSIGSET);
        m = &full;
    }
    if (tmo == NULL || maxevents <= 0) goto real;
    switch (rel_deadline(tmo, &T)) {
    case VT_DL_TIMED:
        break;
    case VT_DL_UNTIMED:
        tmo = NULL;
        goto real;
    default:
        goto real;
    }
    /* One real non-blocking call first. The kernel validates epfd and
     * maxevents before it waits: an fd that is not an epoll instance (an idle
     * pipe never polls readable) or a maxevents above its limit must fail
     * with EINVAL at once, not time out. It comes after the timeout was
     * validated, the kernel's own order for epoll_pwait2. Events that are
     * already there are returned without a registration. */
    long n0 = vt_sc(SYS_epoll_pwait, epfd, events, maxevents, 0, NULL, VT_KSIGSET);
    if (n0 < 0) { errno = (int)-n0; return -1; }
    if (n0 > 0) { errno = saved; return (int)n0; }
    for (;;) {
        struct pollfd p[2] = { { epfd, POLLIN, 0 } };
        int r = vt_block(VT_KIND_EPOLL, T, p, 1, mask, 0, NULL);
        if (r < 0) { errno = -r; return -1; }
        if (r == 0) { errno = saved; return 0; }
        /* ready: the real non-blocking call collects the events */
        long n = vt_sc(SYS_epoll_pwait, epfd, events, maxevents, 0, NULL, VT_KSIGSET);
        if (n < 0) { errno = (int)-n; return -1; }
        if (n > 0) { errno = saved; return (int)n; }
        /* another thread took the events: wait again unless the deadline passed */
        if (vt_now_mono() >= T) { errno = saved; return 0; }
    }
real:
    return VT_REAL(epoll_pwait2)(epfd, events, maxevents, tmo, m);
}

static int epoll_ms(int epfd, struct epoll_event *events, int maxevents, int timeout, const sigset_t *mask)
{
    struct timespec ts = { timeout / 1000, (long)(timeout % 1000) * 1000000L };
    return vt_do_epoll(epfd, events, maxevents, &ts, mask);
}

VT_EXPORT int epoll_wait(int epfd, struct epoll_event *events, int maxevents, int timeout)
{
    if (!vt_enter() || timeout <= 0 || maxevents <= 0) return VT_REAL(epoll_wait)(epfd, events, maxevents, timeout);
    return epoll_ms(epfd, events, maxevents, timeout, NULL);
}

VT_EXPORT int epoll_pwait(int epfd, struct epoll_event *events, int maxevents, int timeout, const sigset_t *mask)
{
    if (!vt_enter() || timeout <= 0 || maxevents <= 0)
        return VT_REAL(epoll_pwait)(epfd, events, maxevents, timeout, mask);
    return epoll_ms(epfd, events, maxevents, timeout, mask);
}

VT_EXPORT int epoll_pwait2(int epfd, struct epoll_event *events, int maxevents, const struct timespec *tmo,
                           const sigset_t *mask)
{
    if (!vt_enter() || tmo == NULL || maxevents <= 0)
        return VT_REAL(epoll_pwait2)(epfd, events, maxevents, tmo, mask);
    return vt_do_epoll(epfd, events, maxevents, tmo, mask);
}
