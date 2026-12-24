/* libvtime syscall() wrapper.
 *
 * The exported `syscall` is defined with seven integer parameters instead of
 * `(long, ...)`: on aarch64 and x86_64 a variadic call passes them in the
 * same places, and without a va_list the pass-through is a tail call into
 * glibc's own syscall(), so a number nobody registered behaves exactly as it
 * does without the library (this file must not include <unistd.h>, which
 * declares the variadic prototype).
 *
 * Dispatch is a table indexed by syscall number, filled from constructors
 * with vt_syscall_register() (vtime_internal.h, section 10). The core registers the
 * clock, sleep and fd-wait numbers below; SYS_futex, SYS_statx,
 * SYS_newfstatat and SYS_fstat belong to the extension files. */
#define _GNU_SOURCE
#include "vtime_internal.h"

#include <signal.h>
#include <sys/epoll.h>
#include <sys/select.h>
#include <sys/time.h>

typedef long (*real_syscall_fn)(long, long, long, long, long, long, long);

static vt_syscall_fn g_table[VT_SYS_MAX];
static void *g_real_syscall;

void vt_syscall_register(long nr, vt_syscall_fn fn)
{
    if ((unsigned long)nr < VT_SYS_MAX) __atomic_store_n(&g_table[nr], fn, __ATOMIC_RELEASE);
}

static __attribute__((noinline)) long handled(vt_syscall_fn h, long nr, long a0, long a1, long a2, long a3, long a4, long a5)
{
    if (!vt_enter()) return vt_syscall_raw(nr, a0, a1, a2, a3, a4, a5);
    return h(a0, a1, a2, a3, a4, a5);
}

long vt_syscall_entry(long nr, long a0, long a1, long a2, long a3, long a4, long a5) __asm__("syscall");
VT_EXPORT long vt_syscall_entry(long nr, long a0, long a1, long a2, long a3, long a4, long a5)
{
    if ((unsigned long)nr < VT_SYS_MAX) {
        vt_syscall_fn h = __atomic_load_n(&g_table[nr], __ATOMIC_ACQUIRE);
        if (__builtin_expect(h != NULL, 0)) return handled(h, nr, a0, a1, a2, a3, a4, a5);
    }
    real_syscall_fn real = (real_syscall_fn)__atomic_load_n(&g_real_syscall, __ATOMIC_RELAXED);
    if (__builtin_expect(real != NULL, 1)) return real(nr, a0, a1, a2, a3, a4, a5);
    return vt_syscall_raw(nr, a0, a1, a2, a3, a4, a5);        /* before the constructor ran */
}

/* ---- forwards to the core wrappers ---------------------------------------------------- */
#define UNUSED(x) ((void)(x))

static long sys_clock_gettime(long a0, long a1, long a2, long a3, long a4, long a5)
{
    UNUSED(a2); UNUSED(a3); UNUSED(a4); UNUSED(a5);
    return clock_gettime((clockid_t)a0, (struct timespec *)a1);
}

static long sys_clock_nanosleep(long a0, long a1, long a2, long a3, long a4, long a5)
{
    UNUSED(a4); UNUSED(a5);
    int e = clock_nanosleep((clockid_t)a0, (int)a1, (const struct timespec *)a2, (struct timespec *)a3);
    if (e) { errno = e; return -1; }
    return 0;
}

static long sys_nanosleep(long a0, long a1, long a2, long a3, long a4, long a5)
{
    UNUSED(a2); UNUSED(a3); UNUSED(a4); UNUSED(a5);
    return nanosleep((const struct timespec *)a0, (struct timespec *)a1);
}

static long sys_ppoll(long a0, long a1, long a2, long a3, long a4, long a5)
{
    if (a3 != 0 && a4 != VT_KSIGSET) return vt_syscall_raw(SYS_ppoll, a0, a1, a2, a3, a4, a5);
    return vt_do_ppoll((struct pollfd *)a0, (nfds_t)(unsigned int)a1, (const struct timespec *)a2, (const void *)a3);
}

