/* Group thread_waits: raw futex waits through syscall(), the way Rust std,
 * parking_lot and libstdc++ park. FUTEX_WAIT with a relative timeout,
 * FUTEX_WAIT_BITSET with an absolute deadline on MONOTONIC and (with
 * FUTEX_CLOCK_REALTIME) on REALTIME, private and shared: timeout at the
 * virtual deadline, EAGAIN, woken early, EINTR, and a wait without a timeout
 * passed through. */
#include "tw.h"

#include <linux/futex.h>
#include <pthread.h>

static uint32_t g_word;
static pthread_t g_main;
static uint64_t g_base;
static int g_done, g_waker_op;
static volatile int g_hits;

static long futex(uint32_t *uaddr, int op, uint32_t val, const struct timespec *tmo, uint32_t val3)
{
    return syscall(SYS_futex, uaddr, op, val, tmo, NULL, val3);
}

/* Rust std's futex_wait (library/std/src/sys/pal/unix/futex.rs): the
 * deadline is absolute on CLOCK_MONOTONIC, computed from the clock the
 * program sees. Returns 0 on a timeout, 1 otherwise. */
static int rust_futex_wait(uint32_t *word, uint32_t expected, int64_t timeout_ns)
{
    struct timespec ts = t_ts(t_virt_ns(CLOCK_MONOTONIC) + timeout_ns);
    for (;;) {
        if (__atomic_load_n(word, __ATOMIC_RELAXED) != expected) return 1;
        long r = syscall(SYS_futex, word, FUTEX_WAIT_BITSET | FUTEX_PRIVATE_FLAG, expected, &ts, NULL, ~0u);
        if (r < 0 && errno == ETIMEDOUT) return 0;
        if (r < 0 && errno == EINTR) continue;
        return 1;
    }
}

static void on_usr1(int sig) { (void)sig; g_hits++; }

/* change the word and wake, once the waiter is registered */
static void *waker(void *arg)
{
    (void)arg;
    t_wait_registered(g_base, 1);
    __atomic_store_n(&g_word, 1, __ATOMIC_RELEASE);
    futex(&g_word, g_waker_op, 1, NULL, 0);
    return NULL;
}

static void *kicker(void *arg)
{
    (void)arg;
    t_wait_registered(g_base, 1);
    while (!__atomic_load_n(&g_done, __ATOMIC_ACQUIRE)) {
        pthread_kill(g_main, SIGUSR1);
        t_real_sleep_ms(30);
    }
    return NULL;
}

/* a wait that is not registered: no timeout, or one beyond 2^53 ns (104 days) */
static const struct timespec *g_untimed_tmo;
static void *untimed_waiter(void *arg)
{
    long r = futex(&g_word, FUTEX_WAIT_PRIVATE, 0, g_untimed_tmo, 0);
    *(long *)arg = r < 0 ? -errno : r;
    __atomic_store_n(&g_done, 1, __ATOMIC_RELEASE);
    return NULL;
}

