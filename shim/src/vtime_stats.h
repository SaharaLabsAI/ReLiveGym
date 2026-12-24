/* libvtime test hook. The only symbol of the library that is not
 * a libc interposer: `vtime_stats()` has default visibility, so a test finds
 * it with dlsym(RTLD_DEFAULT, "vtime_stats") when the library is preloaded. */
#ifndef VTIME_STATS_H
#define VTIME_STATS_H
#include <stdint.h>

struct vtime_stats {
    uint64_t waits;             /* registered waits (a WAIT was sent) */
    uint64_t fallback_waits;    /* waits timed in real time because the clock was unreachable */
    uint64_t reconnects;        /* connections re-opened in the middle of a wait */
    uint64_t stale_wakes;       /* messages discarded because their id was not the wait in progress */
    uint64_t seq_stuck;         /* page reads that fell back to the last good snapshot */
    uint64_t cond_clock_guess;  /* pthread_cond_timedwait calls whose clock was assumed (glibc outside 2.25-2.41) */
    uint32_t p2b;               /* build constant VT_P2B: 1 when explicit file times are interposed */
};

const struct vtime_stats *vtime_stats(void);
#endif
