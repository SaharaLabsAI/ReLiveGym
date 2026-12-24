/* Group lifecycle: a thread's connection is closed when the thread exits or
 * is cancelled; a cancelled sleeper really is cancelled. */
#include "lifecycle.h"

#include <pthread.h>

static int g_in_thread = -1;

static void *short_sleeper(void *arg)
{
    (void)arg;
    struct timespec ts = { 1, 0 };
    nanosleep(&ts, NULL);
    g_in_thread = high_fds(NULL);
    return NULL;
}

static void *forever(void *arg)
{
    (void)arg;
    for (;;) sleep(1000);                       /* cancellation point */
    return NULL;
}

int main(void)
{
    T_BEGIN("thread exit and cancellation");
    CHECK(high_fds(NULL) == 0, "the main thread already has a connection");
    pthread_t th;
    pthread_create(&th, NULL, short_sleeper, NULL);
    pthread_join(th, NULL);
    CHECK(g_in_thread == 1, "the sleeping thread had %d connections", g_in_thread);
    CHECK(high_fds(NULL) == 0, "%d connections left after the thread exited", high_fds(NULL));

    CHECK(t_clockctl("hold", "threads") == 0, "clockctl hold");
    pthread_create(&th, NULL, forever, NULL);
    for (int i = 0; i < 2000 && high_fds(NULL) < 1; i++) t_real_sleep_ms(1);
    t_real_sleep_ms(30);
    int64_t r0 = t_real_ns();
    pthread_cancel(th);
    void *ret = NULL;
    pthread_join(th, &ret);
    CHECK(ret == PTHREAD_CANCELED, "the sleeper was not cancelled");
    CHECK(t_real_ns() - r0 < T_S * t_slack(), "cancellation took %lld ms", (long long)((t_real_ns() - r0) / T_MS));
    CHECK(high_fds(NULL) == 0, "%d connections left after the cancellation", high_fds(NULL));
    CHECK(t_clockctl("release", "threads") == 0, "clockctl release");
    return T_END();
}
