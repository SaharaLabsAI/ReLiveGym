/* Group files, read side: every entry point of the stat family returns
 * the kernel's stamps mapped real -> virtual through the segment table.
 *
 *   a_stat_family DIR [real]
 *
 * Checked: all wrappers and syscall() forms agree with the segment mapping applied
 * to the stamp on disk; a new file's mtime is the virtual now; a file from
 * before the clock started keeps its age; a zero stamp stays zero; errno; and
 * (not in real mode) a file created before a jump keeps its virtual mtime
 * while one created after it lands in the new segment. Where the clock
 * advances by jumps (a rate below 1): a file written right after each of a
 * row of sub-second sleeps is stamped now, not with the time of a record up
 * to a second old, and keeps that stamp; a file written under a hold reads
 * the hold instant itself. */
#include "files.h"

#if defined(__x86_64__)
#define XSTAT_VER 1
#else
#define XSTAT_VER 0
#endif

static char g_path[512];
static int g_fd = -1;

/* ---- one getter per entry point: fills *st for g_path / g_fd, returns the call's result ---- */
typedef int (*xstat_fn)(int, const char *, struct stat *);
typedef int (*fxstat_fn)(int, int, struct stat *);
typedef int (*fxstatat_fn)(int, int, const char *, struct stat *, int);
static void *sym(const char *name)
{
    void *p = dlsym(RTLD_DEFAULT, name);
    if (!p) { fprintf(stderr, "no symbol %s\n", name); exit(2); }
    return p;
}

/* What a binary linked against glibc < 2.33 contains: a reference to the
 * versioned compat symbol. The unversioned definition in the shim must win it. */
#if defined(__x86_64__)
__asm__(".symver old_xstat, __xstat@GLIBC_2.2.5");
__asm__(".symver old_fxstat, __fxstat@GLIBC_2.2.5");
#else
__asm__(".symver old_xstat, __xstat@GLIBC_2.17");
__asm__(".symver old_fxstat, __fxstat@GLIBC_2.17");
#endif
extern int old_xstat(int, const char *, struct stat *);
extern int old_fxstat(int, int, struct stat *);
static int g_old_xstat(struct stat *st) { return old_xstat(XSTAT_VER, g_path, st); }
static int g_old_fxstat(struct stat *st) { return old_fxstat(XSTAT_VER, g_fd, st); }

static int g_stat(struct stat *st) { return stat(g_path, st); }
static int g_fstat(struct stat *st) { return fstat(g_fd, st); }
static int g_lstat(struct stat *st) { return lstat(g_path, st); }
static int g_fstatat(struct stat *st) { return fstatat(AT_FDCWD, g_path, st, 0); }
static int g_fstatat_empty(struct stat *st) { return fstatat(g_fd, "", st, AT_EMPTY_PATH); }
static int g_stat64(struct stat *st) { return stat64(g_path, (struct stat64 *)st); }
static int g_fstat64(struct stat *st) { return fstat64(g_fd, (struct stat64 *)st); }
static int g_lstat64(struct stat *st) { return lstat64(g_path, (struct stat64 *)st); }
static int g_fstatat64(struct stat *st) { return fstatat64(AT_FDCWD, g_path, (struct stat64 *)st, 0); }
static int g_xstat(struct stat *st) { return ((xstat_fn)sym("__xstat"))(XSTAT_VER, g_path, st); }
static int g_fxstat(struct stat *st) { return ((fxstat_fn)sym("__fxstat"))(XSTAT_VER, g_fd, st); }
static int g_lxstat(struct stat *st) { return ((xstat_fn)sym("__lxstat"))(XSTAT_VER, g_path, st); }
static int g_fxstatat(struct stat *st) { return ((fxstatat_fn)sym("__fxstatat"))(XSTAT_VER, AT_FDCWD, g_path, st, 0); }
static int g_xstat64(struct stat *st) { return ((xstat_fn)sym("__xstat64"))(XSTAT_VER, g_path, st); }
static int g_fxstat64(struct stat *st) { return ((fxstat_fn)sym("__fxstat64"))(XSTAT_VER, g_fd, st); }
static int g_lxstat64(struct stat *st) { return ((xstat_fn)sym("__lxstat64"))(XSTAT_VER, g_path, st); }
static int g_fxstatat64(struct stat *st) { return ((fxstatat_fn)sym("__fxstatat64"))(XSTAT_VER, AT_FDCWD, g_path, st, 0); }
static int g_sys_newfstatat(struct stat *st) { return (int)syscall(SYS_newfstatat, AT_FDCWD, g_path, st, 0); }
static int g_sys_fstat(struct stat *st) { return (int)syscall(SYS_fstat, g_fd, st); }
#ifdef SYS_stat
static int g_sys_stat(struct stat *st) { return (int)syscall(SYS_stat, g_path, st); }
#endif
#ifdef SYS_lstat
static int g_sys_lstat(struct stat *st) { return (int)syscall(SYS_lstat, g_path, st); }
#endif

