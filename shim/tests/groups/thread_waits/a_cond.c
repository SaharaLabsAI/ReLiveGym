/* Group thread_waits: condition variables. pthread_cond_timedwait on a
 * REALTIME (default) and a CLOCK_MONOTONIC-attribute variable,
 * pthread_cond_clockwait on both clocks, cnd_timedwait.
 * Timeout path: the wait returns only when virtual time reached the deadline
 * (rate 1/1000000: by a jump). Signalled path, under a hold: it returns 0 at
 * once and virtual time has not moved. */
#include "tw.h"

#include <pthread.h>
#include <threads.h>

static pthread_mutex_t g_mu = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t g_rt = PTHREAD_COND_INITIALIZER;      /* default: CLOCK_REALTIME */
static pthread_cond_t g_mono;                               /* attribute CLOCK_MONOTONIC */
static cnd_t g_cnd;
static mtx_t g_mtx;

static void p_lock(void) { pthread_mutex_lock(&g_mu); }
static void p_unlock(void) { pthread_mutex_unlock(&g_mu); }
static void c_lock(void) { mtx_lock(&g_mtx); }
static void c_unlock(void) { mtx_unlock(&g_mtx); }
static void sig_rt(void) { pthread_cond_signal(&g_rt); }
static void sig_mono(void) { pthread_cond_signal(&g_mono); }
static void sig_cnd(void) { cnd_signal(&g_cnd); }

static int w_timed_rt(const struct timespec *abs) { return pthread_cond_timedwait(&g_rt, &g_mu, abs); }
static int w_timed_mono(const struct timespec *abs) { return pthread_cond_timedwait(&g_mono, &g_mu, abs); }
/* an explicit clock wins over the attribute of the variable */
static int w_clock_mono(const struct timespec *abs) { return pthread_cond_clockwait(&g_rt, &g_mu, CLOCK_MONOTONIC, abs); }
static int w_clock_rt(const struct timespec *abs) { return pthread_cond_clockwait(&g_mono, &g_mu, CLOCK_REALTIME, abs); }
static int w_cnd(const struct timespec *abs)
{
    int r = cnd_timedwait(&g_cnd, &g_mtx, abs);
    return r == thrd_success ? 0 : r == thrd_timedout ? ETIMEDOUT : -1;
}

static const struct kase {
    const char *name;
    clockid_t clk;                              /* the clock the deadline is on */
    int64_t d;                                  /* timeout of the timeout test */
    int (*wait)(const struct timespec *abs);    /* 0, ETIMEDOUT, or something else */
    void (*lock)(void), (*unlock)(void), (*signal)(void);
} g_cases[] = {
    { "pthread_cond_timedwait, REALTIME cond", CLOCK_REALTIME, 60 * T_S, w_timed_rt, p_lock, p_unlock, sig_rt },
    { "pthread_cond_timedwait, MONOTONIC cond", CLOCK_MONOTONIC, 30 * T_S, w_timed_mono, p_lock, p_unlock, sig_mono },
    { "pthread_cond_clockwait(CLOCK_MONOTONIC)", CLOCK_MONOTONIC, 20 * T_S, w_clock_mono, p_lock, p_unlock, sig_rt },
    { "pthread_cond_clockwait(CLOCK_REALTIME)", CLOCK_REALTIME, 10 * T_S, w_clock_rt, p_lock, p_unlock, sig_mono },
    { "cnd_timedwait", CLOCK_REALTIME, 5 * T_S, w_cnd, c_lock, c_unlock, sig_cnd },
};
#define NCASES (int)(sizeof g_cases / sizeof g_cases[0])


static const struct kase *g_k;
static int g_flag;
static uint64_t g_base;

static void *signaller(void *arg)
{
    (void)arg;
    t_wait_registered(g_base, 1);               /* the waiter is registered and in a slice */
    g_k->lock();
    g_flag = 1;
    g_k->signal();
    g_k->unlock();
    return NULL;
}

static void *bc_waiter(void *arg)
{
    struct timespec abs = abs_in(CLOCK_MONOTONIC, 1000 * T_S);
    int r = 0;
    pthread_mutex_lock(&g_mu);
    while (!g_flag && r == 0) r = pthread_cond_timedwait(&g_mono, &g_mu, &abs);
    pthread_mutex_unlock(&g_mu);
    *(int *)arg = r;
    return NULL;
}

