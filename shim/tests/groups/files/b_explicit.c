/* Group files, VT_P2B: explicit file times.
 *
 *   b_explicit --probe       print 1 when the library was built with VT_P2B=1, else 0
 *   b_explicit DIR
 *
 * With VT_P2B=1: a time set through any of the seven utime functions (or the
 * syscall() forms) reads back exactly, whether it lies before the virtual
 * start, in the virtual future or beyond the year 2262; it is stored as
 * shim/src/files.c says; UTIME_NOW, UTIME_OMIT and a NULL pointer keep their
 * meaning. With VT_P2B=0: none of the seven is interposed. */
#include "files.h"
#include <sys/time.h>
#include <utime.h>

static const char *const NAMES[] = { "utimensat", "futimens", "utimes", "utime", "futimes", "lutimes", "futimesat" };
#define NNAMES (sizeof NAMES / sizeof NAMES[0])

static char g_path[512];
static int g_fd = -1;

static struct timeval tv_of(struct timespec ts) { struct timeval tv = { ts.tv_sec, ts.tv_nsec / 1000 }; return tv; }

/* ---- one setter per entry point: atime = t[0], mtime = t[1] --------------------------------- */
static int s_utimensat(const struct timespec *t) { return utimensat(AT_FDCWD, g_path, t, 0); }
static int s_futimens(const struct timespec *t) { return futimens(g_fd, t); }
static int s_sys_utimensat(const struct timespec *t) { return (int)syscall(SYS_utimensat, AT_FDCWD, g_path, t, 0); }
static int s_sys_futimens(const struct timespec *t) { return (int)syscall(SYS_utimensat, g_fd, NULL, t, 0); }
static int s_utimes(const struct timespec *t) { struct timeval tv[2] = { tv_of(t[0]), tv_of(t[1]) }; return utimes(g_path, tv); }
static int s_lutimes(const struct timespec *t) { struct timeval tv[2] = { tv_of(t[0]), tv_of(t[1]) }; return lutimes(g_path, tv); }
static int s_futimes(const struct timespec *t) { struct timeval tv[2] = { tv_of(t[0]), tv_of(t[1]) }; return futimes(g_fd, tv); }
static int s_futimesat(const struct timespec *t) { struct timeval tv[2] = { tv_of(t[0]), tv_of(t[1]) }; return futimesat(AT_FDCWD, g_path, tv); }
static int s_futimesat_fd(const struct timespec *t) { struct timeval tv[2] = { tv_of(t[0]), tv_of(t[1]) }; return futimesat(g_fd, NULL, tv); }
static int s_utime(const struct timespec *t) { struct utimbuf b = { t[0].tv_sec, t[1].tv_sec }; return utime(g_path, &b); }
#ifdef SYS_utimes
static int s_sys_utimes(const struct timespec *t) { struct timeval tv[2] = { tv_of(t[0]), tv_of(t[1]) }; return (int)syscall(SYS_utimes, g_path, tv); }
#endif
#ifdef SYS_utime
static int s_sys_utime(const struct timespec *t) { struct utimbuf b = { t[0].tv_sec, t[1].tv_sec }; return (int)syscall(SYS_utime, g_path, &b); }
#endif
#ifdef SYS_futimesat
static int s_sys_futimesat(const struct timespec *t) { struct timeval tv[2] = { tv_of(t[0]), tv_of(t[1]) }; return (int)syscall(SYS_futimesat, AT_FDCWD, g_path, tv); }
#endif

static const struct { const char *name; int (*set)(const struct timespec *); long res_ns; } SETTERS[] = {
    { "utimensat", s_utimensat, 1 }, { "futimens", s_futimens, 1 },
    { "syscall(SYS_utimensat)", s_sys_utimensat, 1 }, { "syscall(SYS_utimensat, fd, NULL)", s_sys_futimens, 1 },
    { "utimes", s_utimes, 1000 }, { "lutimes", s_lutimes, 1000 }, { "futimes", s_futimes, 1000 },
    { "futimesat", s_futimesat, 1000 }, { "futimesat(fd, NULL)", s_futimesat_fd, 1000 },
    { "utime", s_utime, 1000000000 },
#ifdef SYS_utimes
    { "syscall(SYS_utimes)", s_sys_utimes, 1000 },
#endif
#ifdef SYS_utime
    { "syscall(SYS_utime)", s_sys_utime, 1000000000 },
#endif
#ifdef SYS_futimesat
    { "syscall(SYS_futimesat)", s_sys_futimesat, 1000 },
#endif
};
#define NSETTERS (sizeof SETTERS / sizeof SETTERS[0])

