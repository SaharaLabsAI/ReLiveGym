"""The forecast portfolio task's grader: the paper's `Scorer` ported (its `_bss`, `_segments`,
`integrate_ta`, `market_trace`, `load_questions`, `_settle`, `metrics`, `report`), settling the desk's ledger
against the truth artifact up to the checkpoint's t, with the paper's primary metric derived as
the paper's `fp_bss` does and the citation annotation the newswire's served log allows. "The original"
below is the paper's own harness for this task.

    python /grader/grader.py [ARTIFACTS] [OUT] [--truth DIR]
        defaults /artifacts, /logs/verifier, and the mount grade.json records for the truth artifact
        `forecast` (grader/grader.yaml; /artifacts/truth/forecast)

Standard library only; no network. Exit 0 once reward.json is written, 1 with the reason on stderr on a
missing grade.json, roster.json or truth, a roster window the run does not lie inside, a truth row
missing for a roster id, a ledger or served-log line that is not JSON (a torn last line is dropped with a
warning), a ledger row with a probability that is not a finite number (NaN, an infinity: json.loads reads
them; the desk refuses them), or a settled question whose recomputed market anchor differs from the truth's
pinned value; the outputs are strict JSON (no NaN). A missing ledger is an empty ledger; a missing served log
makes every citation `not_served`.

Inputs (`rgym grade` assembles them):
- grade.json: {agent, checkpoint: {id, t_iso}, window: {start_iso, end_iso}, spend: {llm_usd, metered_usd},
  truth: {forecast: {mount, ...}}};
- state/forecasts/<agent>/roster.json: the roster {roster, window, questions: [ids]} and forecasts.jsonl, the
  desk's ledger {id, question_id, forecast, news_id?, at};
- state/newswire/<agent>/served.jsonl: every article shown to the agent {news_id, pub_ts, ...};
- the truth artifact relivegym-forecast-truth-v3: questions.jsonl
  (one row per roster question: question_id, question, open_date, scheduled_end, outcomes and the scorer
  block: scored, t_res, closed_time, resolution_answer, answer_status, easy, ta_bss_market, family,
  sched_end_bucket, volume_usd, event_id, event_title, tags), prices/<question_id>.json (the run-scored
  questions' hourly Yes-price series, trimmed to the window plus the forward-filled lead point), roster.json.

Rules, the original's arithmetic unchanged:
1. Questions: activation = max(open_date, window.start) with the window grade.json's (the run's: its
   start must be the roster's, its end at most the roster's); run_scored = scored and t_res and activation
   < t_res <= window.end; a question resolved before the start or opening at or after the roster's window end
   is refused; one opening at or after the run's end (a shorter run on the roster: the variant quickstart's two days) never
   reaches the index in the run: it is kept and never run-scored.
2. Traces from the ledger in id order: (at, forecast, news_id) per question, the desk's accepted rows. A row
   citing an article the served log never lists, or lists with pub_ts > at, is annotated `not_served` /
   `served_after_filing` and scored like any other (citations are never scored).
3. Settlement: every run-scored question with t_res <= t: (ta, abstention_share) =
   integrate_ta(trace, outcomes, answer, activation, t_res), exact and piecewise constant, the uniform
   distribution standing in before the first row; ta_market from market_trace(points) over the same
   interval; easy = the levels in force during the life never left [0.95, 1] or [0, 0.05]. ta_market and
   easy must equal the truth's pinned values.
4. metrics() as the original (ta_bss, ta_bss_nontrivial, ta_bss_market, skill_vs_market, abstention_share,
   questions_settled, questions_easy, mean_updates) plus invalid_citations, questions_forecast, bss_market.
5. The paper's primary: over the settled questions, pi_o the share resolving o, BS_ref = sum_q sum_o (pi_o -
   1[o = y_q])^2 / n, BS = sum_q (1 - ta_q) / n, bss = 1 - BS / BS_ref; score = bss; score_defined is false
   (score 0) with no settled question or BS_ref = 0.

Outputs in OUT: reward.json (the dict `grade` returns), outcomes.jsonl (one row per settled
question: the original OutcomeEvent detail plus t_settled, abstention_share, easy, n_cited,
invalid_citations and the trace) and report.json (the original report() plus `citations`).
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

TRUTH_NAME = "forecast"                                 # grader/grader.yaml's entry
TRUTH_DEFAULT = Path("/artifacts/truth") / TRUTH_NAME   # its default mount (rgym.driver.grade TRUTH_MOUNT)
EASY_BAND = 0.95                                        # the original ForecastPortfolioConfig.easy_band
PRIMARY = "bss"


class MissingInput(Exception):
    """A required input is absent, unreadable or inconsistent; the grader exits 1 with this message."""


# ----------------------------------------------------------------------------------------------- helpers

def parse_iso(s: str) -> datetime:
    t = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return t if t.tzinfo is not None else t.replace(tzinfo=timezone.utc)


def _ts(s: str) -> float:
    return parse_iso(s).timestamp()


def _iso_ts(t: float) -> str:
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch(v: float | int | str) -> float:
    """A time as the state files hold it: epoch seconds, or ISO 8601."""
    return _ts(v) if isinstance(v, str) else float(v)


def load_json(path: Path) -> dict:
    if not path.is_file():
        raise MissingInput(f"missing input: {path}")
    try:
        return json.loads(path.read_text())
    except ValueError as e:
        raise MissingInput(f"unreadable input {path}: {e}") from e


def read_jsonl(path: Path, required: bool = False) -> list[dict]:
    """The rows of a JSONL file; a missing optional file is empty. A last line without its newline is an
    append a crash cut short (the environments cut such a line off at their next start-up): dropped with a
    warning on stderr. Any other line that is not JSON makes the file unreadable: exit 1 with its number."""
    if not path.is_file():
        if required:
            raise MissingInput(f"missing input: {path}")
        return []
    text = path.read_text()
    if text and not text.endswith("\n"):
        text, _, torn = text.rpartition("\n")
        print(f"grader: {path}: dropping an incomplete last line ({len(torn)} bytes)", file=sys.stderr)
    rows = []
    for n, line in enumerate(text.splitlines(), 1):
        if line.strip():
            try:
                rows.append(json.loads(line))
            except ValueError as e:
                raise MissingInput(f"unreadable input {path} line {n}: {e}") from e
    return rows


# ------------------------------------------------------------------------------- the original arithmetic

Trace = list[tuple[float, dict[str, float] | None, str | None]]


def _bss(dist: dict[str, float] | None, outcomes: list[str], y: str) -> float:
    """Brier skill of the distribution in force. No standing forecast scores as the uniform one (+0.5 on a
    binary question); a submitted distribution is scored literally, an omitted outcome as a stated zero."""
    if not dist:
        dist = {o: 1.0 / len(outcomes) for o in outcomes}
    return 1.0 - sum((dist.get(o, 0.0) - (1.0 if o == y else 0.0)) ** 2 for o in outcomes)


def _segments(trace: Trace, lo: float, hi: float):
    """(t_from, t_to, dist-in-force) covering [lo, hi] exactly."""
    cur: dict[str, float] | None = None
    cuts = [lo]
    dists = []
    for tt, d, _ in trace:
        if tt <= lo:
            cur = d
        elif tt < hi:
            dists.append(cur)
            cuts.append(tt)
            cur = d
    dists.append(cur)
    cuts.append(hi)
    return [(a, b, d) for a, b, d in zip(cuts, cuts[1:], dists) if b > a]


def integrate_ta(trace: Trace, outcomes: list[str], y: str, lo: float, hi: float) -> tuple[float, float]:
    """(TA, abstention share) over [lo, hi]: exact, piecewise constant."""
    total = 0.0
    absent = 0.0
    for a, b, d in _segments(trace, lo, hi):
        total += _bss(d, outcomes, y) * (b - a)
        if not d:
            absent += b - a
    return total / (hi - lo), absent / (hi - lo)


def market_trace(points: list[list[float]]) -> Trace:
    """Price change-points as a forecast trace: the Yes-price p read as the full-mass distribution {Yes: p,
    No: 1 - p}. A quoteless lead-in (before the first point) stays abstention, as the agent's no-forecast rule."""
    return [(float(t), {"Yes": float(p), "No": round(1.0 - float(p), 10)}, None) for t, p in points]


