/* Group procfs, part a: every way of opening /proc/stat, /proc/uptime and a
 * task's stat file gives the rewritten content.
 *
 *     a_paths [real]
 *
 * Entry points: open, open64, openat, openat64, the fortified __open_2
 * family, fopen (r, re, rb), fopen64, freopen, syscall(SYS_openat),
 * syscall(SYS_open) where it exists, syscall(SYS_openat2).
 * Path forms: absolute, with `.`, `..` and doubled slashes, relative to a
 * working directory inside /proc, relative to a directory descriptor,
 * through symbolic links, `self`, `thread-self`, numeric pid and tid.
 *
 * What "rewritten" means here, checked without the library's own arithmetic:
 *   btime     the second of the page's rt_offset (sim); the kernel's (real)
 *   uptime    what clock_gettime(CLOCK_BOOTTIME) reads under the shim
 *   field 22  rt_offset + ticks is the instant the task was created at, by the
 *             virtual clock read before and after the fork; every form gives
 *             the same number; the rest of the line is the kernel's, byte for
 *             byte, also for a comm with blanks and parentheses
 * In `real` every text equals the kernel's own. */
#include "procfs.h"

#include <pthread.h>
#include <sys/vfs.h>

int __open_2(const char *path, int flags);
int __open64_2(const char *path, int flags);
int __openat_2(int dirfd, const char *path, int flags);
int __openat64_2(int dirfd, const char *path, int flags);

enum {
    H_OPEN, H_OPEN_CLOEXEC, H_OPEN64, H_OPEN_2, H_OPEN64_2, H_SYS_OPEN, H_FOPEN_R, H_FOPEN_RE, H_FOPEN_RB, H_FOPEN64,
    H_FREOPEN,
    H_AT_FIRST,                     /* from here on: forms that take a directory descriptor */
    H_OPENAT = H_AT_FIRST, H_OPENAT64, H_OPENAT_2, H_OPENAT64_2, H_SYS_OPENAT, H_SYS_OPENAT2,
    H_COUNT
};
static const char *const how_name[H_COUNT] = {
    "open", "open(O_CLOEXEC)", "open64", "__open_2", "__open64_2", "syscall(SYS_open)", "fopen(r)", "fopen(re)",
    "fopen(rb)", "fopen64", "freopen", "openat", "openat64", "__openat_2", "__openat64_2", "syscall(SYS_openat)",
    "syscall(SYS_openat2)",
};

static int real_mode;
static int64_t tick;
static long long raw_btime;
static char raw[PF_CAP], buf[PF_CAP], ref[PF_CAP];

/* Content of `path` (relative to `dirfd` for the *at forms) through entry
 * point `how`: bytes read, -1 on failure, -2 when this build or kernel does
 * not have the entry point. */
static long get(int how, int dirfd, const char *path, char *out)
{
    int fd = -1;
    FILE *fp = NULL;
    switch (how) {
    case H_OPEN:         fd = open(path, O_RDONLY); break;
    case H_OPEN_CLOEXEC: fd = open(path, O_RDONLY | O_CLOEXEC | O_NOCTTY); break;
    case H_OPEN64:       fd = open64(path, O_RDONLY); break;
    case H_OPEN_2:       fd = __open_2(path, O_RDONLY); break;
    case H_OPEN64_2:     fd = __open64_2(path, O_RDONLY | O_CLOEXEC); break;
    case H_SYS_OPEN:
#ifdef SYS_open
        fd = (int)syscall(SYS_open, path, O_RDONLY);
        break;
#else
        return -2;
#endif
    case H_FOPEN_R:      fp = fopen(path, "r"); break;
    case H_FOPEN_RE:     fp = fopen(path, "re"); break;
    case H_FOPEN_RB:     fp = fopen(path, "rb"); break;
    case H_FOPEN64:      fp = fopen64(path, "r"); break;
    case H_FREOPEN:
        fp = fopen("/dev/null", "r");
        if (fp) fp = freopen(path, "r", fp);
        break;
    case H_OPENAT:       fd = openat(dirfd, path, O_RDONLY); break;
    case H_OPENAT64:     fd = openat64(dirfd, path, O_RDONLY | O_CLOEXEC); break;
    case H_OPENAT_2:     fd = __openat_2(dirfd, path, O_RDONLY); break;
    case H_OPENAT64_2:   fd = __openat64_2(dirfd, path, O_RDONLY); break;
    case H_SYS_OPENAT:   fd = (int)syscall(SYS_openat, dirfd, path, O_RDONLY); break;
    case H_SYS_OPENAT2: {
#ifdef SYS_openat2
        struct { uint64_t flags, mode, resolve; } how_ = { O_RDONLY | O_CLOEXEC, 0, 0 };
        fd = (int)syscall(SYS_openat2, dirfd, path, &how_, sizeof how_);
        if (fd < 0 && (errno == ENOSYS || errno == EPERM)) return -2;
        break;
#else
        return -2;
#endif
    }
    }
    long n;
    if (how >= H_FOPEN_R && how <= H_FREOPEN) {
        if (!fp) return -1;
        n = (long)fread(out, 1, PF_CAP - 1, fp);
        out[n] = 0;
        fclose(fp);
    } else {
        if (fd < 0) return -1;
        n = pf_read_fd(fd, out, PF_CAP);
        close(fd);
    }
    return n;
}

