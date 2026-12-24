/* libvtime wait core: the per-thread clock connection, the fd table,
 * vt_block and the slice helpers. The messages are those of vtime_proto.h. */
#define _GNU_SOURCE
#include "vtime_internal.h"

#include <fcntl.h>
#include <pthread.h>
#include <setjmp.h>
#include <signal.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>

/* ---- fd table -------------------------------------------------------------------- */
#define VT_FD_SLOTS 4096
struct fd_rec {
    int32_t fdp1;               /* 0 free, -1 being written, fd + 1 valid */
    int32_t tid;                /* owner */
    uint64_t dev, ino;
};
static struct fd_rec g_fds[VT_FD_SLOTS];

static int fd_ident(int fd, uint64_t *dev, uint64_t *ino)
{
    struct stat st;
    if (vt_sc(SYS_fstat, fd, &st) != 0) return -1;
    *dev = (uint64_t)st.st_dev;
    *ino = (uint64_t)st.st_ino;
    return 0;
}

static int fd_is(int fd, uint64_t dev, uint64_t ino)
{
    uint64_t d, i;
    return fd_ident(fd, &d, &i) == 0 && d == dev && i == ino;
}

/* slot index, or -1 when the table is full */
static int fd_insert(int fd, uint64_t dev, uint64_t ino, int tid)
{
    for (unsigned i = 0; i < VT_FD_SLOTS; i++) {
        unsigned k = ((unsigned)fd + i) & (VT_FD_SLOTS - 1);
        int32_t z = 0;
        if (__atomic_load_n(&g_fds[k].fdp1, __ATOMIC_RELAXED) != 0) continue;
        if (!__atomic_compare_exchange_n(&g_fds[k].fdp1, &z, -1, 0, __ATOMIC_ACQUIRE, __ATOMIC_RELAXED)) continue;
        g_fds[k].dev = dev; g_fds[k].ino = ino; g_fds[k].tid = tid;
        __atomic_store_n(&g_fds[k].fdp1, fd + 1, __ATOMIC_RELEASE);
        return (int)k;
    }
    return -1;
}

static int fd_find(int fd)
{
    for (unsigned i = 0; i < VT_FD_SLOTS; i++) {
        unsigned k = ((unsigned)fd + i) & (VT_FD_SLOTS - 1);
        if (__atomic_load_n(&g_fds[k].fdp1, __ATOMIC_ACQUIRE) == fd + 1) return (int)k;
    }
    return -1;
}

int vt_fd_move_high(int fd)
{
    long hi = vt_sc(SYS_fcntl, fd, F_DUPFD_CLOEXEC, 512);
    if (hi < 0) return fd;                      /* EMFILE: keep the plain fd */
    vt_sc(SYS_close, fd);
    return (int)hi;
}

int vt_fd_register(int fd)
{
    uint64_t dev, ino;
    if (fd_ident(fd, &dev, &ino) != 0) return -1;
    return fd_insert(fd, dev, ino, vt_gettid()) >= 0 ? 0 : -1;
}

int vt_fd_valid(int fd)
{
    int k = fd_find(fd);
    return k >= 0 && fd_is(fd, g_fds[k].dev, g_fds[k].ino);
}

void vt_fd_close(int fd)
{
    int k = fd_find(fd);
    if (k < 0) return;
    if (fd_is(fd, g_fds[k].dev, g_fds[k].ino)) vt_sc(SYS_close, fd);
    __atomic_store_n(&g_fds[k].fdp1, 0, __ATOMIC_RELEASE);
}

/* ---- per-thread state ---------------------------------------------------------------- */
struct vt_conn {
    int have;                   /* fd is a live connection of this thread */
    int fd;
    int tid, pid;               /* owner, cached at open */
    int slotp1;                 /* index in g_fds + 1, 0 = not recorded */
    uint64_t dev, ino;
    uint64_t next_id;
    uint64_t act_id;            /* wait in progress on this thread (0 = none) */
    int64_t act_T;
    uint32_t act_kind;
    unsigned rxlen;             /* partial message */
    uint8_t rx[VT_MSG_SIZE];
    int key_set;
    void *scratch;
    size_t scratch_len;
};
static __thread struct vt_conn tl;

