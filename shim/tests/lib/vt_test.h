/* Helpers for the libvtime C tests. Header only.
 *
 *     #include "vt_test.h"
 *     int main(void) {
 *         T_BEGIN("nanosleep");
 *         ...
 *         CHECK(cond, "what went wrong: %d", value);
 *         return T_END();
 *     }
 *
 * A test program runs under the shim (LD_PRELOAD), so every libc time
 * function it calls is virtual. Real time comes from the raw-syscall helpers
 * below (t_real_ns, t_real_sleep_ms), which the shim never sees.
 */
#ifndef VT_TEST_H
#define VT_TEST_H

#ifndef _GNU_SOURCE
#define _GNU_SOURCE
#endif
#include <arpa/inet.h>
#include <dlfcn.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>

#include "vtime_internal.h"      /* raw syscalls, arithmetic, struct vt_page, struct vtime_stats */

#define T_MS 1000000LL
#define T_S  1000000000LL

static int t_failures;
static const char *t_name = "?";

/* SIGCHLD is blocked for the whole test (threads inherit the mask), so a
 * child that exits never interrupts a timed wait under test. Note for test
 * authors: under user-mode emulation (linux/amd64 on an arm64 host) a fork()
 * makes blocking system calls of the other threads return EINTR, with or
 * without the shim. Do not fork while another thread is in a wait whose
 * result is checked; t_clockctl() below does not fork. */
static inline void t_begin(const char *name)
{
    sigset_t chld;
    t_name = name;
    setvbuf(stdout, NULL, _IOLBF, 0);
    sigemptyset(&chld);
    sigaddset(&chld, SIGCHLD);
    sigprocmask(SIG_BLOCK, &chld, NULL);
}
#define T_BEGIN(name) t_begin(name)
#define CHECK(cond, ...) do { \
        if (!(cond)) { \
            t_failures++; \
            fprintf(stderr, "FAIL %s (%s:%d): %s: ", t_name, __FILE__, __LINE__, #cond); \
            fprintf(stderr, __VA_ARGS__); \
            fputc('\n', stderr); \
        } \
    } while (0)
static inline int T_END(void)
{
    printf("%s %s\n", t_failures ? "FAIL" : "ok  ", t_name);
    return t_failures ? 1 : 0;
}

/* ---- real time (never virtual) ---------------------------------------------------- */
static inline int64_t t_real_ns(void) { return vt_real_mono_ns(); }
static inline void t_real_sleep_ms(long ms) { vt_real_sleep_ns((int64_t)ms * T_MS); }
/* multiplier on real-time bounds (RGYM_TEST_SLACK) */
static inline long t_slack(void)
{
    const char *s = getenv("RGYM_TEST_SLACK");
    long v = s ? atol(s) : 1;
    return v > 0 ? v : 1;
}

/* ---- virtual time through the wrappers --------------------------------------------- */
static inline int64_t t_virt_ns(clockid_t clk)
{
    struct timespec ts;
    if (clock_gettime(clk, &ts) != 0) return -1;
    return (int64_t)ts.tv_sec * T_S + ts.tv_nsec;
}
static inline struct timespec t_ts(int64_t ns)
{
    struct timespec ts = { ns / T_S, ns % T_S };
    return ts;
}

/* ---- the page, read directly ---------------------------------------------------------- */
static inline const struct vt_page *t_page(void)
{
    static const struct vt_page *pg;
    if (!pg) {
        int fd = open(VT_PAGE_PATH, O_RDONLY | O_CLOEXEC);
        if (fd < 0) { perror(VT_PAGE_PATH); exit(2); }
        pg = mmap(NULL, VT_PAGE_SIZE, PROT_READ, MAP_SHARED, fd, 0);
        close(fd);
        if (pg == MAP_FAILED) { perror("mmap page"); exit(2); }
    }
    return pg;
}

/* ---- shim statistics --------------------------------------------------------------------- */
static inline const struct vtime_stats *t_stats(void)
{
    const struct vtime_stats *(*fn)(void) = (const struct vtime_stats *(*)(void))dlsym(RTLD_DEFAULT, "vtime_stats");
    if (!fn) { fprintf(stderr, "vtime_stats not found: is the shim preloaded?\n"); exit(2); }
    return fn();
}