static int count_lines(const char *s)
{
    int n = 0;
    for (; *s; s++) n += (*s == '\n');
    return n;
}

/* ---- the three checks ------------------------------------------------------------------- */
static void check_stat(const char *what, const char *text, long n)
{
    const struct vt_page *pg = t_page();
    long long bt = n > 0 ? pf_btime(text) : -1;
    CHECK(n > 0 && strncmp(text, "cpu ", 4) == 0, "%s: /proc/stat does not read as /proc/stat (%ld bytes)", what, n);
    if (n <= 0) return;
    if (real_mode) {
        CHECK(bt == raw_btime, "%s: btime %lld, the kernel says %lld", what, bt, raw_btime);
    } else {
        /* the second of rt_offset (1 ms of slack for the case where the mapped boot instant is taken) */
        CHECK(bt * T_S <= pg->rt_offset_ns + T_MS && pg->rt_offset_ns - T_MS < (bt + 1) * T_S,
              "%s: btime %lld is not the second of rt_offset %" PRId64, what, bt, pg->rt_offset_ns);
        CHECK(bt != raw_btime, "%s: btime %lld is the real one", what, bt);
    }
    CHECK(count_lines(text) == count_lines(raw) && strstr(text, "\nctxt ") && strstr(text, "\nprocesses "),
          "%s: lines were lost (%d, the kernel has %d)", what, count_lines(text), count_lines(raw));
}

static void check_uptime(const char *what, const char *text, long n, int64_t boot_before)
{
    int64_t up = n > 0 ? pf_uptime_ns(text) : -1, boot_after = t_virt_ns(CLOCK_BOOTTIME);
    double idle = -1;
    CHECK(n > 0 && up >= 0 && text[n - 1] == '\n', "%s: /proc/uptime does not parse: '%s'", what, n > 0 ? text : "");
    if (up < 0) return;
    /* two decimals, truncated: within 10 ms below the clock */
    CHECK(up >= boot_before - 10 * T_MS - T_MS && up <= boot_after + T_MS,
          "%s: uptime %" PRId64 " ns, CLOCK_BOOTTIME read %" PRId64 " before and %" PRId64 " after", what, up,
          boot_before, boot_after);
    CHECK(sscanf(text, "%*s %lf", &idle) == 1 && idle >= 0, "%s: the idle field is gone: '%s'", what, text);
}

/* `pid`: the task the text must describe; `want`: field 22 another form gave, -1 for none */
static long long check_pidstat(const char *what, const char *text, long n, int pid, long long want)
{
    long long f22 = n > 0 ? pf_stat_field(text, 22) : -1;
    CHECK(n > 0 && atoi(text) == pid && f22 >= 0, "%s: not the stat line of %d: '%.60s'", what, pid, n > 0 ? text : "");
    if (want >= 0) CHECK(f22 == want, "%s: field 22 is %lld, another form gave %lld", what, f22, want);
    return f22;
}

/* A task created between the virtual instants v0 and v1 has start ticks
 * `f22`. Two ticks of play below: the kernel's tick is a floor, and so is the
 * tick on the virtual grid (in `real` the grids coincide: one tick). */
static void check_start(const char *what, long long f22, int64_t v0, int64_t v1)
{
    int64_t start = t_page()->rt_offset_ns + f22 * tick, below = (real_mode ? 1 : 2) * tick + 2 * T_MS;
    CHECK(start >= v0 - below && start <= v1 + 2 * T_MS,
          "%s: start %" PRId64 " is outside the fork window [%" PRId64 " - %" PRId64 ", %" PRId64 "]", what, start, v0,
          below, v1);
}

