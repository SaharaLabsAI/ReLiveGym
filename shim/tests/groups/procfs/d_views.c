/* Group procfs, part d: the three texts a reader combines into an age and a
 * date agree, in whole ticks, at many instants of the clock.
 *
 *     d_views [real]       the sweep
 *     d_views land-short   sleep until the next uptime value that reads one
 *                          tick short (below), 3 ms into its tick, and print
 *                          the tick; exit status 3 when none lies within a day
 *
 * /proc/uptime is "now", field 22 of /proc/<pid>/stat the start of a task and
 * btime of /proc/stat the boot instant: uptime - start is the task's age,
 * btime + start its date. The sweep sleeps to an instant and forks; the child
 * reads the files in the order `ps` reads them (the uptime, then its own stat
 * file), the uptime once more, and the clocks around them. Compared as whole
 * numbers of ticks and nanoseconds, without the library's arithmetic:
 *   - the child's start is not after the uptime it read, before or after its
 *     stat file: no task starts after "now";
 *   - it is not before the instant the sleep ended at (two ticks of play: a
 *     floor on the kernel's grid, then a floor on the virtual one);
 *   - the uptime is CLOCK_BOOTTIME cut to hundredths, and does not go back;
 *   - btime + start ticks is not after CLOCK_REALTIME;
 *   - the parent's start does not move: the parent reads the same ticks
 *     after the sweep as before it, and every child reads them to one tick
 *     (each process estimates the real boot instant for itself, to a fraction
 *     of a microsecond, so two readers can differ where a start lies that
 *     close to the edge of a tick); no child starts before its parent.
 *
 * The instants. In `sim` the sleep ends by a jump of the clock, so the fork
 * comes a moment after the clock landed where the sweep put it: on the first
 * nanosecond of a tick, on its last, and in between, 48 times. Every other
 * instant is an uptime value that reads one tick short: procps before 4.0.5
 * takes `(unsigned long long)(uptime * HZ)` in double precision for the ticks
 * since boot, and for about one two-decimal value in six with the seconds in
 * [2^n, 1.28 * 2^n) the product lies just below the whole number (for none
 * elsewhere). A task as old as the tick it is asked in then starts one tick
 * after "now" by that reader's arithmetic, on any Linux, and `ps -o etime`
 * shows a wrapped age. The sweep repeats that arithmetic, counts those
 * instants and checks that the reader's loss is this one tick and nothing
 * else. In `real` the clock does not jump: the instants are the next ticks
 * as they come. */
#include "procfs.h"

#define N_INSTANTS 48

struct view {                       /* what the child read */
    int64_t b0, b1, rt1;            /* CLOCK_BOOTTIME before the reads and after them, CLOCK_REALTIME after them */
    int64_t up1, up2;               /* /proc/uptime in ns, before and after the stat file; -1: malformed */
    long long f22, parent_f22, btime;
    char up1_text[32];              /* the first field of the first uptime, as text */
};

static int64_t tick;
static long hz;
static char big[PF_CAP];

/* The ticks since boot that procps before 4.0.5 makes of an uptime text: the product in double precision, cut.
 * (volatile: computed at run time, one operation at a time, as that library does.) */
static unsigned long long reader_ticks(const char *text)
{
    volatile double up = strtod(text, NULL);
    volatile double product = up * (double)hz;
    return (unsigned long long)product;
}

/* Does the uptime of `u` ticks read one tick short? (HZ 100: the text has hundredths.) */
static int reads_short(uint64_t u)
{
    char text[32];
    snprintf(text, sizeof text, "%" PRIu64 ".%02" PRIu64, u / 100, u % 100);
    return reader_ticks(text) < u;
}

/* The first tick at or after `u` that reads short, 0 when it lies more than `limit` ticks ahead. Such values fill
 * the first 28 % of each power-of-two range of seconds, so after a stretch without one the search goes on at the
 * start of the next range. */