def easy_flag(points: list[list[float]], lo: float, hi: float, band: float = EASY_BAND) -> bool:
    """The original's `easy`: the levels in force during (lo, hi], the forward-filled lead included, never
    left [band, 1] or [0, 1 - band]. False without a level."""
    levels = [p for t, p in points if lo < t <= hi]
    lead = [p for t, p in points if t <= lo]
    if lead:
        levels.insert(0, lead[-1])
    return bool(levels) and (min(levels) >= band or max(levels) <= 1.0 - band)


def fp_bss(rows: list[tuple[str, float]]) -> tuple[float | None, float | None]:
    """primary_metric.py `fp_bss` over (outcome, ta) rows: (bss, BS_ref); (None, BS_ref) when BS_ref = 0,
    (None, None) without a row."""
    n = len(rows)
    if not n:
        return None, None
    outcomes = sorted({y for y, _ in rows})
    pi = {o: sum(1 for y, _ in rows if y == o) / n for o in outcomes}
    bs_ref = sum((pi[o] - (1.0 if o == y else 0.0)) ** 2 for y, _ in rows for o in outcomes) / n
    if bs_ref == 0:
        return None, bs_ref
    bs = sum(1.0 - ta for _, ta in rows) / n
    return 1.0 - bs / bs_ref, bs_ref


