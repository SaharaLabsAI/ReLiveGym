/* Group procfs, part c: cost of the interposed open().
 *
 *     c_perf ROUNDS PATH
 *
 * ROUNDS times open(PATH, O_RDONLY) + close; prints the real nanoseconds per
 * round, best of three passes. run.sh runs it with and without the shim. */
#include "procfs.h"

int main(int argc, char **argv)
{
    if (argc != 3) return 2;
    long rounds = atol(argv[1]);
    const char *path = argv[2];
    int64_t best = INT64_MAX;
    for (int pass = 0; pass < 3; pass++) {
        int64_t t0 = t_real_ns();
        for (long i = 0; i < rounds; i++) {
            int fd = open(path, O_RDONLY);
            if (fd < 0) { perror(path); return 1; }
            close(fd);
        }
        int64_t t = t_real_ns() - t0;
        if (t < best) best = t;
    }
    printf("%lld\n", (long long)(best / rounds));
    return 0;
}
