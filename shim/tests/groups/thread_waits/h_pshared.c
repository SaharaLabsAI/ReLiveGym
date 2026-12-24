/* Group thread_waits: a process-shared condition variable, signalled from
 * another process.
 *
 * The slice loop of a timed condition wait relies on a counter that every
 * pthread_cond_signal of the process bumps (see d_lost_wake). A signal from
 * another process bumps that process's counter, so a signal that fell
 * between two slices was lost and the wait ran to its deadline: 1000 s of
 * virtual time by a jump, or a real hang in real mode. A process-shared
 * variable is therefore not sliced at all: its timed wait is
 * translation-only (one real wait until the real instant of the virtual
 * deadline, not registered).
 *
 *   h_pshared [real]
 *
 * The parent waits (+1000 s) in rounds; a fork child sets the flag and
 * signals after a random 0-12 ms of real time, alternately while holding the
 * mutex and after unlocking it, and reports a waiter that has not answered
 * within 3 s. Then: a 300 ms wait nobody signals times out after 300 ms of
 * real time, for a REALTIME and a MONOTONIC variable. In sim the clock is
 * held throughout. */
#include "tw.h"

#include <pthread.h>

#define ROUNDS 300

struct shared {
    pthread_mutex_t mu;
    pthread_cond_t cv[2];                       /* REALTIME, MONOTONIC */
    int flag, acked, lost, stop;
};

static void signaller(struct shared *sh)
{
    uint64_t rng = 0x9E3779B97F4A7C15ULL ^ (uint64_t)t_real_ns();
    for (int i = 0; i < 2 * ROUNDS; i++) {
        pthread_cond_t *cv = &sh->cv[i >= ROUNDS];
        int inside = i & 1;
        rng ^= rng << 13; rng ^= rng >> 7; rng ^= rng << 17;
        vt_real_sleep_ns((int64_t)(rng % 12000) * 1000);
        pthread_mutex_lock(&sh->mu);
        sh->flag = 1;
        if (inside) pthread_cond_signal(cv);
        pthread_mutex_unlock(&sh->mu);
        if (!inside) pthread_cond_signal(cv);
        int64_t r0 = t_real_ns();
        while (__atomic_load_n(&sh->acked, __ATOMIC_ACQUIRE) != i + 1) {
            if (t_real_ns() - r0 > 3 * T_S * t_slack()) {
                /* the waiter slept through the signal: say so, then get it out of its wait */
                __atomic_store_n(&sh->lost, i + 1, __ATOMIC_RELEASE);
                __atomic_store_n(&sh->stop, 1, __ATOMIC_RELEASE);
                while (__atomic_load_n(&sh->acked, __ATOMIC_ACQUIRE) != i + 1) {
                    pthread_mutex_lock(&sh->mu);
                    sh->flag = 1;
                    pthread_cond_broadcast(cv);
                    pthread_mutex_unlock(&sh->mu);
                    vt_real_sleep_ns(5 * T_MS);
                }
                _exit(1);
            }
            vt_real_sleep_ns(50000);
        }
    }
    _exit(0);
}