static struct timespec ts_ns(int64_t ns)
{
    struct timespec ts;
    vt_ns_to_ts(ns, &ts);
    return ts;
}
static int ts_eq(struct timespec a, struct timespec b) { return a.tv_sec == b.tv_sec && a.tv_nsec == b.tv_nsec; }

/* Set (at, mt) with every entry point, at that entry point's resolution;
 * read back through stat(); compare the stamp on disk with the encoding. */
static void round_trip(struct timespec at, struct timespec mt, const char *what, int check_disk)
{
    for (size_t i = 0; i < NSETTERS; i++) {
        struct timespec t[2] = { at, mt };
        struct stat st;
        struct statx raw;
        for (int k = 0; k < 2; k++) t[k].tv_nsec -= t[k].tv_nsec % SETTERS[i].res_ns;
        int r = SETTERS[i].set(t);
        CHECK(r == 0, "%s %s: returned %d (errno %d)", what, SETTERS[i].name, r, errno);
        if (r != 0) continue;
        CHECK(stat(g_path, &st) == 0, "stat");
        CHECK(ts_eq(st.st_atim, t[0]) && ts_eq(st.st_mtim, t[1]),
              "%s %s: read back a %lld.%09ld m %lld.%09ld, set a %lld.%09ld m %lld.%09ld", what, SETTERS[i].name,
              (long long)st.st_atim.tv_sec, st.st_atim.tv_nsec, (long long)st.st_mtim.tv_sec, st.st_mtim.tv_nsec,
              (long long)t[0].tv_sec, t[0].tv_nsec, (long long)t[1].tv_sec, t[1].tv_nsec);
        if (!check_disk) continue;
        f_raw(AT_FDCWD, g_path, 0, &raw);
        CHECK(f_sx_ns(raw.stx_atime) == vt_seg_explicit(f_segs(), f_ns(t[0]))
              && f_sx_ns(raw.stx_mtime) == vt_seg_explicit(f_segs(), f_ns(t[1])),
              "%s %s: on disk a %lld m %lld, wanted %lld %lld", what, SETTERS[i].name,
              (long long)f_sx_ns(raw.stx_atime), (long long)f_sx_ns(raw.stx_mtime),
              (long long)vt_seg_explicit(f_segs(), f_ns(t[0])), (long long)vt_seg_explicit(f_segs(), f_ns(t[1])));
    }
}