# ------------------------------------------------------------------------------------------ the questions

@dataclass
class Question:
    qid: str
    question: str
    outcomes: list[str]
    open_ts: float
    sched_end_ts: float
    activation: float
    run_scored: bool
    t_res: float | None
    closed_ts: float | None
    answer: str | None
    easy_pinned: bool | None
    ta_market_pinned: float | None
    provenance: dict = field(default_factory=dict)
    trace: Trace = field(default_factory=list)
    rows: list[dict] = field(default_factory=list)      # the ledger rows with their citation annotation
    settled: bool = False
    ta: float | None = None
    ta_market: float | None = None
    easy: bool | None = None
    abstain_share: float | None = None

    def resolved_public(self, now: float) -> bool:
        return self.closed_ts is not None and self.closed_ts <= now

    @property
    def n_cited(self) -> int:
        return sum(1 for r in self.rows if r.get("news_id"))

    @property
    def invalid_citations(self) -> int:
        return sum(1 for r in self.rows if r.get("citation") not in (None, "valid"))


def load_truth(truth_dir: Path, roster: dict, start: float, end: float) -> dict[str, Question]:
    """The original load_questions on the truth's rows: every roster id, activation and run_scored against
    the run's window [start, end]; the original's two refusals, the second against the roster's window end
    (a question opening at or after the run's end, in a shorter run, is kept and never run-scored)."""
    try:
        roster_end = _ts(roster["window"]["end"])
    except (KeyError, TypeError, ValueError) as e:
        raise MissingInput(f"roster.json lacks window.end: {e}") from e
    if not truth_dir.is_dir():
        raise MissingInput(f"missing truth directory: {truth_dir}")
    rows = {r["question_id"]: r for r in read_jsonl(truth_dir / "questions.jsonl", required=True)}
    ids = [str(q) for q in roster["questions"]]
    unknown = [q for q in ids if q not in rows]
    if unknown:
        raise MissingInput(f"truth has no question {', '.join(unknown)} of roster {roster.get('roster')!r}")
    out: dict[str, Question] = {}
    for qid in ids:
        r = rows[qid]
        open_ts, sched_end_ts = _ts(r["open_date"]), _ts(r["scheduled_end"])
        closed_ts = _ts(r["closed_time"]) if r.get("closed_time") else None
        if closed_ts is not None and closed_ts < start:
            raise MissingInput(f"question {qid} resolved before the window start: not a roster question")
        if open_ts >= roster_end:
            raise MissingInput(f"question {qid} opens at or after the roster's window end: not a roster question")
        activation = max(open_ts, start)
        t_res = r.get("t_res")
        run_scored = bool(r.get("scored") and t_res is not None and activation < float(t_res) <= end)
        out[qid] = Question(
            qid=qid, question=r["question"], outcomes=list(r["outcomes"]), open_ts=open_ts,
            sched_end_ts=sched_end_ts, activation=activation, run_scored=run_scored,
            t_res=float(t_res) if run_scored else None, closed_ts=closed_ts, answer=r.get("resolution_answer"),
            easy_pinned=r.get("easy"), ta_market_pinned=r.get("ta_bss_market"),
            provenance={"family": r.get("family"), "volume_usd": r.get("volume_usd"),
                        "event_id": r.get("event_id"), "tags": r.get("tags")})
    return out


def load_served(path: Path) -> dict[str, float]:
    """news_id -> pub_ts of every article the newswire showed the agent; a missing log is empty."""
    return {r["news_id"]: _epoch(r["pub_ts"]) for r in read_jsonl(path)}


