/* libvtime kernel timers: timer_create / timer_settime /
 * timer_gettime / timer_delete, setitimer and getitimer for ITIMER_REAL,
 * alarm, ualarm.
 *
 * A kernel timer expires on the kernel's clock, and the thread that will get
 * the signal is usually in an untimed wait (`timeout N cmd` sits in
 * sigsuspend), so no thread of the process holds a deadline the clock could
 * see. The expiry is therefore emulated:
 *
 *   - the kernel object exists (timer_create passes through) but the
 *     wrappers never arm it. The virtual expiry T and the interval live in a
 *     process-global table; slot 0 is ITIMER_REAL (alarm, ualarm, setitimer);
 *   - one helper thread per process, created lazily, waits for the earliest
 *     T with a registered wait of kind `timer` on its own clock connection
 *     plus a wake pipe that every table change pokes;
 *   - at the deadline the helper first updates the table and then arms the
 *     kernel object for immediate expiry, so the kernel delivers the signal
 *     with its own si_code, si_value, SIGEV_THREAD_ID and SIGEV_THREAD
 *     behaviour. The WAKE is acknowledged only when every object it armed
 *     reads disarmed again, i.e. the signal is on its way.
 *
 * Timers on clocks that are not virtualised (CPU-time clocks), ITIMER_VIRTUAL
 * and ITIMER_PROF are not recorded and go to the real functions.
 *
 * The table lock is taken with every signal blocked, so the wrappers stay
 * usable from signal handlers (alarm, setitimer, timer_settime and
 * timer_gettime are async-signal-safe); nothing here allocates. The one
 * exception is the creation of the helper thread, which happens in
 * timer_create and in the first arming setitimer / alarm / ualarm.
 *
 * Both modes run the same code: the helper, its pipe and its connection
 * appear at the same calls in `real` and in `sim`.
 *
 * The helper is a thread glibc counts. A process whose main thread ends with
 * pthread_exit() lives until its last thread has left, and the helper would
 * be that thread for ever, deaf to every signal. So pthread_exit and
 * thrd_exit are interposed to note that the main thread is leaving, and from
 * then on the helper
 *   - ends itself when no timer is left in the table (glibc's own last-thread
 *     rule then ends the process when the other threads are gone; a later
 *     timer_create or arming call makes a new helper), and otherwise
 *   - looks every 50 ms of real time whether it is alone with the dead main
 *     thread, and calls exit(0) when it is, as glibc would have.
 */
#define _GNU_SOURCE
#include "vtime_internal.h"

#include <fcntl.h>
#include <limits.h>
#include <linux/futex.h>
#include <pthread.h>
#include <signal.h>
#include <stdlib.h>
#include <string.h>
#include <sys/time.h>
#include <threads.h>
#include <unistd.h>

VT_REAL_DEF(timer_create)
VT_REAL_DEF(timer_settime)
VT_REAL_DEF(timer_gettime)
VT_REAL_DEF(timer_delete)
VT_REAL_DEF(setitimer)
VT_REAL_DEF(getitimer)
VT_REAL_DEF(alarm)
VT_REAL_DEF(ualarm)
VT_REAL_DEF(pthread_exit)
VT_REAL_DEF(thrd_exit)

/* ---- the table ------------------------------------------------------------------------ */
#define TM_SLOTS 1024                   /* slot 0 is ITIMER_REAL; 1023 POSIX timers */
#define TM_NEVER INT64_MAX              /* tab_earliest: nothing to wait for */

struct tm_ent {
    timer_t   id;                       /* glibc's timer id (slots >= 1) */
    int64_t   T;                        /* expiry on virtual MONOTONIC, valid while armed (saturated at INT64_MAX) */
    int64_t   interval;                 /* ns; 0 = one-shot */
    clockid_t clk;                      /* the clock absolute values are converted by */
    uint8_t   used, armed;
    uint8_t   never;                    /* armed more than 2^53 ns ahead (the limit of a registered wait): it is
                                           reported with its real expiry T, and never fires */
    uint8_t   firing;                   /* the helper armed the kernel object and waits for it to read disarmed */
};
static struct tm_ent g_tab[TM_SLOTS];
static int g_hi = 1;                    /* slots >= g_hi are free */
static int g_owner;                     /* pid the table belongs to */
static int g_lock;                      /* 0 free, 1 held, 2 held with waiters */
static int g_helper;                    /* 0 none, 1 being created, 2 running */
static int g_wake_r = -1, g_wake_w = -1;
static int g_it_pass;                   /* ITIMER_REAL is a plain kernel timer: no helper thread could be created */
static int g_leader_gone;               /* the main thread has called pthread_exit or thrd_exit */

