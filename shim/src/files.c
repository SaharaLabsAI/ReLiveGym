/* libvtime file times: the read side and, built with VT_P2B=1, explicit times.
 *
 * Read side. The kernel stamps files with the real CLOCK_REALTIME_COARSE.
 * Every st_atim / st_mtim / st_ctim and stx_btime a program reads through the
 * stat family is mapped real -> virtual (as src/rgym/clock/page.py real_to_virtual):
 * a stamp older than record 0 keeps its age relative to the virtual start, a
 * stamp of exactly 0 stays 0, a stamp taken since the last page write goes
 * through the page record (the segment record of the current page state,
 * carried by the page itself), anything else through the table record that
 * was current when it was written. One page snapshot serves all the stamps
 * of one call. Wrapped: stat, fstat, lstat, fstatat,
 * their *64 names, statx, the pre-2.33 __xstat family and its *64 names, and
 * the syscall() numbers SYS_statx, SYS_newfstatat, SYS_fstat (plus SYS_stat
 * and SYS_lstat where the architecture has them).
 *
 * Explicit times (compiled only with VT_P2B=1). A time a program sets
 * itself (touch -d, cp -p, tar x) is a virtual time. It is stored on disk as
 *     t = v + D          for v <= virt_start_0
 *     t = v + D + G      for v >  virt_start_0     (G = 100 years)
 * with D = real_start_0 - virt_start_0, and read back by the branch
 *     t >= real_start_0 + G  ->  v = t - D - G
 * which runs before the segment lookup. Both directions are exact and do not
 * depend on later jumps. All arithmetic here is done on (seconds,
 * nanoseconds) pairs: an encoded stamp can lie beyond the year 2262, where a
 * 64-bit nanosecond count ends.
 *
 * Every function here is async-signal-safe: no lock, no allocation, and the
 * mapping itself makes no system call. */
#define _GNU_SOURCE
#include "vtime_internal.h"

#include <fcntl.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <utime.h>

/* ---- (seconds, nanoseconds) helpers ------------------------------------------------ */
struct sn { int64_t s, n; };                    /* n in [0, 1e9) */

static inline struct sn sn_of_ns(int64_t ns)    /* floor division */
{
    struct sn r = { ns / VT_NS_PER_S, ns % VT_NS_PER_S };
    if (r.n < 0) { r.n += VT_NS_PER_S; r.s -= 1; }
    return r;
}

/* ---- real -> virtual (read side, and the explicit decode branch) ------------------- */
/* What one call maps with: the table, the records valid in it and the page
 * record, all of one page snapshot (vt_segments). */
struct fview { const struct vt_seg *rec; uint32_t n; struct vt_seg pr; };
static inline void fview_take(struct fview *v) { v->rec = vt_segments(&v->n, &v->pr); }

static void file_r2v(const struct fview *fv, int64_t *sec, int64_t *nsec)
{
    if ((*sec == 0 && *nsec == 0) || (uint64_t)*nsec >= (uint64_t)VT_NS_PER_S) return;
    const struct vt_seg *rec = fv->rec;
    uint32_t n = fv->n;
    if (n == 0) return;
#if VT_P2B
    {   /* explicit stamp: t >= real_start_0 + G  ->  v = virt_start_0 + (t - (real_start_0 + G)) */
        struct sn r0 = sn_of_ns(rec[0].real_realtime_start_ns);
        int64_t es = r0.s + (int64_t)VT_EXPLICIT_GAP_S, ds;
        if ((*sec > es || (*sec == es && *nsec >= r0.n)) && !__builtin_sub_overflow(*sec, es, &ds)) {
            struct sn v0 = sn_of_ns(rec[0].virt_realtime_start_ns);
            int64_t s, ns = v0.n + (*nsec - r0.n);
            if (__builtin_add_overflow(v0.s, ds, &s)) return;
            if (ns < 0) { ns += VT_NS_PER_S; s -= 1; } else if (ns >= VT_NS_PER_S) { ns -= VT_NS_PER_S; s += 1; }
            *sec = s;
            *nsec = ns;
            return;
        }
    }
#endif
    int64_t t;
    if (__builtin_mul_overflow(*sec, VT_NS_PER_S, &t) || __builtin_add_overflow(t, *nsec, &t)) return;
    struct sn v = sn_of_ns(vt_seg_r2v(rec, n, &fv->pr, t, 0));     /* the explicit branch ran above */
    *sec = v.s;
    *nsec = v.n;
}