/* ---- a second thread: its own stat file ---------------------------------------------------- */
struct th { int tid; long long f22; int ok; };
static void *thread_main(void *arg)
{
    struct th *t = arg;
    char b[4096];
    t->tid = (int)syscall(SYS_gettid);
    long n = pf_shim_read("/proc/thread-self/stat", b, sizeof b);
    t->ok = n > 0 && atoi(b) == t->tid;
    t->f22 = n > 0 ? pf_stat_field(b, 22) : -1;
    return NULL;
}

int main(int argc, char **argv)
{
    T_BEGIN("procfs: path forms and entry points");
    real_mode = pf_is_real_mode(argc, argv);
    tick = pf_tick_ns();
    char path[256], what[512];

    CHECK(pf_raw_read("/proc/stat", raw, sizeof raw) > 0, "cannot read /proc/stat");
    raw_btime = pf_btime(raw);

    system("rm -rf /tmp/pfs && mkdir -p /tmp/pfs/d");
    CHECK(symlink("/proc", "/tmp/pfs/ln") == 0 && symlink("/proc/stat", "/tmp/pfs/stat") == 0
          && symlink("/proc/uptime", "/tmp/pfs/uptime") == 0, "symlink: %s", strerror(errno));
    FILE *f = fopen("/tmp/pfs/d/stat", "w");
    fputs("btime 12345\nplain file\n", f);
    fclose(f);
    f = fopen("/tmp/pfs/d/uptime", "w");
    fputs("1.00 2.00\n", f);
    fclose(f);

    /* a stopped child whose comm defeats a parser that counts blanks or takes the first ')' */
    int64_t v0 = t_virt_ns(CLOCK_REALTIME);
    pid_t child = fork();
    if (child == 0) {
        prctl(PR_SET_NAME, ") 1 2 (x) 3 4", 0, 0, 0);
        raise(SIGSTOP);
        _exit(0);
    }
    int status;
    CHECK(waitpid(child, &status, WUNTRACED) == child && WIFSTOPPED(status), "the child did not stop");
    int64_t v1 = t_virt_ns(CLOCK_REALTIME);
    snprintf(path, sizeof path, "/proc/%d/stat", (int)child);
    char craw[4096];
    CHECK(pf_raw_read(path, craw, sizeof craw) > 0, "cannot read %s", path);
    long long raw_f22 = pf_stat_field(craw, 22);
    CHECK(strstr(craw, "() 1 2 (x) 3 4) T ") != NULL, "the child's comm is not in place: '%.50s'", craw);

    /* ---- A. every entry point, absolute paths -------------------------------------------- */
    int procfd = open("/proc", O_RDONLY | O_DIRECTORY);
    long long child_f22 = -1;
    for (int how = 0; how < H_COUNT; how++) {
        int dirfd = how >= H_AT_FIRST ? procfd : AT_FDCWD;      /* an absolute path ignores it */
        long n = get(how, dirfd, "/proc/stat", buf);
        if (n == -2) { printf("     %s: not on this platform\n", how_name[how]); continue; }
        snprintf(what, sizeof what, "%s /proc/stat", how_name[how]);
        check_stat(what, buf, n);

        int64_t b0 = t_virt_ns(CLOCK_BOOTTIME);
        n = get(how, dirfd, "/proc/uptime", buf);
        snprintf(what, sizeof what, "%s /proc/uptime", how_name[how]);
        check_uptime(what, buf, n, b0);

        n = get(how, dirfd, path, buf);
        snprintf(what, sizeof what, "%s %s", how_name[how], path);
        child_f22 = check_pidstat(what, buf, n, (int)child, child_f22);
        if (how == 0 && n > 0) {
            check_start("the stopped child", child_f22, v0, v1);
            if (real_mode) {
                CHECK(strcmp(buf, craw) == 0, "real mode: the stat line differs from the kernel's:\n%s%s", buf, craw);
            } else {
                const char *a = pf_stat_field_ptr(buf, 22), *b = pf_stat_field_ptr(craw, 22);
                CHECK(a && b && a - buf == b - craw && memcmp(buf, craw, (size_t)(a - buf)) == 0,
                      "fields 1 to 21 differ from the kernel's:\n%s%s", buf, craw);
                CHECK(a && b && strcmp(strchr(a, ' '), strchr(b, ' ')) == 0,
                      "the fields after 22 differ from the kernel's:\n%s%s", buf, craw);
                /* the child started just now: its ticks are ahead of the kernel's by as much as the
                   virtual time since boot is ahead of the real one (7200 s after run.sh's sleep) */
                int64_t skew = t_virt_ns(CLOCK_BOOTTIME) - vt_real_clock_ns(CLOCK_BOOTTIME);
                CHECK(llabs((child_f22 - raw_f22) - skew / tick) <= 2,
                      "field 22 is %lld, the kernel's %lld, the clocks are %" PRId64 " ticks apart", child_f22, raw_f22,
                      skew / tick);
            }
            strcpy(ref, buf);
        } else if (n > 0) {
            CHECK(strcmp(buf, ref) == 0, "%s: the text differs from open()'s:\n%s%s", what, buf, ref);
        }
    }

    /* ---- B. path forms, relative to the working directory ------------------------------------ */
    char cdir[64], ctask[96], crel[64];
    snprintf(cdir, sizeof cdir, "/proc/%d", (int)child);
    snprintf(ctask, sizeof ctask, "/proc/%d/task/%d", (int)child, (int)child);
    snprintf(crel, sizeof crel, "%d/stat", (int)child);
    static const int hows_b[] = { H_OPEN, H_OPEN64, H_FOPEN_R, H_SYS_OPENAT, H_OPENAT, H_OPEN_2 };
    struct { const char *cwd, *path; int kind; } forms[] = {
        { "/", "//proc//stat", 's' },               { "/", "/proc/./stat", 's' },
        { "/", "/proc/self/../stat", 's' },         { "/", "/proc/self/task/../../stat", 's' },
        { "/", "proc/stat", 's' },                  { "/proc", "stat", 's' },
        { "/proc", "./stat", 's' },                 { "/proc/self", "../stat", 's' },
        { "/tmp", "pfs/ln/stat", 's' },             { "/", "/tmp/pfs/ln/stat", 's' },
        { "/", "/tmp/pfs/stat", 's' },              { "/tmp/pfs", "stat", 's' },
        { "/proc", "uptime", 'u' },                 { "/", "/proc/self/../uptime", 'u' },
        { "/", "/tmp/pfs/ln/uptime", 'u' },         { "/tmp/pfs", "uptime", 'u' },
        { "/proc/self/task", "../../uptime", 'u' },
        { cdir, "stat", 'p' },                      { ctask, "stat", 'p' },
        { "/proc", crel, 'p' },                     { cdir, "task/../stat", 'p' },
        { "/tmp/pfs/ln", crel, 'p' },
    };
    for (size_t i = 0; i < sizeof forms / sizeof forms[0]; i++) {
        CHECK(chdir(forms[i].cwd) == 0, "chdir %s: %s", forms[i].cwd, strerror(errno));
        for (size_t h = 0; h < sizeof hows_b / sizeof hows_b[0]; h++) {
            int64_t b0 = t_virt_ns(CLOCK_BOOTTIME);
            long n = get(hows_b[h], AT_FDCWD, forms[i].path, buf);
            snprintf(what, sizeof what, "%s '%s' in %s", how_name[hows_b[h]], forms[i].path, forms[i].cwd);
            if (forms[i].kind == 's') check_stat(what, buf, n);
            else if (forms[i].kind == 'u') check_uptime(what, buf, n, b0);
            else check_pidstat(what, buf, n, (int)child, child_f22);
        }
    }
    CHECK(chdir("/") == 0, "chdir /");

    /* ---- C. relative to a directory descriptor -------------------------------------------------- */
    static const int hows_c[] = { H_OPENAT, H_OPENAT64, H_OPENAT_2, H_OPENAT64_2, H_SYS_OPENAT, H_SYS_OPENAT2 };
    struct { const char *dir, *path; int kind; } atforms[] = {
        { "/proc", "stat", 's' },       { "/", "proc/stat", 's' },      { "/proc/self", "../stat", 's' },
        { "/tmp/pfs", "ln/stat", 's' }, { "/tmp/pfs/ln", "stat", 's' },
        { "/proc", "uptime", 'u' },     { "/tmp/pfs", "uptime", 'u' },
        { cdir, "stat", 'p' },          { ctask, "stat", 'p' },         { "/proc", crel, 'p' },
    };
    for (size_t i = 0; i < sizeof atforms / sizeof atforms[0]; i++) {
        int dfd = open(atforms[i].dir, O_RDONLY | O_DIRECTORY);
        CHECK(dfd >= 0, "open %s: %s", atforms[i].dir, strerror(errno));
        for (size_t h = 0; h < sizeof hows_c / sizeof hows_c[0]; h++) {
            int64_t b0 = t_virt_ns(CLOCK_BOOTTIME);
            long n = get(hows_c[h], dfd, atforms[i].path, buf);
            if (n == -2) continue;
            snprintf(what, sizeof what, "%s (dir %s, '%s')", how_name[hows_c[h]], atforms[i].dir, atforms[i].path);
            if (atforms[i].kind == 's') check_stat(what, buf, n);
            else if (atforms[i].kind == 'u') check_uptime(what, buf, n, b0);
            else check_pidstat(what, buf, n, (int)child, child_f22);
        }
        close(dfd);
    }

    /* ---- D. self, thread-self, a second thread ------------------------------------------------------ */
    int me = getpid();
    snprintf(path, sizeof path, "/proc/%d/stat", me);
    long long my_f22 = check_pidstat(path, buf, pf_shim_read(path, buf, sizeof buf), me, -1);
    const char *selfs[] = { "/proc/self/stat", "/proc/thread-self/stat" };
    for (int i = 0; i < 2; i++)
        check_pidstat(selfs[i], buf, pf_shim_read(selfs[i], buf, sizeof buf), me, my_f22);
    snprintf(path, sizeof path, "/proc/self/task/%d/stat", me);
    check_pidstat(path, buf, pf_shim_read(path, buf, sizeof buf), me, my_f22);
    snprintf(path, sizeof path, "/proc/%d/task/%d/stat", me, me);
    check_pidstat(path, buf, get(H_FOPEN_R, AT_FDCWD, path, buf), me, my_f22);
    CHECK(chdir("/proc/self") == 0, "chdir /proc/self");
    check_pidstat("'stat' in /proc/self", buf, pf_shim_read("stat", buf, sizeof buf), me, my_f22);
    CHECK(chdir("/proc/thread-self") == 0, "chdir /proc/thread-self");
    check_pidstat("'stat' in /proc/thread-self", buf, get(H_FOPEN_R, AT_FDCWD, "stat", buf), me, my_f22);
    CHECK(chdir("/") == 0, "chdir /");
    check_pidstat("openat(/proc, self/stat)", buf, get(H_OPENAT, procfd, "self/stat", buf), me, my_f22);
    check_pidstat("openat(/proc, thread-self/stat)", buf, get(H_SYS_OPENAT, procfd, "thread-self/stat", buf), me, my_f22);

    struct th th = { 0, -1, 0 };
    pthread_t pt;
    int64_t w0 = t_virt_ns(CLOCK_REALTIME);
    pthread_create(&pt, NULL, thread_main, &th);
    pthread_join(pt, NULL);         /* the task is gone after the join: its file was read inside */
    int64_t w1 = t_virt_ns(CLOCK_REALTIME);
    CHECK(th.ok && th.tid != me, "/proc/thread-self/stat in a second thread is not that thread's");
    check_start("a second thread", th.f22, w0, w1);
    CHECK(th.f22 >= my_f22, "the thread (%lld) started before its process (%lld)", th.f22, my_f22);

    /* ---- E. everything else is the real file ---------------------------------------------------------- */
    const char *plain[] = { "/proc/self/status", "/proc/loadavg", "/proc/self/statm", "/proc/meminfo", "/proc/self/sched" };
    for (size_t i = 0; i < sizeof plain / sizeof plain[0]; i++) {
        struct statfs sf;
        int fd = open(plain[i], O_RDONLY);
        if (fd < 0 && errno == ENOENT) continue;
        CHECK(fd >= 0 && fstatfs(fd, &sf) == 0 && sf.f_type == 0x9fa0, "%s is not served by procfs any more", plain[i]);
        if (fd >= 0) close(fd);
    }
    static const int hows_e[] = { H_OPEN, H_FOPEN_R, H_OPENAT, H_SYS_OPENAT, H_OPEN_2 };
    for (size_t h = 0; h < sizeof hows_e / sizeof hows_e[0]; h++) {
        long n = get(hows_e[h], AT_FDCWD, "/tmp/pfs/d/stat", buf);
        CHECK(n > 0 && strcmp(buf, "btime 12345\nplain file\n") == 0, "%s: a plain file named stat was changed: '%s'",
              how_name[hows_e[h]], n > 0 ? buf : "");
        n = get(hows_e[h], AT_FDCWD, "/tmp/pfs/d/uptime", buf);
        CHECK(n > 0 && strcmp(buf, "1.00 2.00\n") == 0, "%s: a plain file named uptime was changed", how_name[hows_e[h]]);
    }
    int dfd = open("/proc/net/stat", O_RDONLY | O_DIRECTORY);         /* a directory of that name */
    if (dfd >= 0) {
        struct stat st;
        CHECK(fstat(dfd, &st) == 0 && S_ISDIR(st.st_mode), "/proc/net/stat is not a directory any more");
        close(dfd);
    }

    close(procfd);
    kill(child, SIGKILL);
    waitpid(child, NULL, 0);
    system("rm -rf /tmp/pfs");
    return T_END();
}
