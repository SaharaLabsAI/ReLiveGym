// CFLAGS: -fexceptions
/* Group timers: a main thread that ends with pthread_exit().
 *
 * Without the shim the process lives until its last thread has left and then
 * exits with status 0, running the atexit handlers and flushing stdio. The
 * shim's helper thread is a thread glibc counts, so a process that had ever
 * used a timer stayed for ever: a zombie main thread plus the helper, deaf
 * to every signal but SIGKILL.
 *
 *   f_pexit t1 [flow]       timer_create; timer_delete; pthread_exit       exits at once
 *   f_pexit unwind [flow]   the same; a cleanup handler and a cleanup-attribute variable of main's
 *                           frame must run (pthread_exit unwinds through the shim's wrapper)
 *   f_pexit thrd [flow]     the same with thrd_exit
 *   f_pexit t2 [flow]       alarm(1000); alarm(0); a detached worker returns 200 ms later
 *   f_pexit exists [flow]   a timer that exists (never armed) while the worker runs
 *   f_pexit far [flow]      a timer armed 200 days ahead while the worker runs
 *   f_pexit armed [flow]    alarm(1000) armed when main leaves; the worker returns 200 ms later
 *   f_pexit worker [flow]   the worker arms an interval timer after main has gone: three expiries, on time
 *   f_pexit late [flow]     the helper has ended itself (nothing in the table); the worker then calls alarm(1)
 *
 * Every mode must end with exit status 0 and print "atexit" last (run.sh
 * runs it under timeout(1) and checks both). A failed check prints FAIL. */
#include "timers.h"

#include <pthread.h>
#include <threads.h>

static const char *g_mode;
static int64_t g_unit;

static void bye(void) { printf("atexit\n"); }       /* stdout is a pipe: this line appears only if exit() flushes */

static void on_alrm(int sig) { (void)sig; }

static void cleanup_handler(void *arg) { printf("cleanup handler %s\n", (const char *)arg); }
static void cleanup_attr(int *p) { printf("cleanup attribute %d\n", *p); }

/* pthread_exit with a cleanup handler pushed and a variable with a cleanup function in scope
 * (this file is built with -fexceptions, so both hang on the unwinder reaching this frame) */
static void leave_with_cleanups(void)
{
    pthread_cleanup_push(cleanup_handler, "ran");
    int marker __attribute__((cleanup(cleanup_attr))) = 7;
    (void)marker;
    pthread_exit(NULL);
    pthread_cleanup_pop(0);
}

static void *worker(void *arg)
{
    (void)arg;
    sigset_t alrm;
    int sig;
    sigemptyset(&alrm);
    sigaddset(&alrm, SIGALRM);
    t_real_sleep_ms(200);                       /* the main thread has gone by now */

    if (strcmp(g_mode, "worker") == 0) {
        struct itimerval it;
        it.it_value.tv_sec = it.it_interval.tv_sec = g_unit / T_S;
        it.it_value.tv_usec = it.it_interval.tv_usec = (g_unit % T_S) / 1000;
        int64_t v0 = t_virt_ns(CLOCK_MONOTONIC);
        if (setitimer(ITIMER_REAL, &it, NULL) != 0) printf("FAIL setitimer: errno %d\n", errno);
        for (int i = 1; i <= 3; i++) {
            sigwait(&alrm, &sig);
            int64_t at = t_virt_ns(CLOCK_MONOTONIC) - v0;
            if (at < i * g_unit || at > i * g_unit + tm_tol())
                printf("FAIL expiry %d at %+lld us, due at %+lld us\n", i, (long long)(at / 1000), (long long)(i * g_unit / 1000));
        }
        memset(&it, 0, sizeof it);
        setitimer(ITIMER_REAL, &it, NULL);
        printf("fired 3\n");
    }
    if (strcmp(g_mode, "late") == 0) {
        /* nothing was left in the table when main went: the helper has ended itself */
        int n = tm_threads(NULL);
        if (n != 2) printf("FAIL %d threads before the late alarm (the dead main thread and this one were expected)\n", n);
        int64_t v0 = t_virt_ns(CLOCK_MONOTONIC);
        if (alarm(1) != 0) printf("FAIL alarm(1) returned non-zero\n");
        n = tm_threads(NULL);
        if (n != 3) printf("FAIL %d threads after the late alarm (a new helper was expected)\n", n);
        sigwait(&alrm, &sig);
        int64_t at = t_virt_ns(CLOCK_MONOTONIC) - v0;
        if (at < T_S || at > T_S + tm_tol()) printf("FAIL late alarm at %+lld us\n", (long long)(at / 1000));
        printf("fired late\n");
    }
    return NULL;
}

int main(int argc, char **argv)
{
    if (argc < 2) { fprintf(stderr, "usage: f_pexit MODE [flow]\n"); return 2; }
    g_mode = argv[1];
    g_flow = argc > 2 && strcmp(argv[2], "flow") == 0;
    g_unit = g_flow ? 100 * T_MS : T_S;
    atexit(bye);
    printf("start %s", g_mode);                 /* no newline: flushed by exit() only */
    struct sigaction sa;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = on_alrm;
    sigaction(SIGALRM, &sa, NULL);
    tm_block(SIGALRM);                          /* inherited by the worker, which collects it with sigwait */
    timer_t t;
    struct itimerspec its;
    pthread_t th;
    pthread_attr_t at;
    pthread_attr_init(&at);
    pthread_attr_setdetachstate(&at, PTHREAD_CREATE_DETACHED);
    memset(&its, 0, sizeof its);

    if (strcmp(g_mode, "t1") == 0 || strcmp(g_mode, "thrd") == 0 || strcmp(g_mode, "unwind") == 0) {
        if (timer_create(CLOCK_MONOTONIC, NULL, &t) != 0 || timer_delete(t) != 0) printf(" FAIL timer_create/delete");
        printf("\n");
        if (strcmp(g_mode, "thrd") == 0) thrd_exit(0);
        if (strcmp(g_mode, "unwind") == 0) leave_with_cleanups();
        pthread_exit(NULL);
    }
    if (strcmp(g_mode, "t2") == 0 || strcmp(g_mode, "late") == 0) {
        alarm(1000);
        alarm(0);
    } else if (strcmp(g_mode, "exists") == 0) {
        if (timer_create(CLOCK_MONOTONIC, NULL, &t) != 0) printf(" FAIL timer_create");
    } else if (strcmp(g_mode, "far") == 0) {
        its.it_value.tv_sec = 200 * 86400;
        if (timer_create(CLOCK_MONOTONIC, NULL, &t) != 0 || timer_settime(t, 0, &its, NULL) != 0) printf(" FAIL timer far ahead");
    } else if (strcmp(g_mode, "armed") == 0) {
        alarm(1000);
    } else if (strcmp(g_mode, "worker") != 0) {
        fprintf(stderr, "unknown mode %s\n", g_mode);
        return 2;
    }
    printf("\n");
    if (pthread_create(&th, &at, worker, NULL) != 0) printf("FAIL pthread_create\n");
    pthread_exit(NULL);
}
