/* Group vectors: the arithmetic the shim compiles from
 * vtime_internal.h against src/rgym/clock/testdata/wire_vectors.json: V, the real
 * deadline (with the two saturating vectors), the segment mapping with and
 * without a page record (`segments`, and the cases of `mapping`), the page
 * (80 bytes of fields) and message layouts, and the explicit encoding when
 * built with VT_P2B=1. Input: the lines of flatten.py on stdin. */
#include "vt_test.h"

#include <inttypes.h>

static int unhex(const char *hex, uint8_t *out, size_t n)
{
    if (strlen(hex) != 2 * n) return -1;
    for (size_t i = 0; i < n; i++) {
        unsigned b;
        if (sscanf(hex + 2 * i, "%2x", &b) != 1) return -1;
        out[i] = (uint8_t)b;
    }
    return 0;
}

int main(void)
{
    T_BEGIN("vectors");
    const char *p2b_env = getenv("VT_P2B");
    int p2b = p2b_env && atoi(p2b_env) == 1;
    struct vt_seg recs[64], pr = { 0, 0, 0, 1, 0 };
    uint32_t nrec = 0;
    int have_pr = 0, n_case = 0, n_pr = 0, n_page_rec = 0;
    int n_time = 0, n_dl = 0, n_r2v = 0, n_exp = 0, n_page = 0, n_msg = 0;
    char line[2048], hex[512];

    while (fgets(line, sizeof line, stdin)) {
        int64_t a, b, T, now, want;
        uint32_t kn, kd;
        if (sscanf(line, "time %" SCNd64 " %" SCNd64 " %" SCNu32 " %" SCNu32 " %" SCNd64 " %" SCNd64,
                   &a, &b, &kn, &kd, &now, &want) == 6) {
            int64_t got = vt_vmono(a, b, kn, kd, now);
            CHECK(got == want, "time: got %" PRId64 " want %" PRId64, got, want);
            n_time++;
        } else if (sscanf(line, "deadline %" SCNd64 " %" SCNd64 " %" SCNu32 " %" SCNu32 " %" SCNd64 " %" SCNd64 " %" SCNd64,
                          &a, &b, &kn, &kd, &T, &now, &want) == 7) {
            int64_t got = vt_real_deadline(a, b, kn, kd, T, now);
            CHECK(got == want, "deadline: got %" PRId64 " want %" PRId64, got, want);
            n_dl++;
        } else if (strncmp(line, "case ", 5) == 0) {            /* a `mapping` case: a new table */
            nrec = 0; have_pr = 0; n_case++;
        } else if (sscanf(line, "pagerec %" SCNd64 " %" SCNd64 " %" SCNu32 " %" SCNu32, &a, &b, &kn, &kd) == 4) {
            pr = (struct vt_seg){ a, b, kn, kd, 0 }; have_pr = 1; n_pr++;
        } else if (sscanf(line, "seg %" SCNd64 " %" SCNd64 " %" SCNu32 " %" SCNu32, &a, &b, &kn, &kd) == 4) {
            if (nrec < 64) recs[nrec++] = (struct vt_seg){ a, b, kn, kd, 0 };
        } else if (sscanf(line, "r2v %" SCNd64 " %" SCNd64, &a, &want) == 2) {
            int64_t got = vt_seg_r2v(recs, nrec, have_pr ? &pr : NULL, a, p2b);
            CHECK(got == want, "r2v(%" PRId64 "): got %" PRId64 " want %" PRId64, a, got, want);
            if (!have_pr) {                                     /* "no page record" has two spellings */
                struct vt_seg none = { 0, 0, 1, 1, 0 };
                got = vt_seg_r2v(recs, nrec, &none, a, p2b);
                CHECK(got == want, "r2v(%" PRId64 ") with an empty page record: got %" PRId64 " want %" PRId64, a, got, want);
            }
            n_r2v++;
        } else if (sscanf(line, "explicit %" SCNd64 " %" SCNd64, &a, &want) == 2) {
            if (p2b) {
                int64_t t = vt_seg_explicit(recs, a);
                CHECK(t == want, "explicit encode(%" PRId64 "): got %" PRId64 " want %" PRId64, a, t, want);
                int64_t back = vt_seg_r2v(recs, nrec, have_pr ? &pr : NULL, want, 1);
                CHECK(back == a, "explicit decode(%" PRId64 "): got %" PRId64 " want %" PRId64, want, back, a);
            }
            n_exp++;
        } else if (strncmp(line, "page ", 5) == 0) {
            struct vt_page pg;
            uint8_t raw[VT_PAGE_SIZE];
            memset(&pg, 0, sizeof pg);
            int n = sscanf(line, "page %511s %" SCNu32 " %" SCNu32 " %" SCNu32 " %" SCNu32 " %" SCNd64 " %" SCNd64 " %" SCNd64
                           " %" SCNu32 " %" SCNu32 " %" SCNu32 " %" SCNu32 " %" SCNd64 " %" SCNd64 " %" SCNd64,
                           hex, &pg.magic, &pg.version, &pg.seq, &pg.mode, &pg.v_base_ns, &pg.real_anchor_ns,
                           &pg.rt_offset_ns, &pg.k_num, &pg.k_den, &pg.epoch, &pg.nsegments, &pg.short_wait_ns,
                           &pg.anchor_realtime_coarse_ns, &pg.anchor_virt_realtime_ns);
            CHECK(n == 15 && unhex(hex, raw, sizeof raw) == 0, "page line does not parse");
            CHECK(memcmp(&pg, raw, sizeof raw) == 0, "page layout differs from the vector");
            CHECK(pg.magic == VT_MAGIC && pg.version == VT_VERSION && pg.mode == VT_MODE_VIRTUAL, "page constants");
            n_page++;
            if (pg.anchor_realtime_coarse_ns != 0) n_page_rec++;
        } else if (strncmp(line, "message ", 8) == 0) {
            struct vt_msg m;
            uint8_t raw[VT_MSG_SIZE];
            memset(&m, 0, sizeof m);
            int n = sscanf(line, "message %511s %" SCNu32 " %" SCNu32 " %" SCNu64 " %" SCNd64 " %" SCNu32 " %" SCNu32,
                           hex, &m.op, &m.kind, &m.id, &m.deadline_vmono_ns, &m.pid, &m.tid);
            CHECK(n == 7 && unhex(hex, raw, sizeof raw) == 0, "message line does not parse");
            CHECK(memcmp(&m, raw, sizeof raw) == 0, "message layout differs from the vector");
            n_msg++;
        } else {
            CHECK(0, "unknown line: %s", line);
        }
    }
    CHECK(n_time >= 8 && n_dl >= 5 && nrec >= 1 && n_r2v >= 8 && n_exp >= 3 && n_page >= 1 && n_msg >= 3,
          "vector file is short: time %d deadline %d records %u r2v %d explicit %d page %d message %d",
          n_time, n_dl, nrec, n_r2v, n_exp, n_page, n_msg);
    /* the six mapping cases (four of them with a page record), 40 mapped
     * stamps in all, and pages that carry a page record */
    CHECK(n_case >= 6 && n_pr >= 4 && n_r2v >= 40 && n_exp >= 9 && n_page >= 4 && n_page_rec >= 2,
          "the mapping vectors are missing: %d mapping cases, %d page records, %d r2v, %d explicit, %d pages (%d with a page record)",
          n_case, n_pr, n_r2v, n_exp, n_page, n_page_rec);
    printf("     %d time, %d deadline, %d mapping cases, %d r2v, %d explicit (%s), %d page, %d message\n",
           n_time, n_dl, n_case, n_r2v, n_exp, p2b ? "checked" : "skipped: VT_P2B=0", n_page, n_msg);
    return T_END();
}
