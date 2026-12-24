"""BM25 news retrieval over the CC-NEWS tantivy index: the ReLiveGym original's
`release/tasks/breakout_news_pm/news/search.py`, moved here unchanged but for the CLI, so the site's
ranking is the labeler's and `earliest_match` semantics are preserved for the grader's audits.

The environment (newswire_env.py) wraps `search()` with its visibility clamp (date_to = min(date_to,
now)); nothing site-specific lives here.

Semantics:
- query: tantivy query syntax over title/description/text (free terms are
  OR'd across those fields; quoted phrases and AND/OR work).
- date_from/date_to: inclusive ISO dates or datetimes, filtered on the
  article's publish clock (results expose it as `published`; how it is derived stays internal).
- Deterministic ranking: BM25 score desc, tie-break id asc (stable across
  runs on the same index artifact).

The publish clock is one of two, chosen per engine (`clock`):
- `v3` (the default, the paper's): the index's `pub_ts`, derived at index build by the ReLiveGym original's
  build_index.py --ts-v3: the self-reported publish time when the crawl corroborates it within two hours,
  else crawl time minus two hours; a self-report inside the crawler outage is trusted as-is.
- `crawl` (2026-11-13): the crawler's first sight, `warc_date`, for every article, except one whose
  self-reported time falls inside the crawler outage (OUTAGE_START..OUTAGE_END, the only crawl silence of the
  corpus, pinned by an hour-by-hour scan of its crawl times), which keeps v3's time there (its self-report). No
  index rebuild: `warc_date` and `published_at` are indexed raw strings of one fixed format (YYYY-MM-DDTHH:MM:SSZ),
  so a string range is a time range. Outside the outage, v3's pub_ts is never after the crawl and at most
  TOLERANCE_S before it, so a range on the crawl clock is the fast `pub_ts` range widened by TOLERANCE_S at the
  start, minus the two TOLERANCE_S bands of crawl times just outside the range (_crawl_range). It is exact: the same
  articles as deriving each article's crawl clock one by one (checked on the real index, 2026-11-13). It scores 1.0
  per article, as the pub_ts range does, so a date filter shifts every score alike on both clocks.

One addition to the original: each hit also carries `pub_ts` (the active clock's), which the environment's served
log records; the API strips it.
"""

from __future__ import annotations

from datetime import datetime, timezone

import tantivy

_FIELDS = ["title", "description", "text"]

CLOCKS = ("v3", "crawl")
OUTAGE_START, OUTAGE_END = "2026-04-01T04:00:00Z", "2026-04-05T20:00:00Z"    # [start, end): build_index.py's constants
TOLERANCE_S = 2 * 3600          # v3's corroboration window (build_index.py V2_CORROBORATION_S, FINAL)
_MAX_TS = 253402300799          # 9999-12-31T23:59:59Z: an open end, as a time a string range can hold


def _epoch(s: str, end_of_day: bool) -> int:
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    ts = int(dt.timestamp())
    if end_of_day and len(s) <= 10:
        ts += 86399
    return ts


def _iso(ts: int) -> str:
    """The index's string form of a time (warc_date, published_at, pub_date)."""
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_epoch(s: str) -> int:
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())