static inline void map_ts(const struct fview *fv, struct timespec *ts)
{
    int64_t s = ts->tv_sec, n = ts->tv_nsec;
    file_r2v(fv, &s, &n);
    ts->tv_sec = (time_t)s;
    ts->tv_nsec = (long)n;
}

/* struct stat and struct stat64 are the same type on LP64 (and the kernel's). */
static void map_stat(struct stat *st)
{
    struct fview fv;
    fview_take(&fv);
    map_ts(&fv, &st->st_atim);
    map_ts(&fv, &st->st_mtim);
    map_ts(&fv, &st->st_ctim);
}
_Static_assert(sizeof(struct stat) == sizeof(struct stat64), "LP64 only");
_Static_assert(offsetof(struct stat, st_mtim) == offsetof(struct stat64, st_mtim), "LP64 only");

static inline void map_stx(const struct fview *fv, struct statx_timestamp *x)
{
    int64_t s = x->tv_sec, n = x->tv_nsec;
    file_r2v(fv, &s, &n);
    x->tv_sec = s;
    x->tv_nsec = (uint32_t)n;
}
static void map_statx(struct statx *sx)
{
    struct fview fv;
    fview_take(&fv);
    map_stx(&fv, &sx->stx_atime);
    map_stx(&fv, &sx->stx_btime);
    map_stx(&fv, &sx->stx_ctime);
    map_stx(&fv, &sx->stx_mtime);
}

/* ---- the stat family ------------------------------------------------------------------ */
VT_REAL_DEF(stat)
VT_REAL_DEF(fstat)
VT_REAL_DEF(lstat)
VT_REAL_DEF(fstatat)
VT_REAL_DEF(stat64)
VT_REAL_DEF(fstat64)
VT_REAL_DEF(lstat64)
VT_REAL_DEF(fstatat64)
VT_REAL_DEF(statx)

#define DONE(r, st) do { if ((r) == 0 && on) map_stat((struct stat *)(st)); return (r); } while (0)

VT_EXPORT int stat(const char *restrict path, struct stat *restrict st)
{
    int on = vt_enter(), r = VT_REAL(stat)(path, st);
    DONE(r, st);
}
VT_EXPORT int fstat(int fd, struct stat *st)
{
    int on = vt_enter(), r = VT_REAL(fstat)(fd, st);
    DONE(r, st);
}
VT_EXPORT int lstat(const char *restrict path, struct stat *restrict st)
{
    int on = vt_enter(), r = VT_REAL(lstat)(path, st);
    DONE(r, st);
}
VT_EXPORT int fstatat(int dirfd, const char *restrict path, struct stat *restrict st, int flags)
{
    int on = vt_enter(), r = VT_REAL(fstatat)(dirfd, path, st, flags);
    DONE(r, st);
}
VT_EXPORT int stat64(const char *restrict path, struct stat64 *restrict st)
{
    int on = vt_enter(), r = VT_REAL(stat64)(path, st);
    DONE(r, st);
}
VT_EXPORT int fstat64(int fd, struct stat64 *st)
{
    int on = vt_enter(), r = VT_REAL(fstat64)(fd, st);
    DONE(r, st);
}
VT_EXPORT int lstat64(const char *restrict path, struct stat64 *restrict st)
{
    int on = vt_enter(), r = VT_REAL(lstat64)(path, st);
    DONE(r, st);
}
VT_EXPORT int fstatat64(int dirfd, const char *restrict path, struct stat64 *restrict st, int flags)
{
    int on = vt_enter(), r = VT_REAL(fstatat64)(dirfd, path, st, flags);
    DONE(r, st);
}

VT_EXPORT int statx(int dirfd, const char *restrict path, int flags, unsigned int mask, struct statx *restrict sx)
{
    int on = vt_enter(), r = VT_REAL(statx)(dirfd, path, flags, mask, sx);
    if (r == 0 && on) map_statx(sx);
    return r;
}