static long sys_pselect6(long a0, long a1, long a2, long a3, long a4, long a5)
{
    const void *mask = NULL;
    if (a5 != 0) {                              /* { const sigset_t *ss; size_t ss_len; } */
        const long *sig = (const long *)a5;
        if (sig[0] != 0 && sig[1] != VT_KSIGSET) return vt_syscall_raw(SYS_pselect6, a0, a1, a2, a3, a4, a5);
        mask = (const void *)sig[0];
    }
    return vt_do_pselect((int)a0, (void *)a1, (void *)a2, (void *)a3, (const struct timespec *)a4, mask);
}

static long sys_epoll_pwait(long a0, long a1, long a2, long a3, long a4, long a5)
{
    int timeout = (int)a3;
    if (timeout <= 0 || (int)a2 <= 0 || (a4 != 0 && a5 != VT_KSIGSET))
        return vt_syscall_raw(SYS_epoll_pwait, a0, a1, a2, a3, a4, a5);
    struct timespec ts = { timeout / 1000, (long)(timeout % 1000) * 1000000L };
    return vt_do_epoll((int)a0, (void *)a1, (int)a2, &ts, (const void *)a4);
}

#ifdef SYS_epoll_pwait2
static long sys_epoll_pwait2(long a0, long a1, long a2, long a3, long a4, long a5)
{
    if (a3 == 0 || (int)a2 <= 0 || (a4 != 0 && a5 != VT_KSIGSET))
        return vt_syscall_raw(SYS_epoll_pwait2, a0, a1, a2, a3, a4, a5);
    return vt_do_epoll((int)a0, (void *)a1, (int)a2, (const struct timespec *)a3, (const void *)a4);
}
#endif

#ifdef SYS_poll
static long sys_poll(long a0, long a1, long a2, long a3, long a4, long a5)
{
    UNUSED(a3); UNUSED(a4); UNUSED(a5);
    return poll((struct pollfd *)a0, (nfds_t)(unsigned int)a1, (int)a2);
}
#endif
#ifdef SYS_select
static long sys_select(long a0, long a1, long a2, long a3, long a4, long a5)
{
    UNUSED(a5);
    return select((int)a0, (fd_set *)a1, (fd_set *)a2, (fd_set *)a3, (struct timeval *)a4);
}
#endif
#ifdef SYS_epoll_wait
static long sys_epoll_wait(long a0, long a1, long a2, long a3, long a4, long a5)
{
    UNUSED(a4); UNUSED(a5);
    return epoll_wait((int)a0, (struct epoll_event *)a1, (int)a2, (int)a3);
}
#endif
#ifdef SYS_gettimeofday
static long sys_gettimeofday(long a0, long a1, long a2, long a3, long a4, long a5)
{
    UNUSED(a2); UNUSED(a3); UNUSED(a4); UNUSED(a5);
    return gettimeofday((struct timeval *)a0, (void *)a1);
}
#endif
#ifdef SYS_time
static long sys_time(long a0, long a1, long a2, long a3, long a4, long a5)
{
    UNUSED(a1); UNUSED(a2); UNUSED(a3); UNUSED(a4); UNUSED(a5);
    return (long)time((time_t *)a0);
}
#endif

__attribute__((constructor)) static void syscall_ctor(void)
{
    vt_resolve(&g_real_syscall, "syscall");
    vt_syscall_register(SYS_clock_gettime, sys_clock_gettime);
    vt_syscall_register(SYS_clock_nanosleep, sys_clock_nanosleep);
    vt_syscall_register(SYS_nanosleep, sys_nanosleep);
    vt_syscall_register(SYS_ppoll, sys_ppoll);
    vt_syscall_register(SYS_pselect6, sys_pselect6);
    vt_syscall_register(SYS_epoll_pwait, sys_epoll_pwait);
#ifdef SYS_epoll_pwait2
    vt_syscall_register(SYS_epoll_pwait2, sys_epoll_pwait2);
#endif
#ifdef SYS_poll
    vt_syscall_register(SYS_poll, sys_poll);
#endif
#ifdef SYS_select
    vt_syscall_register(SYS_select, sys_select);
#endif
#ifdef SYS_epoll_wait
    vt_syscall_register(SYS_epoll_wait, sys_epoll_wait);
#endif
#ifdef SYS_gettimeofday
    vt_syscall_register(SYS_gettimeofday, sys_gettimeofday);
#endif
#ifdef SYS_time
    vt_syscall_register(SYS_time, sys_time);
#endif
}