/* The lock: a futex mutex taken with all signals blocked. `mask` receives
 * the caller's signal mask and goes back in tm_unlock. */
static void tm_lock(uint64_t *mask)
{
    uint64_t all = ~0ULL;
    int c = 0;
    vt_sc(SYS_rt_sigprocmask, SIG_SETMASK, &all, mask, VT_KSIGSET);
    if (__atomic_compare_exchange_n(&g_lock, &c, 1, 0, __ATOMIC_ACQUIRE, __ATOMIC_RELAXED)) return;
    if (c != 2) c = __atomic_exchange_n(&g_lock, 2, __ATOMIC_ACQUIRE);
    while (c != 0) {
        vt_sc(SYS_futex, &g_lock, FUTEX_WAIT | FUTEX_PRIVATE_FLAG, 2, 0);
        c = __atomic_exchange_n(&g_lock, 2, __ATOMIC_ACQUIRE);
    }
}

static void tm_unlock(const uint64_t *mask)
{
    if (__atomic_exchange_n(&g_lock, 0, __ATOMIC_RELEASE) == 2)
        vt_sc(SYS_futex, &g_lock, FUTEX_WAKE | FUTEX_PRIVATE_FLAG, 1);
    vt_sc(SYS_rt_sigprocmask, SIG_SETMASK, mask, 0, VT_KSIGSET);
}

/* under the lock */
static struct tm_ent *tab_find(timer_t id)
{
    for (int i = 1; i < g_hi; i++)
        if (g_tab[i].used && g_tab[i].id == id) return &g_tab[i];
    return NULL;
}

/* under the lock; 0, or -1 when the table is full */
static int tab_insert(timer_t id, clockid_t clk)
{
    struct tm_ent *e = tab_find(id);            /* a stale record of a timer deleted behind our back */
    for (int i = 1; !e && i < TM_SLOTS; i++)
        if (!g_tab[i].used) {
            e = &g_tab[i];
            if (i >= g_hi) g_hi = i + 1;
        }
    if (!e) return -1;
    memset(e, 0, sizeof *e);
    e->id = id;
    e->clk = clk;
    e->used = 1;
    return 0;
}

/* under the lock */
static void tab_remove(struct tm_ent *e)
{
    memset(e, 0, sizeof *e);
    while (g_hi > 1 && !g_tab[g_hi - 1].used) g_hi--;
}

/* under the lock: the earliest expiry the helper waits for, TM_NEVER when there is none */
static int64_t tab_earliest(void)
{
    int64_t T = TM_NEVER;
    for (int i = 0; i < g_hi; i++)
        if (g_tab[i].armed && !g_tab[i].never && g_tab[i].T < T) T = g_tab[i].T;
    return T;
}

/* under the lock: no POSIX timer exists and ITIMER_REAL is not armed */
static int tab_empty(void) { return g_hi == 1 && !g_tab[0].armed; }

/* Remaining time of an entry. An armed entry never reads 0: one whose expiry
 * is due but not yet delivered reads `floor` (the kernel's 1 ns / 1 us). */
static int64_t ent_remaining(const struct tm_ent *e, int64_t V, int64_t floor)
{
    if (!e->armed) return 0;
    return e->T > V && e->T - V > floor ? e->T - V : floor;
}

/* Expiry at V >= T, table first: an interval entry moves to its first
 * expiry after V, a one-shot entry is disarmed. */
static void ent_expire(struct tm_ent *e, int64_t V)
{
    int64_t step, t;
    if (e->interval <= 0) {
        e->armed = 0;
        return;
    }
    if (__builtin_mul_overflow(e->interval, 1 + (V - e->T) / e->interval, &step)
        || __builtin_add_overflow(e->T, step, &t)) {
        t = INT64_MAX;
        e->never = 1;
    }
    e->T = t;
}