int main(void)
{
    T_BEGIN("futex waits");
    g_main = pthread_self();
    struct t_span sp;
    struct timespec ts;
    uint64_t w0 = t_stats()->waits;

    /* ---- timeout path ---- */
    sp = t_start(); ts = t_ts(30 * T_S); errno = 0;
    CHECK(futex(&g_word, FUTEX_WAIT, 0, &ts, 0) == -1 && errno == ETIMEDOUT, "FUTEX_WAIT: errno %d", errno);
    TW_CHECK_SPAN(sp, 30 * T_S, "FUTEX_WAIT 30 s");

    sp = t_start(); ts = t_ts(10 * T_S); errno = 0;
    CHECK(futex(&g_word, FUTEX_WAIT_PRIVATE, 0, &ts, 0) == -1 && errno == ETIMEDOUT, "FUTEX_WAIT_PRIVATE: errno %d", errno);
    TW_CHECK_SPAN(sp, 10 * T_S, "FUTEX_WAIT_PRIVATE 10 s");

    sp = t_start();
    CHECK(rust_futex_wait(&g_word, 0, 20 * T_S) == 0, "the Rust-style wait did not time out");
    TW_CHECK_SPAN(sp, 20 * T_S, "FUTEX_WAIT_BITSET|PRIVATE, absolute MONOTONIC, 20 s");

    sp = t_start(); ts = t_ts(t_virt_ns(CLOCK_REALTIME) + 10 * T_S); errno = 0;
    CHECK(futex(&g_word, FUTEX_WAIT_BITSET | FUTEX_CLOCK_REALTIME, 0, &ts, FUTEX_BITSET_MATCH_ANY) == -1 && errno == ETIMEDOUT,
          "FUTEX_WAIT_BITSET|CLOCK_REALTIME: errno %d", errno);
    CHECK(t_virt_ns(CLOCK_REALTIME) >= (int64_t)ts.tv_sec * T_S + ts.tv_nsec, "REALTIME deadline not reached");
    TW_CHECK_SPAN(sp, 10 * T_S, "FUTEX_WAIT_BITSET, absolute REALTIME, 10 s");
    CHECK(t_stats()->waits == w0 + 4, "4 waits made %llu registrations", (unsigned long long)(t_stats()->waits - w0));

    sp = t_start(); ts = t_ts(20 * T_MS);
    CHECK(futex(&g_word, FUTEX_WAIT_PRIVATE, 0, &ts, 0) == -1 && errno == ETIMEDOUT, "20 ms wait");
    T_CHECK_SPAN(sp, 20 * T_MS, 0, "FUTEX_WAIT 20 ms");

    /* ---- no registration ---- */
    w0 = t_stats()->waits;
    int64_t r0 = t_real_ns();
    ts = t_ts(10 * T_S); errno = 0;
    CHECK(futex(&g_word, FUTEX_WAIT, 7, &ts, 0) == -1 && errno == EAGAIN, "FUTEX_WAIT, other value: errno %d", errno);
    ts = t_ts(t_virt_ns(CLOCK_MONOTONIC) + 10 * T_S); errno = 0;
    CHECK(futex(&g_word, FUTEX_WAIT_BITSET_PRIVATE, 7, &ts, ~0u) == -1 && errno == EAGAIN, "FUTEX_WAIT_BITSET, other value: errno %d", errno);
    errno = 0;
    CHECK(futex(&g_word, FUTEX_WAIT_BITSET_PRIVATE, 0, &ts, 0) == -1 && errno == EINVAL, "empty bitset: errno %d", errno);
    ts = t_ts(t_virt_ns(CLOCK_MONOTONIC) - T_S); errno = 0;
    CHECK(futex(&g_word, FUTEX_WAIT_BITSET_PRIVATE, 0, &ts, ~0u) == -1 && errno == ETIMEDOUT, "deadline in the past: errno %d", errno);
    ts = t_ts(0); errno = 0;
    CHECK(futex(&g_word, FUTEX_WAIT, 0, &ts, 0) == -1 && errno == ETIMEDOUT, "zero timeout: errno %d", errno);
    ts.tv_sec = 1; ts.tv_nsec = 1000000000L; errno = 0;
    CHECK(futex(&g_word, FUTEX_WAIT, 0, &ts, 0) == -1 && errno == EINVAL, "invalid tv_nsec: errno %d", errno);
    CHECK(futex(&g_word, FUTEX_WAKE, 1, NULL, 0) == 0, "FUTEX_WAKE with nobody waiting");
    CHECK(t_stats()->waits == w0, "calls that must not register made %llu registrations",
          (unsigned long long)(t_stats()->waits - w0));
    CHECK(t_real_ns() - r0 < 500 * T_MS * t_slack(), "non-blocking forms blocked");

    /* ---- under a hold: woken early, EINTR, no timeout ---- */
    CHECK(t_clockctl("hold", "tw") == 0, "clockctl hold");
    int64_t v0 = t_virt_ns(CLOCK_MONOTONIC);
    pthread_t th;
    for (int i = 0; i < 3; i++) {
        g_word = 0;
        g_waker_op = i == 1 ? FUTEX_WAKE : FUTEX_WAKE_PRIVATE;
        g_base = t_stats()->waits;
        r0 = t_real_ns();
        pthread_create(&th, NULL, waker, NULL);
        if (i == 0) {
            CHECK(rust_futex_wait(&g_word, 0, 1000 * T_S) == 1, "Rust-style wait, woken: reported a timeout");
        } else {
            /* 0 when the wake found the waiter in a slice, EAGAIN when it fell between two */
            ts = t_ts(1000 * T_S); errno = 4242;
            long r = futex(&g_word, i == 1 ? FUTEX_WAIT : FUTEX_WAIT_PRIVATE, 0, &ts, 0);
            CHECK((r == 0 && errno == 4242) || (r == -1 && errno == EAGAIN), "FUTEX_WAIT, woken (%d): r %ld errno %d", i, r, errno);
        }
        CHECK(g_word == 1, "woken (%d) before the word changed", i);
        CHECK(t_real_ns() - r0 < 2 * T_S * t_slack(), "woken (%d): %lld ms of real time", i, (long long)((t_real_ns() - r0) / T_MS));
        pthread_join(th, NULL);
    }

    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = on_usr1;
    sa.sa_flags = SA_RESTART;                   /* a timed futex wait is not restarted, even so */
    sigaction(SIGUSR1, &sa, NULL);
    g_word = 0;
    g_base = t_stats()->waits;
    __atomic_store_n(&g_done, 0, __ATOMIC_RELEASE);
    pthread_create(&th, NULL, kicker, NULL);
    ts = t_ts(1000 * T_S); errno = 0;
    CHECK(futex(&g_word, FUTEX_WAIT_PRIVATE, 0, &ts, 0) == -1 && errno == EINTR, "FUTEX_WAIT under a signal: errno %d", errno);
    __atomic_store_n(&g_done, 1, __ATOMIC_RELEASE);
    pthread_join(th, NULL);
    CHECK(g_hits >= 1, "no signal handled");

    struct timespec far = t_ts(200 * 86400 * T_S);
    for (int k = 0; k < 2; k++) {
        long ur = 99;
        g_untimed_tmo = k ? &far : NULL;
        g_word = 0;
        w0 = t_stats()->waits;
        __atomic_store_n(&g_done, 0, __ATOMIC_RELEASE);
        pthread_create(&th, NULL, untimed_waiter, &ur);
        t_real_sleep_ms(20);
        __atomic_store_n(&g_word, 1, __ATOMIC_RELEASE);
        for (int i = 0; i < 5000 && !__atomic_load_n(&g_done, __ATOMIC_ACQUIRE); i++) {
            futex(&g_word, FUTEX_WAKE_PRIVATE, 1, NULL, 0);
            t_real_sleep_ms(1);
        }
        pthread_join(th, NULL);
        CHECK(ur == 0 || ur == -EAGAIN, "FUTEX_WAIT %s returned %ld", k ? "200 days long" : "without a timeout", ur);
        CHECK(t_stats()->waits == w0, "a FUTEX_WAIT %s was registered", k ? "200 days long" : "without a timeout");
    }

    CHECK(t_virt_ns(CLOCK_MONOTONIC) - v0 < T_S, "virtual time moved under the hold");
    CHECK(t_clockctl("release", "tw") == 0, "clockctl release");
    CHECK(t_stats()->fallback_waits == 0, "fallback_waits %llu", (unsigned long long)t_stats()->fallback_waits);
    return T_END();
}