/* The targets of the inline stat() of glibc < 2.33, still referenced by older
 * prebuilt binaries. Since 2.33 libc keeps them only as compat symbols, which
 * dlsym(RTLD_NEXT) does not return, so the real work goes through the modern
 * functions. On aarch64 and x86_64 glibc itself ignores `ver` in all eight
 * and makes the same system call as stat / fstat / lstat / fstatat. */
int __xstat(int ver, const char *path, struct stat *st);
int __fxstat(int ver, int fd, struct stat *st);
int __lxstat(int ver, const char *path, struct stat *st);
int __fxstatat(int ver, int dirfd, const char *path, struct stat *st, int flags);
int __xstat64(int ver, const char *path, struct stat64 *st);
int __fxstat64(int ver, int fd, struct stat64 *st);
int __lxstat64(int ver, const char *path, struct stat64 *st);
int __fxstatat64(int ver, int dirfd, const char *path, struct stat64 *st, int flags);

VT_EXPORT int __xstat(int ver, const char *path, struct stat *st)
{
    (void)ver;
    int on = vt_enter(), r = VT_REAL(stat)(path, st);
    DONE(r, st);
}
VT_EXPORT int __fxstat(int ver, int fd, struct stat *st)
{
    (void)ver;
    int on = vt_enter(), r = VT_REAL(fstat)(fd, st);
    DONE(r, st);
}
VT_EXPORT int __lxstat(int ver, const char *path, struct stat *st)
{
    (void)ver;
    int on = vt_enter(), r = VT_REAL(lstat)(path, st);
    DONE(r, st);
}
VT_EXPORT int __fxstatat(int ver, int dirfd, const char *path, struct stat *st, int flags)
{
    (void)ver;
    int on = vt_enter(), r = VT_REAL(fstatat)(dirfd, path, st, flags);
    DONE(r, st);
}
VT_EXPORT int __xstat64(int ver, const char *path, struct stat64 *st)
{
    (void)ver;
    int on = vt_enter(), r = VT_REAL(stat64)(path, st);
    DONE(r, st);
}
VT_EXPORT int __fxstat64(int ver, int fd, struct stat64 *st)
{
    (void)ver;
    int on = vt_enter(), r = VT_REAL(fstat64)(fd, st);
    DONE(r, st);
}
VT_EXPORT int __lxstat64(int ver, const char *path, struct stat64 *st)
{
    (void)ver;
    int on = vt_enter(), r = VT_REAL(lstat64)(path, st);
    DONE(r, st);
}
VT_EXPORT int __fxstatat64(int ver, int dirfd, const char *path, struct stat64 *st, int flags)
{
    (void)ver;
    int on = vt_enter(), r = VT_REAL(fstatat64)(dirfd, path, st, flags);
    DONE(r, st);
}

/* ---- syscall() forwards: the kernel call itself, then the same mapping -------------- */
/* (libuv, hence Node's fs.stat, calls syscall(SYS_statx, ...).) The kernel's
 * struct stat is glibc's on aarch64 and x86_64. Handlers run only when the
 * library is ready. */
#define UNUSED(x) ((void)(x))

static long sys_statx(long a0, long a1, long a2, long a3, long a4, long a5)
{
    long r = vt_syscall_raw(SYS_statx, a0, a1, a2, a3, a4, a5);
    if (r == 0 && a4 != 0) map_statx((struct statx *)a4);
    return r;
}
static long sys_newfstatat(long a0, long a1, long a2, long a3, long a4, long a5)
{
    long r = vt_syscall_raw(SYS_newfstatat, a0, a1, a2, a3, a4, a5);
    if (r == 0 && a2 != 0) map_stat((struct stat *)a2);
    return r;
}
static long sys_fstat(long a0, long a1, long a2, long a3, long a4, long a5)
{
    long r = vt_syscall_raw(SYS_fstat, a0, a1, a2, a3, a4, a5);
    if (r == 0 && a1 != 0) map_stat((struct stat *)a1);
    return r;
}
#ifdef SYS_stat
static long sys_stat(long a0, long a1, long a2, long a3, long a4, long a5)
{
    long r = vt_syscall_raw(SYS_stat, a0, a1, a2, a3, a4, a5);
    if (r == 0 && a1 != 0) map_stat((struct stat *)a1);
    return r;
}
#endif
#ifdef SYS_lstat
static long sys_lstat(long a0, long a1, long a2, long a3, long a4, long a5)
{
    long r = vt_syscall_raw(SYS_lstat, a0, a1, a2, a3, a4, a5);
    if (r == 0 && a1 != 0) map_stat((struct stat *)a1);
    return r;
}
#endif