/* The expiry a new setting asks for: 1 and *T when it arms, 0 when it
 * disarms (a zero value). `v` has been validated. *never is set for an
 * expiry more than 2^53 ns ahead: *T is then still the expiry asked for
 * (saturated), which is what timer_gettime, getitimer and alarm report. */
static int tm_expiry(const struct vt_snap *s, clockid_t clk, int abs, const struct timespec *v, int64_t *T, uint8_t *never)
{
    *never = 0;
    if (v->tv_sec == 0 && v->tv_nsec == 0) return 0;
    *T = INT64_MAX;
    int r = abs ? vt_deadline_abs(s, clk, v, T) : vt_deadline_rel(s, v, T);
    *never = r != VT_DL_TIMED;
    return 1;
}

static int64_t tm_interval_ns(const struct timespec *iv)
{
    int64_t ns;
    return vt_ts_to_ns(iv, &ns) ? ns : TM_NEVER;
}

/* ---- wake pipe ------------------------------------------------------------------------- */
static void pipe_close(void)
{
    int r = __atomic_exchange_n(&g_wake_r, -1, __ATOMIC_ACQ_REL);
    int w = __atomic_exchange_n(&g_wake_w, -1, __ATOMIC_ACQ_REL);
    if (r >= 0) vt_fd_close(r);                 /* close-if-matching, drop the record */
    if (w >= 0) vt_fd_close(w);
}

/* pipe2(O_CLOEXEC|O_NONBLOCK), both ends above fd 512 and in the shim's fd table
 * (conn.c; a pipe has its own inode, so the dev/ino check tells it from any
 * file that later takes its number). 0 or -1. */
static int pipe_open(void)
{
    int p[2];
    if (vt_sc(SYS_pipe2, p, O_CLOEXEC | O_NONBLOCK) < 0) return -1;
    p[0] = vt_fd_move_high(p[0]);
    p[1] = vt_fd_move_high(p[1]);
    int r0 = vt_fd_register(p[0]), r1 = vt_fd_register(p[1]);
    if (r0 != 0 || r1 != 0) {
        if (r0 == 0) vt_fd_close(p[0]); else vt_sc(SYS_close, p[0]);
        if (r1 == 0) vt_fd_close(p[1]); else vt_sc(SYS_close, p[1]);
        return -1;
    }
    __atomic_store_n(&g_wake_r, p[0], __ATOMIC_RELEASE);
    __atomic_store_n(&g_wake_w, p[1], __ATOMIC_RELEASE);
    return 0;
}

/* Tell the helper that the table changed (one byte, non-blocking). The
 * table is always written before the poke, and the helper drains the pipe
 * before it reads the table, so a change is never missed. */
static void tm_poke(void)
{
    int w = __atomic_load_n(&g_wake_w, __ATOMIC_ACQUIRE);
    char c = 1;
    if (w >= 0 && vt_fd_valid(w)) vt_sc(SYS_write, w, &c, 1);
}

/* ---- the helper thread ------------------------------------------------------------------- */
static int real_disarmed(int slot, const struct tm_ent *e)
{
    if (slot == 0) {
        struct itimerval cur;
        return VT_REAL(getitimer)(ITIMER_REAL, &cur) != 0 || (cur.it_value.tv_sec == 0 && cur.it_value.tv_usec == 0);
    }
    struct itimerspec cur;
    return VT_REAL(timer_gettime)(e->id, &cur) != 0            /* EINVAL counts as disarmed */
           || (cur.it_value.tv_sec == 0 && cur.it_value.tv_nsec == 0);
}

/* The wait for deadline T ended: expire every entry with T <= V. V counts as
 * at least T: a wait that fell back to real time (the clock is gone)
 * reports its deadline although the page never got there. */