/* For a helper thread that must act while another thread is inside a timed
 * wait: block (in real time) until the shim has registered `n` waits beyond
 * `base` (a value of t_stats()->waits read before the wait started), then
 * 5 ms more for the waiter to reach its blocking system call. Gives up after
 * 5 s. A fixed delay instead would race the waiter on a loaded machine. */
static inline void t_wait_registered(uint64_t base, unsigned n)
{
    for (int i = 0; i < 5000 && t_stats()->waits < base + n; i++) t_real_sleep_ms(1);
    t_real_sleep_ms(5);
}

/* ---- the clock log ------------------------------------------------------------------------- */
static inline const char *t_log_path(void)
{
    const char *p = getenv("VT_TEST_LOG");
    return p ? p : "/tmp/clock.jsonl";
}
/* current size of the log: rows written later start here */
static inline long t_log_mark(void)
{
    struct stat st;
    return stat(t_log_path(), &st) == 0 ? (long)st.st_size : 0;
}
/* Number of rows of event `ev` ("jump", "flow", or NULL for either) after
 * `mark` whose `woken` list has an entry for thread `tid`. */
static inline int t_log_wakes(long mark, int tid, const char *ev)
{
    FILE *f = fopen(t_log_path(), "r");
    char *line = NULL, key[64];
    size_t cap = 0;
    int n = 0;
    if (!f) return 0;
    fseek(f, mark, SEEK_SET);
    while (getline(&line, &cap, f) > 0) {
        const char *e = strstr(line, "\"ev\"");
        if (!e) continue;
        e = strchr(e + 4, '"');
        if (!e) continue;
        e++;
        int is_jump = strncmp(e, "jump\"", 5) == 0, is_flow = strncmp(e, "flow\"", 5) == 0;
        if (!(is_jump || is_flow)) continue;
        if (ev && strncmp(e, ev, strlen(ev)) != 0) continue;
        const char *w = strstr(line, "\"woken\"");
        if (!w) continue;
        const char *end = strchr(w, ']');
        for (const char *p = w; (p = strstr(p, "\"tid\"")) != NULL && (!end || p < end); p++) {
            const char *q = p + 5;
            while (*q == ' ' || *q == ':') q++;
            snprintf(key, sizeof key, "%d", tid);
            size_t kl = strlen(key);
            if (strncmp(q, key, kl) == 0 && (q[kl] < '0' || q[kl] > '9')) { n++; break; }
        }
    }
    free(line);
    fclose(f);
    return n;
}

/* ---- clockctl, in process ------------------------------------------------------------------------- */
/* What `shim/tests/clockctl hold|release NAME` does, without a child process:
 * miniclock gets SIGUSR1 / SIGUSR2 and the page is polled for the change;
 * the real clock gets POST http://127.0.0.1:7000/{hold,release}. (A fork
 * while another thread is inside a timed wait would make that wait return
 * EINTR under user-mode emulation.) Returns 0 on success. */
static inline int t_http_post(const char *path, const char *json)
{
    struct sockaddr_in sa;
    struct timeval tv = { 10, 0 };
    char buf[2048];
    int fd = socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC, 0), status = -1;
    if (fd < 0) return -1;
    memset(&sa, 0, sizeof sa);
    sa.sin_family = AF_INET;
    sa.sin_port = htons(7000);
    sa.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof tv);
    if (connect(fd, (struct sockaddr *)&sa, sizeof sa) != 0) { close(fd); return -1; }
    int n = snprintf(buf, sizeof buf,
                     "POST %s HTTP/1.1\r\nHost: 127.0.0.1:7000\r\nContent-Type: application/json\r\n"
                     "Content-Length: %zu\r\nConnection: close\r\n\r\n%s", path, strlen(json), json);
    if (write(fd, buf, (size_t)n) == n) {
        size_t got = 0;
        ssize_t r;
        while (got < sizeof buf - 1 && (r = read(fd, buf + got, sizeof buf - 1 - got)) > 0) {
            got += (size_t)r;
            buf[got] = 0;
            if (strstr(buf, "\r\n\r\n")) break;
        }
        buf[got] = 0;
        if (sscanf(buf, "HTTP/%*s %d", &status) != 1) status = -1;
    }
    close(fd);
    return status;
}

