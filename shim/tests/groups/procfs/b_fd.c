/* Group procfs, part b: the descriptor that an open of a rewritten /proc
 * file returns is the descriptor the caller asked for:
 * its number, its flags, errno, the mode argument of the variadic forms,
 * read / lseek / fstat as on a read-only regular file, fresh content after a
 * rewind, and all of it from threads, from a signal handler and across fork.
 *
 *     b_fd [real]
 */
#include "procfs.h"

#include <pthread.h>
#include <sys/time.h>

static int real_mode;
static char buf[PF_CAP], buf2[PF_CAP];

/* ---- 1. the descriptor number, and no descriptor left behind --------------------------------- */
static void t_numbers(void)
{
    const char *files[] = { "/proc/stat", "/proc/uptime", "/proc/self/stat" };
    for (int i = 0; i < 3; i++) {
        int probe = open("/dev/null", O_RDONLY);
        close(probe);
        int fd = open(files[i], O_RDONLY);
        CHECK(fd == probe, "%s: descriptor %d, the lowest free one was %d", files[i], fd, probe);
        close(fd);
        FILE *f = fopen(files[i], "r");
        CHECK(f && fileno(f) == probe, "fopen %s: descriptor %d, the lowest free one was %d", files[i], f ? fileno(f) : -1,
              probe);
        if (f) fclose(f);
    }
    int saved = dup(0);
    close(0);
    int fd = open("/proc/uptime", O_RDONLY);
    CHECK(fd == 0, "with descriptor 0 free, open returned %d", fd);
    CHECK(pf_read_fd(fd, buf, sizeof buf) > 0 && pf_uptime_ns(buf) > 0, "descriptor 0 does not read as /proc/uptime");
    close(fd);
    dup2(saved, 0);
    close(saved);

    int before = pf_count_fds();
    for (int i = 0; i < 300; i++) {
        int a = open("/proc/stat", O_RDONLY), b = openat(AT_FDCWD, "/proc/uptime", O_RDONLY | O_CLOEXEC);
        int c = open("/proc/thread-self/stat", O_RDONLY);
        FILE *f = fopen("/proc/self/stat", "re");
        if (a < 0 || b < 0 || c < 0 || !f) { CHECK(0, "open failed in the loop: %s", strerror(errno)); break; }
        lseek(a, 0, SEEK_SET);
        close(a); close(b); close(c); fclose(f);
    }
    CHECK(pf_count_fds() == before, "descriptors leaked: %d before, %d after 1200 opens", before, pf_count_fds());
}

/* ---- 2. flags ---------------------------------------------------------------------------------- */
static void t_flags(void)
{
    int fd = open("/proc/uptime", O_RDONLY);
    CHECK((fcntl(fd, F_GETFD) & FD_CLOEXEC) == 0, "open without O_CLOEXEC: FD_CLOEXEC is set");
    CHECK((fcntl(fd, F_GETFL) & O_ACCMODE) == O_RDONLY, "access mode is not O_RDONLY");
    errno = 0;
    CHECK(write(fd, "x", 1) == -1 && errno == EBADF, "write on the descriptor: errno %d, wanted EBADF", errno);
    close(fd);

    fd = open("/proc/self/stat", O_RDONLY | O_CLOEXEC | O_NONBLOCK);
    CHECK((fcntl(fd, F_GETFD) & FD_CLOEXEC) != 0, "open with O_CLOEXEC: FD_CLOEXEC is not set");
    CHECK((fcntl(fd, F_GETFL) & O_NONBLOCK) != 0, "O_NONBLOCK was lost");
    lseek(fd, 0, SEEK_SET);                                     /* the rewind keeps both */
    CHECK((fcntl(fd, F_GETFD) & FD_CLOEXEC) != 0 && (fcntl(fd, F_GETFL) & O_NONBLOCK) != 0, "the rewind lost a flag");
    close(fd);

    fd = openat(AT_FDCWD, "/proc/stat", O_RDONLY | O_CLOEXEC);
    CHECK((fcntl(fd, F_GETFD) & FD_CLOEXEC) != 0, "openat with O_CLOEXEC: FD_CLOEXEC is not set");
    close(fd);

    FILE *f = fopen("/proc/uptime", "re");
    CHECK(f && (fcntl(fileno(f), F_GETFD) & FD_CLOEXEC) != 0, "fopen(\"re\"): FD_CLOEXEC is not set");
    if (f) fclose(f);
    f = fopen("/proc/uptime", "r");
    CHECK(f && (fcntl(fileno(f), F_GETFD) & FD_CLOEXEC) == 0, "fopen(\"r\"): FD_CLOEXEC is set");
    char line[128];
    CHECK(f && fgets(line, sizeof line, f) && pf_uptime_ns(line) > 0 && !fgets(line, sizeof line, f) && feof(f),
          "fgets on /proc/uptime");
    if (f) fclose(f);
}