static void tm_fire(int64_t T)
{
    static const struct itimerspec now_ts = { { 0, 0 }, { 0, 1 } };     /* 1 ns */
    static const struct itimerval now_tv = { { 0, 0 }, { 0, 1 } };      /* 1 us */
    uint64_t m;
    int n = 0;

    tm_lock(&m);
    int64_t V = vt_now_mono();
    if (V < T) V = T;
    for (int i = 0; i < g_hi; i++) {
        struct tm_ent *e = &g_tab[i];
        if (!e->armed || e->never || e->T > V) continue;
        ent_expire(e, V);                       /* the table first: a handler that re-arms writes a fresh entry */
        if (i == 0) VT_REAL(setitimer)(ITIMER_REAL, &now_tv, NULL);
        else VT_REAL(timer_settime)(e->id, 0, &now_ts, NULL);
        e->firing = 1;
        n++;
    }
    tm_unlock(&m);

    /* Wait, for at most 10 ms, until each object armed above reads disarmed:
     * the kernel has then queued its signal. A timer deleted meanwhile has
     * lost its flag with its entry. */
    int64_t t0 = vt_real_mono_ns();
    while (n > 0) {
        tm_lock(&m);
        int late = vt_real_mono_ns() - t0 > 10000000LL;
        n = 0;
        for (int i = 0; i < g_hi; i++) {
            struct tm_ent *e = &g_tab[i];
            if (!e->firing) continue;
            if (late || real_disarmed(i, e)) e->firing = 0;
            else n++;
        }
        tm_unlock(&m);
        if (n > 0) vt_real_sleep_ns(20000);
    }
}

/* The read end of the wake pipe; a pair the program closed or replaced
 * (close_range) is made again. -1 when no pipe can be made. */
static int helper_pipe(void)
{
    int r = __atomic_load_n(&g_wake_r, __ATOMIC_ACQUIRE), w = __atomic_load_n(&g_wake_w, __ATOMIC_ACQUIRE);
    if (r >= 0 && w >= 0 && vt_fd_valid(r) && vt_fd_valid(w)) return r;
    pipe_close();
    return pipe_open() == 0 ? __atomic_load_n(&g_wake_r, __ATOMIC_ACQUIRE) : -1;
}

/* 1 when the process consists of its exited main thread (a zombie that
 * stays until the thread group is gone) and the calling thread, so that no
 * thread is left that could start another. /proc/self/stat is the main
 * thread's line: the state is the field after the last ')', num_threads the
 * 17th field after it. Raw system calls only. */
static int only_helper_left(void)
{
    char buf[512];
    long fd = vt_sc(SYS_openat, AT_FDCWD, "/proc/self/stat", O_RDONLY | O_CLOEXEC);
    if (fd < 0) return 0;
    long n = vt_sc(SYS_read, fd, buf, sizeof buf - 1);
    vt_sc(SYS_close, fd);
    if (n <= 0) return 0;
    buf[n] = 0;
    const char *p = strrchr(buf, ')');
    if (p == NULL || p[1] != ' ' || p[2] != 'Z') return 0;
    p += 2;
    for (int i = 0; i < 17; i++) {
        p = strchr(p, ' ');
        if (p == NULL) return 0;
        p++;
    }
    return p[0] == '2' && p[1] == ' ';
}

/* The main thread is gone and the helper is still needed for a timer: what
 * glibc does when the last thread leaves, done by the thread it cannot see
 * leaving. exit() runs the atexit handlers and flushes stdio. Called at the
 * top of the helper's loop and every VT_BLOCK_TICK_NS of real time from its
 * waits (vt_tick_fn). */
static void helper_tick(void)
{
    if (__atomic_load_n(&g_leader_gone, __ATOMIC_ACQUIRE) && only_helper_left()) exit(0);
}

