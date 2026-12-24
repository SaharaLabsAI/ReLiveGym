/* Group thread_waits: the slices of a registered semaphore wait run on real
 * CLOCK_MONOTONIC (sem_clockwait), whatever clock the caller's deadline is
 * on, so a step of the host's wall clock cannot stretch or cut a slice.
 * Run with the counting library preloaded after libvtime:
 *     LD_PRELOAD="libvtime.so g_semspy" g_sem_clock                          */
#include "tw.h"

#include <pthread.h>
#include <semaphore.h>

struct semspy_counts { unsigned long clockwait_mono, clockwait_other, timedwait; };
static const struct semspy_counts *(*g_spy)(void);
static sem_t g_sem;
static uint64_t g_base;

static void *poster(void *arg)
{
    (void)arg;
    t_wait_registered(g_base, 1);
    t_real_sleep_ms(25);                        /* a few slices pass first */
    sem_post(&g_sem);
    return NULL;
}

/* the real calls libvtime made since `c0` */
static void check_slices(const struct semspy_counts *c0, const char *what)
{
    struct semspy_counts c = *g_spy();
    CHECK(c.clockwait_mono > c0->clockwait_mono, "%s: no slice ran on sem_clockwait(CLOCK_MONOTONIC)", what);
    CHECK(c.timedwait == c0->timedwait, "%s: %lu slice(s) ran on sem_timedwait (real CLOCK_REALTIME)",
          what, c.timedwait - c0->timedwait);
    CHECK(c.clockwait_other == c0->clockwait_other, "%s: %lu slice(s) ran on sem_clockwait with another clock",
          what, c.clockwait_other - c0->clockwait_other);
}

int main(void)
{
    T_BEGIN("sem slices on CLOCK_MONOTONIC");
    g_spy = (const struct semspy_counts *(*)(void))dlsym(RTLD_DEFAULT, "semspy_counts");
    if (!g_spy) { fprintf(stderr, "g_sem_clock: the counting library is not preloaded after libvtime\n"); return 2; }
    sem_init(&g_sem, 0, 0);
    struct timespec abs;
    struct semspy_counts c0;
    struct t_span sp;

    /* timeout by a jump: deadline on virtual REALTIME, then on each clock of sem_clockwait */
    c0 = *g_spy(); sp = t_start(); abs = abs_in(CLOCK_REALTIME, 60 * T_S); errno = 0;
    CHECK(sem_timedwait(&g_sem, &abs) == -1 && errno == ETIMEDOUT, "sem_timedwait: errno %d", errno);
    TW_CHECK_SPAN(sp, 60 * T_S, "sem_timedwait 60 s");
    check_slices(&c0, "sem_timedwait");

    c0 = *g_spy(); sp = t_start(); abs = abs_in(CLOCK_REALTIME, 30 * T_S); errno = 0;
    CHECK(sem_clockwait(&g_sem, CLOCK_REALTIME, &abs) == -1 && errno == ETIMEDOUT, "sem_clockwait REALTIME: errno %d", errno);
    TW_CHECK_SPAN(sp, 30 * T_S, "sem_clockwait REALTIME 30 s");
    check_slices(&c0, "sem_clockwait REALTIME");

    c0 = *g_spy(); sp = t_start(); abs = abs_in(CLOCK_MONOTONIC, 30 * T_S); errno = 0;
    CHECK(sem_clockwait(&g_sem, CLOCK_MONOTONIC, &abs) == -1 && errno == ETIMEDOUT, "sem_clockwait MONOTONIC: errno %d", errno);
    TW_CHECK_SPAN(sp, 30 * T_S, "sem_clockwait MONOTONIC 30 s");
    check_slices(&c0, "sem_clockwait MONOTONIC");

    /* posted after a few slices under a hold: still no slice on the wall clock */
    CHECK(t_clockctl("hold", "tw") == 0, "clockctl hold");
    pthread_t th;
    g_base = t_stats()->waits;
    c0 = *g_spy();
    pthread_create(&th, NULL, poster, NULL);
    abs = abs_in(CLOCK_REALTIME, 1000 * T_S);
    CHECK(sem_timedwait(&g_sem, &abs) == 0, "posted under a hold: errno %d", errno);
    pthread_join(th, NULL);
    check_slices(&c0, "sem_timedwait posted early");
    CHECK(g_spy()->clockwait_mono - c0.clockwait_mono >= 2, "expected several slices before the post, saw %lu",
          g_spy()->clockwait_mono - c0.clockwait_mono);
    CHECK(t_clockctl("release", "tw") == 0, "clockctl release");

    CHECK(t_stats()->fallback_waits == 0, "fallback_waits %llu", (unsigned long long)t_stats()->fallback_waits);
    return T_END();
}