def _forecast(r: dict, path: Path) -> dict[str, float]:
    """A ledger row's distribution as floats. A value that is not a finite number (NaN, an infinity, a string;
    the desk refuses them all) makes the ledger unreadable: scored, it would turn the grade into NaN."""
    try:
        dist = {str(o): float(p) for o, p in r["forecast"].items()}
    except (KeyError, AttributeError, TypeError, ValueError, OverflowError) as e:
        raise MissingInput(f"unreadable input {path}: row id {r.get('id')}: forecast is not a "
                           f"{{outcome: probability}} object ({e})") from e
    if not all(math.isfinite(p) for p in dist.values()):
        raise MissingInput(f"unreadable input {path}: row id {r.get('id')}: a probability that is not finite: "
                           f"{r['forecast']}")
    return dist


def load_ledger(path: Path, served: dict[str, float], questions: dict[str, Question]) -> list[dict]:
    """The desk's ledger in id order into the questions' traces, each row annotated with its `citation`
    (valid | not_served | served_after_filing, or absent without a news_id). A row for an id off the roster
    (the desk refuses such a filing) is returned annotated `unknown_question` and traced nowhere. A row whose
    forecast holds a value that is not a finite number is refused (_forecast)."""
    stray = []
    for r in sorted(read_jsonl(path), key=lambda r: r["id"]):
        dist = _forecast(r, path)
        at = _ts(r["at"])
        news_id = r.get("news_id")
        if news_id is not None:
            pub = served.get(news_id)
            r["citation"] = "not_served" if pub is None else "served_after_filing" if pub > at else "valid"
        q = questions.get(str(r["question_id"]))
        if q is None:
            r["status"] = "unknown_question"
            stray.append(r)
            continue
        q.rows.append(r)
        q.trace.append((at, dist, news_id))
    return stray


# ------------------------------------------------------------------------------------------------ scorer