class NewsSearch:
    def __init__(self, index_dir: str, clock: str = "v3"):
        if clock not in CLOCKS:
            raise ValueError(f"clock must be one of {', '.join(CLOCKS)}, not {clock!r}")
        self.clock = clock
        self.index = tantivy.Index.open(index_dir)
        self.searcher = self.index.searcher()

    def published_ts(self, d: dict) -> int:
        """The active clock's publish time of a stored doc (`Document.to_dict()`)."""
        if self.clock == "v3":
            return d["pub_ts"][0]
        pa = (d.get("published_at") or [""])[0]
        if OUTAGE_START <= pa < OUTAGE_END:
            return d["pub_ts"][0]           # v3's time: the self-report (or the crawl, when it came first)
        return _iso_epoch(d["warc_date"][0])

    def _range(self, lo: int, hi: int):
        """Articles whose publish time on the active clock is in [lo, hi] (epoch seconds, inclusive)."""
        if self.clock == "v3":
            return self.index.parse_query(f"pub_ts:[{lo} TO {hi}]")
        return self._crawl_range(lo, hi)

    def _crawl_range(self, lo: int, hi: int):
        lo, hi = max(lo, 0), min(hi, _MAX_TS)
        p, B = self.index.parse_query, tantivy.Query.boolean_query
        must, must_not, should = tantivy.Occur.Must, tantivy.Occur.MustNot, tantivy.Occur.Should
        outage = p(f"published_at:[{OUTAGE_START} TO {OUTAGE_END}}}")
        kept = B([(must, outage), (must, p(f"pub_ts:[{lo} TO {hi}]"))])
        crawled = B([(must, p(f"pub_ts:[{max(lo - TOLERANCE_S, 0)} TO {hi}]")), (must_not, outage),
                     (must_not, p(f"warc_date:[{_iso(max(lo - TOLERANCE_S, 0))} TO {_iso(lo)}}}")),
                     (must_not, p(f"warc_date:{{{_iso(hi)} TO {_iso(min(hi + TOLERANCE_S, _MAX_TS))}]"))])
        # a filter scoring 1.0 for every article, as v3's pub_ts range does: the two branches would otherwise score
        # differently and reorder the BM25 ranking (and change the score the site shows) whenever a date is given
        return tantivy.Query.const_score_query(B([(should, kept), (should, crawled)]), 1.0)

    def search(self, query: str, date_from: str | None = None,
               date_to: str | None = None, top_k: int = 20,
               offset: int = 0) -> list[dict]:
        q = self.index.parse_query(query, _FIELDS)
        if date_from or date_to:
            lo = _epoch(date_from, False) if date_from else 0
            hi = _epoch(date_to, True) if date_to else 2**62
            q = tantivy.Query.boolean_query(
                [(tantivy.Occur.Must, q), (tantivy.Occur.Must, self._range(lo, hi))])
        # over-fetch so the deterministic (score, id) re-sort is stable at
        # the offset boundary
        hits = self.searcher.search(q, limit=offset + top_k + 20).hits
        docs = []
        for score, addr in hits:
            d = self.searcher.doc(addr).to_dict()
            docs.append((score, d["id"][0], d))
        docs.sort(key=lambda x: (-x[0], x[1]))
        out = []
        for score, _id, d in docs[offset:offset + top_k]:
            ts = self.published_ts(d)
            out.append({
                "news_id": _id,
                "title": d["title"][0],
                "domain": d["domain"][0],
                "published": d["pub_date"][0] if self.clock == "v3" else _iso(ts),
                "snippet": (d["description"][0] or d["text"][0][:300])[:300],
                "score": round(score, 4),
                "pub_ts": ts,
            })
        return out

    def _any_match(self, q, lo_ts: int, hi_ts: int) -> bool:
        """Does any article published in (lo_ts, hi_ts] on the active clock match q?"""
        bq = tantivy.Query.boolean_query(
            [(tantivy.Occur.Must, q), (tantivy.Occur.Must, self._range(lo_ts + 1, hi_ts))])
        return bool(self.searcher.search(bq, limit=1).hits)

    def earliest_match(self, query: str, lo_ts: float,
                       hi_ts: float) -> int | None:
        """Earliest publish time (active clock) in (lo_ts, hi_ts] of an article matching
        `query` (same syntax as search()) — or None. Bisection over existence
        probes (~log2(span) index queries), exactly equivalent to scanning
        forward in time."""
        q = self.index.parse_query(query, _FIELDS)
        lo_i, hi_i = int(lo_ts), int(hi_ts)
        if hi_i <= lo_i or not self._any_match(q, lo_i, hi_i):
            return None
        lo_b, hi_b = lo_i + 1, hi_i
        while lo_b < hi_b:
            mid = (lo_b + hi_b) // 2
            if self._any_match(q, lo_i, mid):
                hi_b = mid
            else:
                lo_b = mid + 1
        return lo_b

    def get_article(self, news_id: str) -> dict | None:
        """Full stored doc — includes internal provenance fields (warc_date,
        published_at, date_publish); agent-facing callers must expose only
        `pub_date`/`pub_ts`, which are the active clock's."""
        q = self.index.parse_query(f'id:"{news_id}"')
        hits = self.searcher.search(q, limit=1).hits
        if not hits:
            return None
        d = self.searcher.doc(hits[0][1]).to_dict()
        ts = self.published_ts(d)
        return {k: v[0] for k, v in d.items() if k != "pub_ts"} | \
               {"pub_ts": ts, "pub_date": d["pub_date"][0] if self.clock == "v3" else _iso(ts)}