/* ---- 3. read, lseek, fstat, pread ------------------------------------------------------------------ */
static void t_regular_file(void)
{
    const char *files[] = { "/proc/stat", "/proc/uptime", "/proc/self/stat" };
    for (int i = 0; i < 3; i++) {
        struct stat st;
        int fd = open(files[i], O_RDONLY);
        long n = pf_read_fd(fd, buf, sizeof buf);
        CHECK(n > 0, "%s: empty", files[i]);
        CHECK(read(fd, buf2, 16) == 0, "%s: no end of file after the content", files[i]);
        CHECK(fstat(fd, &st) == 0 && S_ISREG(st.st_mode) && (st.st_mode & 0777) == 0444,
              "%s: fstat mode %o, wanted a regular file 0444", files[i], (unsigned)st.st_mode);
        CHECK(st.st_size == n, "%s: st_size %lld, %ld bytes were read", files[i], (long long)st.st_size, n);
        CHECK(lseek(fd, 0, SEEK_CUR) == n && lseek(fd, 0, SEEK_END) == n, "%s: lseek does not report the size", files[i]);
        CHECK(lseek(fd, 3, SEEK_SET) == 3 && pf_read_fd(fd, buf2, sizeof buf2) == n - 3 && strcmp(buf2, buf + 3) == 0,
              "%s: a read after lseek(3) is not the content from byte 3", files[i]);
        CHECK(pread(fd, buf2, 4, 1) == 4 && memcmp(buf2, buf + 1, 4) == 0, "%s: pread", files[i]);
        close(fd);

        fd = open(files[i], O_RDONLY);                          /* one byte at a time */
        long got = 0;
        char c;
        while (read(fd, &c, 1) == 1) got++;
        close(fd);
        /* /proc/stat counters move between two opens; its length may differ by a few digits */
        CHECK(i == 0 ? (got > n - 64 && got < n + 64) : got == n, "%s: %ld bytes in single-byte reads, %ld at once",
              files[i], got, n);
    }
}