static const struct { const char *name; int (*get)(struct stat *); } GETTERS[] = {
    { "stat", g_stat }, { "fstat", g_fstat }, { "lstat", g_lstat }, { "fstatat", g_fstatat },
    { "fstatat(AT_EMPTY_PATH)", g_fstatat_empty },
    { "stat64", g_stat64 }, { "fstat64", g_fstat64 }, { "lstat64", g_lstat64 }, { "fstatat64", g_fstatat64 },
    { "__xstat", g_xstat }, { "__fxstat", g_fxstat }, { "__lxstat", g_lxstat }, { "__fxstatat", g_fxstatat },
    { "__xstat64", g_xstat64 }, { "__fxstat64", g_fxstat64 }, { "__lxstat64", g_lxstat64 }, { "__fxstatat64", g_fxstatat64 },
    { "__xstat@GLIBC_2.x (old binary)", g_old_xstat }, { "__fxstat@GLIBC_2.x (old binary)", g_old_fxstat },
    { "syscall(SYS_newfstatat)", g_sys_newfstatat }, { "syscall(SYS_fstat)", g_sys_fstat },
#ifdef SYS_stat
    { "syscall(SYS_stat)", g_sys_stat },
#endif
#ifdef SYS_lstat
    { "syscall(SYS_lstat)", g_sys_lstat },
#endif
};
#define NGETTERS (sizeof GETTERS / sizeof GETTERS[0])

/* Every entry point against the stamps on disk of `path`. */
static void check_all(const char *path, const char *what)
{
    struct statx raw, sx;
    snprintf(g_path, sizeof g_path, "%s", path);
    g_fd = open(path, O_RDONLY | O_CLOEXEC);
    CHECK(g_fd >= 0, "open %s", path);
    f_raw(AT_FDCWD, path, 0, &raw);
    int64_t ea = f_expect(f_sx_ns(raw.stx_atime)), em = f_expect(f_sx_ns(raw.stx_mtime)),
            ec = f_expect(f_sx_ns(raw.stx_ctime)), eb = f_expect(f_sx_ns(raw.stx_btime));

    for (size_t i = 0; i < NGETTERS; i++) {
        struct stat st;
        memset(&st, 0xAA, sizeof st);
        int r = GETTERS[i].get(&st);
        CHECK(r == 0, "%s %s: returned %d (errno %d)", what, GETTERS[i].name, r, errno);
        if (r != 0) continue;
        CHECK(f_ns(st.st_mtim) == em && f_ns(st.st_atim) == ea && f_ns(st.st_ctim) == ec,
              "%s %s: a/m/c %lld %lld %lld, wanted %lld %lld %lld", what, GETTERS[i].name,
              (long long)f_ns(st.st_atim), (long long)f_ns(st.st_mtim), (long long)f_ns(st.st_ctim),
              (long long)ea, (long long)em, (long long)ec);
        CHECK((uint64_t)st.st_ino == raw.stx_ino && (uint64_t)st.st_size == raw.stx_size, "%s %s: other fields damaged",
              what, GETTERS[i].name);
    }
    for (int form = 0; form < 2; form++) {
        const char *name = form ? "syscall(SYS_statx)" : "statx";
        memset(&sx, 0, sizeof sx);
        int r = form ? (int)syscall(SYS_statx, AT_FDCWD, path, 0, STATX_BASIC_STATS | STATX_BTIME, &sx)
                     : statx(AT_FDCWD, path, 0, STATX_BASIC_STATS | STATX_BTIME, &sx);
        CHECK(r == 0, "%s %s: returned %d (errno %d)", what, name, r, errno);
        CHECK(f_sx_ns(sx.stx_mtime) == em && f_sx_ns(sx.stx_atime) == ea && f_sx_ns(sx.stx_ctime) == ec
              && f_sx_ns(sx.stx_btime) == eb,
              "%s %s: a/m/c/b %lld %lld %lld %lld, wanted %lld %lld %lld %lld", what, name,
              (long long)f_sx_ns(sx.stx_atime), (long long)f_sx_ns(sx.stx_mtime), (long long)f_sx_ns(sx.stx_ctime),
              (long long)f_sx_ns(sx.stx_btime), (long long)ea, (long long)em, (long long)ec, (long long)eb);
        CHECK(sx.stx_ino == raw.stx_ino && sx.stx_mask == raw.stx_mask, "%s %s: other fields damaged", what, name);
    }
    close(g_fd);
    g_fd = -1;
}

