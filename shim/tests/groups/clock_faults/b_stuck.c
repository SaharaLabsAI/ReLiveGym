/* Group clock_faults: a page left mid-write (its seq stays odd), as a clock
 * killed inside its write section leaves it. This program writes the page
 * itself while the clock is stopped. The first read waits the 100 ms bound
 * and takes the last good snapshot; while the page shows the same odd seq,
 * later reads take it at once instead of spinning again. A readable page ends
 * that. The page is restored before the clock continues. */
#include "vt_test.h"

#define READS 200

int main(void)
{
    T_BEGIN("stuck page: one bound per process, not per read");
    int fd = open(VT_PAGE_PATH, O_RDWR | O_CLOEXEC);
    if (fd < 0) { perror("open page for writing"); return 2; }
    struct vt_page *wp = mmap(NULL, VT_PAGE_SIZE, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (wp == MAP_FAILED) { perror("mmap"); return 2; }
    uint32_t saved = 0;
    for (int i = 0; ; i++) {                    /* stop the clock outside a write section */
        if (t_clock_freeze() != 0) { fprintf(stderr, "cannot stop the clock process\n"); return 2; }
        saved = __atomic_load_n(&wp->seq, __ATOMIC_SEQ_CST);
        if (!(saved & 1) || i >= 20) break;
        t_clock_thaw();
        t_real_sleep_ms(5);
    }
    int64_t good = t_virt_ns(CLOCK_REALTIME);
    uint64_t stuck0 = t_stats()->seq_stuck;
    __atomic_store_n(&wp->seq, saved + 1, __ATOMIC_SEQ_CST);        /* odd, and stays odd */

    int64_t t0 = t_real_ns();
    int64_t v = t_virt_ns(CLOCK_REALTIME);
    int64_t first = t_real_ns() - t0;
    CHECK(v >= good && v - good < T_S, "the first read gave %lld, the last good one %lld", (long long)v, (long long)good);
    CHECK(first >= 100 * T_MS && first < 1000 * T_MS * t_slack(), "the first read took %lld ms", (long long)(first / T_MS));
    t0 = t_real_ns();
    int64_t last = v;
    for (int i = 0; i < READS; i++) {
        int64_t x = t_virt_ns(CLOCK_REALTIME);
        CHECK(x >= last, "read %d went back: %lld < %lld", i, (long long)x, (long long)last);
        last = x;
    }
    int64_t rest = t_real_ns() - t0;
    CHECK(rest < 50 * T_MS * t_slack(), "%d more reads took %lld ms", READS, (long long)(rest / T_MS));
    CHECK(t_stats()->seq_stuck == stuck0 + 1 + READS, "seq_stuck %llu -> %llu", (unsigned long long)stuck0,
          (unsigned long long)t_stats()->seq_stuck);

    __atomic_store_n(&wp->seq, saved, __ATOMIC_SEQ_CST);            /* readable again, as it was */
    uint64_t stuck1 = t_stats()->seq_stuck;
    t0 = t_real_ns();
    v = t_virt_ns(CLOCK_REALTIME);
    CHECK(t_real_ns() - t0 < 20 * T_MS * t_slack(), "a read of the readable page took %lld ms",
          (long long)((t_real_ns() - t0) / T_MS));
    CHECK(t_stats()->seq_stuck == stuck1, "seq_stuck moved on a readable page");
    t_clock_thaw();
    return T_END();
}
