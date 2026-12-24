/* Shared by the two C tests of group `files`: the segment table read
 * directly, raw (unmapped) stamps, and the expected mapping. */
#ifndef VT_FILES_TEST_H
#define VT_FILES_TEST_H
#include "vt_test.h"

static inline const struct vt_seg *f_segs(void)
{
    static const struct vt_seg *rec;
    if (!rec) {
        int fd = open(VT_SEG_PATH, O_RDONLY | O_CLOEXEC);
        if (fd < 0) { perror(VT_SEG_PATH); exit(2); }
        rec = mmap(NULL, (size_t)VT_SEG_CAP * VT_SEG_SIZE, PROT_READ, MAP_SHARED, fd, 0);
        close(fd);
        if (rec == MAP_FAILED) { perror("mmap segments"); exit(2); }
    }
    return rec;
}
static inline uint32_t f_nseg(void) { return __atomic_load_n(&t_page()->nsegments, __ATOMIC_ACQUIRE); }
static inline int64_t f_real0(void) { return f_segs()[0].real_realtime_start_ns; }
static inline int64_t f_virt0(void) { return f_segs()[0].virt_realtime_start_ns; }

static inline int64_t f_ns(struct timespec ts) { return (int64_t)ts.tv_sec * T_S + ts.tv_nsec; }
static inline int64_t f_sx_ns(struct statx_timestamp x) { return (int64_t)x.tv_sec * T_S + x.tv_nsec; }

/* What is on disk: the kernel's answer, without the shim. */
static inline void f_raw(int dirfd, const char *path, int flags, struct statx *sx)
{
    long r = vt_sc(SYS_statx, dirfd, path, flags, STATX_BASIC_STATS | STATX_BTIME, sx);
    if (r != 0) { fprintf(stderr, "raw statx %s: %ld\n", path, r); exit(2); }
}
/* Set atime / mtime on disk without the shim. */
static inline void f_raw_utimens(const char *path, struct timespec at, struct timespec mt)
{
    struct timespec ts[2] = { at, mt };
    long r = vt_sc(SYS_utimensat, AT_FDCWD, path, ts, 0);
    if (r != 0) { fprintf(stderr, "raw utimensat %s: %ld\n", path, r); exit(2); }
}
/* The segment mapping (shim/src/vtime_internal.h vt_seg_r2v) over the page state now: the table
 * records and the page record of one page snapshot. */
static inline int64_t f_expect(int64_t t)
{
    const struct vt_page *pg = t_page();
    for (;;) {
        uint32_t s1 = __atomic_load_n(&pg->seq, __ATOMIC_ACQUIRE);
        struct vt_seg pr = { pg->anchor_realtime_coarse_ns, pg->anchor_virt_realtime_ns, pg->k_num, pg->k_den, 0 };
        uint32_t n = pg->nsegments;
        __atomic_thread_fence(__ATOMIC_ACQUIRE);
        if (!(s1 & 1) && __atomic_load_n(&pg->seq, __ATOMIC_ACQUIRE) == s1)
            return vt_seg_r2v(f_segs(), n, &pr, t, (int)t_stats()->p2b);
    }
}

static inline void f_create(const char *path)
{
    int fd = open(path, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0644);
    if (fd < 0 || write(fd, "x", 1) != 1) { perror(path); exit(2); }
    close(fd);
}
/* 1 when the function `name` a program would call is the shim's. */
static inline int f_is_shim(const char *name)
{
    Dl_info info;
    void *p = dlsym(RTLD_DEFAULT, name);
    return p && dladdr(p, &info) && info.dli_fname && strstr(info.dli_fname, "libvtime") != NULL;
}
#endif