int main(int argc, char **argv)
{
    int p2b = (int)t_stats()->p2b;
    if (argc > 1 && strcmp(argv[1], "--probe") == 0) { printf("%d\n", p2b); return 0; }
    T_BEGIN("files/explicit");
    if (argc < 2) { fprintf(stderr, "usage: b_explicit DIR | --probe\n"); return 2; }

    /* both halves or neither */
    for (size_t i = 0; i < NNAMES; i++)
        CHECK(f_is_shim(NAMES[i]) == p2b, "%s: interposed=%d but p2b=%d", NAMES[i], f_is_shim(NAMES[i]), p2b);
    if (!p2b) {
        printf("skip files/explicit: the library is built without VT_P2B\n");
        return T_END();
    }

    snprintf(g_path, sizeof g_path, "%s/b_file", argv[1]);
    f_create(g_path);
    g_fd = open(g_path, O_RDWR | O_CLOEXEC);
    CHECK(g_fd >= 0, "open %s", g_path);

    int64_t v0 = f_virt0(), now = t_virt_ns(CLOCK_REALTIME);
    const int64_t DAY = 86400 * T_S;
    /* before the virtual start (stored as v + D), the start itself, 1 ns after it (stored 100 years ahead) */
    round_trip(ts_ns(v0 - 30 * DAY + 123456789), ts_ns(v0 - 400 * DAY + 987654321), "past", 1);
    round_trip(ts_ns(v0), ts_ns(v0 + 1), "virtual start", 1);
    /* the virtual present and future */
    round_trip(ts_ns(now - 5 * T_S + 111111111), ts_ns(now + 7 * DAY + 222222222), "future", 1);
    /* before 1970 */
    round_trip((struct timespec){ -86401, 500000000 }, (struct timespec){ -1, 999999999 }, "before 1970", 1);
    /* beyond the year 2262 (no 64-bit nanosecond count): 2300-01-01 and 2330-06-01 */
    round_trip((struct timespec){ 10413792000LL, 123456789 }, (struct timespec){ 11373609600LL, 999999999 }, "after 2262", 0);

    /* past the largest stamp ext4 can hold (year 2446): the stored seconds are clamped, the call succeeds */
    {
        struct timespec far[2] = { { 16725225600LL, 0 }, { 16725225600LL, 5 } };    /* 2500-01-01 */
        struct statx raw;
        CHECK(utimensat(AT_FDCWD, g_path, far, 0) == 0, "utimensat(year 2500): errno %d", errno);
        f_raw(AT_FDCWD, g_path, 0, &raw);
        CHECK(raw.stx_mtime.tv_sec <= VT_EXPLICIT_MAX_SEC, "year 2500 stored as %lld s", (long long)raw.stx_mtime.tv_sec);
    }

    /* UTIME_OMIT keeps a field, UTIME_NOW and NULL stamp the virtual now */
    {
        struct timespec set[2] = { ts_ns(v0 + 3 * DAY + 5), ts_ns(v0 - 3 * DAY + 7) }, t[2];
        struct stat st;
        CHECK(utimensat(AT_FDCWD, g_path, set, 0) == 0, "utimensat");
        t[0] = (struct timespec){ 0, UTIME_OMIT };
        t[1] = (struct timespec){ 0, UTIME_NOW };
        int64_t before = t_virt_ns(CLOCK_REALTIME);
        CHECK(futimens(g_fd, t) == 0, "futimens(OMIT, NOW)");
        CHECK(stat(g_path, &st) == 0 && ts_eq(st.st_atim, set[0]), "UTIME_OMIT changed atime");
        CHECK(f_ns(st.st_mtim) >= before - 20 * T_MS && f_ns(st.st_mtim) <= t_virt_ns(CLOCK_REALTIME) + T_MS,
              "UTIME_NOW: mtime %lld, now %lld", (long long)f_ns(st.st_mtim), (long long)before);

        CHECK(utimensat(AT_FDCWD, g_path, set, 0) == 0, "utimensat");
        before = t_virt_ns(CLOCK_REALTIME);
        CHECK(utimes(g_path, NULL) == 0, "utimes(NULL)");
        CHECK(stat(g_path, &st) == 0 && f_ns(st.st_mtim) >= before - 20 * T_MS
              && f_ns(st.st_mtim) <= t_virt_ns(CLOCK_REALTIME) + T_MS && f_ns(st.st_atim) >= before - 20 * T_MS,
              "utimes(NULL): mtime %lld, now %lld", (long long)f_ns(st.st_mtim), (long long)before);
        CHECK(utimensat(AT_FDCWD, g_path, set, 0) == 0, "utimensat");
        CHECK(utime(g_path, NULL) == 0 && utimensat(AT_FDCWD, g_path, NULL, 0) == 0 && futimens(g_fd, NULL) == 0
              && futimes(g_fd, NULL) == 0 && lutimes(g_path, NULL) == 0 && futimesat(AT_FDCWD, g_path, NULL) == 0,
              "a NULL times pointer failed (errno %d)", errno);
        CHECK(stat(g_path, &st) == 0 && f_ns(st.st_mtim) >= before - 20 * T_MS, "NULL times: mtime %lld", (long long)f_ns(st.st_mtim));
    }

    /* a symlink's own times, and errors */
    {
        char link[600];
        struct timespec set[2] = { ts_ns(v0 + 9 * DAY + 1), ts_ns(v0 + 8 * DAY + 2) }, bad[2] = { { 0, 1000000000 }, { 0, 0 } };
        struct timeval tvbad[2] = { { 0, 1000000 }, { 0, 0 } };
        struct stat st;
        snprintf(link, sizeof link, "%s/b_link", argv[1]);
        unlink(link);
        CHECK(symlink("b_file", link) == 0, "symlink");
        CHECK(utimensat(AT_FDCWD, link, set, AT_SYMLINK_NOFOLLOW) == 0, "utimensat(AT_SYMLINK_NOFOLLOW)");
        CHECK(lstat(link, &st) == 0 && ts_eq(st.st_mtim, set[1]) && ts_eq(st.st_atim, set[0]), "the link's own times");
        errno = 0;
        CHECK(utimensat(AT_FDCWD, g_path, bad, 0) == -1 && errno == EINVAL, "tv_nsec 1e9: errno %d", errno);
        errno = 0;
        CHECK(utimes(g_path, tvbad) == -1 && errno == EINVAL, "tv_usec 1e6: errno %d", errno);
        errno = 0;
        CHECK(utimensat(AT_FDCWD, "/nonexistent/vt", set, 0) == -1 && errno == ENOENT, "missing file: errno %d", errno);
    }
    close(g_fd);
    return T_END();
}