int main(int argc, char **argv)
{
    int real_mode = argc > 1 && strcmp(argv[1], "real") == 0;
    T_BEGIN(real_mode ? "cond: process-shared (real mode)" : "cond: process-shared");
    struct shared *sh = mmap(NULL, sizeof *sh, PROT_READ | PROT_WRITE, MAP_SHARED | MAP_ANONYMOUS, -1, 0);
    if (sh == MAP_FAILED) { perror("mmap"); return 2; }
    pthread_mutexattr_t ma;
    pthread_condattr_t ca;
    pthread_mutexattr_init(&ma);
    pthread_mutexattr_setpshared(&ma, PTHREAD_PROCESS_SHARED);
    pthread_mutex_init(&sh->mu, &ma);
    pthread_condattr_init(&ca);
    pthread_condattr_setpshared(&ca, PTHREAD_PROCESS_SHARED);
    pthread_cond_init(&sh->cv[0], &ca);
    pthread_condattr_setclock(&ca, CLOCK_MONOTONIC);
    pthread_cond_init(&sh->cv[1], &ca);
    static const clockid_t clk[2] = { CLOCK_REALTIME, CLOCK_MONOTONIC };

    if (!real_mode) CHECK(t_clockctl("hold", "tw") == 0, "clockctl hold");
    uint64_t w0 = t_stats()->waits;
    int64_t r0 = t_real_ns(), v0 = t_virt_ns(CLOCK_MONOTONIC);
    pid_t pid = fork();                         /* before any wait of this (single-threaded) process */
    if (pid == 0) signaller(sh);
    int timeouts = 0;
    for (int i = 0; i < 2 * ROUNDS && !__atomic_load_n(&sh->stop, __ATOMIC_ACQUIRE); i++) {
        int k = i >= ROUNDS;
        struct timespec abs = abs_in(clk[k], 1000 * T_S);
        pthread_mutex_lock(&sh->mu);
        while (!sh->flag)
            if (pthread_cond_timedwait(&sh->cv[k], &sh->mu, &abs) == ETIMEDOUT) { timeouts++; break; }
        sh->flag = 0;
        pthread_mutex_unlock(&sh->mu);
        __atomic_store_n(&sh->acked, i + 1, __ATOMIC_RELEASE);
    }
    int st = 0;
    while (waitpid(pid, &st, 0) < 0 && errno == EINTR) { }
    CHECK(sh->lost == 0, "the waiter slept through signal %d of %d (%s variable)", sh->lost, 2 * ROUNDS,
          sh->lost > ROUNDS ? "MONOTONIC" : "REALTIME");
    CHECK(timeouts == 0, "%d waits ran to their 1000 s deadline", timeouts);
    CHECK(WIFEXITED(st) && WEXITSTATUS(st) == 0, "the signaller ended with status %d", st);
    CHECK(t_stats()->waits == w0, "waits on a process-shared variable made %llu registrations",
          (unsigned long long)(t_stats()->waits - w0));
    if (!real_mode) CHECK(t_virt_ns(CLOCK_MONOTONIC) - v0 < 100 * T_S, "virtual time moved %lld s",
                          (long long)((t_virt_ns(CLOCK_MONOTONIC) - v0) / T_S));
    printf("     %d signals from another process in %lld ms\n", 2 * ROUNDS, (long long)((t_real_ns() - r0) / T_MS));

    /* a timeout nobody signals: its remaining virtual duration, in real time */
    for (int k = 0; k < 2; k++) {
        struct timespec abs = abs_in(clk[k], 300 * T_MS);
        r0 = t_real_ns();
        pthread_mutex_lock(&sh->mu);
        int rc = pthread_cond_timedwait(&sh->cv[k], &sh->mu, &abs);
        pthread_mutex_unlock(&sh->mu);
        int64_t el = (t_real_ns() - r0) / T_MS;
        CHECK(rc == ETIMEDOUT, "a 300 ms wait on a process-shared %s variable returned %d", k ? "MONOTONIC" : "REALTIME", rc);
        CHECK(el >= 290 && el <= 300 + 300 * t_slack(), "a 300 ms wait on a process-shared %s variable took %lld ms of real time",
              k ? "MONOTONIC" : "REALTIME", (long long)el);
    }
    /* a deadline that has passed is a timeout at once */
    {
        struct timespec abs = abs_in(CLOCK_REALTIME, -T_S);
        pthread_mutex_lock(&sh->mu);
        int rc = pthread_cond_timedwait(&sh->cv[0], &sh->mu, &abs);
        pthread_mutex_unlock(&sh->mu);
        CHECK(rc == ETIMEDOUT, "a passed deadline returned %d", rc);
    }
    if (!real_mode) CHECK(t_clockctl("release", "tw") == 0, "clockctl release");
    return T_END();
}