/* ---- 4. errno --------------------------------------------------------------------------------------- */
static void t_errno(void)
{
    const char *volatile null_path = NULL;
    errno = 4242;
    int fd = open("/proc/uptime", O_RDONLY);
    CHECK(fd >= 0 && errno == 4242, "a successful open changed errno to %d", errno);
    close(fd);
    FILE *f = fopen("/proc/self/stat", "r");
    CHECK(f && errno == 4242, "a successful fopen changed errno to %d", errno);
    if (f) fclose(f);

    errno = 0;
    CHECK(open("/proc/4194399/stat", O_RDONLY) == -1 && errno == ENOENT, "no such pid: errno %d, wanted ENOENT", errno);
    errno = 0;
    CHECK(fopen("/proc/4194399/stat", "r") == NULL && errno == ENOENT, "fopen, no such pid: errno %d", errno);
    /* a bad path pointer is the kernel's to refuse (the wrappers look at the path only after a
       successful open). Under user-mode emulation (linux/amd64 on an arm64 host) the emulator
       itself faults on such a pointer, shim or no shim: seen with the raw system call in a child. */
    pid_t probe = fork();
    if (probe == 0) {
        vt_sc(SYS_openat, AT_FDCWD, 0, O_RDONLY);
        _exit(0);
    }
    int pst = 0;
    waitpid(probe, &pst, 0);
    if (WIFSIGNALED(pst)) {
        printf("     a NULL path kills the process on this platform (emulation): not checked\n");
    } else {
        errno = 0;
        CHECK(open(null_path, O_RDONLY) == -1 && errno == EFAULT, "NULL path: errno %d, wanted EFAULT", errno);
        errno = 0;
        CHECK(openat(AT_FDCWD, null_path, O_RDONLY) == -1 && errno == EFAULT, "openat, NULL path: errno %d", errno);
    }
    errno = 0;
    CHECK(open("/proc/stat/", O_RDONLY) == -1 && errno == ENOTDIR, "trailing slash: errno %d, wanted ENOTDIR", errno);
    errno = 0;
    CHECK(open("/proc/uptime", O_RDONLY | O_DIRECTORY) == -1 && errno == ENOTDIR, "O_DIRECTORY: errno %d", errno);
    errno = 0;
    CHECK(openat(-1, "stat", O_RDONLY) == -1 && errno == EBADF, "openat on a bad directory: errno %d", errno);
    errno = 0;
    CHECK(open("/proc/uptime", O_RDONLY | O_CREAT | O_EXCL, 0600) == -1 && errno == EEXIST, "O_EXCL: errno %d", errno);

    /* a process that is gone, and one that is a zombie */
    pid_t z = fork();
    if (z == 0) _exit(0);
    char path[64];
    snprintf(path, sizeof path, "/proc/%d/stat", (int)z);
    siginfo_t si;
    waitid(P_PID, (id_t)z, &si, WEXITED | WNOWAIT);            /* exited, not reaped */
    long n = pf_shim_read(path, buf, sizeof buf);
    const char *state = n > 0 ? pf_stat_field_ptr(buf, 3) : NULL;
    CHECK(state && *state == 'Z' && pf_stat_field(buf, 22) >= 0, "zombie: '%.60s'", n > 0 ? buf : "");
    waitpid(z, NULL, 0);
    errno = 0;
    CHECK(open(path, O_RDONLY) == -1 && errno == ENOENT, "a reaped process: errno %d, wanted ENOENT", errno);
}