void (*vt_tick_fn)(void);

static pthread_key_t g_key;
static int g_key_ok;

static void key_arm(struct vt_conn *c)
{
    if (!c->key_set && g_key_ok) {
        c->key_set = 1;
        pthread_setspecific(g_key, c);
    }
}

/* The connection record of a thread is opened and dropped with every signal
 * blocked. A signal handler may wait, and a handler that ran between
 * the socket() and `have = 1` of an open in progress opened a connection of
 * its own, which the interrupted open then overwrote: one leaked fd and a
 * registration nobody cancels. A handler inside a drop made it close the
 * wrong one. A signal that arrives meanwhile is delivered at the restore,
 * and its handler then finds the finished record. */
static void sig_block(uint64_t *old)
{
    uint64_t all = ~0ULL;
    vt_sc(SYS_rt_sigprocmask, SIG_SETMASK, &all, old, VT_KSIGSET);
}
static void sig_restore(const uint64_t *old) { vt_sc(SYS_rt_sigprocmask, SIG_SETMASK, old, 0, VT_KSIGSET); }

/* close-if-matching and forget */
static void conn_drop(struct vt_conn *c)
{
    uint64_t mask;
    sig_block(&mask);
    if (c->have) {
        c->have = 0;
        c->rxlen = 0;
        if (fd_is(c->fd, c->dev, c->ino)) vt_sc(SYS_close, c->fd);
        if (c->slotp1) {
            struct fd_rec *r = &g_fds[c->slotp1 - 1];
            if (__atomic_load_n(&r->fdp1, __ATOMIC_ACQUIRE) == c->fd + 1 && r->ino == c->ino && r->dev == c->dev)
                __atomic_store_n(&r->fdp1, 0, __ATOMIC_RELEASE);
            c->slotp1 = 0;
        }
    }
    sig_restore(&mask);
}

static int conn_open(struct vt_conn *c, int tid)
{
    uint64_t mask;
    int rc = -1;
    sig_block(&mask);
    if (c->have) {                              /* a handler that waited opened it before the mask went up */
        rc = 0;
        goto out;
    }
    /* Non-blocking: a unix connect completes at once or fails at once. A full
     * listen backlog (EAGAIN: the clock has not accepted for 1024 connections, it is
     * stopped or starved) is a failure like a refused connect: the wait falls back to
     * real time instead of blocking inside the caller's sleep. */
    long fd = vt_sc(SYS_socket, AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC | SOCK_NONBLOCK, 0);
    if (fd < 0) goto out;
    struct sockaddr_un sa;
    memset(&sa, 0, sizeof sa);
    sa.sun_family = AF_UNIX;
    memcpy(sa.sun_path, VT_SOCK_PATH, sizeof VT_SOCK_PATH);
    long r;
    int tries = 0;
    do r = vt_sc(SYS_connect, fd, &sa, sizeof sa); while (r == -EINTR && ++tries < 8);
    if (r < 0) { vt_sc(SYS_close, fd); goto out; }
    fd = vt_fd_move_high((int)fd);
    if (fd_ident((int)fd, &c->dev, &c->ino) != 0) { vt_sc(SYS_close, fd); goto out; }
    c->fd = (int)fd;
    c->tid = tid;
    c->pid = vt_getpid();
    c->rxlen = 0;
    c->have = 1;
    c->slotp1 = fd_insert(c->fd, c->dev, c->ino, tid) + 1;
    key_arm(c);
    rc = 0;
out:
    sig_restore(&mask);
    return rc;
}

/* Before each use compare the cached tid with raw gettid and the fd's dev/ino with the record */
static int conn_check(struct vt_conn *c)
{
    return c->have && c->tid == vt_gettid() && fd_is(c->fd, c->dev, c->ino);
}

/* the validated connection of this thread, opened if needed; -1 when the clock cannot be reached */
static int conn_get(struct vt_conn *c)
{
    int tid = vt_gettid();
    if (c->have) {
        if (c->tid == tid && fd_is(c->fd, c->dev, c->ino)) return c->fd;
        conn_drop(c);
    }
    return conn_open(c, tid) == 0 ? c->fd : -1;
}