int main(void)
{
    T_BEGIN("cond waits");
    pthread_condattr_t attr;
    pthread_condattr_init(&attr);
    pthread_condattr_setclock(&attr, CLOCK_MONOTONIC);
    pthread_cond_init(&g_mono, &attr);
    cnd_init(&g_cnd);
    mtx_init(&g_mtx, mtx_plain);

    /* ---- timeout path ---- */
    uint64_t w0 = t_stats()->waits;
    for (int i = 0; i < NCASES; i++) {
        const struct kase *k = &g_cases[i];
        k->lock();
        struct t_span sp = t_start();
        struct timespec abs = abs_in(k->clk, k->d);
        errno = 4242;
        int r = k->wait(&abs);
        CHECK(r == ETIMEDOUT, "%s returned %d", k->name, r);
        CHECK(errno == 4242, "%s changed errno to %d", k->name, errno);
        CHECK(t_virt_ns(k->clk) >= ns_of(&abs), "%s returned before its deadline", k->name);
        TW_CHECK_SPAN(sp, k->d, k->name);
        if (k->lock == p_lock) CHECK(pthread_mutex_trylock(&g_mu) == EBUSY, "%s: the mutex is not held on return", k->name);
        k->unlock();
    }
    CHECK(t_stats()->waits == w0 + NCASES, "%d waits made %llu registrations", NCASES,
          (unsigned long long)(t_stats()->waits - w0));

    /* a short wait ends by near-deadline flow or a jump, still on time */
    p_lock();
    struct t_span sp = t_start();
    struct timespec abs = abs_in(CLOCK_MONOTONIC, 20 * T_MS);
    CHECK(pthread_cond_timedwait(&g_mono, &g_mu, &abs) == ETIMEDOUT, "20 ms wait");
    T_CHECK_SPAN(sp, 20 * T_MS, 0, "pthread_cond_timedwait 20 ms");

    /* ---- no registration: a deadline in the past, invalid arguments ---- */
    w0 = t_stats()->waits;
    int64_t r0 = t_real_ns();
    abs = abs_in(CLOCK_REALTIME, -5 * T_S);
    CHECK(pthread_cond_timedwait(&g_rt, &g_mu, &abs) == ETIMEDOUT, "deadline in the past");
    CHECK(pthread_mutex_trylock(&g_mu) == EBUSY, "deadline in the past: the mutex is not held on return");
    abs = abs_in(CLOCK_MONOTONIC, -1);
    CHECK(pthread_cond_clockwait(&g_rt, &g_mu, CLOCK_MONOTONIC, &abs) == ETIMEDOUT, "clockwait, deadline in the past");
    abs = abs_in(CLOCK_REALTIME, 5 * T_S);
    abs.tv_nsec = 1000000000L;
    CHECK(pthread_cond_timedwait(&g_rt, &g_mu, &abs) == EINVAL, "invalid tv_nsec");
    abs = abs_in(CLOCK_REALTIME, 5 * T_S);
    CHECK(pthread_cond_clockwait(&g_rt, &g_mu, CLOCK_PROCESS_CPUTIME_ID, &abs) == EINVAL, "clockwait on a CPU clock");
    CHECK(t_stats()->waits == w0, "calls that must not register made %llu registrations",
          (unsigned long long)(t_stats()->waits - w0));
    CHECK(t_real_ns() - r0 < 500 * T_MS * t_slack(), "non-blocking forms blocked");
    p_unlock();

    /* ---- signalled path, under a hold: virtual time cannot reach the deadline ---- */
    CHECK(t_clockctl("hold", "tw") == 0, "clockctl hold");
    for (int i = 0; i < NCASES; i++) {
        const struct kase *k = &g_cases[i];
        pthread_t th;
        g_k = k;
        g_flag = 0;
        g_base = t_stats()->waits;
        pthread_create(&th, NULL, signaller, NULL);
        k->lock();
        int64_t v0 = t_virt_ns(CLOCK_MONOTONIC);
        r0 = t_real_ns();
        abs = abs_in(k->clk, 1000 * T_S);
        int r = 0;
        while (!g_flag && r == 0) r = k->wait(&abs);
        CHECK(r == 0 && g_flag, "%s, signalled: returned %d, flag %d", k->name, r, g_flag);
        k->unlock();
        pthread_join(th, NULL);
        CHECK(t_real_ns() - r0 < 2 * T_S * t_slack(), "%s, signalled: %lld ms of real time", k->name,
              (long long)((t_real_ns() - r0) / T_MS));
        CHECK(t_virt_ns(CLOCK_MONOTONIC) - v0 < T_S, "%s, signalled: virtual time moved", k->name);
    }

    /* broadcast wakes two waiters */
    pthread_t a, b;
    int ra = -1, rb = -1;
    g_flag = 0;
    g_base = t_stats()->waits;
    r0 = t_real_ns();
    pthread_create(&a, NULL, bc_waiter, &ra);
    pthread_create(&b, NULL, bc_waiter, &rb);
    t_wait_registered(g_base, 2);
    p_lock();
    g_flag = 1;
    pthread_cond_broadcast(&g_mono);
    p_unlock();
    pthread_join(a, NULL);
    pthread_join(b, NULL);
    CHECK(ra == 0 && rb == 0, "broadcast: waiters returned %d and %d", ra, rb);
    CHECK(t_real_ns() - r0 < 2 * T_S * t_slack(), "broadcast: %lld ms of real time", (long long)((t_real_ns() - r0) / T_MS));
    CHECK(t_clockctl("release", "tw") == 0, "clockctl release");

    CHECK(t_stats()->cond_clock_guess == 0, "cond_clock_guess %llu", (unsigned long long)t_stats()->cond_clock_guess);
    CHECK(t_stats()->fallback_waits == 0, "fallback_waits %llu", (unsigned long long)t_stats()->fallback_waits);
    return T_END();
}