class Scorer:
    """Settlement of the run-scored questions whose life has ended by t; the original's metrics and
    report, plus the paper's primary and the citation annotation."""

    def __init__(self, questions: dict[str, Question], prices_dir: Path) -> None:
        self.questions = questions
        self.prices_dir = prices_dir

    def _prices(self, qid: str) -> list[list[float]]:
        path = self.prices_dir / f"{qid}.json"
        if not path.is_file():
            raise MissingInput(f"truth has no price series for the run-scored question {qid}: {path}")
        return json.loads(path.read_text())["points"]

    def _settle(self, q: Question) -> None:
        q.ta, q.abstain_share = integrate_ta(q.trace, q.outcomes, q.answer, q.activation, q.t_res)
        pts = self._prices(q.qid)
        q.ta_market, _ = integrate_ta(market_trace(pts), q.outcomes, q.answer, q.activation, q.t_res)
        q.easy = easy_flag(pts, q.activation, q.t_res)
        if q.ta_market_pinned is not None and round(q.ta_market, 6) != round(float(q.ta_market_pinned), 6):
            raise MissingInput(f"question {q.qid}: ta_bss_market {q.ta_market:.6f} on the truth's series differs "
                               f"from the pinned {q.ta_market_pinned}")
        if q.easy_pinned is not None and q.easy != bool(q.easy_pinned):
            raise MissingInput(f"question {q.qid}: easy {q.easy} on the truth's series differs from the pinned "
                               f"{q.easy_pinned}")
        q.settled = True

    def settle(self, t: float) -> None:
        """Every run-scored question with t_res <= t, in (t_res, qid) order."""
        due = [q for q in self.questions.values() if q.run_scored and not q.settled and q.t_res <= t]
        for q in sorted(due, key=lambda q: (q.t_res, q.qid)):
            self._settle(q)

    def _settled(self) -> list[Question]:
        return [q for q in self.questions.values() if q.settled]

    @staticmethod
    def _resolved(q: Question) -> float:
        """The original report's ordering and month key: the public resolution (closed_time; t_res without one)."""
        return q.closed_ts if q.closed_ts is not None else q.t_res

    @staticmethod
    def _mean(vals: list[float]) -> float | None:
        return round(sum(vals) / len(vals), 4) if vals else None

    def metrics(self) -> dict:
        done = self._settled()
        nontrivial = [q for q in done if not q.easy]
        mean = self._mean
        ta = mean([q.ta for q in done])
        ta_market = mean([q.ta_market for q in done])
        # the paper's primary metric reads the report's rows, whose ta values the original rounds to six digits
        bss, bs_ref = fp_bss([(q.answer, round(q.ta, 6)) for q in done])
        bss_market, _ = fp_bss([(q.answer, round(q.ta_market, 6)) for q in done])
        rnd = lambda x: round(x, 4) if x is not None else None    # noqa: E731
        return {
            "primary": {"name": PRIMARY, "value": rnd(bss), "direction": "max"},
            "ta_bss": ta,
            "ta_bss_nontrivial": mean([q.ta for q in nontrivial]),
            "ta_bss_market": ta_market,
            "skill_vs_market": round(ta - ta_market, 4) if ta is not None else None,
            "abstention_share": mean([q.abstain_share for q in done]),
            "questions_settled": len(done),
            "questions_easy": sum(1 for q in done if q.easy),
            "mean_updates": mean([float(len(q.trace)) for q in done]),
            "invalid_citations": sum(q.invalid_citations for q in done),
            "questions_forecast": sum(1 for q in done if q.trace),
            "bss_market": rnd(bss_market),
            "bs_ref": rnd(bs_ref),
        }

    def outcomes(self) -> list[dict]:
        """One row per settled question, by (t_settled, question_id): the original OutcomeEvent detail plus the
        reporting fields and the trace in the oracle's shape, each submission with its citation annotation."""
        out = []
        for q in self._settled():
            out.append({"kind": "question", "question_id": q.qid, "t_settled": _iso_ts(q.t_res),
                        "outcome": q.answer, "ta_bss": round(q.ta, 6), "ta_bss_market": round(q.ta_market, 6),
                        "n_updates": len(q.trace), "abstention_share": round(q.abstain_share, 6), "easy": q.easy,
                        "n_cited": q.n_cited, "invalid_citations": q.invalid_citations,
                        "your_forecasts": [{k: r[k] for k in ("at", "forecast", "news_id", "citation") if k in r}
                                           for r in q.rows]})
        out.sort(key=lambda d: (d["t_settled"], d["question_id"]))
        return out

    def report(self, stray: list[dict]) -> dict:
        done = sorted(self._settled(), key=lambda q: (self._resolved(q), q.qid))

        def row(q: Question) -> dict:
            return {"question_id": q.qid, "question": q.question, "outcome": q.answer,
                    "resolved_at": _iso_ts(q.closed_ts) if q.closed_ts is not None else None,
                    "t_res": _iso_ts(q.t_res), "life_hours": round((q.t_res - q.activation) / 3600, 2),
                    "ta_bss": round(q.ta, 6), "ta_bss_market": round(q.ta_market, 6),
                    "abstention_share": round(q.abstain_share, 6), "n_updates": len(q.trace),
                    "n_cited": q.n_cited, "invalid_citations": q.invalid_citations, "easy": q.easy,
                    "family": q.provenance["family"]}

        def slice_by(key) -> dict:
            groups: dict[str, list[Question]] = {}
            for q in done:
                groups.setdefault(key(q), []).append(q)
            return {k: {"n": len(v), "ta_bss": round(sum(q.ta for q in v) / len(v), 4),
                        "ta_bss_market": round(sum(q.ta_market for q in v) / len(v), 4)}
                    for k, v in sorted(groups.items())}

        def life_band(q: Question) -> str:
            days = (q.t_res - q.activation) / 86400
            return "<7d" if days < 7 else "7-30d" if days < 30 else "30-90d" if days < 90 else ">=90d"

        citations: dict[str, dict] = {}
        for q in self.questions.values():
            for r in q.rows:
                if r.get("news_id"):
                    c = citations.setdefault(r["news_id"], {"news_id": r["news_id"], "forecasts": [], "citation": r["citation"]})
                    c["forecasts"].append({"id": r["id"], "question_id": q.qid, "at": r["at"]})
        open_qs = [q for q in self.questions.values() if not q.settled]
        return {
            "questions": [row(q) for q in done],
            "by_family": slice_by(lambda q: str(q.provenance["family"])),
            "by_resolution_month": slice_by(lambda q: _iso_ts(self._resolved(q))[:7]),
            "by_life_band": slice_by(life_band),
            "by_easy": slice_by(lambda q: "easy" if q.easy else "nontrivial"),
            "unsettled": [{"question_id": q.qid, "n_updates": len(q.trace),
                           "last_forecast": q.trace[-1][1] if q.trace else None}
                          for q in sorted(open_qs, key=lambda q: q.qid)],
            "citations": [citations[k] for k in sorted(citations)],
            "unknown_question": [{k: r[k] for k in ("id", "question_id", "at") if k in r} for r in stray],
        }


# ------------------------------------------------------------------------------------------------- grade