/* ---- explicit times (VT_P2B), virtual -> stored ---------------------------------------- */
#if VT_P2B
VT_REAL_DEF(utimensat)
VT_REAL_DEF(futimens)
VT_REAL_DEF(utimes)
VT_REAL_DEF(utime)
VT_REAL_DEF(futimes)
VT_REAL_DEF(lutimes)
VT_REAL_DEF(futimesat)

#define DS_LIMIT (1LL << 60)        /* beyond any file system; keeps the sums below far from overflow */

/* One field of a utimensat() pair, in place. UTIME_NOW and UTIME_OMIT pass
 * through (the kernel stamps real now, which reads back as virtual now); an
 * invalid field passes through for the kernel to reject. */
static void file_explicit(struct timespec *ts)
{
    if (ts->tv_nsec == UTIME_NOW || ts->tv_nsec == UTIME_OMIT) return;
    if ((unsigned long)ts->tv_nsec >= (unsigned long)VT_NS_PER_S) return;
    uint32_t n;
    const struct vt_seg *rec = vt_segments(&n, NULL);           /* the encoding needs record 0 only */
    if (n == 0) return;
    struct sn r0 = sn_of_ns(rec[0].real_realtime_start_ns), v0 = sn_of_ns(rec[0].virt_realtime_start_ns);
    int64_t ds, dn = (int64_t)ts->tv_nsec - v0.n;               /* v - virt_start_0 */
    if (__builtin_sub_overflow((int64_t)ts->tv_sec, v0.s, &ds) || ds > DS_LIMIT) {
        if (ts->tv_sec > 0) ts->tv_sec = (time_t)VT_EXPLICIT_MAX_SEC;
        return;
    }
    if (ds < -DS_LIMIT) return;
    int after = ds > 0 || (ds == 0 && dn > 0);                  /* v > virt_start_0 */
    int64_t s = r0.s + ds + (after ? (int64_t)VT_EXPLICIT_GAP_S : 0), ns = r0.n + dn;
    if (ns < 0) { ns += VT_NS_PER_S; s -= 1; } else if (ns >= VT_NS_PER_S) { ns -= VT_NS_PER_S; s += 1; }
    if (after && s > VT_EXPLICIT_MAX_SEC) s = VT_EXPLICIT_MAX_SEC;
    ts->tv_sec = (time_t)s;
    ts->tv_nsec = (long)ns;
}

VT_EXPORT int utimensat(int dirfd, const char *path, const struct timespec times[2], int flags)
{
    if (!vt_enter() || times == NULL) return VT_REAL(utimensat)(dirfd, path, times, flags);
    struct timespec t[2] = { times[0], times[1] };
    file_explicit(&t[0]);
    file_explicit(&t[1]);
    return VT_REAL(utimensat)(dirfd, path, t, flags);
}

VT_EXPORT int futimens(int fd, const struct timespec times[2])
{
    if (!vt_enter() || times == NULL) return VT_REAL(futimens)(fd, times);
    struct timespec t[2] = { times[0], times[1] };
    file_explicit(&t[0]);
    file_explicit(&t[1]);
    return VT_REAL(futimens)(fd, t);
}

/* The four timeval functions and utime() carry microseconds or whole
 * seconds, but the stored stamp v + D (+ G) has nanoseconds of its own, so
 * the real call is always the nanosecond one (which is also what glibc makes
 * of them). 1 when `t` holds the encoded pair; 0 when the caller's values
 * must go to the real function unchanged (it reports the error). */
static int tv_explicit(const struct timeval tv[2], struct timespec t[2])
{
    for (int i = 0; i < 2; i++) {
        if (tv[i].tv_usec < 0 || tv[i].tv_usec >= 1000000) return 0;
        t[i].tv_sec = tv[i].tv_sec;
        t[i].tv_nsec = (long)tv[i].tv_usec * 1000;
        file_explicit(&t[i]);
    }
    return 1;
}