static void *helper_main(void *arg)
{
    struct pollfd fds[2];                       /* the pipe, and vt_block's scratch entry */
    char buf[64];
    uint64_t m, id;
    (void)arg;

    for (;;) {
        int rd = helper_pipe();
        if (rd < 0) {
            helper_tick();
            vt_real_sleep_ns(10000000LL);
            continue;
        }
        while (vt_sc(SYS_read, rd, buf, sizeof buf) > 0) { }
        /* read after the drain, like the table: the flag is set before its poke */
        int gone = __atomic_load_n(&g_leader_gone, __ATOMIC_ACQUIRE);
        if (gone) helper_tick();

        tm_lock(&m);
        int64_t T = tab_earliest();
        int pr = -1, pw = -1, retire = gone && tab_empty();
        if (retire) {
            /* Nothing left to wait for and the main thread is gone: end this
             * thread, so that the process ends with its last other thread.
             * Under the lock, pipe first: a call that puts a timer into the
             * table looks at g_helper under the same lock and makes a new
             * helper (with a new pipe) when it reads 0. */
            pr = __atomic_exchange_n(&g_wake_r, -1, __ATOMIC_ACQ_REL);
            pw = __atomic_exchange_n(&g_wake_w, -1, __ATOMIC_ACQ_REL);
            __atomic_store_n(&g_helper, 0, __ATOMIC_RELEASE);
        }
        tm_unlock(&m);
        if (retire) {
            if (pr >= 0) vt_fd_close(pr);
            if (pw >= 0) vt_fd_close(pw);
            return NULL;                        /* the connection goes with the thread (pthread_key destructor) */
        }

        fds[0].fd = rd;
        fds[0].events = POLLIN;
        fds[0].revents = 0;
        long r;
        if (T == TM_NEVER) {                    /* nothing armed: no registration; untimed while the main thread lives */
            struct timespec tick = { 0, VT_BLOCK_TICK_NS };
            r = vt_ppoll_cancellable(fds, 1, gone ? &tick : NULL, NULL);
        } else {
            r = vt_block(VT_KIND_TIMER, T, fds, 1, NULL, VT_BLOCK_DEFER_ACK | (gone ? VT_BLOCK_TICK : 0), &id);
            if (r == 0) {
                tm_fire(T);
                vt_ack(id);                     /* only now may the clock jump again */
            }
        }
        /* r > 0: the table changed (vt_block has sent its CANCEL); EINTR: start again */
        if (r < 0 && r != -EINTR) vt_real_sleep_ns(1000000LL);     /* a failing ppoll must not spin */
    }
    return NULL;
}

static int helper_spawn(void)
{
    pthread_attr_t at;
    pthread_t th;
    sigset_t all, old;
    long min = sysconf(_SC_THREAD_STACK_MIN);
    int r;

    if (pthread_attr_init(&at) != 0) return -1;
    pthread_attr_setdetachstate(&at, PTHREAD_CREATE_DETACHED);
    pthread_attr_setstacksize(&at, min > 262144 ? (size_t)min : 262144);
    /* glibc's pthread_sigmask keeps SIGCANCEL and SIGSETXID out of the set:
     * with a raw full mask a later setuid() would wait for this thread for ever. */
    sigfillset(&all);
    pthread_sigmask(SIG_SETMASK, &all, &old);
    r = pthread_create(&th, &at, helper_main, NULL);
    if (r == EINVAL) {                          /* static TLS larger than our stack: the default size */
        pthread_attr_destroy(&at);
        pthread_attr_init(&at);
        pthread_attr_setdetachstate(&at, PTHREAD_CREATE_DETACHED);
        r = pthread_create(&th, &at, helper_main, NULL);
    }
    pthread_sigmask(SIG_SETMASK, &old, NULL);
    pthread_attr_destroy(&at);
    return r == 0 ? 0 : -1;
}

/* 1 when the process has (or is getting) its helper, 0 when none can be
 * created; the caller then leaves the timer to the kernel. */
static int ensure_helper(void)
{
    int st = __atomic_load_n(&g_helper, __ATOMIC_ACQUIRE);
    if (__builtin_expect(st != 0, 1)) return 1;
    if (!__atomic_compare_exchange_n(&g_helper, &st, 1, 0, __ATOMIC_ACQ_REL, __ATOMIC_ACQUIRE)) return 1;
    int saved = errno;
    if (pipe_open() == 0) {
        if (helper_spawn() == 0) {
            __atomic_store_n(&g_helper, 2, __ATOMIC_RELEASE);
            errno = saved;
            return 1;
        }
        pipe_close();
    }
    __atomic_store_n(&g_helper, 0, __ATOMIC_RELEASE);
    errno = saved;
    return 0;
}

/* ---- fork, raw clone ------------------------------------------------------------------------ */
/* Timers and itimers are not inherited (POSIX): forget everything. The
 * parent's helper does not exist in the child; its pipe and its connection
 * were closed by the core's fork handler. After a raw clone(), which runs no
 * handler, the pipe is closed here (see tm_mine). */