/* Bound on a send to a clock that does not read. The send buffer of a connection
 * holds a few hundred messages, so it is full only when the clock has not read this
 * connection for a long while (stopped, starved, hung): give it this long, then the
 * connection is given up (SEND_STALLED). */
#define VT_SEND_BOUND_NS 20000000LL
enum { SEND_OK = 0, SEND_LOST = -1, SEND_STALLED = -2 };

static int conn_send(struct vt_conn *c, uint32_t op, uint32_t kind, uint64_t id, int64_t T)
{
    struct vt_msg m = { op, 0, id, 0, 0, 0 };
    if (op == VT_OP_WAIT) { m.kind = kind; m.deadline_vmono_ns = T; m.pid = (uint32_t)c->pid; m.tid = (uint32_t)c->tid; }
    int64_t until = 0;
    for (int i = 0; i < 8; ) {
        long r = vt_sc(SYS_sendto, c->fd, &m, sizeof m, MSG_NOSIGNAL | MSG_DONTWAIT, 0, 0);
        if (r == (long)sizeof m) return SEND_OK;
        if (r == -EINTR) { i++; continue; }
        if (r != -EAGAIN) break;                /* a short write cannot happen for 32 bytes: lost too */
        int64_t now = vt_real_mono_ns();
        if (until == 0) until = now + VT_SEND_BOUND_NS;
        if (now >= until) return SEND_STALLED;
        struct pollfd p = { c->fd, POLLOUT, 0 };
        struct timespec ts;
        vt_ns_to_ts(until - now, &ts);
        vt_raw_ppoll(&p, 1, &ts, NULL);
    }
    return SEND_LOST;
}

enum { RX_NONE = 0, RX_MINE = 1, RX_LOST = -1 };

/* Read every message that is already there. Messages whose id is not `want`
 * are discarded (stale_wakes). */
static int conn_read(struct vt_conn *c, uint64_t want)
{
    int mine = 0;
    for (;;) {
        long r = vt_sc(SYS_recvfrom, c->fd, c->rx + c->rxlen, VT_MSG_SIZE - c->rxlen, MSG_DONTWAIT, 0, 0);
        if (r == -EINTR) continue;
        if (r == -EAGAIN) return mine ? RX_MINE : RX_NONE;
        if (r <= 0) return mine ? RX_MINE : RX_LOST;       /* EOF, ECONNRESET, EBADF, ... */
        c->rxlen += (unsigned)r;
        if (c->rxlen < VT_MSG_SIZE) continue;
        c->rxlen = 0;
        struct vt_msg m;
        memcpy(&m, c->rx, sizeof m);
        if (m.op == VT_OP_WAKE && want != 0 && m.id == want) mine = 1;
        else VT_STAT_INC(stale_wakes);
    }
}

/* ---- wait registration ------------------------------------------------------------------ */
static void go_fallback(struct vt_wait *w)
{
    struct vt_snap s;
    vt_snapshot(&s);
    w->fallback = 1;
    w->fb_deadline = s.real_mono + (w->T > s.vmono ? w->T - s.vmono : 0);
    VT_STAT_INC(fallback_waits);
}

/* The connection failed (EOF, EPIPE, ECONNRESET, fork): reconnect once per
 * wait and re-send WAIT{same id, same T}; otherwise fall back to real time.
 * Returns 1 when the wait is registered again. */
static int conn_lost(struct vt_wait *w)
{
    struct vt_conn *c = &tl;
    conn_drop(c);
    if (!w->reconnected) {
        w->reconnected = 1;
        if (conn_get(c) >= 0) {
            if (conn_send(c, VT_OP_WAIT, w->kind, w->id, w->T) == 0) {
                VT_STAT_INC(reconnects);
                return 1;
            }
            conn_drop(c);
        }
    }
    go_fallback(w);
    return 0;
}

/* The clock did not take the WAIT within the bound: the connection is given up (the clock
 * drops its registrations at the EOF when it reads again) and this wait is timed in real
 * time. No reconnect: a clock that does not read would not read a new connection either. */
