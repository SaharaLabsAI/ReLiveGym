/* Group vectors: the process times of /proc as the shim computes them
 * (vt_proc_uptime_ns, vt_proc_start_ticks and vt_proc_btime of
 * vtime_internal.h), swept over boot instants, uptimes and starts that sit
 * on, just before and just after every edge there is: a tick, a hundredth, a
 * second, the boot instant, "now". No clock, no shim, no input.
 *
 * For every combination, in whole numbers and by multiplication only (the
 * functions divide):
 *   - the start in ticks is not after the uptime, and btime + start is not
 *     after the date: no task starts after "now";
 *   - a start between the boot instant and "now" is the tick it lies in, a
 *     later one is the tick of "now", an earlier one is tick 0;
 *   - btime is the second of the boot instant, and the uptime cut to
 *     hundredths (the text of /proc/uptime) is not below the start in ticks.
 * The results are also folded into one number (FNV-1a over the uptime, the
 * start ticks and btime of every combination, eight bytes each, low byte
 * first) and compared with the value the same sweep gives with unbounded
 * integers and floor division: the answers are the same on every
 * architecture. */
#include "vt_test.h"

#include <inttypes.h>

#define FOLD_WANTED UINT64_C(0x6ce1a36ef4d8b7f9)

static uint64_t fold = UINT64_C(0xcbf29ce484222325);
static long n_cases;

static void fold_in(uint64_t v)
{
    for (int i = 0; i < 8; i++) { fold ^= (v >> (8 * i)) & 0xff; fold *= UINT64_C(0x100000001b3); }
}

static void one(int64_t boot, int64_t now, int64_t start, int64_t tick)
{
    int64_t up = vt_proc_uptime_ns(now, boot);
    uint64_t s = vt_proc_start_ticks(start, now, boot, tick), bt = vt_proc_btime(boot);
    __int128 st = (__int128)s * tick;                           /* the start, ns after the boot instant */
    n_cases++;
    fold_in((uint64_t)up); fold_in(s); fold_in(bt);

    CHECK(up == (now > boot ? now - boot : 0), "uptime(%" PRId64 ", %" PRId64 ") = %" PRId64, now, boot, up);
    CHECK(st <= up, "start %" PRIu64 " ticks of %" PRId64 " ns is after the uptime %" PRId64 " (boot %" PRId64 ", now %"
          PRId64 ", start %" PRId64 ")", s, tick, up, boot, now, start);
    /* the instant the ticks count from boot to: `start` held inside [boot, now] */
    int64_t at = start > now ? now : start;
    __int128 d = at > boot ? (__int128)at - boot : 0;
    CHECK(st <= d && d < st + tick, "start %" PRId64 " (boot %" PRId64 ", now %" PRId64 ", tick %" PRId64 ") is tick %"
          PRIu64, start, boot, now, tick, s);
    if (boot >= 0) {
        CHECK((__int128)bt * T_S <= boot && boot < ((__int128)bt + 1) * T_S, "btime of %" PRId64 " is %" PRIu64, boot, bt);
        if (now >= boot)
            CHECK((__int128)bt * T_S + st <= now, "btime %" PRIu64 " + %" PRIu64 " ticks is after the date %" PRId64, bt,
                  s, now);
    }
    if (tick == 10 * T_MS) {                                    /* HZ 100: the hundredths of the text are ticks */
        int64_t cs = up / (10 * T_MS);
        CHECK((int64_t)s <= cs, "start %" PRIu64 " ticks, the uptime text has %" PRId64 " hundredths", s, cs);
    }
}

int main(void)
{
    T_BEGIN("process times");
    static const int64_t boot_s[] = { 0, 1, 1775033710, 4102444800 };
    static const int64_t frac[] = { 0, 1, 4999999, 5000000, 9999999, 10000000, 123456789, 500000000, 999999999 };
    static const int64_t ticks[] = { 10 * T_MS, T_MS };
    static const int64_t up_ticks[] = { 0, 1, 2, 99, 100, 101, 5999, 6000, 720006, 720007, 819200, 1048576, 8640000,
                                        2147483655 };
    for (size_t b = 0; b < sizeof boot_s / sizeof boot_s[0]; b++)
        for (size_t f = 0; f < sizeof frac / sizeof frac[0]; f++)
            for (size_t t = 0; t < sizeof ticks / sizeof ticks[0]; t++)
                for (size_t k = 0; k < sizeof up_ticks / sizeof up_ticks[0]; k++) {
                    int64_t boot = boot_s[b] * T_S + frac[f], tick = ticks[t];
                    const int64_t in_tick[] = { 0, 1, tick / 2, tick - 1 };
                    for (int g = 0; g < 4; g++) {
                        int64_t up = up_ticks[k] * tick + in_tick[g], now = boot + up;
                        const int64_t starts[] = { boot - 5, boot, boot + 1, now - 2 * tick, now - tick - 1, now - tick,
                                                   now - tick + 1, now - 1, now, now + 1, now + tick, now + 1000 * T_S };
                        for (size_t i = 0; i < sizeof starts / sizeof starts[0]; i++) one(boot, now, starts[i], tick);
                        one(boot, boot - 1 - in_tick[g], boot, tick);                /* a clock behind the boot instant */
                    }
                }
    /* and away from the edges: 200000 combinations from a fixed sequence */
    uint64_t x = 88172645463325252ULL;
    for (int i = 0; i < 200000; i++) {
        uint64_t r[3];
        for (int j = 0; j < 3; j++) { x ^= x << 13; x ^= x >> 7; x ^= x << 17; r[j] = x; }
        int64_t boot = 1775033710 * T_S + (int64_t)(r[0] % (uint64_t)T_S);
        int64_t up = (int64_t)(r[1] % (uint64_t)(400 * 86400 * T_S)), now = boot + up;
        int64_t start = boot - 20 * T_MS + (int64_t)(r[2] % (uint64_t)(up + 40 * T_MS));       /* 20 ms either side */
        one(boot, now, start, 10 * T_MS);
    }
    CHECK(fold == FOLD_WANTED, "the folded results are 0x%016" PRIx64 ", wanted 0x%016" PRIx64, fold,
          (uint64_t)FOLD_WANTED);
    printf("     %ld combinations of boot instant, now and start\n", n_cases);
    return T_END();
}