static void tm_reset(void)
{
    pipe_close();
    memset(g_tab, 0, sizeof g_tab[0] * (size_t)g_hi);
    g_hi = 1;
    __atomic_store_n(&g_lock, 0, __ATOMIC_RELEASE);
    __atomic_store_n(&g_helper, 0, __ATOMIC_RELEASE);
    __atomic_store_n(&g_it_pass, 0, __ATOMIC_RELEASE);
    __atomic_store_n(&g_leader_gone, 0, __ATOMIC_RELEASE);
    __atomic_store_n(&g_owner, vt_getpid(), __ATOMIC_RELEASE);
}

/* 1 when the table belongs to this process. It does not in the child of a
 * raw clone(), which ran no fork handler. A call that creates or arms a
 * timer there (`claim`) resets the table first. A call that only reads or
 * disarms gets 0 and answers that the process has no timers, which is true,
 * without writing anything: a vfork() child shares the parent's memory, and
 * an alarm(0) before its exec must not wipe the parent's timers. */
static inline int tm_mine(int claim)
{
    if (__builtin_expect(__atomic_load_n(&g_owner, __ATOMIC_ACQUIRE) == vt_getpid(), 1)) return 1;
    if (claim) tm_reset();
    return claim;
}

__attribute__((constructor)) static void tm_ctor(void)
{
    __atomic_store_n(&g_owner, vt_getpid(), __ATOMIC_RELEASE);
    vt_atfork_child(tm_reset);
    vt_tick_fn = helper_tick;
}

/* ---- the main thread leaves with pthread_exit ---------------------------------------------- */
/* Only noted here: the caller's cleanup handlers and thread-specific
 * destructors run in the real function, and the helper does the rest (see
 * the top of the file). The flag is set whether or not a helper exists: a
 * thread that stays may create one later. Not covered: a main thread that is
 * cancelled, or that leaves by a raw exit system call. */
static void leader_leaving(void)
{
    int pid = vt_getpid();
    if (vt_gettid() != pid || __atomic_load_n(&g_owner, __ATOMIC_ACQUIRE) != pid) return;
    __atomic_store_n(&g_leader_gone, 1, __ATOMIC_RELEASE);
    tm_poke();
}

VT_EXPORT void pthread_exit(void *ret)
{
    if (vt_enter()) leader_leaving();
    VT_REAL(pthread_exit)(ret);
    __builtin_unreachable();
}

VT_EXPORT void thrd_exit(int res)
{
    if (vt_enter()) leader_leaving();
    VT_REAL(thrd_exit)(res);
    __builtin_unreachable();
}

/* ---- POSIX timers ------------------------------------------------------------------------------ */
VT_EXPORT int timer_create(clockid_t clk, struct sigevent *restrict sev, timer_t *restrict id)
{
    if (!vt_enter() || vt_clock_class(clk) == VT_CLK_NONE) return VT_REAL(timer_create)(clk, sev, id);
    tm_mine(1);
    int saved = errno;
    int r = VT_REAL(timer_create)(clk, sev, id);        /* a real, disarmed kernel timer */
    if (r != 0) return r;
    if (!ensure_helper()) return 0;                     /* not recorded: it stays a plain kernel timer */

    uint64_t m;
    tm_lock(&m);
    r = tab_insert(*id, clk);
    /* read under the lock: once the entry is in the table the helper stays */
    int orphan = r == 0 && __atomic_load_n(&g_helper, __ATOMIC_ACQUIRE) == 0;
    tm_unlock(&m);
    if (r != 0) {
        VT_REAL(timer_delete)(*id);
        errno = EAGAIN;
        return -1;
    }
    if (orphan && !ensure_helper()) {           /* the helper retired meanwhile and no new one can be made */
        tm_lock(&m);
        struct tm_ent *e = tab_find(*id);
        if (e) tab_remove(e);
        tm_unlock(&m);
    }
    errno = saved;
    return 0;
}

