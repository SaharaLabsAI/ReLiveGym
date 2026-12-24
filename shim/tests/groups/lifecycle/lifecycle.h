/* shared by the lifecycle tests */
#include "vt_test.h"

#include <dirent.h>

/* The shim keeps its connections at fd numbers >= 512. */
static inline int high_fds(int *one)
{
    DIR *d = opendir("/proc/self/fd");
    struct dirent *e;
    int n = 0;
    if (!d) return -1;
    while ((e = readdir(d)) != NULL) {
        int fd = atoi(e->d_name);
        if (e->d_name[0] >= '0' && e->d_name[0] <= '9' && fd >= 512 && fd != dirfd(d)) {
            n++;
            if (one) *one = fd;
        }
    }
    closedir(d);
    return n;
}
