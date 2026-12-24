/* Helpers of the procfs group (process times in /proc, shim/src/procfs.c). */
#ifndef PROCFS_TEST_H
#define PROCFS_TEST_H

#include "vt_test.h"

#include <ctype.h>
#include <errno.h>
#include <inttypes.h>
#include <sys/prctl.h>
#include <sys/sysinfo.h>

#define PF_CAP 65536

/* the whole file, read with raw system calls: what the kernel says, never the shim */
static inline long pf_raw_read(const char *path, char *buf, size_t cap)
{
    long fd = vt_sc(SYS_openat, AT_FDCWD, path, O_RDONLY | O_CLOEXEC), r;
    size_t got = 0;
    if (fd < 0) return fd;
    while (got < cap - 1 && (r = vt_sc(SYS_read, fd, buf + got, cap - 1 - got)) > 0) got += (size_t)r;
    vt_sc(SYS_close, fd);
    buf[got] = 0;
    return (long)got;
}

/* the rest of a descriptor, read with libc's read() */
static inline long pf_read_fd(int fd, char *buf, size_t cap)
{
    size_t got = 0;
    ssize_t r;
    while (got < cap - 1 && (r = read(fd, buf + got, cap - 1 - got)) > 0) got += (size_t)r;
    buf[got] = 0;
    return (long)got;
}

/* the whole file through the interposed open() */
static inline long pf_shim_read(const char *path, char *buf, size_t cap)
{
    int fd = open(path, O_RDONLY);
    if (fd < 0) return -1;
    long n = pf_read_fd(fd, buf, cap);
    close(fd);
    return n;
}

/* field `n` (1-based, n >= 3) of a /proc/<pid>/stat line; fields are counted from the last ')' */
static inline const char *pf_stat_field_ptr(const char *s, int n)
{
    const char *p = strrchr(s, ')');
    if (!p || p[1] != ' ') return NULL;
    p += 2;
    for (int f = 3; f < n; f++) {
        p = strchr(p, ' ');
        if (!p) return NULL;
        p++;
    }
    return p;
}
static inline long long pf_stat_field(const char *s, int n)
{
    const char *p = pf_stat_field_ptr(s, n);
    return p && isdigit((unsigned char)*p) ? strtoll(p, NULL, 10) : -1;
}

/* btime of a /proc/stat text, -1 if absent */
static inline long long pf_btime(const char *s)
{
    const char *p = strncmp(s, "btime ", 6) == 0 ? s : strstr(s, "\nbtime ");
    if (!p) return -1;
    return strtoll(p + (*p == '\n' ? 7 : 6), NULL, 10);
}

/* first field of a /proc/uptime text in ns (two decimals), -1 if malformed */
static inline int64_t pf_uptime_ns(const char *s)
{
    long long sec, cs;
    if (sscanf(s, "%lld.%2lld ", &sec, &cs) != 2) return -1;
    return (int64_t)sec * T_S + (int64_t)cs * 10 * T_MS;
}

static inline int64_t pf_tick_ns(void) { return T_S / sysconf(_SC_CLK_TCK); }

/* number of open descriptors of this process (raw) */
static inline int pf_count_fds(void)
{
    int n = 0;
    for (int fd = 0; fd < 1024; fd++)
        if (vt_sc(SYS_fcntl, fd, F_GETFD) >= 0) n++;
    return n;
}

static inline int pf_is_real_mode(int argc, char **argv) { return argc > 1 && strcmp(argv[1], "real") == 0; }

#endif
