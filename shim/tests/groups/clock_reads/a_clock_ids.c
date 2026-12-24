/* Group clock reads: every clock id, the offset across a jump, agreement of
 * the read functions, errno, the syscall() forward. */
#include "vt_test.h"

#include <sys/time.h>
#include <sys/timeb.h>

static int64_t rd(clockid_t c) { return t_virt_ns(c); }

int main(void)
{
    T_BEGIN("clock ids");
    const struct vt_page *pg = t_page();
    int64_t off = pg->rt_offset_ns;
    int64_t real_mono = t_real_ns();

    /* one virtual timeline for the MONOTONIC family, starting at the real monotonic of clock start */
    int64_t m0 = rd(CLOCK_MONOTONIC), m1 = rd(CLOCK_MONOTONIC_RAW), m2 = rd(CLOCK_MONOTONIC_COARSE), m3 = rd(CLOCK_BOOTTIME);
    CHECK(m0 <= m1 && m1 <= m2 && m2 <= m3 && m3 - m0 < 50 * T_MS, "monotonic family: %lld %lld %lld %lld",
          (long long)m0, (long long)m1, (long long)m2, (long long)m3);
    CHECK(m0 <= real_mono + 60 * T_S, "virtual MONOTONIC %lld is far from the real one %lld", (long long)m0, (long long)real_mono);

    /* REALTIME family = MONOTONIC + rt_offset */
    int64_t a = rd(CLOCK_MONOTONIC), r0 = rd(CLOCK_REALTIME), r1 = rd(CLOCK_REALTIME_COARSE), b = rd(CLOCK_MONOTONIC);
    CHECK(r0 >= a + off && r1 >= r0 && r1 <= b + off, "realtime family is not MONOTONIC + rt_offset");
    /* the sim clock of the suite starts on 2026-04-01T09:00:00Z; the real date differs */
    CHECK(r0 >= 1775034000LL * T_S && r0 < (1775034000LL + 3600) * T_S, "virtual REALTIME is %lld s", (long long)(r0 / T_S));

    /* TAI = virtual realtime + (real TAI - real REALTIME) */
    int64_t tai_off = vt_real_clock_ns(CLOCK_TAI) - vt_real_clock_ns(CLOCK_REALTIME);
    int64_t tai = rd(CLOCK_TAI), r2 = rd(CLOCK_REALTIME);
    CHECK(llabs((tai - r2) - tai_off) < 50 * T_MS, "TAI offset %lld, real %lld", (long long)(tai - r2), (long long)tai_off);

    /* CPU-time clocks, clock_getres and unknown ids are real */
    struct timespec ts;
    CHECK(clock_gettime(CLOCK_PROCESS_CPUTIME_ID, &ts) == 0 && ts.tv_sec < 60, "process cputime");
    CHECK(clock_gettime(CLOCK_THREAD_CPUTIME_ID, &ts) == 0 && ts.tv_sec < 60, "thread cputime");
    CHECK(clock_getres(CLOCK_MONOTONIC, &ts) == 0 && ts.tv_sec == 0, "clock_getres");
    errno = 0;
    CHECK(clock_gettime((clockid_t)12345, &ts) == -1 && errno == EINVAL, "bad clock id: errno %d", errno);

    /* errno is untouched on success */
    errno = 4242;
    clock_gettime(CLOCK_REALTIME, &ts);
    (void)time(NULL);
    CHECK(errno == 4242, "a clock read changed errno to %d", errno);

    /* time, gettimeofday, timespec_get, ftime agree with clock_gettime(REALTIME) */
    struct timeval tv;
    struct timespec tg;
    struct timeb tb;
    int64_t c0 = rd(CLOCK_REALTIME);
    time_t t = time(NULL), t2;
    CHECK(gettimeofday(&tv, NULL) == 0, "gettimeofday");
    CHECK(timespec_get(&tg, TIME_UTC) == TIME_UTC, "timespec_get");
#pragma GCC diagnostic push
#pragma GCC diagnostic ignored "-Wdeprecated-declarations"
    CHECK(ftime(&tb) == 0, "ftime");
#pragma GCC diagnostic pop
    time(&t2);
    int64_t c1 = rd(CLOCK_REALTIME);
    int64_t g = (int64_t)tv.tv_sec * T_S + tv.tv_usec * 1000, s = (int64_t)tg.tv_sec * T_S + tg.tv_nsec;
    int64_t f = (int64_t)tb.time * T_S + tb.millitm * T_MS;
    CHECK(t >= c0 / T_S && t <= c1 / T_S && t2 >= t && t2 <= c1 / T_S, "time() = %lld outside [%lld, %lld]",
          (long long)t, (long long)(c0 / T_S), (long long)(c1 / T_S));
    CHECK(g >= c0 - 1000 && g <= c1, "gettimeofday disagrees");
    CHECK(s >= c0 && s <= c1, "timespec_get disagrees");
    CHECK(f >= c0 - T_MS && f <= c1, "ftime disagrees");

    /* syscall(SYS_clock_gettime) is forwarded to the wrapper */
    int64_t s0 = rd(CLOCK_REALTIME);
    CHECK(syscall(SYS_clock_gettime, CLOCK_REALTIME, &ts) == 0, "syscall(SYS_clock_gettime)");
    int64_t sv = (int64_t)ts.tv_sec * T_S + ts.tv_nsec, s1 = rd(CLOCK_REALTIME);
    CHECK(sv >= s0 && sv <= s1, "syscall(SYS_clock_gettime) returned real time");
#ifdef SYS_gettimeofday
    CHECK(syscall(SYS_gettimeofday, &tv, NULL) == 0 && tv.tv_sec >= s0 / T_S && tv.tv_sec <= s1 / T_S + 1,
          "syscall(SYS_gettimeofday)");
#endif
#ifdef SYS_time
    CHECK(syscall(SYS_time, NULL) >= s0 / T_S && syscall(SYS_time, NULL) <= s1 / T_S + 1, "syscall(SYS_time)");
#endif
    /* a number nobody registered still works through the wrapper */
    CHECK(syscall(SYS_getpid) == getpid(), "syscall(SYS_getpid)");
    errno = 0;
    CHECK(syscall(SYS_close, -1) == -1 && errno == EBADF, "syscall error convention: errno %d", errno);

    /* REALTIME - MONOTONIC is constant across a jump */
    uint32_t epoch0 = pg->epoch;
    int64_t before = rd(CLOCK_MONOTONIC);
    struct timespec hour = { 3600, 0 };
    int64_t real0 = t_real_ns();
    CHECK(nanosleep(&hour, NULL) == 0, "nanosleep(3600 s)");
    int64_t real1 = t_real_ns(), after = rd(CLOCK_MONOTONIC);
    CHECK(after - before >= 3600 * T_S && real1 - real0 < 2 * T_S * t_slack(), "no jump: virtual %lld ms, real %lld ms",
          (long long)((after - before) / T_MS), (long long)((real1 - real0) / T_MS));
    CHECK(pg->epoch != epoch0 && pg->rt_offset_ns == off, "page after the jump: epoch %u -> %u", epoch0, pg->epoch);
    a = rd(CLOCK_MONOTONIC); r0 = rd(CLOCK_REALTIME); b = rd(CLOCK_MONOTONIC);
    CHECK(r0 >= a + off && r0 <= b + off, "REALTIME - MONOTONIC changed across the jump");

    return T_END();
}