static void wait_stalled(struct vt_wait *w)
{
    conn_drop(&tl);
    go_fallback(w);
}

/* WAIT again for a wait whose registration was withdrawn (a nested wait, a handler) */
static void wait_resend(struct vt_wait *w)
{
    struct vt_conn *c = &tl;
    int st = conn_send(c, VT_OP_WAIT, w->kind, w->id, w->T);
    if (st == SEND_STALLED) wait_stalled(w);
    else if (st != SEND_OK) conn_lost(w);
}

static void wait_begin(struct vt_wait *w, uint32_t kind, int64_t T, const struct vt_snap *s)
{
    struct vt_conn *c = &tl;
    w->o_id = c->act_id; w->o_T = c->act_T; w->o_kind = c->act_kind;
    w->T = T;
    w->kind = (kind & VT_KIND_CLASS_MASK) | (T - s->vmono <= s->short_wait_ns ? VT_KIND_SHORT : 0);
    w->fallback = 0;
    w->reconnected = 0;
    w->fb_deadline = 0;
    /* Where a short wait ends if virtual time runs at 1/1 from now on (near-deadline flow),
     * and how long the wait keeps looking for that rate on its own (opt_bound) */
    w->opt_deadline = w->opt_until = 0;
    if (w->kind & VT_KIND_SHORT) {
        int64_t d = T - s->vmono;
        w->opt_deadline = s->real_mono + d;
        w->opt_until = s->real_mono + (4 * d > 20000000LL ? 4 * d : 20000000LL);
    }
    w->id = ++c->next_id;
    /* The thread's wait in progress is recorded before the WAIT is sent, so a
     * signal handler that waits in between can restore it (see wait_end). */
    c->act_id = w->id; c->act_T = T; c->act_kind = w->kind;

    if (conn_get(c) < 0) { go_fallback(w); return; }
    int st = conn_read(c, 0) == RX_LOST ? SEND_LOST : conn_send(c, VT_OP_WAIT, w->kind, w->id, T);
    if (st == SEND_OK) {
        VT_STAT_INC(waits);
        return;
    }
    if (st == SEND_STALLED) { wait_stalled(w); return; }
    if (conn_lost(w)) VT_STAT_INC(waits);
}

static void wait_end(struct vt_wait *w, int send_cancel)
{
    struct vt_conn *c = &tl;
    /* Restore the interrupted outer wait first: from here on a nested handler
     * sees the outer wait, not this one. */
    c->act_id = w->o_id; c->act_T = w->o_T; c->act_kind = w->o_kind;
    if (!c->have) return;
    if (!conn_check(c)) { conn_drop(c); return; }      /* never write to an fd that is no longer ours */
    if (send_cancel && conn_send(c, VT_OP_CANCEL, 0, w->id, 0) != 0) { conn_drop(c); return; }
    /* This wait replaced the registration of the wait it interrupted: put it
     * back, unless its deadline has passed. A live outer wait needs no
     * registration then (vt_block ends with EINTR or sees V >= T, a slice loop
     * looks at the page before it registers again), and a dead one, left by a
     * jump the wrappers below cannot see (__builtin_longjmp, swapcontext),
     * would be woken at once and never acknowledged: the clock would not jump
     * for a whole ack timeout, after every later wait of this thread. */
    if (w->o_id != 0) {
        struct vt_snap s;
        vt_snapshot(&s);
        if (w->o_T <= s.vmono) return;
        if (conn_send(c, VT_OP_WAIT, w->o_kind, w->o_id, w->o_T) != 0) conn_drop(c);
    }
}