VT_EXPORT int utimes(const char *path, const struct timeval tv[2])
{
    struct timespec t[2];
    if (!vt_enter() || tv == NULL || !tv_explicit(tv, t)) return VT_REAL(utimes)(path, tv);
    return VT_REAL(utimensat)(AT_FDCWD, path, t, 0);
}

VT_EXPORT int lutimes(const char *path, const struct timeval tv[2])
{
    struct timespec t[2];
    if (!vt_enter() || tv == NULL || !tv_explicit(tv, t)) return VT_REAL(lutimes)(path, tv);
    return VT_REAL(utimensat)(AT_FDCWD, path, t, AT_SYMLINK_NOFOLLOW);
}

VT_EXPORT int futimes(int fd, const struct timeval tv[2])
{
    struct timespec t[2];
    if (!vt_enter() || tv == NULL || !tv_explicit(tv, t)) return VT_REAL(futimes)(fd, tv);
    return VT_REAL(futimens)(fd, t);
}

VT_EXPORT int futimesat(int dirfd, const char *path, const struct timeval tv[2])
{
    struct timespec t[2];
    if (!vt_enter() || tv == NULL || !tv_explicit(tv, t)) return VT_REAL(futimesat)(dirfd, path, tv);
    if (path == NULL) return VT_REAL(futimens)(dirfd, t);       /* glibc: futimes(dirfd, tv) */
    return VT_REAL(utimensat)(dirfd, path, t, 0);
}

VT_EXPORT int utime(const char *path, const struct utimbuf *buf)
{
    if (!vt_enter() || buf == NULL) return VT_REAL(utime)(path, buf);
    struct timespec t[2] = { { buf->actime, 0 }, { buf->modtime, 0 } };
    file_explicit(&t[0]);
    file_explicit(&t[1]);
    return VT_REAL(utimensat)(AT_FDCWD, path, t, 0);
}

/* syscall() forms of the same calls. */
static long sys_utimensat(long a0, long a1, long a2, long a3, long a4, long a5)
{
    if (a2 == 0) return vt_syscall_raw(SYS_utimensat, a0, a1, a2, a3, a4, a5);
    const struct timespec *times = (const struct timespec *)a2;
    struct timespec t[2] = { times[0], times[1] };
    file_explicit(&t[0]);
    file_explicit(&t[1]);
    return vt_syscall_raw(SYS_utimensat, a0, a1, (long)t, a3, a4, a5);
}
#ifdef SYS_utimes
static long sys_utimes(long a0, long a1, long a2, long a3, long a4, long a5)
{
    UNUSED(a2); UNUSED(a3); UNUSED(a4); UNUSED(a5);
    return utimes((const char *)a0, (const struct timeval *)a1);
}
#endif
#ifdef SYS_utime
static long sys_utime(long a0, long a1, long a2, long a3, long a4, long a5)
{
    UNUSED(a2); UNUSED(a3); UNUSED(a4); UNUSED(a5);
    return utime((const char *)a0, (const struct utimbuf *)a1);
}
#endif
#ifdef SYS_futimesat
static long sys_futimesat(long a0, long a1, long a2, long a3, long a4, long a5)
{
    UNUSED(a3); UNUSED(a4); UNUSED(a5);
    return futimesat((int)a0, (const char *)a1, (const struct timeval *)a2);
}
#endif
#endif /* VT_P2B */

__attribute__((constructor)) static void files_ctor(void)
{
    vt_syscall_register(SYS_statx, sys_statx);
    vt_syscall_register(SYS_newfstatat, sys_newfstatat);
    vt_syscall_register(SYS_fstat, sys_fstat);
#ifdef SYS_stat
    vt_syscall_register(SYS_stat, sys_stat);
#endif
#ifdef SYS_lstat
    vt_syscall_register(SYS_lstat, sys_lstat);
#endif
#if VT_P2B
    vt_syscall_register(SYS_utimensat, sys_utimensat);
#ifdef SYS_utimes
    vt_syscall_register(SYS_utimes, sys_utimes);
#endif
#ifdef SYS_utime
    vt_syscall_register(SYS_utime, sys_utime);
#endif
#ifdef SYS_futimesat
    vt_syscall_register(SYS_futimesat, sys_futimesat);
#endif
#endif
}
