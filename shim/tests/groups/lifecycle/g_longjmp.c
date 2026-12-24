/* Group lifecycle: a timed wait left by a non-local jump from a signal
 * handler (the alarm + sigsetjmp timeout idiom of older C programs).
 *
 *   g_longjmp [sig|plain|under]     which pair: sigsetjmp/siglongjmp (default),
 *                                   setjmp/longjmp, _setjmp/_longjmp
 *
 * The wait never reaches its end inside the shim, so the jump itself has to
 * withdraw it: the library interposes the longjmp family. Checked:
 *   - after the jump nothing is registered: an idle process does not see
 *     virtual time move to the abandoned deadline, not at once and not after
 *     a later wait of the same thread (the old code registered the dead wait
 *     again after every wait);
 *   - once that deadline has passed, a sleeper on another thread is not held
 *     up for an ack timeout, and no WAKE for the dead wait ever arrives;
 *   - the thread is not left asynchronously cancellable;
 *   - a jump that stays inside the handler leaves the interrupted wait alive:
 *     a sleep ends with EINTR as after any handler, a condition wait still
 *     ends at its deadline, by the clock.
 * g_longjmp_chk.c is the same program built with _FORTIFY_SOURCE=2, where all
 * three names become __longjmp_chk. */
#include "lifecycle.h"

#include <poll.h>
#include <pthread.h>
#include <setjmp.h>

static int g_mode;                              /* 0 sig, 1 plain, 2 underscore */
static sigjmp_buf g_sjb;
static jmp_buf g_jb, g_inner;
static pthread_t g_main;
static uint64_t g_base;
static volatile sig_atomic_t g_armed, g_inside;
static int g_ran, g_release;

static void on_usr1(int sig)
{
    (void)sig;
    if (g_inside) {                             /* a jump that does not leave the wait */
        if (g_mode == 2 ? _setjmp(g_inner) == 0 : setjmp(g_inner) == 0) {
            if (g_mode == 2) _longjmp(g_inner, 1);
            longjmp(g_inner, 1);
        }
        __atomic_store_n(&g_ran, 1, __ATOMIC_RELEASE);
        return;
    }
    if (!g_armed) return;                       /* a second signal: the wait is gone already */
    g_armed = 0;
    __atomic_store_n(&g_ran, 1, __ATOMIC_RELEASE);
    if (g_mode == 0) siglongjmp(g_sjb, 1);
    if (g_mode == 1) longjmp(g_jb, 1);
    _longjmp(g_jb, 1);
}

/* SIGUSR1 to the main thread once its wait is registered, again every 30 ms
 * until the handler ran; then, if asked, the hold is released (after the
 * time of a few slices) */
static void *kicker(void *arg)
{
    (void)arg;
    t_wait_registered(g_base, 1);
    while (!__atomic_load_n(&g_ran, __ATOMIC_ACQUIRE)) {
        pthread_kill(g_main, SIGUSR1);
        t_real_sleep_ms(30);
    }
    if (g_release) {
        t_real_sleep_ms(50);
        t_clockctl("release", "longjmp");
    }
    return NULL;
}
static pthread_t kick(int release)
{
    pthread_t th;
    g_base = t_stats()->waits;
    g_release = release;
    __atomic_store_n(&g_ran, 0, __ATOMIC_RELEASE);
    pthread_create(&th, NULL, kicker, NULL);
    return th;
}

static void *sleep_30s(void *arg)
{
    struct t_span sp = t_start();
    struct timespec ts = { 30, 0 };
    (void)arg;
    CHECK(nanosleep(&ts, NULL) == 0, "nanosleep on the second thread");
    T_CHECK_SPAN(sp, 30 * T_S, 1, "a sleeper on another thread after the abandoned deadline passed");
    return NULL;
}

/* idle for `ms` of real time (nothing registered): how far did virtual time move? */
static int64_t idle_virtual(long ms)
{
    int64_t v0 = t_virt_ns(CLOCK_MONOTONIC);
    t_real_sleep_ms(ms);
    return t_virt_ns(CLOCK_MONOTONIC) - v0;
}

