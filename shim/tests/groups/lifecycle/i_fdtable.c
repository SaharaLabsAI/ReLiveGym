/* Group lifecycle: the library makes room in the fd table for its
 * descriptors (512 and above) when the process starts, not at the
 * first timed wait. The kernel grows a table that threads share only after
 * an RCU grace period, which made the first short wait of a threaded process
 * take 10 to 35 ms. Checked: the table is large enough when main starts and
 * nothing was left open up there; and, measured for the record, the first
 * 1 ms wait of a process with two threads. */
#include "lifecycle.h"

#include <pthread.h>

static int fd_table_size(void)
{
    char line[256];
    int size = -1;
    FILE *f = fopen("/proc/self/status", "r");
    while (f && fgets(line, sizeof line, f)) if (sscanf(line, "FDSize: %d", &size) == 1) break;
    if (f) fclose(f);
    return size;
}

static void *idle(void *arg)
{
    (void)arg;
    for (;;) t_real_sleep_ms(1000);
    return NULL;
}

int main(void)
{
    int size = fd_table_size(), high = high_fds(NULL);     /* before anything else */
    T_BEGIN("fd table grown at start");
    CHECK(size >= 1024, "FDSize is %d when main starts: fd 512 does not fit yet", size);
    CHECK(high == 0, "%d descriptors at 512 and above are open when main starts", high);

    pthread_t th;
    pthread_create(&th, NULL, idle, NULL);      /* the table is shared now */
    int64_t r0 = t_real_ns();
    usleep(1000);
    int64_t first = t_real_ns() - r0;
    r0 = t_real_ns();
    usleep(1000);
    int64_t second = t_real_ns() - r0;
    CHECK(high_fds(NULL) == 1 && fd_table_size() == size, "the first wait changed the table: FDSize %d, %d high fds",
          fd_table_size(), high_fds(NULL));
    /* not asserted: the kernel's own sleeps are up to 10 ms late on some hosts */
    printf("     with two threads: first usleep(1000) %lld us, second %lld us of real time\n",
           (long long)(first / 1000), (long long)(second / 1000));
    return T_END();                             /* exit ends the idle thread */
}
