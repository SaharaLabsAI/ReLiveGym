/* Group clock reads: seqlock stress. This program writes the page itself
 * (the clock process is stopped with SIGSTOP meanwhile and never sees it):
 * a writer toggles two self-consistent field sets under
 * the seqlock while 8 readers call clock_gettime; a torn read would return a
 * value that belongs to neither set. Then a writer that stays in its section
 * for 300 ms makes readers fall back to the last good snapshot (seq_stuck).
 * The original page is restored before the clock continues. */
#include "vt_test.h"

#include <pthread.h>

#define READERS 8
#define READS 250000

/* set A: MONOTONIC 1e15, REALTIME 2e15.  set B: MONOTONIC 2e15, REALTIME 5e15. Rate 0, so V = v_base. */
#define A_BASE 1000000000000000LL
#define A_OFF  1000000000000000LL
#define B_BASE 2000000000000000LL
#define B_OFF  3000000000000000LL

static struct vt_page *wp;
static int g_stop, g_torn;
static long g_seen_a, g_seen_b, g_sections;
static int g_pause = 200;                       /* turns of the writer's loop between two write sections */

/* One write section: the count is odd for the readers before a field changes
 * and even again after the last one has. The fields are stored with release
 * stores, which no earlier store can come after. A plain store can: on
 * aarch64 the store of the count is a store-release, it orders what came
 * before it and nothing that follows, and on a current server core a field
 * stored right after it is often visible first. A reader then finds the old
 * even count on both sides of a half-written set, and that is the writer's
 * fault, not a torn read. On x86-64 a release store is the plain store. */
#define PUT(field, value) __atomic_store_n(&wp->field, (value), __ATOMIC_RELEASE)

static void write_set(int b)
{
    __atomic_store_n(&wp->seq, wp->seq + 1, __ATOMIC_SEQ_CST);        /* odd */
    PUT(v_base_ns, b ? B_BASE : A_BASE);
    PUT(real_anchor_ns, b ? 77 : 33);
    PUT(rt_offset_ns, b ? B_OFF : A_OFF);
    PUT(k_num, 0);
    PUT(k_den, b ? 3 : 1);
    PUT(epoch, wp->epoch + 1);
    __atomic_store_n(&wp->seq, wp->seq + 1, __ATOMIC_SEQ_CST);        /* even */
}

/* The writer pauses between two sections for about four reads' time, and
 * never for fewer than 200 turns of its loop: most reads then fit between two
 * sections and about one in four meets one. A read holds the page across a
 * system call (the real clock is sampled inside the retry loop), and where
 * that takes longer than the pause hardly any read gets through: with a
 * fixed 200 turns one run on an aarch64 server took over a minute. */
static void set_pause(void)
{
    enum { CAL_READS = 20000, CAL_TURNS = 2000000 };
    int64_t t0 = t_real_ns();
    for (int i = 0; i < CAL_READS; i++) (void)t_virt_ns(CLOCK_REALTIME);
    int64_t read_ns = (t_real_ns() - t0) / CAL_READS;
    t0 = t_real_ns();
    for (volatile int i = 0; i < CAL_TURNS; i++) { }
    int64_t turn_ps = (t_real_ns() - t0) * 1000 / CAL_TURNS;
    int64_t turns = turn_ps > 0 ? 4 * read_ns * 1000 / turn_ps : 0;
    g_pause = turns < 200 ? 200 : turns > 200000 ? 200000 : (int)turns;
}

static void *writer(void *arg)
{
    long n = 0;
    (void)arg;
    for (int b = 0; !__atomic_load_n(&g_stop, __ATOMIC_RELAXED); b ^= 1, n++) {
        write_set(b);
        for (volatile int i = 0; i < g_pause; i++) { }  /* leave the readers a window */
    }
    g_sections = n;
    return NULL;
}