int main(int argc, char **argv)
{
    g_mode = argc > 1 && strcmp(argv[1], "plain") == 0 ? 1 : argc > 1 && strcmp(argv[1], "under") == 0 ? 2 : 0;
    T_BEGIN(g_mode == 0 ? "wait left by siglongjmp" : g_mode == 1 ? "wait left by longjmp" : "wait left by _longjmp");
    g_main = pthread_self();
    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = on_usr1;
    sigaction(SIGUSR1, &sa, NULL);
    sigset_t usr1;
    sigemptyset(&usr1);
    sigaddset(&usr1, SIGUSR1);
    pthread_t th;
    volatile int jumped = 0;
    int64_t moved;
    int type = -1;

    /* ---- poll(NULL, 0, 5000 s) left by a jump out of the handler, under a hold ---- */
    CHECK(t_clockctl("hold", "longjmp") == 0, "clockctl hold");
    int64_t v0 = t_virt_ns(CLOCK_MONOTONIC);
    g_armed = 1;
    th = kick(0);
    if (g_mode == 0 ? sigsetjmp(g_sjb, 1) == 0 : g_mode == 1 ? setjmp(g_jb) == 0 : _setjmp(g_jb) == 0) {
        int r = poll(NULL, 0, 5000 * 1000);
        CHECK(0, "poll returned %d (errno %d): the handler did not jump", r, errno);
    } else {
        jumped = 1;
    }
    pthread_join(th, NULL);
    pthread_sigmask(SIG_UNBLOCK, &usr1, NULL);  /* setjmp and _setjmp do not put the mask back */
    CHECK(jumped, "no jump");
    pthread_setcanceltype(PTHREAD_CANCEL_DEFERRED, &type);
    CHECK(type == PTHREAD_CANCEL_DEFERRED, "the thread was left asynchronously cancellable");
    CHECK(t_stats()->waits == g_base + 1, "the poll made %llu registrations", (unsigned long long)(t_stats()->waits - g_base));

    CHECK(t_clockctl("release", "longjmp") == 0, "clockctl release");
    moved = idle_virtual(300);
    CHECK(moved < T_S, "idle after the jump: virtual time moved %lld ms (the abandoned poll is still registered)",
          (long long)(moved / T_MS));

    /* a later wait of this thread must not register the dead one again */
    struct t_span sp = t_start();
    struct timespec ts = { 2, 0 };
    CHECK(nanosleep(&ts, NULL) == 0, "nanosleep after the jump");
    T_CHECK_SPAN(sp, 2 * T_S, 1, "sleep after the jump");
    moved = idle_virtual(300);
    CHECK(moved < T_S, "idle after a later wait: virtual time moved %lld ms (the dead poll was registered again)",
          (long long)(moved / T_MS));
    CHECK(t_virt_ns(CLOCK_MONOTONIC) - v0 < 100 * T_S, "virtual time is %lld s past the start",
          (long long)((t_virt_ns(CLOCK_MONOTONIC) - v0) / T_S));

    /* past the abandoned deadline: nobody is woken for it, nobody waits for its acknowledgement */
    sp = t_start();
    ts.tv_sec = 6000;
    CHECK(nanosleep(&ts, NULL) == 0, "nanosleep past the abandoned deadline");
    T_CHECK_SPAN(sp, 6000 * T_S, 1, "sleep past the abandoned deadline");
    pthread_create(&th, NULL, sleep_30s, NULL);
    pthread_join(th, NULL);                     /* this thread is idle meanwhile */
    sp = t_start();
    ts.tv_sec = 1;
    CHECK(nanosleep(&ts, NULL) == 0, "nanosleep");      /* reads whatever the clock sent this thread meanwhile */
    T_CHECK_SPAN(sp, T_S, 1, "last sleep");
    CHECK(t_stats()->stale_wakes == 0, "%llu WAKEs for a wait nobody is in", (unsigned long long)t_stats()->stale_wakes);

    /* ---- a jump that stays inside the handler: the interrupted wait goes on ---- */
    g_inside = 1;
    CHECK(t_clockctl("hold", "longjmp") == 0, "clockctl hold");
    struct timespec rem = { -1, -1 };
    ts.tv_sec = 1000;
    th = kick(0);
    errno = 0;
    CHECK(nanosleep(&ts, &rem) == -1 && errno == EINTR, "nanosleep with a handler that jumps inside itself: errno %d", errno);
    CHECK(rem.tv_sec == 999 || (rem.tv_sec == 1000 && rem.tv_nsec == 0), "remainder %lld.%09ld", (long long)rem.tv_sec, rem.tv_nsec);
    pthread_join(th, NULL);
    pthread_setcanceltype(PTHREAD_CANCEL_DEFERRED, &type);
    CHECK(type == PTHREAD_CANCEL_DEFERRED, "asynchronously cancellable after a jump inside the handler");

    /* A condition wait is not interrupted by the handler. The jump inside it withdrew the
     * registration; the next slice registers again, so after the release the clock jumps to
     * the deadline. (Without that the wait would sit at the creep.) */
    pthread_mutex_t mu = PTHREAD_MUTEX_INITIALIZER;
    pthread_cond_t cv = PTHREAD_COND_INITIALIZER;
    struct timespec abs = t_ts(t_virt_ns(CLOCK_REALTIME) + 10 * T_S);
    int rc;
    v0 = t_virt_ns(CLOCK_MONOTONIC);
    int64_t r0 = t_real_ns();
    pthread_mutex_lock(&mu);
    th = kick(1);
    while ((rc = pthread_cond_timedwait(&cv, &mu, &abs)) == 0) { }
    pthread_mutex_unlock(&mu);
    pthread_join(th, NULL);
    CHECK(rc == ETIMEDOUT, "pthread_cond_timedwait returned %d", rc);
    int64_t v_el = t_virt_ns(CLOCK_MONOTONIC) - v0;
    CHECK(v_el >= 10 * T_S && v_el <= 10 * T_S + 50 * T_MS, "the condition wait took %lld ms of virtual time", (long long)(v_el / T_MS));
    CHECK(t_real_ns() - r0 < 4 * T_S * t_slack(), "the condition wait took %lld ms of real time", (long long)((t_real_ns() - r0) / T_MS));

    CHECK(t_stats()->fallback_waits == 0, "fallback_waits %llu", (unsigned long long)t_stats()->fallback_waits);
    return T_END();
}