VT_EXPORT int timer_settime(timer_t id, int flags, const struct itimerspec *restrict new, struct itimerspec *restrict old)
{
    if (!vt_enter() || new == NULL || !vt_ts_valid(&new->it_value) || !vt_ts_valid(&new->it_interval) || !tm_mine(0))
        return VT_REAL(timer_settime)(id, flags, new, old);     /* the kernel reports the error; nothing gets armed */

    uint64_t m;
    struct vt_snap s;
    int64_t T = 0;
    tm_lock(&m);
    struct tm_ent *e = tab_find(id);
    if (e) {
        vt_snapshot(&s);
        if (old) {
            vt_ns_to_ts(e->interval, &old->it_interval);
            vt_ns_to_ts(ent_remaining(e, s.vmono, 1), &old->it_value);
        }
        e->armed = (uint8_t)tm_expiry(&s, e->clk, flags & TIMER_ABSTIME, &new->it_value, &T, &e->never);
        e->T = T;
        e->interval = e->armed ? tm_interval_ns(&new->it_interval) : 0;
    }
    tm_unlock(&m);
    if (!e) return VT_REAL(timer_settime)(id, flags, new, old);
    tm_poke();
    return 0;
}

VT_EXPORT int timer_gettime(timer_t id, struct itimerspec *cur)
{
    if (!vt_enter() || cur == NULL || !tm_mine(0)) return VT_REAL(timer_gettime)(id, cur);

    uint64_t m;
    tm_lock(&m);
    struct tm_ent *e = tab_find(id);
    if (e) {
        vt_ns_to_ts(e->interval, &cur->it_interval);
        vt_ns_to_ts(ent_remaining(e, vt_now_mono(), 1), &cur->it_value);
    }
    tm_unlock(&m);
    return e ? 0 : VT_REAL(timer_gettime)(id, cur);
}

VT_EXPORT int timer_delete(timer_t id)
{
    if (!vt_enter() || !tm_mine(0)) return VT_REAL(timer_delete)(id);

    uint64_t m;
    tm_lock(&m);
    struct tm_ent *e = tab_find(id);
    if (e) tab_remove(e);
    int r = VT_REAL(timer_delete)(id);          /* before the lock goes: the helper never arms a deleted timer */
    tm_unlock(&m);
    if (e) tm_poke();
    return r;
}

/* ---- ITIMER_REAL: setitimer, getitimer, alarm, ualarm ------------------------------------------- */
/* Whether this call is served from the table. An arming call creates the
 * helper; when that is impossible ITIMER_REAL becomes a plain kernel timer
 * (g_it_pass) until a later arming call finds a helper. */
static int itimer_virtual(int arming)
{
    if (!arming) return !__atomic_load_n(&g_it_pass, __ATOMIC_ACQUIRE);
    if (!ensure_helper()) {
        __atomic_store_n(&g_it_pass, 1, __ATOMIC_RELEASE);
        return 0;
    }
    if (__atomic_exchange_n(&g_it_pass, 0, __ATOMIC_ACQ_REL)) {
        static const struct itimerval off;
        int saved = errno;
        VT_REAL(setitimer)(ITIMER_REAL, &off, NULL);
        errno = saved;
    }
    return 1;
}

/* Set slot 0: expiry `value` ns from now (0 disarms), then every `interval`
 * ns. Returns the previous setting. */
static void itimer_set(int64_t value, int64_t interval, int64_t *old_value, int64_t *old_interval)
{
    uint64_t m;
    struct vt_snap s;
    struct tm_ent *e = &g_tab[0];
    int64_t T = 0;

    tm_lock(&m);
    vt_snapshot(&s);
    *old_value = ent_remaining(e, s.vmono, 1000);
    *old_interval = e->interval;
    e->armed = value > 0;
    e->never = e->armed && vt_deadline_rel_ns(&s, value, &T) != VT_DL_TIMED;    /* T is the expiry either way */
    e->T = T;
    e->interval = e->armed ? interval : 0;
    /* read under the lock: once the entry is armed the helper stays */
    int orphan = e->armed && __atomic_load_n(&g_helper, __ATOMIC_ACQUIRE) == 0;
    tm_unlock(&m);
    if (orphan) ensure_helper();                /* the helper retired meanwhile (the main thread is gone) */
    tm_poke();
}