/* ---- 5. the mode argument ------------------------------------------------------------------------------ */
static void t_mode(void)
{
    struct stat st;
    mode_t old = umask(0);
    system("rm -rf /tmp/pfs_mode && mkdir -p /tmp/pfs_mode");
    int fd = open("/tmp/pfs_mode/stat", O_CREAT | O_WRONLY | O_EXCL, 0640);
    CHECK(fd >= 0 && fstat(fd, &st) == 0 && (st.st_mode & 07777) == 0640, "open(O_CREAT, 0640): mode %o", (unsigned)st.st_mode);
    CHECK(write(fd, "data\n", 5) == 5, "write to a new file named stat");
    close(fd);
    fd = open64("/tmp/pfs_mode/uptime", O_CREAT | O_RDWR, 0604);
    CHECK(fd >= 0 && fstat(fd, &st) == 0 && (st.st_mode & 07777) == 0604, "open64(O_CREAT, 0604): mode %o", (unsigned)st.st_mode);
    close(fd);
    int dfd = open("/tmp/pfs_mode", O_RDONLY | O_DIRECTORY);
    fd = openat(dfd, "b", O_CREAT | O_WRONLY, 0751);
    CHECK(fd >= 0 && fstat(fd, &st) == 0 && (st.st_mode & 07777) == 0751, "openat(O_CREAT, 0751): mode %o", (unsigned)st.st_mode);
    close(fd);
    fd = openat64(dfd, "c", O_CREAT | O_WRONLY, 0444);
    CHECK(fd >= 0 && fstat(fd, &st) == 0 && (st.st_mode & 07777) == 0444, "openat64(O_CREAT, 0444): mode %o", (unsigned)st.st_mode);
    close(fd);
    close(dfd);
    fd = open("/tmp/pfs_mode", O_TMPFILE | O_RDWR, 0600);
    if (fd >= 0 || errno != EOPNOTSUPP) {
        CHECK(fd >= 0 && fstat(fd, &st) == 0 && (st.st_mode & 07777) == 0600, "open(O_TMPFILE, 0600): mode %o, errno %d",
              (unsigned)st.st_mode, errno);
        if (fd >= 0) close(fd);
    }
    fd = (int)syscall(SYS_openat, AT_FDCWD, "/tmp/pfs_mode/d", O_CREAT | O_WRONLY, 0660);
    CHECK(fd >= 0 && fstat(fd, &st) == 0 && (st.st_mode & 07777) == 0660, "syscall(SYS_openat, O_CREAT, 0660): mode %o",
          (unsigned)st.st_mode);
    close(fd);
    /* read back the plain file named stat: the real file, with its own inode */
    struct stat on_disk;
    fd = open("/tmp/pfs_mode/stat", O_RDONLY);
    CHECK(fd >= 0 && fstat(fd, &st) == 0 && stat("/tmp/pfs_mode/stat", &on_disk) == 0 && st.st_ino == on_disk.st_ino
          && st.st_dev == on_disk.st_dev, "a plain file named stat was not opened as itself");
    CHECK(pf_read_fd(fd, buf, sizeof buf) == 5 && strcmp(buf, "data\n") == 0, "a plain file named stat reads '%s'", buf);
    close(fd);
    system("rm -rf /tmp/pfs_mode");
    umask(old);
}

/* ---- 6. a descriptor kept open and rewound ----------------------------------------------------------------- */
static long long ctxt_of(const char *s)
{
    const char *p = strstr(s, "\nctxt ");
    return p ? strtoll(p + 6, NULL, 10) : -1;
}