/* ---- waits left by a non-local jump ----------------------------------------------------------- */
/* `if (sigsetjmp(jb, 1) == 0) { alarm(1); sleep(100); }` with a SIGALRM
 * handler that calls siglongjmp leaves the sleep without passing wait_end:
 * the registration stayed at the clock, and the wait stayed recorded as this
 * thread's wait in progress, to be registered again after every later wait
 * (and in fork children). The clock then jumped to a deadline nobody held
 * or, once it had passed, waited a whole ack timeout for a thread that would
 * never answer. So the longjmp family is interposed: whatever wait the
 * thread has recorded is withdrawn before the jump. If the jump does not
 * leave the wait (it stays inside the handler) the wait is still live and
 * registers again by itself (vt_block, vt_slice_expired).
 *
 * The cancellation type that vt_ppoll_cancellable switched is put back too:
 * a thread that leaves the blocking call this way must not stay
 * asynchronously cancellable. Depth and saved type are per thread. */
static __thread int tl_canc_depth, tl_canc_old;

static void wait_abandon(void)
{
    struct vt_conn *c = &tl;
    if (tl_canc_depth > 0) {
        tl_canc_depth = 0;
        pthread_setcanceltype(tl_canc_old, NULL);
    }
    uint64_t id = c->act_id;
    if (id == 0) return;
    c->act_id = 0; c->act_T = 0; c->act_kind = 0;
    if (!c->have) return;
    if (!conn_check(c) || conn_send(c, VT_OP_CANCEL, 0, id, 0) != 0) conn_drop(c);
}

/* The real functions are resolved by constructors (VT_REAL_DEF), so no dlsym
 * runs in a signal handler; wait_abandon touches thread-local data and makes
 * raw system calls only. __longjmp_chk is what a _FORTIFY_SOURCE build calls
 * for all three names. */
extern void __longjmp_chk(jmp_buf env, int val) __attribute__((noreturn));
VT_REAL_DEF(longjmp)
VT_REAL_DEF(_longjmp)
VT_REAL_DEF(siglongjmp)
VT_REAL_DEF(__longjmp_chk)

VT_EXPORT void longjmp(jmp_buf env, int val)
{
    if (vt_enter()) wait_abandon();
    VT_REAL(longjmp)(env, val);
    __builtin_unreachable();
}

VT_EXPORT void _longjmp(jmp_buf env, int val)
{
    if (vt_enter()) wait_abandon();
    VT_REAL(_longjmp)(env, val);
    __builtin_unreachable();
}

VT_EXPORT void siglongjmp(sigjmp_buf env, int val)
{
    if (vt_enter()) wait_abandon();
    VT_REAL(siglongjmp)(env, val);
    __builtin_unreachable();
}

VT_EXPORT void __longjmp_chk(jmp_buf env, int val)
{
    if (vt_enter()) wait_abandon();
    VT_REAL(__longjmp_chk)(env, val);
    __builtin_unreachable();
}

/* ---- vt_block ----------------------------------------------------------------------------- */
/* The one blocking system call of a registered wait, as a cancellation point.
 * glibc sends its cancellation signal only to a thread that has asynchronous
 * cancellation enabled, which its own sleep and poll functions do around
 * their system call; a bare raw syscall would leave a cancelled sleeper
 * blocked. Enabling it also acts on a cancellation that is already pending. */
long vt_ppoll_cancellable(struct pollfd *fds, unsigned long n, struct timespec *ts, const void *mask)
{
    int old, outermost = tl_canc_depth++ == 0;  /* counted first: wait_abandon may run from here on */
    pthread_setcanceltype(PTHREAD_CANCEL_ASYNCHRONOUS, &old);
    if (outermost) tl_canc_old = old;
    long r = vt_raw_ppoll(fds, n, ts, mask);
    if (tl_canc_depth > 0) tl_canc_depth--;     /* 0: a handler left by longjmp has put the type back */
    pthread_setcanceltype(old, NULL);
    return r;
}

/* The real wait of a short wait ends no later than the real instant at
 * which its deadline falls if virtual time runs at 1/1 from the registration
 * on. `left` is the page-rate timeout (-1 = none); the caller has seen
 * V < T in `s`. When that instant has passed, the clock has not put 1/1 on
 * the page yet or did so late: the next look comes after the time the
 * deadline needs at 1/1 from here (which is the page-rate timeout itself
 * once the rate is 1/1), until opt_until; then the page rate alone counts
 * (under a hold: an untimed wait, as before). */
