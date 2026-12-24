/* Group sleeps: each wrapped sleep, relative and TIMER_ABSTIME on REALTIME,
 * MONOTONIC and BOOTTIME; argument edge cases; the syscall() forwards.
 * Rate 1/1000000: every sleep longer than the near threshold ends by a jump. */
#include "vt_test.h"

#include <threads.h>

extern int __nanosleep(const struct timespec *, struct timespec *);

static struct timespec abs_in(clockid_t clk, int64_t ns) { return t_ts(t_virt_ns(clk) + ns); }

int main(void)
{
    T_BEGIN("sleeps");
    struct t_span sp;
    struct timespec ts, rem;
    uint64_t w0 = t_stats()->waits;

    sp = t_start(); ts = t_ts(60 * T_S);
    CHECK(nanosleep(&ts, NULL) == 0, "nanosleep");
    T_CHECK_SPAN(sp, 60 * T_S, 1, "nanosleep 60 s");

    sp = t_start(); ts = t_ts(30 * T_S);
    CHECK(__nanosleep(&ts, &rem) == 0, "__nanosleep");
    T_CHECK_SPAN(sp, 30 * T_S, 1, "__nanosleep 30 s");

    sp = t_start();
    CHECK(sleep(7) == 0, "sleep");
    T_CHECK_SPAN(sp, 7 * T_S, 1, "sleep 7 s");

    sp = t_start();
    CHECK(usleep(500000) == 0, "usleep");
    T_CHECK_SPAN(sp, 500 * T_MS, 1, "usleep 500 ms");

    sp = t_start(); ts = t_ts(2 * T_S);
    CHECK(thrd_sleep(&ts, NULL) == 0, "thrd_sleep");
    T_CHECK_SPAN(sp, 2 * T_S, 1, "thrd_sleep 2 s");

    sp = t_start(); ts = t_ts(10 * T_S);
    CHECK(clock_nanosleep(CLOCK_MONOTONIC, 0, &ts, NULL) == 0, "clock_nanosleep relative");
    T_CHECK_SPAN(sp, 10 * T_S, 1, "clock_nanosleep relative 10 s");

    clockid_t clocks[] = { CLOCK_REALTIME, CLOCK_MONOTONIC, CLOCK_BOOTTIME };
    const char *names[] = { "abs REALTIME", "abs MONOTONIC", "abs BOOTTIME" };
    for (int i = 0; i < 3; i++) {
        sp = t_start(); ts = abs_in(clocks[i], 20 * T_S);
        int r = clock_nanosleep(clocks[i], TIMER_ABSTIME, &ts, NULL);
        CHECK(r == 0, "%s returned %d", names[i], r);
        CHECK(t_virt_ns(clocks[i]) >= (int64_t)ts.tv_sec * T_S + ts.tv_nsec, "%s returned before its deadline", names[i]);
        T_CHECK_SPAN(sp, 20 * T_S - 1 * T_MS, 1, names[i]);
    }
    CHECK(t_stats()->waits == w0 + 9, "9 sleeps made %llu registrations", (unsigned long long)(t_stats()->waits - w0));

    /* a short sleep ends by near-deadline flow or a jump, still on time */
    sp = t_start(); ts = t_ts(20 * T_MS);
    CHECK(nanosleep(&ts, NULL) == 0, "nanosleep 20 ms");
    T_CHECK_SPAN(sp, 20 * T_MS, 0, "nanosleep 20 ms");

    /* the syscall() forwards */
    sp = t_start(); ts = t_ts(5 * T_S);
    CHECK(syscall(SYS_nanosleep, &ts, NULL) == 0, "syscall(SYS_nanosleep)");
    T_CHECK_SPAN(sp, 5 * T_S, 1, "syscall(SYS_nanosleep)");
    sp = t_start(); ts = t_ts(5 * T_S);
    CHECK(syscall(SYS_clock_nanosleep, CLOCK_MONOTONIC, 0, &ts, NULL) == 0, "syscall(SYS_clock_nanosleep)");
    T_CHECK_SPAN(sp, 5 * T_S, 1, "syscall(SYS_clock_nanosleep)");
    errno = 0; ts.tv_sec = 1; ts.tv_nsec = 2000000000L;
    CHECK(syscall(SYS_clock_nanosleep, CLOCK_MONOTONIC, 0, &ts, NULL) == -1 && errno == EINVAL,
          "syscall(SYS_clock_nanosleep) error convention: errno %d", errno);

    /* no registration: zero, a deadline in the past, invalid arguments */
    w0 = t_stats()->waits;
    int64_t r0 = t_real_ns();
    ts = t_ts(0);
    CHECK(nanosleep(&ts, NULL) == 0, "nanosleep 0");
    CHECK(sleep(0) == 0 && usleep(0) == 0, "sleep(0), usleep(0)");
    ts = abs_in(CLOCK_REALTIME, -5 * T_S);
    CHECK(clock_nanosleep(CLOCK_REALTIME, TIMER_ABSTIME, &ts, NULL) == 0, "abs deadline in the past");
    ts.tv_sec = 1; ts.tv_nsec = 1000000000L;
    errno = 0;
    CHECK(nanosleep(&ts, NULL) == -1 && errno == EINVAL, "nanosleep invalid: errno %d", errno);
    errno = 77;
    CHECK(clock_nanosleep(CLOCK_MONOTONIC, 0, &ts, NULL) == EINVAL && errno == 77, "clock_nanosleep invalid");
    ts = t_ts(T_S);
    CHECK(clock_nanosleep(CLOCK_THREAD_CPUTIME_ID, 0, &ts, NULL) == EINVAL, "CLOCK_THREAD_CPUTIME_ID");
    CHECK(t_stats()->waits == w0, "calls that must not register made %llu registrations",
          (unsigned long long)(t_stats()->waits - w0));
    CHECK(t_real_ns() - r0 < 500 * T_MS * t_slack(), "non-blocking forms blocked");

    /* errno is preserved by a successful sleep */
    errno = 4242; ts = t_ts(T_S);
    nanosleep(&ts, NULL);
    CHECK(errno == 4242, "nanosleep changed errno to %d", errno);

    CHECK(t_stats()->fallback_waits == 0, "fallback_waits %llu", (unsigned long long)t_stats()->fallback_waits);
    return T_END();
}