static void t_rewind(void)
{
    int up = open("/proc/uptime", O_RDONLY), st = open("/proc/stat", O_RDONLY), me = open("/proc/self/stat", O_RDONLY);
    FILE *f = fopen("/proc/uptime", "r");
    setvbuf(f, NULL, _IONBF, 0);
    CHECK(pf_read_fd(up, buf, sizeof buf) > 0, "read /proc/uptime");
    int64_t u1 = pf_uptime_ns(buf);
    CHECK(pf_read_fd(st, buf, sizeof buf) > 0, "read /proc/stat");
    long long c1 = ctxt_of(buf), bt1 = pf_btime(buf);
    CHECK(pf_read_fd(me, buf, sizeof buf) > 0, "read /proc/self/stat");
    long long s1 = pf_stat_field(buf, 22), utime1 = pf_stat_field(buf, 14) + pf_stat_field(buf, 15);
    CHECK(fgets(buf, 128, f) != NULL, "fgets");

    int64_t d = real_mode ? 300 * T_MS : 3600 * T_S;            /* sim: the clock jumps an hour */
    struct timespec ts = t_ts(d);
    struct t_span sp = t_start();
    nanosleep(&ts, NULL);
    T_CHECK_SPAN(sp, d, 0, "nanosleep between two reads");
    for (volatile unsigned long i = 0; i < 30000000UL; i++) { }   /* some CPU time for field 14 */

    CHECK(lseek(up, 0, SEEK_SET) == 0 && pf_read_fd(up, buf, sizeof buf) > 0, "re-read /proc/uptime");
    int64_t u2 = pf_uptime_ns(buf);
    CHECK(u2 - u1 >= d - 10 * T_MS && u2 - u1 <= d + 2 * T_S * t_slack(),
          "uptime on a rewound descriptor grew by %" PRId64 " ns over a sleep of %" PRId64, u2 - u1, d);
    CHECK(lseek64(st, 0, SEEK_SET) == 0 && pf_read_fd(st, buf, sizeof buf) > 0, "re-read /proc/stat");
    CHECK(ctxt_of(buf) > c1, "/proc/stat on a rewound descriptor is the old copy (ctxt %lld, was %lld)", ctxt_of(buf), c1);
    CHECK(pf_btime(buf) == bt1, "btime changed across a sleep: %lld, was %lld", pf_btime(buf), bt1);
    CHECK(syscall(SYS_lseek, me, 0, SEEK_SET) == 0 && pf_read_fd(me, buf, sizeof buf) > 0, "re-read /proc/self/stat");
    CHECK(pf_stat_field(buf, 22) == s1, "this process's start moved across a sleep: %lld, was %lld", pf_stat_field(buf, 22), s1);
    CHECK(pf_stat_field(buf, 14) + pf_stat_field(buf, 15) > utime1, "the stat line on a rewound descriptor is the old copy");

    /* a rewind through the stream's descriptor (unbuffered stream) */
    CHECK(lseek(fileno(f), 0, SEEK_SET) == 0 && fgets(buf, 128, f) && pf_uptime_ns(buf) - u1 >= d - 10 * T_MS,
          "uptime through a stream whose descriptor was rewound");
    fclose(f);

    /* pread at offset 0 reads the file of now and leaves the offset alone */
    int pr = open("/proc/uptime", O_RDONLY);
    char c;
    CHECK(read(pr, &c, 1) == 1, "read one byte");
    ts = t_ts(real_mode ? 50 * T_MS : 600 * T_S);
    nanosleep(&ts, NULL);
    long n = pread(pr, buf, 127, 0);
    buf[n > 0 ? n : 0] = 0;
    int64_t u3 = pf_uptime_ns(buf);
    CHECK(n > 0 && u3 - u2 >= (real_mode ? 40 * T_MS : 600 * T_S - 10 * T_MS), "pread at 0 gave the old copy (%" PRId64
          " after %" PRId64 ")", u3, u2);
    CHECK(lseek(pr, 0, SEEK_CUR) == 1, "pread moved the offset to %ld", (long)lseek(pr, 0, SEEK_CUR));
    n = pread64(pr, buf2, 127, 0);
    buf2[n > 0 ? n : 0] = 0;
    CHECK(n > 0 && pf_uptime_ns(buf2) >= u3, "pread64 at 0");
    n = syscall(SYS_pread64, pr, buf2, 127, 0);
    CHECK(n > 0, "syscall(SYS_pread64)");
    close(pr);

    /* across fork: the child rewinds the descriptor it inherited */
    fflush(NULL);
    pid_t pid = fork();
    if (pid == 0) {
        char b[256];
        int ok = lseek(up, 0, SEEK_SET) == 0 && pf_read_fd(up, b, sizeof b) > 0 && pf_uptime_ns(b) >= u2;
        int own = pf_shim_read("/proc/self/stat", b, sizeof b) > 0 && atoi(b) == getpid();
        _exit(ok && own ? 0 : 1);
    }
    int status = -1;
    waitpid(pid, &status, 0);
    CHECK(WIFEXITED(status) && WEXITSTATUS(status) == 0, "a forked child could not use an inherited descriptor (status %d)", status);

    /* the number goes to another file: a rewind of that file must leave it alone */
    close(up);
    int other = open("/tmp/pfs_other", O_CREAT | O_RDWR | O_TRUNC, 0600);
    CHECK(other == up, "expected the freed number %d, got %d", up, other);
    CHECK(write(other, "hello", 5) == 5 && lseek(other, 0, SEEK_SET) == 0 && read(other, buf, 5) == 5
          && memcmp(buf, "hello", 5) == 0, "a file that reuses the number of a closed /proc/uptime was disturbed");
    close(other);
    unlink("/tmp/pfs_other");
    close(st);
    close(me);
}