static int64_t opt_bound(struct vt_wait *w, const struct vt_snap *s, int64_t left)
{
    if (w->opt_deadline == 0) return left;                  /* not a short wait, or no longer looking */
    int64_t o = w->opt_deadline - s->real_mono;
    if (o <= 0) {
        if (s->real_mono >= w->opt_until) {
            w->opt_deadline = 0;
            return left;
        }
        o = w->T - s->vmono;
        w->opt_deadline = s->real_mono + o;
    }
    if (o > 100000000LL) o -= o / 512;
    return left < 0 || o < left ? o : left;
}

int vt_block(uint32_t kind, int64_t T, struct pollfd *fds, nfds_t n, const void *sigmask,
             int flags, uint64_t *id_out)
{
    struct vt_conn *c = &tl;
    struct vt_wait w;
    struct vt_snap s;
    struct timespec ts;
    long r;
    int first = 1;

    if (id_out) *id_out = 0;
    if (n > 0) {                                /* ready already: no registration */
        ts.tv_sec = 0; ts.tv_nsec = 0;
        r = vt_raw_ppoll(fds, n, &ts, NULL);
        if (r != 0) return (int)r;
    }
    vt_snapshot(&s);
    if (s.vmono >= T) return 0;

    wait_begin(&w, kind, T, &s);
    if (id_out) *id_out = w.id;

    for (;;) {
        int64_t left;
        int reached, ticked = 0;

        if (!w.fallback && !first && !conn_check(c)) conn_lost(&w);
        first = 0;
        if (!w.fallback && c->act_id != w.id) {
            /* a handler that ran outside the ppoll below and jumped (longjmp)
             * without leaving this wait withdrew its registration */
            c->act_id = w.id; c->act_T = w.T; c->act_kind = w.kind;
            if (!c->have) conn_lost(&w);
            else wait_resend(&w);
        }
        vt_snapshot(&s);
        if (w.fallback) {
            left = w.fb_deadline - s.real_mono;
            reached = left <= 0;
            if (left > 100000000LL) left -= left / 512;
        } else {
            reached = s.vmono >= T;
            left = reached ? 0 : opt_bound(&w, &s, vt_real_wait_ns(&s, T, 1));
        }
        if (reached) {
            r = 0;
            if (n > 0) {                        /* the non-blocking real form */
                ts.tv_sec = 0; ts.tv_nsec = 0;
                r = vt_raw_ppoll(fds, n, &ts, NULL);
            }
            wait_end(&w, r != 0 || !(flags & VT_BLOCK_DEFER_ACK));
            return (int)r;
        }

        fds[n].fd = w.fallback ? -1 : c->fd;
        fds[n].events = POLLIN;
        fds[n].revents = 0;
        struct timespec *tsp = NULL;
        if ((flags & VT_BLOCK_TICK) && (left < 0 || left > VT_BLOCK_TICK_NS)) { left = VT_BLOCK_TICK_NS; ticked = 1; }
        if (left >= 0) { vt_ns_to_ts(left, &ts); tsp = &ts; }
        r = vt_ppoll_cancellable(fds, n + 1, tsp, sigmask);
        if (r < 0) {
            wait_end(&w, 1);
            return (int)r;
        }
        if (r == 0 && ticked && vt_tick_fn) vt_tick_fn();      /* the caller's real-time tick */
        if (r == 0) continue;                   /* own real timeout: look at the page again */

        int conn_ready = fds[n].revents != 0;
        int user_ready = (int)r - conn_ready;
        if (conn_ready) {
            int st = conn_check(c) ? conn_read(c, w.id) : RX_LOST;
            if (st == RX_MINE) {                /* the WAKE of this wait */
                wait_end(&w, user_ready > 0 || !(flags & VT_BLOCK_DEFER_ACK));
                return user_ready;
            }
            if (st == RX_LOST) conn_lost(&w);
        }
        if (user_ready > 0) {
            wait_end(&w, 1);
            return user_ready;
        }
    }
}

void vt_ack(uint64_t id)
{
    struct vt_conn *c = &tl;
    if (id == 0 || !c->have) return;
    if (!conn_check(c) || conn_send(c, VT_OP_CANCEL, 0, id, 0) != 0) conn_drop(c);
}