static void *reader(void *arg)
{
    (void)arg;
    long a = 0, b = 0;
    for (long i = 0; i < READS; i++) {
        int64_t r = t_virt_ns(CLOCK_REALTIME);
        if (r == A_BASE + A_OFF) a++;
        else if (r == B_BASE + B_OFF) b++;
        else __atomic_fetch_add(&g_torn, 1, __ATOMIC_RELAXED);
    }
    __atomic_fetch_add(&g_seen_a, a, __ATOMIC_RELAXED);
    __atomic_fetch_add(&g_seen_b, b, __ATOMIC_RELAXED);
    return NULL;
}

int main(void)
{
    T_BEGIN("seqlock stress");
    int fd = open(VT_PAGE_PATH, O_RDWR | O_CLOEXEC);
    if (fd < 0) { perror("open page for writing"); return 2; }
    wp = mmap(NULL, VT_PAGE_SIZE, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    if (wp == MAP_FAILED) { perror("mmap"); return 2; }
    struct vt_page saved;
    for (int i = 0; ; i++) {                    /* freeze the clock outside a write section */
        if (t_clock_freeze() != 0) { fprintf(stderr, "cannot stop the clock process\n"); return 2; }
        saved = *wp;
        if (!(saved.seq & 1) || i >= 20) break;
        t_clock_thaw();
        t_real_sleep_ms(5);
    }

    write_set(0);
    set_pause();
    pthread_t w, r[READERS];
    pthread_create(&w, NULL, writer, NULL);
    for (int i = 0; i < READERS; i++) pthread_create(&r[i], NULL, reader, NULL);
    for (int i = 0; i < READERS; i++) pthread_join(r[i], NULL);
    __atomic_store_n(&g_stop, 1, __ATOMIC_RELAXED);
    pthread_join(w, NULL);
    CHECK(g_torn == 0, "%d torn reads", g_torn);
    CHECK(g_seen_a > 0 && g_seen_b > 0, "readers saw only one set (A %ld, B %ld)", g_seen_a, g_seen_b);
    printf("     %ld reads of set A, %ld of set B, %d torn, across %ld write sections %d turns apart\n", g_seen_a,
           g_seen_b, g_torn, g_sections, g_pause);

    /* a writer stuck in its section: the reader waits 100 ms, then uses the last good snapshot */
    write_set(1);
    CHECK(t_virt_ns(CLOCK_REALTIME) == B_BASE + B_OFF, "set B is not current");
    uint64_t stuck0 = t_stats()->seq_stuck;
    __atomic_store_n(&wp->seq, wp->seq + 1, __ATOMIC_SEQ_CST);        /* odd, and stays odd */
    wp->v_base_ns = 123;
    int64_t t0 = t_real_ns();
    int64_t v = t_virt_ns(CLOCK_REALTIME);
    int64_t el = t_real_ns() - t0;
    CHECK(v == B_BASE + B_OFF, "stuck writer: read %lld, wanted the last good value", (long long)v);
    CHECK(el >= 100 * T_MS && el < 1000 * T_MS * t_slack(), "stuck writer: the read took %lld ms", (long long)(el / T_MS));
    CHECK(t_stats()->seq_stuck == stuck0 + 1, "seq_stuck %llu -> %llu", (unsigned long long)stuck0,
          (unsigned long long)t_stats()->seq_stuck);

    /* put the clock's page back exactly as it was, then let the clock continue */
    wp->v_base_ns = saved.v_base_ns;
    wp->real_anchor_ns = saved.real_anchor_ns;
    wp->rt_offset_ns = saved.rt_offset_ns;
    wp->k_num = saved.k_num;
    wp->k_den = saved.k_den;
    wp->epoch = saved.epoch;
    __atomic_store_n(&wp->seq, saved.seq, __ATOMIC_SEQ_CST);
    t_clock_thaw();
    int64_t now = t_virt_ns(CLOCK_REALTIME);
    CHECK(now >= 1775034000LL * T_S && now < (1775034000LL + 86400) * T_S, "page not restored: REALTIME %lld s",
          (long long)(now / T_S));
    return T_END();
}