static uint64_t next_short(uint64_t u, uint64_t limit)
{
    uint64_t end = u + limit, from = u, p = 1;
    if (hz != 100) return 0;
    while (p * 2 <= u / 100) p *= 2;
    for (int range = 0; range < 2 && from <= end; range++) {
        for (uint64_t c = from; c <= end && c < from + 4096; c++)
            if (reads_short(c)) return c;
        p *= 2;
        from = p * 100;
    }
    return 0;
}

static int sleep_to(int64_t T)
{
    struct timespec ts = t_ts(T);
    return clock_nanosleep(CLOCK_BOOTTIME, TIMER_ABSTIME, &ts, NULL);
}

static void look(struct view *v, int parent)
{
    char b[4096], path[64];
    memset(v, 0, sizeof *v);
    v->b0 = t_virt_ns(CLOCK_BOOTTIME);
    long n = pf_shim_read("/proc/uptime", b, sizeof b);
    v->up1 = n > 0 ? pf_uptime_ns(b) : -1;
    if (n > 0) sscanf(b, "%31s", v->up1_text);
    n = pf_shim_read("/proc/self/stat", b, sizeof b);
    v->f22 = n > 0 ? pf_stat_field(b, 22) : -1;
    n = pf_shim_read("/proc/uptime", b, sizeof b);
    v->up2 = n > 0 ? pf_uptime_ns(b) : -1;
    snprintf(path, sizeof path, "/proc/%d/stat", parent);
    n = pf_shim_read(path, b, sizeof b);
    v->parent_f22 = n > 0 ? pf_stat_field(b, 22) : -1;
    n = pf_shim_read("/proc/stat", big, sizeof big);
    v->btime = n > 0 ? pf_btime(big) : -1;
    v->b1 = t_virt_ns(CLOCK_BOOTTIME);
    v->rt1 = t_virt_ns(CLOCK_REALTIME);
}