static int tv_valid(const struct timeval *tv)
{
    return tv->tv_sec >= 0 && tv->tv_usec >= 0 && tv->tv_usec < 1000000;
}

static int64_t tv_to_ns(const struct timeval *tv)
{
    int64_t ns;
    if (__builtin_mul_overflow((int64_t)tv->tv_sec, VT_NS_PER_S, &ns)
        || __builtin_add_overflow(ns, (int64_t)tv->tv_usec * 1000, &ns))
        return TM_NEVER;
    return ns;
}

static void ns_to_tv(int64_t ns, struct timeval *tv)
{
    tv->tv_sec = ns / VT_NS_PER_S;
    tv->tv_usec = (ns % VT_NS_PER_S) / 1000;
}

VT_EXPORT int setitimer(__itimer_which_t which, const struct itimerval *restrict new, struct itimerval *restrict old)
{
    static const struct itimerval off;
    if (!vt_enter() || which != ITIMER_REAL) return VT_REAL(setitimer)(which, new, old);
    const struct itimerval *nv = new ? new : &off;      /* the kernel takes NULL as "disarm" */
    if (!tv_valid(&nv->it_value) || !tv_valid(&nv->it_interval)) return VT_REAL(setitimer)(which, new, old);
    int64_t value = tv_to_ns(&nv->it_value), ov, oi;
    if (!tm_mine(value > 0)) {                          /* nothing to disarm in this process */
        if (old) memset(old, 0, sizeof *old);
        return 0;
    }
    if (!itimer_virtual(value > 0)) return VT_REAL(setitimer)(which, new, old);

    itimer_set(value, tv_to_ns(&nv->it_interval), &ov, &oi);
    if (old) {
        ns_to_tv(ov, &old->it_value);
        ns_to_tv(oi, &old->it_interval);
    }
    return 0;
}

VT_EXPORT int getitimer(__itimer_which_t which, struct itimerval *cur)
{
    if (!vt_enter() || which != ITIMER_REAL || cur == NULL) return VT_REAL(getitimer)(which, cur);
    if (!tm_mine(0)) {
        memset(cur, 0, sizeof *cur);
        return 0;
    }
    if (!itimer_virtual(0)) return VT_REAL(getitimer)(which, cur);

    uint64_t m;
    tm_lock(&m);
    ns_to_tv(ent_remaining(&g_tab[0], vt_now_mono(), 1000), &cur->it_value);
    ns_to_tv(g_tab[0].interval, &cur->it_interval);
    tm_unlock(&m);
    return 0;
}

/* Returns the seconds that were left: rounded to the nearest second, and at
 * least 1 while time remains. An alarm more than 2^53 ns ahead reports what
 * is left of the time it was set for, like any other. */
VT_EXPORT unsigned int alarm(unsigned int seconds)
{
    if (!vt_enter()) return VT_REAL(alarm)(seconds);
    if (!tm_mine(seconds != 0)) return 0;
    if (!itimer_virtual(seconds != 0)) return VT_REAL(alarm)(seconds);

    int64_t ov, oi;
    itimer_set((int64_t)seconds * VT_NS_PER_S, 0, &ov, &oi);
    int64_t sec = ov / VT_NS_PER_S, ns = ov % VT_NS_PER_S;
    if (ns >= VT_NS_PER_S / 2 || (sec == 0 && ns > 0)) sec++;
    return sec > UINT_MAX ? UINT_MAX : (unsigned int)sec;
}

/* Returns the microseconds that were left. glibc hands both arguments to
 * setitimer as tv_usec, so a value of a second or more is the kernel's EINVAL. */
VT_EXPORT useconds_t ualarm(useconds_t value, useconds_t interval)
{
    if (!vt_enter() || value >= 1000000 || interval >= 1000000) return VT_REAL(ualarm)(value, interval);
    if (!tm_mine(value != 0)) return 0;
    if (!itimer_virtual(value != 0)) return VT_REAL(ualarm)(value, interval);

    int64_t ov, oi;
    itimer_set((int64_t)value * 1000, (int64_t)interval * 1000, &ov, &oi);
    ov /= 1000;
    return ov > UINT_MAX ? UINT_MAX : (useconds_t)ov;
}
