/* Group lifecycle: fork with a second thread sleeping, then kill the parent.
 *
 *   M (this program) -> P: a thread sleeps 1000 s (registered; the clock is held)
 *                       P forks C.
 *   C: the atfork child handler closed the connection inherited from P's
 *      sleeping thread; C kills P; the clock sees EOF on P's connection, so
 *      when C sleeps 5 s the jump that wakes it leaves nothing pending.
 *   C reports to M through a pipe. */
#include "lifecycle.h"

#include <pthread.h>

static void *sleeper(void *arg)
{
    (void)arg;
    struct timespec ts = { 1000, 0 };
    nanosleep(&ts, NULL);
    return NULL;
}

/* "pending" of the last jump row after `mark` that woke `tid`; -1 if none */
static int jump_pending(long mark, int tid)
{
    FILE *f = fopen(t_log_path(), "r");
    char *line = NULL, key[32];
    size_t cap = 0;
    int pending = -1;
    if (!f) return -1;
    snprintf(key, sizeof key, "\"tid\": %d,", tid);
    fseek(f, mark, SEEK_SET);
    while (getline(&line, &cap, f) > 0) {
        char alt[32];
        snprintf(alt, sizeof alt, "\"tid\":%d,", tid);
        if (!strstr(line, "jump") || !(strstr(line, key) || strstr(line, alt))) continue;
        const char *p = strstr(line, "\"pending\"");
        if (p) pending = atoi(strchr(p, ':') + 1);
    }
    free(line);
    fclose(f);
    return pending;
}

static int child(void)
{
    T_BEGIN("fork child");
    pid_t parent = getppid();
    CHECK(high_fds(NULL) == 0, "%d shim fds survived the fork", high_fds(NULL));
    kill(parent, SIGKILL);
    for (int i = 0; i < 2000 && getppid() == parent; i++) t_real_sleep_ms(1);
    CHECK(getppid() != parent, "the parent is still alive");
    t_real_sleep_ms(50);                        /* the clock reads the EOF */
    CHECK(t_clockctl("release", "fork") == 0, "clockctl release");
    struct t_span sp = t_start();
    struct timespec ts = { 5, 0 };
    CHECK(nanosleep(&ts, NULL) == 0, "nanosleep in the child");
    T_CHECK_SPAN(sp, 5 * T_S, 1, "child sleep 5 s");
    CHECK(high_fds(NULL) == 1, "the child has %d connections", high_fds(NULL));
    int pending = jump_pending(sp.mark, (int)syscall(SYS_gettid));
    CHECK(pending == 0, "the jump left %d registrations pending: the dead parent's wait is still there", pending);
    CHECK(t_stats()->fallback_waits == 0, "fallback_waits");
    return T_END();
}

int main(void)
{
    T_BEGIN("fork with a sleeping thread");
    int res[2];
    if (pipe(res) != 0) { perror("pipe"); return 2; }
    CHECK(t_clockctl("hold", "fork") == 0, "clockctl hold");
    pid_t p = fork();
    if (p == 0) {                               /* P */
        close(res[0]);
        pthread_t th;
        pthread_create(&th, NULL, sleeper, NULL);
        for (int i = 0; i < 2000 && high_fds(NULL) < 1; i++) t_real_sleep_ms(1);
        t_real_sleep_ms(50);                    /* the WAIT is on its way */
        pid_t c = fork();
        if (c == 0) {
            char code = (char)child();
            if (write(res[1], &code, 1) != 1) perror("write");
            _exit(0);
        }
        for (;;) pause();                       /* killed by C */
    }
    close(res[1]);
    char code = 9;
    ssize_t n;
    while ((n = read(res[0], &code, 1)) < 0 && errno == EINTR) { }
    CHECK(n == 1 && code == 0, "the child reported %d", n == 1 ? code : -1);
    int st = 0;
    while (waitpid(p, &st, 0) < 0) { }
    CHECK(WIFSIGNALED(st) && WTERMSIG(st) == SIGKILL, "the parent was not killed (status %d)", st);
    t_clockctl("release", "fork");
    return T_END();
}