int main(int argc, char **argv)
{
    tick = pf_tick_ns();
    hz = sysconf(_SC_CLK_TCK);
    const uint64_t day = (uint64_t)86400 * (uint64_t)hz;

    if (argc > 1 && strcmp(argv[1], "land-short") == 0) {
        uint64_t u = next_short((uint64_t)(t_virt_ns(CLOCK_BOOTTIME) / tick) + 300, day);
        if (u == 0) return 3;
        if (sleep_to((int64_t)u * tick + 3 * T_MS) != 0) return 1;
        printf("%" PRIu64 "\n", u);
        return 0;
    }

    T_BEGIN("procfs: uptime, start ticks and btime in whole ticks");
    int real_mode = pf_is_real_mode(argc, argv);
    const int64_t in_tick[] = { 0, 1, 999983, 3 * T_MS, 5 * T_MS + 1, tick - 1 };
    const int64_t below = (real_mode ? 1 : 2) * tick + 2 * T_MS;
    int me = getpid(), n_short = 0, n_short_read = 0, n_same = 0, n_ahead = 0;
    char path[64], what[160];

    snprintf(path, sizeof path, "/proc/%d/stat", me);
    long long my_f22 = pf_shim_read(path, big, sizeof big) > 0 ? pf_stat_field(big, 22) : -1;
    CHECK(my_f22 >= 0, "cannot read %s", path);

    for (int i = 0; i < N_INSTANTS; i++) {
        uint64_t now_tick = (uint64_t)(t_virt_ns(CLOCK_BOOTTIME) / tick), u;
        if (real_mode) {
            u = now_tick + 1 + (uint64_t)(i % 2);
        } else {
            u = now_tick + 211 + 37 * (uint64_t)(i % 7);        /* seconds ahead: the sleep ends by a jump */
            uint64_t s = (i & 1) ? next_short(u, day) : 0;
            if (s) { u = s; n_short++; }
        }
        int64_t T = (int64_t)u * tick + in_tick[i % 6];
        int r = sleep_to(T);
        int64_t woke = t_virt_ns(CLOCK_BOOTTIME);
        CHECK(r == 0 && woke >= T, "instant %d: the sleep to %" PRId64 " returned %d at %" PRId64, i, T, r, woke);

        struct view v;
        int pfd[2];
        if (pipe(pfd) != 0) { CHECK(0, "pipe: %s", strerror(errno)); break; }
        pid_t child = fork();
        if (child == 0) {
            look(&v, me);
            _exit(write(pfd[1], &v, sizeof v) == (ssize_t)sizeof v ? 0 : 1);
        }
        close(pfd[1]);
        ssize_t got = read(pfd[0], &v, sizeof v);
        close(pfd[0]);
        int status = -1;
        waitpid(child, &status, 0);
        if (child < 0 || got != (ssize_t)sizeof v || status != 0) {
            CHECK(0, "instant %d: the child did not report", i);
            continue;
        }

        snprintf(what, sizeof what, "instant %d (tick %" PRIu64 " + %" PRId64 " ns, uptime %s, start %lld)", i, u,
                 in_tick[i % 6], v.up1_text, v.f22);
        CHECK(v.up1 >= 0 && v.up2 >= 0 && v.f22 >= 0 && v.btime > 0, "%s: a file does not parse", what);
        if (v.up1 < 0 || v.up2 < 0 || v.f22 < 0 || v.btime <= 0) continue;
        int64_t start = v.f22 * tick;                           /* ns since the boot instant */

        CHECK(start <= v.up1, "%s: the child starts after the uptime it read before its stat file", what);
        CHECK(v.up1 <= v.up2, "%s: the uptime went back, %" PRId64 " then %" PRId64, what, v.up1, v.up2);
        CHECK(start >= T - below, "%s: the child starts %" PRId64 " ns before the instant the sleep ended at", what,
              T - start);
        /* two decimals, cut: within 10 ms below the clock (1 ms of slack where the mapped boot instant is taken) */
        CHECK(v.up1 >= v.b0 - 10 * T_MS - T_MS && v.up2 <= v.b1 + T_MS,
              "%s: uptime %" PRId64 " to %" PRId64 " ns, CLOCK_BOOTTIME %" PRId64 " to %" PRId64, what, v.up1, v.up2, v.b0,
              v.b1);
        CHECK(v.btime * T_S + start <= v.rt1, "%s: btime %lld + start is %" PRId64 " ns after the date", what, v.btime,
              (int64_t)(v.btime * T_S + start - v.rt1));
        CHECK(llabs(v.parent_f22 - my_f22) <= 1, "%s: the parent's start moved, %lld then %lld", what, my_f22,
              v.parent_f22);
        CHECK(v.f22 >= my_f22, "%s: the child starts before its parent (%lld)", what, my_f22);

        if (hz == 100) {                                        /* what procps before 4.0.5 makes of the same texts */
            unsigned long long up_ticks = (unsigned long long)(v.up1 / tick), rd = reader_ticks(v.up1_text);
            CHECK(rd == up_ticks || rd + 1 == up_ticks, "%s: the double product gives %llu ticks", what, rd);
            if (rd < up_ticks) n_short_read++;
            if ((unsigned long long)v.f22 == up_ticks) n_same++;
            if ((unsigned long long)v.f22 > rd) {
                n_ahead++;
                CHECK((unsigned long long)v.f22 == rd + 1 && (unsigned long long)v.f22 == up_ticks,
                      "%s: the start is %lld ticks ahead of the reader's %llu, more than its own cut", what,
                      v.f22 - (long long)rd, rd);
            }
        }
    }
    long long my_f22_after = pf_shim_read(path, big, sizeof big) > 0 ? pf_stat_field(big, 22) : -1;
    CHECK(my_f22_after == my_f22, "the parent's start moved over the sweep, %lld then %lld", my_f22, my_f22_after);
    if (hz == 100) {
        /* the sweep must have met the case it is about: a task read in the tick it started in */
        CHECK(n_same >= 1, "no child read the uptime in the tick it started in (%d instants)", N_INSTANTS);
        printf("     %d instants, %d placed on an uptime that reads one tick short: %d children were as old as the tick"
               " they read, %d read such an uptime, %d did both (ps before 4.0.5 shows those with a wrapped age)\n",
               N_INSTANTS, n_short, n_same, n_short_read, n_ahead);
    }
    return T_END();
}