/* ---- slice loop ----------------------------------------------------------------------------- */
void vt_slice_begin(struct vt_wait *w, uint32_t kind, int64_t T)
{
    struct vt_snap s;
    vt_snapshot(&s);
    wait_begin(w, kind, T, &s);
}

int64_t vt_slice_ns(struct vt_wait *w)
{
    struct vt_snap s;
    int64_t rem;
    vt_snapshot(&s);
    if (w->fallback) rem = w->fb_deadline - s.real_mono;
    else if (s.vmono >= w->T) rem = 0;
    else rem = opt_bound(w, &s, s.k_num == 0 ? 10000000LL : vt_real_wait_ns(&s, w->T, 0));
    if (rem < 1000000LL) return 1000000LL;
    if (rem > 10000000LL) return 10000000LL;
    return rem;
}

void vt_slice_deadline(struct vt_wait *w, clockid_t real_clock, struct timespec *abs)
{
    vt_ns_to_ts(vt_real_clock_ns(real_clock) + vt_slice_ns(w), abs);
}

int vt_slice_expired(struct vt_wait *w)
{
    struct vt_conn *c = &tl;
    struct vt_snap s;

    if (!w->fallback) {
        if (!conn_check(c)) {
            conn_lost(w);
        } else {
            int st = conn_read(c, w->id);
            if (st == RX_MINE) return 1;
            if (st == RX_LOST) conn_lost(w);
        }
    }
    if (w->fallback) return vt_real_mono_ns() >= w->fb_deadline;
    vt_snapshot(&s);
    if (s.vmono >= w->T) return 1;
    if (c->act_id != w->id) {                   /* a nested wait replaced the registration */
        c->act_id = w->id; c->act_T = w->T; c->act_kind = w->kind;
        if (c->have) wait_resend(w);
    }
    return 0;
}

void vt_slice_end(struct vt_wait *w) { wait_end(w, 1); }

/* ---- scratch, thread exit, fork ---------------------------------------------------------------- */
void *vt_scratch(size_t bytes)
{
    struct vt_conn *c = &tl;
    if (c->scratch_len >= bytes) return c->scratch;
    size_t len = (bytes + 65535) & ~(size_t)65535;
    if (len < bytes) return NULL;
    long m = vt_sc(SYS_mmap, 0, len, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (vt_sys_err(m)) return NULL;
    if (c->scratch) vt_sc(SYS_munmap, c->scratch, c->scratch_len);
    c->scratch = (void *)m;
    c->scratch_len = len;
    key_arm(c);
    return c->scratch;
}

/* pthread_key destructor: thread exit or cancellation */
static void conn_thread_exit(void *arg)
{
    struct vt_conn *c = arg;
    c->key_set = 0;
    conn_drop(c);
    if (c->scratch) {
        vt_sc(SYS_munmap, c->scratch, c->scratch_len);
        c->scratch = NULL;
        c->scratch_len = 0;
    }
}

__attribute__((constructor)) static void conn_ctor(void)
{
    if (pthread_key_create(&g_key, conn_thread_exit) == 0) g_key_ok = 1;
}

/* atfork child handler (called by core.c): the child must never write to a
 * connection it shares with the parent. */
void vt_conn_fork_child(void) VT_HIDDEN;
void vt_conn_fork_child(void)
{
    for (unsigned k = 0; k < VT_FD_SLOTS; k++) {
        int32_t f = g_fds[k].fdp1;
        if (f > 0 && fd_is(f - 1, g_fds[k].dev, g_fds[k].ino)) vt_sc(SYS_close, f - 1);
        g_fds[k].fdp1 = 0;
    }
    struct vt_conn *c = &tl;
    c->have = 0;
    c->rxlen = 0;
    c->slotp1 = 0;
    /* A wait of the parent is not the child's to register again. (A wait the
     * forking thread is really inside, when fork() was called from a signal
     * handler, registers itself on the child's own connection: conn_lost.) */
    c->act_id = 0; c->act_T = 0; c->act_kind = 0;
}