/* ---- 6b. stdio streams kept open (procps 4: fflush, rewind, fread) ---------------------------------------------- */
static long slurp(FILE *f, char *out)
{
    long n = (long)fread(out, 1, PF_CAP - 1, f);
    out[n] = 0;
    return n;
}

static void t_stdio_rewind(void)
{
    FILE *st = fopen("/proc/stat", "r"), *up = fopen("/proc/uptime", "r");
    CHECK(st && up, "fopen");
    if (!st || !up) return;
    CHECK(slurp(st, buf) > 0 && feof(st), "read /proc/stat through a stream");
    long long c1 = ctxt_of(buf), bt = pf_btime(buf);
    char first[128], again[128];
    struct timespec ts = t_ts(real_mode ? 50 * T_MS : 600 * T_S);
    int64_t step = real_mode ? 40 * T_MS : 600 * T_S - 10 * T_MS;

    /* (a) a stream that knows its offset (it did a seek) and has the start of the file in its
       buffer: libc answers a rewind from that buffer, without a system call. The stream then shows
       the copy it has, once, and after it the end of the file (not that copy followed by the new
       file). */
    CHECK(fseek(up, 0, SEEK_SET) == 0, "fseek on a fresh stream");
    CHECK(fgets(first, sizeof first, up) != NULL, "fgets /proc/uptime");
    int64_t u1 = pf_uptime_ns(first);
    if (real_mode) {
        nanosleep(&ts, NULL);
    } else {                                    /* sleep until the uptime has one digit more: the new file is longer */
        int64_t next = 10;
        while (next <= u1 / T_S) next *= 10;
        int64_t need = next - u1 / T_S + 1;
        if (need > 8000000) need = 600;         /* beyond 2^53 ns a sleep is untimed: a host up for months */
        struct timespec longer = { (time_t)need, 0 };
        nanosleep(&longer, NULL);
    }
    rewind(up);
    CHECK(fgets(again, sizeof again, up) && strcmp(again, first) == 0, "rewind inside the buffer: '%s' after '%s'", again, first);
    CHECK(fgets(again, sizeof again, up) == NULL && feof(up), "rewind inside the buffer: more text after the line: '%s'", again);

    /* (a2) the stream saw the end of the file: libc forgot the offset, the rewind is a real seek */
    rewind(up);
    CHECK(fgets(again, sizeof again, up) && pf_uptime_ns(again) - u1 >= step, "rewind after the end of the file: '%s' after '%s'",
          again, first);
    u1 = pf_uptime_ns(again);
    nanosleep(&ts, NULL);

    /* (b) fflush drops the buffer: each of the ways back to 0 then reads the file of now */
    int64_t last = u1;
    fpos_t zero;
    for (int how = 0; how < 5; how++) {
        static const char *const name[] = { "rewind", "fseek", "fseeko", "fseeko64", "fsetpos" };
        fflush(up);
        switch (how) {
        case 0: rewind(up); break;
        case 1: CHECK(fseek(up, 0, SEEK_SET) == 0, "fseek"); break;
        case 2: CHECK(fseeko(up, 0, SEEK_SET) == 0, "fseeko"); break;
        case 3: CHECK(fseeko64(up, 0, SEEK_SET) == 0, "fseeko64"); break;
        case 4: CHECK(fsetpos(up, &zero) == 0, "fsetpos"); break;
        }
        if (how == 0) CHECK(fgetpos(up, &zero) == 0, "fgetpos at 0");
        long n = slurp(up, buf);
        int64_t u = pf_uptime_ns(buf);
        CHECK(n > 0 && feof(up) && u - last >= step, "fflush + %s: uptime %" PRId64 " after %" PRId64 " and a sleep", name[how],
              u, last);
        last = u;
        nanosleep(&ts, NULL);
    }
    fflush(st);
    rewind(st);
    CHECK(slurp(st, buf) > 0 && ctxt_of(buf) > c1 && pf_btime(buf) == bt,
          "fflush + rewind on /proc/stat: ctxt %lld (was %lld), btime %lld (was %lld)", ctxt_of(buf), c1, pf_btime(buf), bt);
    fclose(st);
    fclose(up);
}

