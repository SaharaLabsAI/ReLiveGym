/* Shared by the thread_waits tests. */
#ifndef TW_H
#define TW_H
#include "vt_test.h"

static inline struct timespec abs_in(clockid_t clk, int64_t ns) { return t_ts(t_virt_ns(clk) + ns); }
static inline int64_t ns_of(const struct timespec *ts) { return (int64_t)ts->tv_sec * T_S + ts->tv_nsec; }

/* A sliced wait looks at the page after every slice, so it can end on its
 * own page read in the instant between the clock's page write and the jump
 * row (the row is written before the WAKE, not before the page). The row
 * that woke this thread is therefore awaited for a moment. */
static inline int tw_jump_row(long mark)
{
    int tid = (int)syscall(SYS_gettid);
    for (long i = 0; i < 500 * t_slack(); i++) {
        if (t_log_wakes(mark, tid, "jump") >= 1) return 1;
        t_real_sleep_ms(1);
    }
    return 0;
}

/* virtual elapsed in [d, d + 50 ms], real elapsed under 2 s, and a jump row that woke this thread */
#define TW_CHECK_SPAN(span, d_ns, what) do { \
        T_CHECK_SPAN(span, d_ns, 0, what); \
        CHECK(tw_jump_row((span).mark), "%s: no jump row woke tid %d", (what), (int)syscall(SYS_gettid)); \
    } while (0)

#endif