/* A file created now: its virtual mtime is the virtual now (never the future). Returns the mtime. */
static int64_t check_new(const char *path, const char *what)
{
    struct stat st;
    int64_t before = t_virt_ns(CLOCK_REALTIME);
    f_create(path);
    int64_t after = t_virt_ns(CLOCK_REALTIME);
    CHECK(stat(path, &st) == 0, "stat %s", path);
    int64_t m = f_ns(st.st_mtim);
    CHECK(m >= before - 20 * T_MS && m <= after + 1 * T_MS, "%s: mtime %lld outside [now - 20 ms, now] (now %lld .. %lld)",
          what, (long long)m, (long long)before, (long long)after);
    return m;
}

int main(int argc, char **argv)
{
    T_BEGIN("files/stat_family");
    if (argc < 2) { fprintf(stderr, "usage: a_stat_family DIR [real]\n"); return 2; }
    int real_mode = argc > 2 && strcmp(argv[2], "real") == 0;
    char f1[512], f2[512], fz[512];
    snprintf(f1, sizeof f1, "%s/a_one", argv[1]);
    snprintf(f2, sizeof f2, "%s/a_two", argv[1]);
    snprintf(fz, sizeof fz, "%s/a_zero", argv[1]);

    /* the 17 stat-family names are the shim's */
    static const char *const NAMES[] = { "stat", "fstat", "lstat", "fstatat", "stat64", "fstat64", "lstat64", "fstatat64",
        "statx", "__xstat", "__fxstat", "__lxstat", "__fxstatat", "__xstat64", "__fxstat64", "__lxstat64", "__fxstatat64" };
    for (size_t i = 0; i < sizeof NAMES / sizeof NAMES[0]; i++) CHECK(f_is_shim(NAMES[i]), "%s is not interposed", NAMES[i]);

    /* a new file: virtual now, through every entry point */
    int64_t m1 = check_new(f1, "new file");
    check_all(f1, "new file");

    /* a file from before the clock started keeps its age relative to the start */
    {
        struct statx raw;
        struct stat st;
        f_raw(AT_FDCWD, "/bin/ls", 0, &raw);
        int64_t t = f_sx_ns(raw.stx_mtime);
        CHECK(t < f_real0(), "/bin/ls is not older than the clock (%lld)", (long long)t);
        CHECK(stat("/bin/ls", &st) == 0, "stat /bin/ls");
        CHECK(f_virt0() - f_ns(st.st_mtim) == f_real0() - t, "image file: virtual age %lld, real age %lld",
              (long long)(f_virt0() - f_ns(st.st_mtim)), (long long)(f_real0() - t));
        check_all("/bin/ls", "image file");
        if (real_mode) CHECK(f_ns(st.st_mtim) == t, "real mode is not the identity: %lld vs %lld", (long long)f_ns(st.st_mtim), (long long)t);
    }

    /* a stamp of exactly 0 stays 0; 1 ns is an ordinary old stamp */
    {
        struct stat st;
        f_create(fz);
        f_raw_utimens(fz, (struct timespec){ 0, 1 }, (struct timespec){ 0, 0 });
        CHECK(stat(fz, &st) == 0, "stat %s", fz);
        CHECK(st.st_mtim.tv_sec == 0 && st.st_mtim.tv_nsec == 0, "zero stamp became %lld.%09ld",
              (long long)st.st_mtim.tv_sec, st.st_mtim.tv_nsec);
        CHECK(f_ns(st.st_atim) == 1 - (f_real0() - f_virt0()), "1 ns stamp became %lld", (long long)f_ns(st.st_atim));
        check_all(fz, "zero stamp");
    }

    /* errors pass through; success leaves errno alone */
    {
        struct stat st;
        struct statx sx;
        errno = 0;
        CHECK(stat("/nonexistent/vt", &st) == -1 && errno == ENOENT, "stat of a missing file: errno %d", errno);
        errno = 0;
        CHECK(statx(AT_FDCWD, "/nonexistent/vt", 0, STATX_BASIC_STATS, &sx) == -1 && errno == ENOENT, "statx: errno %d", errno);
        errno = 0;
        CHECK(syscall(SYS_statx, AT_FDCWD, "/nonexistent/vt", 0, STATX_BASIC_STATS, &sx) == -1 && errno == ENOENT,
              "syscall(SYS_statx): errno %d", errno);
        errno = 0;
        CHECK(fstat(-1, &st) == -1 && errno == EBADF, "fstat(-1): errno %d", errno);
        errno = 4242;
        CHECK(stat(f1, &st) == 0 && errno == 4242, "stat touched errno on success (%d)", errno);
    }

    if (real_mode) {
        /* identity parameters: what the kernel wrote is what the program reads */
        struct statx raw;
        struct stat st;
        f_raw(AT_FDCWD, f1, 0, &raw);
        CHECK(stat(f1, &st) == 0 && f_ns(st.st_mtim) == f_sx_ns(raw.stx_mtime), "real mode: mtime %lld, on disk %lld",
              (long long)f_ns(st.st_mtim), (long long)f_sx_ns(raw.stx_mtime));
        return T_END();
    }

    /* across a jump */
    {
        struct stat st;
        struct timespec hour = { 3600, 0 };
        t_real_sleep_ms(20);                    /* the write and the jump must not share a coarse-clock tick */
        struct t_span span = t_start();
        CHECK(nanosleep(&hour, NULL) == 0, "nanosleep");
        T_CHECK_SPAN(span, 3600 * T_S, 1, "nanosleep(1 h)");
        CHECK(stat(f1, &st) == 0 && f_ns(st.st_mtim) == m1, "a file from before the jump moved: %lld -> %lld",
              (long long)m1, (long long)f_ns(st.st_mtim));
        check_all(f1, "old file after the jump");
        int64_t m2 = check_new(f2, "new file after the jump");
        CHECK(m2 - m1 >= 3600 * T_S && m2 - m1 < (3600 + 5 * t_slack()) * T_S, "the two files are %lld ns apart", (long long)(m2 - m1));
        check_all(f2, "new file after the jump");
    }

    if (t_page()->k_num >= t_page()->k_den) return T_END();     /* flowing clock: no jumps, nothing below applies */

    /* sub-second sleeps, each ended by a jump the clock may append to the table only later: the
     * file written right after it maps through the page record, and reads the same afterwards */
    {
        enum { ROUNDS = 8 };
        char path[ROUNDS][560];
        int64_t m[ROUNDS];
        struct stat st;
        struct timespec nap = { 0, 300 * T_MS };
        for (int i = 0; i < ROUNDS; i++) {
            t_real_sleep_ms(6);                 /* the previous write and this jump must not share a coarse-clock tick */
            int64_t v0 = t_virt_ns(CLOCK_REALTIME);
            CHECK(nanosleep(&nap, NULL) == 0, "nanosleep");
            int64_t v1 = t_virt_ns(CLOCK_REALTIME);
            CHECK(v1 - v0 >= 300 * T_MS && v1 - v0 < 400 * T_MS, "nanosleep(300 ms) took %lld us", (long long)((v1 - v0) / 1000));
            snprintf(path[i], sizeof path[i], "%s/a_sub_%d", argv[1], i);
            m[i] = check_new(path[i], "new file after a sub-second sleep");
            check_all(path[i], "new file after a sub-second sleep");
            if (i > 0) CHECK(m[i] - m[i - 1] >= 300 * T_MS, "files of rounds %d and %d are %lld us apart", i - 1, i,
                             (long long)((m[i] - m[i - 1]) / 1000));
        }
        t_real_sleep_ms(1300);                  /* whatever the clock deferred has reached the table by now */
        for (int i = 0; i < ROUNDS; i++)
            CHECK(stat(path[i], &st) == 0 && f_ns(st.st_mtim) == m[i], "round %d: the mtime moved from %lld to %lld", i,
                  (long long)m[i], (long long)f_ns(st.st_mtim));
    }

    /* under a hold virtual time stands still: a file written then reads that very instant
     * (not 1 ns before it), and still does after the release and a jump */
    {
        char fh[560];
        struct stat st;
        struct timespec nap = { 5, 0 };
        snprintf(fh, sizeof fh, "%s/a_held", argv[1]);
        CHECK(t_clockctl("hold", "files") == 0, "clockctl hold");
        int64_t h = t_virt_ns(CLOCK_REALTIME);
        t_real_sleep_ms(30);                    /* past the coarse-clock tick of the hold */
        f_create(fh);
        CHECK(t_virt_ns(CLOCK_REALTIME) == h, "virtual time moved under the hold");
        CHECK(stat(fh, &st) == 0 && f_ns(st.st_mtim) == h, "a file written under a hold: mtime %lld, the hold instant is %lld",
              (long long)f_ns(st.st_mtim), (long long)h);
        check_all(fh, "file written under a hold");
        t_real_sleep_ms(30);
        CHECK(t_clockctl("release", "files") == 0, "clockctl release");
        CHECK(nanosleep(&nap, NULL) == 0, "nanosleep");
        CHECK(stat(fh, &st) == 0 && f_ns(st.st_mtim) == h, "after the release and a jump the file reads %lld, not %lld",
              (long long)f_ns(st.st_mtim), (long long)h);
    }
    return T_END();
}