/* ---- 7. from a signal handler, while the main program is inside the same calls ---------------------------------- */
static int g_sig_fd = -1;
static volatile int g_sig_runs, g_sig_bad;

static void on_alarm(int sig)
{
    (void)sig;
    char b[512];
    int saved = errno, fd = open("/proc/uptime", O_RDONLY | O_CLOEXEC);
    if (fd < 0) { g_sig_bad++; errno = saved; return; }
    long n = read(fd, b, sizeof b - 1);
    b[n > 0 ? n : 0] = 0;
    if (n <= 0 || b[0] < '0' || b[0] > '9' || !strchr(b, '.')) g_sig_bad++;
    close(fd);
    if (lseek(g_sig_fd, 0, SEEK_SET) != 0 || (n = read(g_sig_fd, b, sizeof b - 1)) <= 0 || atoi(b) != getpid()) g_sig_bad++;
    g_sig_runs++;
    errno = saved;
}

static void t_signal(void)
{
    struct sigaction sa, old;
    memset(&sa, 0, sizeof sa);
    sa.sa_handler = on_alarm;
    sa.sa_flags = SA_RESTART;
    sigaction(SIGALRM, &sa, &old);
    g_sig_fd = open("/proc/self/stat", O_RDONLY);
    int before = pf_count_fds(), me = getpid(), bad = 0;
    /* a real interval timer (raw system call: the shim's setitimer is virtual) */
    struct itimerval it = { { 0, 500 }, { 0, 500 } }, off = { { 0, 0 }, { 0, 0 } };
    vt_sc(SYS_setitimer, ITIMER_REAL, &it, 0);
    int64_t end = t_real_ns() + 500 * T_MS;
    int rounds = 0;
    while (t_real_ns() < end || g_sig_runs < 20) {
        char b[4096];
        if (pf_shim_read("/proc/self/stat", b, sizeof b) <= 0 || atoi(b) != me) bad++;
        if (pf_shim_read("/proc/uptime", b, sizeof b) <= 0 || pf_uptime_ns(b) <= 0) bad++;
        FILE *f = fopen("/proc/stat", "r");
        if (!f || !fgets(b, sizeof b, f) || strncmp(b, "cpu ", 4) != 0) bad++;
        if (f) fclose(f);
        if (++rounds > 2000000 || t_real_ns() > end + 20 * T_S * t_slack()) break;
    }
    vt_sc(SYS_setitimer, ITIMER_REAL, &off, 0);
    sigaction(SIGALRM, &old, NULL);
    CHECK(g_sig_runs >= 20, "the handler ran %d times in %d rounds", g_sig_runs, rounds);
    CHECK(bad == 0 && g_sig_bad == 0, "%d bad reads in the main loop, %d in the handler (%d runs, %d rounds)", bad, g_sig_bad,
          g_sig_runs, rounds);
    CHECK(pf_count_fds() == before, "descriptors leaked under signals: %d before, %d after", before, pf_count_fds());
    close(g_sig_fd);
}

