/* Shared by the tests of group timers.
 *
 * Every program runs twice: against a clock that advances by jumps (rate
 * 1/1000000) and, with the argument `flow`, against a clock in real mode
 * (rate 1/1, no jumps), where a timer expires through the page rate. Under
 * flow the durations are short, because they are waited out in real time. */
#ifndef TIMERS_TEST_H
#define TIMERS_TEST_H
#include "vt_test.h"

#include <dirent.h>
#include <sys/time.h>

static int g_flow;

static inline void tm_args(int argc, char **argv) { g_flow = argc > 1 && strcmp(argv[1], "flow") == 0; }

/* allowed lateness of an expiry in virtual time */
static inline int64_t tm_tol(void) { return g_flow ? 50 * T_MS * t_slack() : 50 * T_MS; }

static inline int tm_tid(void) { return (int)syscall(SYS_gettid); }

/* Number of threads of this process; *other = a tid that is not the caller's. */
static inline int tm_threads(int *other)
{
    DIR *d = opendir("/proc/self/task");
    struct dirent *e;
    int n = 0, me = tm_tid();
    if (!d) return -1;
    while ((e = readdir(d)) != NULL) {
        if (e->d_name[0] < '0' || e->d_name[0] > '9') continue;
        n++;
        if (other && atoi(e->d_name) != me) *other = atoi(e->d_name);
    }
    closedir(d);
    return n;
}

/* An expiry seen at virtual time `at` was due at `due`: never early, at most `tol` late. */
#define TM_CHECK_AT(at, due, tol, what) \
    CHECK((at) >= (due) && (at) <= (due) + (tol), "%s: fired at %+lld us, due at %+lld us", (what), \
          (long long)((at) / 1000), (long long)((due) / 1000))

/* Wait until *counter reaches n. `sig` must be blocked by the caller, so no signal is lost. */
static inline void tm_wait(const volatile int *counter, int n)
{
    sigset_t none;
    sigemptyset(&none);
    while (*counter < n) sigsuspend(&none);
}

static inline void tm_block(int sig)
{
    sigset_t s;
    sigemptyset(&s);
    sigaddset(&s, sig);
    sigprocmask(SIG_BLOCK, &s, NULL);
}

static inline void tm_unblock(int sig)
{
    sigset_t s;
    sigemptyset(&s);
    sigaddset(&s, sig);
    sigprocmask(SIG_UNBLOCK, &s, NULL);
}

static inline int64_t tv_ns(const struct timeval *tv) { return (int64_t)tv->tv_sec * T_S + (int64_t)tv->tv_usec * 1000; }
static inline int64_t ts_ns(const struct timespec *ts) { return (int64_t)ts->tv_sec * T_S + ts->tv_nsec; }

#endif