static inline int t_clockctl(const char *verb, const char *name)
{
    const char *impl = getenv("CLOCK_IMPL");
    int hold = strcmp(verb, "hold") == 0;
    if (impl && strcmp(impl, "rgym") == 0) {
        char path[32], body[128];
        snprintf(path, sizeof path, "/%s", verb);
        snprintf(body, sizeof body, "{\"name\": \"%s\"}", name);
        int st = t_http_post(path, body);
        return st >= 200 && st < 300 ? 0 : 1;
    }
    char buf[256] = "";
    int pid = 0;
    FILE *f = fopen("/tmp/miniclock.pid", "r");
    if (!f) return 1;
    if (!fgets(buf, sizeof buf, f)) buf[0] = 0;
    fclose(f);
    const char *p = strstr(buf, "\"pid\"");
    if (!p || sscanf(strchr(p, ':') + 1, "%d", &pid) != 1 || pid <= 1) return 1;
    if (kill(pid, hold ? SIGUSR1 : SIGUSR2) != 0) return 1;
    if (!strstr(buf, "\"sim\"")) return 0;          /* real mode: a hold changes nothing on the page */
    for (int i = 0; i < 5000; i++) {
        if ((t_page()->k_num == 0) == hold) return 0;
        t_real_sleep_ms(1);
    }
    return 1;
}

/* ---- the clock process ---------------------------------------------------------------------------- */
/* pid of the clock run.sh started (either implementation); 0 if unknown */
static inline int t_clock_pid(void)
{
    FILE *f = fopen("/tmp/vt_clock.pid", "r");
    int pid = 0;
    if (f) {
        if (fscanf(f, "%d", &pid) != 1) pid = 0;
        fclose(f);
    }
    return pid > 1 ? pid : 0;
}
/* SIGSTOP the clock and wait until it is stopped (it then cannot write the page); 0 on success */
static inline int t_clock_freeze(void)
{
    int pid = t_clock_pid();
    char path[64], buf[256];
    if (!pid || kill(pid, SIGSTOP) != 0) return -1;
    snprintf(path, sizeof path, "/proc/%d/stat", pid);
    for (int i = 0; i < 2000; i++) {
        FILE *f = fopen(path, "r");
        if (!f) return -1;
        const char *st = fgets(buf, sizeof buf, f) ? strrchr(buf, ')') : NULL;
        fclose(f);
        if (st && st[1] == ' ' && st[2] == 'T') return 0;
        t_real_sleep_ms(1);
    }
    return -1;
}
static inline void t_clock_thaw(void)
{
    int pid = t_clock_pid();
    if (pid) kill(pid, SIGCONT);
}

/* ---- the standard assertion on a timed call ------------------------------------------------------ */
struct t_span { int64_t v0, r0; long mark; };
static inline struct t_span t_start(void)
{
    struct t_span s = { t_virt_ns(CLOCK_MONOTONIC), t_real_ns(), t_log_mark() };
    return s;
}
/* virtual elapsed in [d, d + 50 ms], real elapsed under 2 s (x slack). With
 * `need_jump` the clock log must show a jump that woke this thread: use it
 * for waits that cannot end by flow in the test's real-time budget. */
#define T_CHECK_SPAN(span, d_ns, need_jump, what) do { \
        int64_t v_el_ = t_virt_ns(CLOCK_MONOTONIC) - (span).v0, r_el_ = t_real_ns() - (span).r0; \
        CHECK(v_el_ >= (d_ns) && v_el_ <= (d_ns) + 50 * T_MS, "%s: virtual elapsed %lld ns, wanted [%lld, +50 ms]", \
              (what), (long long)v_el_, (long long)(d_ns)); \
        CHECK(r_el_ < 2 * T_S * t_slack(), "%s: real elapsed %lld ms", (what), (long long)(r_el_ / T_MS)); \
        if (need_jump) CHECK(t_log_wakes((span).mark, (int)syscall(SYS_gettid), "jump") >= 1, \
                             "%s: no jump row woke tid %d", (what), (int)syscall(SYS_gettid)); \
    } while (0)

#endif /* VT_TEST_H */