/* ---- 8. threads ---------------------------------------------------------------------------------------------- */
#define NTHREADS 8
static void *thread_loop(void *arg)
{
    long bad = 0;
    char b[4096];
    int tid = (int)syscall(SYS_gettid), up = open("/proc/uptime", O_RDONLY);
    int64_t last = 0;
    long long f22 = -1;
    (void)arg;
    for (int i = 0; i < 300; i++) {
        long n = pf_shim_read("/proc/thread-self/stat", b, sizeof b);
        long long s = n > 0 ? pf_stat_field(b, 22) : -1;
        if (n <= 0 || atoi(b) != tid || s < 0 || (f22 >= 0 && s != f22)) bad++;
        f22 = s;
        if (lseek(up, 0, SEEK_SET) != 0 || pf_read_fd(up, b, sizeof b) <= 0) { bad++; continue; }
        int64_t u = pf_uptime_ns(b);
        if (u < last) bad++;
        last = u;
        if ((i & 7) == 0) {                                     /* churn the table: more descriptors than it has slots */
            int fds[6];
            for (int k = 0; k < 6; k++) fds[k] = open(k & 1 ? "/proc/uptime" : "/proc/self/stat", O_RDONLY);
            for (int k = 0; k < 6; k++) { if (fds[k] < 0) bad++; else close(fds[k]); }
        }
    }
    close(up);
    return (void *)bad;
}

static void t_threads(void)
{
    pthread_t th[NTHREADS];
    int before = pf_count_fds();
    long bad = 0;
    for (int i = 0; i < NTHREADS; i++) pthread_create(&th[i], NULL, thread_loop, NULL);
    for (int i = 0; i < NTHREADS; i++) {
        void *r;
        pthread_join(th[i], &r);
        bad += (long)r;
    }
    CHECK(bad == 0, "%ld bad results in %d threads", bad, NTHREADS);
    CHECK(pf_count_fds() == before, "descriptors leaked in threads: %d before, %d after", before, pf_count_fds());
}

/* ---- 9. sysinfo ------------------------------------------------------------------------------------------------ */
static void t_sysinfo(void)
{
    struct sysinfo si, sr, raw;
    memset(&si, 0, sizeof si);
    CHECK(pf_shim_read("/proc/uptime", buf, sizeof buf) > 0, "read /proc/uptime");
    int64_t up = pf_uptime_ns(buf);
    CHECK(sysinfo(&si) == 0, "sysinfo: %s", strerror(errno));
    CHECK(syscall(SYS_sysinfo, &sr) == 0, "syscall(SYS_sysinfo): %s", strerror(errno));
    CHECK(vt_sc(SYS_sysinfo, &raw) == 0, "raw sysinfo");
    /* the kernel rounds up; /proc/uptime truncates to 10 ms */
    CHECK(si.uptime >= up / T_S && si.uptime <= up / T_S + 2, "sysinfo uptime %ld, /proc/uptime %" PRId64 " ns", (long)si.uptime, up);
    CHECK(sr.uptime >= si.uptime && sr.uptime <= si.uptime + 1, "syscall(SYS_sysinfo) uptime %ld, sysinfo() %ld",
          (long)sr.uptime, (long)si.uptime);
    CHECK(si.totalram == raw.totalram && si.mem_unit == raw.mem_unit && si.totalswap == raw.totalswap,
          "sysinfo changed a field other than uptime");
    int64_t skew = (t_virt_ns(CLOCK_BOOTTIME) - vt_real_clock_ns(CLOCK_BOOTTIME)) / T_S;
    CHECK(llabs((long long)(si.uptime - raw.uptime) - skew) <= 1, "sysinfo uptime %ld, the kernel's %ld, the clocks are %" PRId64
          " s apart", (long)si.uptime, (long)raw.uptime, skew);
    errno = 0;
    struct sysinfo *volatile bad = NULL;
    CHECK(sysinfo(bad) == -1 && errno == EFAULT, "sysinfo(NULL): errno %d, wanted EFAULT", errno);
}

int main(int argc, char **argv)
{
    T_BEGIN("procfs: the descriptor");
    real_mode = pf_is_real_mode(argc, argv);
    t_numbers();
    t_flags();
    t_regular_file();
    t_errno();
    t_mode();
    t_rewind();
    t_stdio_rewind();
    t_signal();
    t_threads();
    t_sysinfo();
    return T_END();
}
