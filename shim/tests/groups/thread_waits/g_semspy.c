// CFLAGS: -shared -fPIC
/* Group thread_waits: not a test program but a small library, preloaded
 * AFTER libvtime (LD_PRELOAD="libvtime.so g_semspy"). libvtime reaches the
 * real semaphore primitives through dlsym(RTLD_NEXT), which then finds these
 * definitions first: they count the call and pass it on to libc. g_sem_clock
 * reads the counters to see which primitive, on which real clock, a sliced
 * semaphore wait runs on. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <semaphore.h>
#include <time.h>

struct semspy_counts { unsigned long clockwait_mono, clockwait_other, timedwait; };
static struct semspy_counts g_counts;

__attribute__((visibility("default"))) const struct semspy_counts *semspy_counts(void) { return &g_counts; }

__attribute__((visibility("default"))) int sem_clockwait(sem_t *sem, clockid_t clk, const struct timespec *abs)
{
    static int (*real)(sem_t *, clockid_t, const struct timespec *);
    if (!real) real = (int (*)(sem_t *, clockid_t, const struct timespec *))dlsym(RTLD_NEXT, "sem_clockwait");
    __atomic_fetch_add(clk == CLOCK_MONOTONIC ? &g_counts.clockwait_mono : &g_counts.clockwait_other, 1, __ATOMIC_RELAXED);
    return real(sem, clk, abs);
}

__attribute__((visibility("default"))) int sem_timedwait(sem_t *sem, const struct timespec *abs)
{
    static int (*real)(sem_t *, const struct timespec *);
    if (!real) real = (int (*)(sem_t *, const struct timespec *))dlsym(RTLD_NEXT, "sem_timedwait");
    __atomic_fetch_add(&g_counts.timedwait, 1, __ATOMIC_RELAXED);
    return real(sem, abs);
}
