/* Group thread_waits: no wake-up is lost between two slices of a timed
 * condition wait. Eight waiter/signaller pairs play ping-pong under a hold
 * (the waiter's deadline, 1000 s ahead, is never reached). The signaller
 * waits a random 0-12 ms of real time before each signal, so its signals
 * fall at every phase of the waiter's 10 ms slices; half of the pairs signal
 * after unlocking the mutex, half before. A swallowed signal leaves a waiter
 * blocked with its predicate true, which the signaller reports after 3 s. */
#include "vt_test.h"

#include <pthread.h>

#define PAIRS 8
#define ROUNDS 150

static struct pair {
    pthread_mutex_t mu;
    pthread_cond_t cv;
    int flag;
    int acked;
    int lost;
    uint64_t rng;
} g_pairs[PAIRS];

static void *waiter(void *arg)
{
    struct pair *p = arg;
    for (int i = 0; i < ROUNDS; i++) {
        struct timespec abs = t_ts(t_virt_ns(CLOCK_MONOTONIC) + 1000 * T_S);
        pthread_mutex_lock(&p->mu);
        while (!p->flag) pthread_cond_timedwait(&p->cv, &p->mu, &abs);
        p->flag = 0;
        pthread_mutex_unlock(&p->mu);
        __atomic_store_n(&p->acked, i + 1, __ATOMIC_RELEASE);
    }
    return NULL;
}

static void *signaller(void *arg)
{
    struct pair *p = arg;
    int inside = (p - g_pairs) & 1;             /* signal while holding the mutex */
    for (int i = 0; i < ROUNDS; i++) {
        p->rng ^= p->rng << 13; p->rng ^= p->rng >> 7; p->rng ^= p->rng << 17;
        vt_real_sleep_ns((int64_t)(p->rng % 12000) * 1000);
        pthread_mutex_lock(&p->mu);
        p->flag = 1;
        if (inside) pthread_cond_signal(&p->cv);
        pthread_mutex_unlock(&p->mu);
        if (!inside) pthread_cond_signal(&p->cv);
        int64_t r0 = t_real_ns();
        while (__atomic_load_n(&p->acked, __ATOMIC_ACQUIRE) != i + 1) {
            if (t_real_ns() - r0 > 3 * T_S * t_slack()) { p->lost = i + 1; return NULL; }
            vt_real_sleep_ns(50000);
        }
    }
    return NULL;
}

int main(void)
{
    T_BEGIN("cond: no lost wake-up between slices");
    pthread_t w[PAIRS], s[PAIRS];
    pthread_condattr_t attr;
    pthread_condattr_init(&attr);
    pthread_condattr_setclock(&attr, CLOCK_MONOTONIC);
    CHECK(t_clockctl("hold", "tw") == 0, "clockctl hold");
    int64_t r0 = t_real_ns();
    for (int i = 0; i < PAIRS; i++) {
        pthread_mutex_init(&g_pairs[i].mu, NULL);
        pthread_cond_init(&g_pairs[i].cv, &attr);
        g_pairs[i].rng = 0x9E3779B97F4A7C15ULL * (uint64_t)(i + 1) + (uint64_t)r0;
        pthread_create(&w[i], NULL, waiter, &g_pairs[i]);
        pthread_create(&s[i], NULL, signaller, &g_pairs[i]);
    }
    int lost = 0;
    for (int i = 0; i < PAIRS; i++) {
        pthread_join(s[i], NULL);
        if (g_pairs[i].lost) {
            lost++;
            CHECK(0, "pair %d (%s the mutex): the waiter slept through signal %d", i, i & 1 ? "inside" : "outside", g_pairs[i].lost);
        }
    }
    if (lost) {                                 /* the stuck waiters cannot be joined */
        t_clockctl("release", "tw");
        T_END();
        _exit(1);
    }
    for (int i = 0; i < PAIRS; i++) pthread_join(w[i], NULL);
    CHECK(t_clockctl("release", "tw") == 0, "clockctl release");
    printf("     %d signals in %lld ms\n", PAIRS * ROUNDS, (long long)((t_real_ns() - r0) / T_MS));
    return T_END();
}