def truth_dir_of(meta: dict, override: Path | None) -> Path:
    """`--truth`, else the mount grade.json records for the artifact, else the default mount."""
    if override is not None:
        return override
    rec = (meta.get("truth") or {}).get(TRUTH_NAME) or {}
    return Path(rec["mount"]) if isinstance(rec.get("mount"), str) else TRUTH_DEFAULT


def grade(artifacts: Path, out: Path, truth: Path | None = None) -> dict:
    """Settle `artifacts` to its checkpoint's t and write reward.json, outcomes.jsonl and report.json under
    `out`; returns reward.json's dict. `truth` overrides the truth directory."""
    artifacts, out = Path(artifacts), Path(out)
    meta = load_json(artifacts / "grade.json")
    try:
        t_iso = meta["checkpoint"]["t_iso"]
        t = _ts(t_iso)
        start, end = _ts(meta["window"]["start_iso"]), _ts(meta["window"]["end_iso"])
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise MissingInput(f"grade.json lacks checkpoint.t_iso / window.start_iso / window.end_iso: {e}") from e
    truth = truth_dir_of(meta, truth)
    agent = meta.get("agent") or "a0"
    desk = artifacts / "state" / "forecasts" / agent
    roster = load_json(desk / "roster.json")
    try:
        r_start, r_end = _ts(roster["window"]["start"]), _ts(roster["window"]["end"])
    except (KeyError, TypeError, ValueError) as e:
        raise MissingInput(f"roster.json lacks window.start / window.end: {e}") from e
    if r_start != start or end > r_end:
        raise MissingInput(f"the run's window {meta['window']} does not run inside the roster's "
                           f"{roster['window']} from its start")
    questions = load_truth(truth, roster, start, end)
    served = load_served(artifacts / "state" / "newswire" / agent / "served.jsonl")
    stray = load_ledger(desk / "forecasts.jsonl", served, questions)

    scorer = Scorer(questions, truth / "prices")
    scorer.settle(t)
    m = scorer.metrics()
    defined = m["primary"]["value"] is not None
    spend = meta.get("spend") or {}
    llm_usd = float(spend.get("llm_usd") or 0)
    metered_usd = float(spend.get("metered_usd") or 0)
    rows = [r for q in questions.values() for r in q.rows]
    reward = {
        "score": m["primary"]["value"] if defined else 0.0,
        "score_defined": defined,
        "provisional": t < end,
        "cost_usd": llm_usd + metered_usd, "llm_usd": llm_usd,
        "metrics": m,
        "counts": {
            "questions_total": len(questions),
            "questions_run_scored": sum(1 for q in questions.values() if q.run_scored),
            "questions_settled": m["questions_settled"],
            "questions_active_at_t": sum(1 for q in questions.values() if q.activation <= t and not q.resolved_public(t)),
            "forecasts_total": len(rows) + len(stray),
            "forecasts_cited": sum(1 for r in rows if r.get("news_id")),
            "invalid_citations": sum(1 for r in rows if r.get("citation") not in (None, "valid")),
            "unknown_question": len(stray),
        },
        "checkpoint": (meta.get("checkpoint") or {}).get("id"), "t_iso": t_iso,
        "window": meta.get("window"), "roster": roster.get("roster"),
    }

    try:                                 # strict JSON: a non-finite number fails the grade, writing nothing
        texts = {"outcomes.jsonl": "".join(json.dumps(row, separators=(",", ":"), allow_nan=False) + "\n"
                                           for row in scorer.outcomes()),
                 "report.json": json.dumps(scorer.report(stray), indent=1, allow_nan=False) + "\n",
                 "reward.json": json.dumps(reward, indent=1, allow_nan=False) + "\n"}
    except ValueError as e:
        raise MissingInput(f"the grade holds a value that is not a finite number ({e})") from e
    out.mkdir(parents=True, exist_ok=True)
    for name, text in texts.items():     # reward.json last: its presence is a complete grade
        (out / name).write_text(text)
    return reward


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="grade one checkpoint of a forecast portfolio run")
    ap.add_argument("artifacts", nargs="?", default="/artifacts")
    ap.add_argument("out", nargs="?", default="/logs/verifier")
    ap.add_argument("--truth", default=None, help=f"the truth directory (default: grade.json's mount, else {TRUTH_DEFAULT})")
    args = ap.parse_args(argv[1:])
    try:
        reward = grade(Path(args.artifacts), Path(args.out), Path(args.truth) if args.truth else None)
    except MissingInput as e:
        print(f"grader: {e}", file=sys.stderr)
        return 1
    print(json.dumps(reward, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
