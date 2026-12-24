/* Group flow, clock in real mode: the same code path with identity
 * parameters. nanosleep(300 ms) takes 300-400 ms of real time, is registered
 * like any wait, and virtual time equals real time. */
#include "vt_test.h"

int main(void)
{
    T_BEGIN("real mode");
    const struct vt_page *pg = t_page();
    CHECK(pg->mode == VT_MODE_VIRTUAL && pg->k_num == 1 && pg->k_den == 1, "real-mode page: mode %u rate %u/%u",
          pg->mode, pg->k_num, pg->k_den);
    int64_t skew = t_virt_ns(CLOCK_REALTIME) - vt_real_clock_ns(CLOCK_REALTIME);
    CHECK(llabs(skew) < 50 * T_MS, "virtual REALTIME is %lld ms from the real one", (long long)(skew / T_MS));
    skew = t_virt_ns(CLOCK_MONOTONIC) - t_real_ns();
    CHECK(llabs(skew) < 50 * T_MS, "virtual MONOTONIC is %lld ms from the real one", (long long)(skew / T_MS));

    uint64_t w0 = t_stats()->waits;
    int64_t r0 = t_real_ns(), v0 = t_virt_ns(CLOCK_MONOTONIC);
    struct timespec ts = { 0, 300000000 };
    CHECK(nanosleep(&ts, NULL) == 0, "nanosleep");
    int64_t r_el = t_real_ns() - r0, v_el = t_virt_ns(CLOCK_MONOTONIC) - v0;
    CHECK(r_el >= 300 * T_MS && r_el <= 400 * T_MS * t_slack(), "real elapsed %lld ms", (long long)(r_el / T_MS));
    CHECK(v_el >= 300 * T_MS && v_el <= 400 * T_MS * t_slack(), "virtual elapsed %lld ms", (long long)(v_el / T_MS));
    CHECK(t_stats()->waits == w0 + 1 && t_stats()->fallback_waits == 0, "the sleep was not registered");

    /* a hold changes nothing in real mode */
    CHECK(t_clockctl("hold", "real") == 0, "clockctl hold");
    r0 = t_real_ns();
    ts.tv_nsec = 100000000;
    CHECK(nanosleep(&ts, NULL) == 0, "nanosleep under a real-mode hold");
    r_el = t_real_ns() - r0;
    CHECK(r_el >= 100 * T_MS && r_el <= 200 * T_MS * t_slack(), "under a hold: real elapsed %lld ms", (long long)(r_el / T_MS));
    CHECK(t_clockctl("release", "real") == 0, "clockctl release");
    return T_END();
}
