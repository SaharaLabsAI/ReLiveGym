"""The resolution detection task's grader: the paper's `Scorer`, `Question`,
`Claim` and `load_questions` (its task.py) ported, settling the claims desk's
ledger against the truth artifact up to the checkpoint's t, plus the citation annotation the newswire's
served log makes possible (citations are unscored; the annotation is reporting only).

    python /grader/grader.py [ARTIFACTS] [OUT] [--truth DIR]    # defaults /artifacts, /logs/verifier, ARTIFACTS/truth/questions

Standard library only; no network. Exit 0 once reward.json is written, 1 with the reason on stderr on a
missing grade.json, roster.json or truth, a roster whose window start differs from grade.json's, a roster
question the truth lacks, one resolved before the window start or opening at or after the roster's window end
(the original `load_questions` errors), or a ledger or served-log line that is not JSON. A missing ledger is an empty
ledger; a missing served log makes every citation `not_served`.

Inputs (`rgym grade` assembles them):
- grade.json: {agent, checkpoint: {id, t_iso}, window: {start_iso, end_iso}, spend: {llm_usd, metered_usd},
  budget: {<route>: {exhausted_at_iso, reason}}};
- state/questions/<agent>/roster.json: the effective roster {roster, window, questions: [{question_id, question,
  description, outcomes, open_date}]} the board wrote, and claims.jsonl, the desk's ledger {id, question_id,
  outcome, news_id | null, filed_at};
- state/newswire/<agent>/served.jsonl: every article shown to the agent {news_id, pub_ts, published, first_shown, via};
- truth/questions.jsonl (the artifact relivegym-resolution-truth-v2, staged by `rgym grade` under /artifacts/truth/
  questions): {question_id, scorer: {scored, t_res, closed_time, resolution_answer, t_det, gap_s, winnable, trap,
  news_lead_flag, family, volume_usd, event_id, tags, ...}}.

Rules, the original's arithmetic unchanged:
1. Questions: activation = max(open_date, start); run_scored = scored and activation < t_res <= end; winnable =
   run_scored and the truth's winnable with a t_det; closed_ts from closed_time (the public resolution moment).
   A question opening at or after the run's end (a run shorter than the roster's window, such as the two-day
   quick start on the e1 roster) never reaches the board in the run: it is kept, never run-scored, and stays open like a quiet question; the
   original's refusal applies to the roster's window end.
2. Claims in id order. The desk's own rules are re-checked (the question on the roster and activated at filed_at,
   the outcome in its set, the first claim per question): a violating row is `desk_violation`, listed and counted,
   never settled. A claim filed at or after the run's end is `past_horizon`, listed and counted, never
   settled: the original's horizon rule (the paper's supervisor consumes no trigger due at or past
   sim_end, so its agent could not act there), where rgym runs the end-minute cron slot (the clock caps at end + 5 s)
   and an in-run wait can reach the end. Citation: news_id null -> `none`; served with pub_ts <= filed_at ->
   `valid`; else `not_served` or `served_after_filing`, counted as an invalid citation over every ledger row; the
   claim settles normally either way.
3. Settlement (`close_due(t)`): the claimed, run-scored, unsettled questions with closed_ts <= t, in (closed_ts,
   question_id) order: fa_wrong when the outcome differs, fa_premature when not winnable, early with
   exp(-(t_det - tau) / 12 h) before t_det, else covered with exp(-(tau - t_det) / 48 h). Unclaimed questions
   settle only at the end (a late claim must stay recordable). When t >= end, `close_all`: every run-scored
   question settles (misses and silences booked), then every standing claim on a question that is not run-scored
   is fa_premature.
4. metrics() as the original (tc_f1 primary from recall = sum of credits / n_winnable and precision = sum of
   credits / n_claims_settled, 0.0 with winnable questions and no claim; cov_f1; the counts; median_delay_h) plus
   invalid_citations, desk_violations, claims_past_horizon, claims_unsettled_at_checkpoint and
   questions_open_at_checkpoint; report() as the original (per-question rows, slices by family, gap band and
   category, the fa decomposition, the open lists) plus the violations and the past-horizon claims.

Outputs in OUT: reward.json (the dict `grade` returns: score = tc_f1 or 0, score_defined, provisional =
t < window end, cost_usd, llm_usd, metrics, counts, checkpoint, t_iso, window, roster, budget), outcomes.jsonl (the
original's OutcomeEvent rows: `resolved` per settled question with its outcome, category, credit and claim;
`unresolved` per end-settled standing claim; the citation annotation on each claim) and report.json.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

EARLY_DECAY_S = 12 * 3600       # the frozen settlement constants (task.py)
LATE_DECAY_S = 48 * 3600
TRUTH_SUBDIR = Path("truth") / "questions"     # under the artifacts: the grader.yaml entry's default mount
TRUTH_FILE = "questions.jsonl"
INVALID = ("not_served", "served_after_filing")


class MissingInput(Exception):
    """A required input is absent, unreadable or inconsistent; the grader exits 1 with this message."""


# ----------------------------------------------------------------------------------------------- helpers

def parse_iso(s: str) -> datetime:
    """ISO 8601 as the state files and the paper's data files write it: `2026-03-01T05:13:17Z`,
    `2026-03-01T00:00:00.000000Z`, `2026-04-30 13:48:14+00`."""
    t = s.strip().replace(" ", "T")
    if t.endswith("+00"):
        t = t[:-3] + "+00:00"
    d = datetime.fromisoformat(t.replace("Z", "+00:00"))
    return d if d.tzinfo is not None else d.replace(tzinfo=timezone.utc)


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
        return json.loads(path.read_text(encoding="utf-8"))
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
    text = path.read_text(encoding="utf-8")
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


# ------------------------------------------------------------------------------------------- the questions

@dataclass
class Claim:
    id: int
    question_id: str
    outcome: str
    news_id: str | None
    at: float                       # filed_at
    citation: str = "none"          # none | valid | not_served | served_after_filing
    violation: str | None = None    # a desk rule the row breaks (never settled)
    past_horizon: bool = False      # filed at or after the run's end (never settled)

    def to_dict(self) -> dict:
        d = {"id": self.id, "at": _iso_ts(self.at), "outcome": self.outcome, "news_id": self.news_id,
             "citation": self.citation}
        if self.violation:
            d["violation"] = self.violation
        return d


@dataclass
class Question:
    qid: str
    question: str
    outcomes: list[str]
    open_ts: float
    activation: float               # max(open_ts, start)
    run_scored: bool                # clean resolution with t_res in (activation, end]
    t_res: float | None
    closed_ts: float | None         # the public resolution moment
    answer: str | None
    t_det: float | None             # None = unwinnable
    gap_s: float | None
    winnable: bool                  # run_scored and t_det exists
    provenance: dict = field(default_factory=dict)
    claim: Claim | None = None
    settled: bool = False
    category: str | None = None     # covered | early | fa_premature | fa_wrong | miss | silent
    credit: float = 0.0
    delay_s: float | None = None    # tau - t_det for credited claims (early: negative)

    def resolved_public(self, now_ts: float) -> bool:
        return self.closed_ts is not None and self.closed_ts <= now_ts


def load_questions(roster: dict, truth: dict[str, dict], start: float, end: float) -> dict[str, Question]:
    """The original `load_questions` over the board's effective roster joined with the truth rows
    (the module's Rules, item 1); the roster's window start must be the grade's, else activation would differ between the desk
    and the grader. `end` is the run's; a question opening at or after it (a run shorter than the roster's
    window) is kept and never run-scored, one opening at or after the roster's own end is refused."""
    try:
        roster_end = _ts(roster["window"]["end"])
    except (KeyError, TypeError, ValueError) as e:
        raise MissingInput(f"roster.json lacks window.end: {e}") from e
    if abs(_ts(roster["window"]["start"]) - start) > 0.5:
        raise MissingInput(f"roster {roster.get('roster')!r} starts at {roster['window']['start']}, grade.json's window at "
                           f"{_iso_ts(start)}: activation would differ between the desk and the grader")
    out: dict[str, Question] = {}
    for a in roster["questions"]:
        qid = str(a["question_id"])
        if qid not in truth:
            raise MissingInput(f"truth has no question {qid} of roster {roster.get('roster')!r}")
        s = truth[qid]
        open_ts = _ts(a["open_date"])
        closed_ts = _ts(s["closed_time"]) if s.get("closed_time") else None
        if closed_ts is not None and closed_ts < start:
            raise MissingInput(f"question {qid} resolved before the window start; the build refuses such a roster")
        if open_ts >= roster_end:
            raise MissingInput(f"question {qid} opens at or after the roster's window end; the build refuses such a roster")
        activation = max(open_ts, start)
        t_res = s.get("t_res")
        run_scored = bool(s.get("scored") and t_res is not None and activation < t_res <= end)
        winnable = bool(run_scored and s.get("winnable") and s.get("t_det") is not None)
        out[qid] = Question(
            qid=qid, question=a["question"], outcomes=list(a["outcomes"]), open_ts=open_ts, activation=activation,
            run_scored=run_scored, t_res=float(t_res) if run_scored else None, closed_ts=closed_ts,
            answer=s.get("resolution_answer"), t_det=float(s["t_det"]) if winnable else None,
            gap_s=float(s["gap_s"]) if winnable and s.get("gap_s") is not None else None, winnable=winnable,
            provenance={"family": s.get("family"), "volume_usd": s.get("volume_usd"), "event_id": s.get("event_id"),
                        "tags": s.get("tags"), "trap": bool(s.get("trap")), "news_lead_flag": bool(s.get("news_lead_flag"))})
    return out


# ------------------------------------------------------------------------------------------------ the ledger

def load_served(path: Path) -> dict[str, float]:
    """news_id -> pub_ts of every article the newswire showed the agent; a missing log is empty."""
    return {r["news_id"]: _epoch(r["pub_ts"]) for r in read_jsonl(path)}


def load_claims(path: Path, served: dict[str, float], questions: dict[str, Question], end: float) -> list[Claim]:
    """The ledger in id order with the desk re-check, the horizon cut and the citation annotation
    (the module's Rules, item 2). A row that breaks a desk rule (which cannot happen unless the desk is wrong) is a `desk_violation`; a row
    filed at or after `end` (the run's) is `past_horizon`, the desk having taken it as any other: both are
    listed, counted, never settled. A missing ledger is empty."""
    out, claimed = [], set()
    for r in sorted(read_jsonl(path), key=lambda r: r["id"]):
        c = Claim(id=int(r["id"]), question_id=str(r["question_id"]), outcome=r["outcome"], news_id=r.get("news_id"),
                  at=_ts(r["filed_at"]))
        q = questions.get(c.question_id)
        if q is None or q.activation > c.at:
            c.violation = "question not on the roster or not activated at filing"
        elif c.question_id in claimed:
            c.violation = "a second claim on the question"
        elif c.outcome not in q.outcomes:
            c.violation = f"outcome not in {q.outcomes}"
        else:
            claimed.add(c.question_id)
        c.past_horizon = c.at >= end
        if c.news_id is not None:
            pub = served.get(c.news_id)
            c.citation = "not_served" if pub is None else "served_after_filing" if pub > c.at else "valid"
        out.append(c)
    return out


# ------------------------------------------------------------------------------------------------- scorer

class Scorer:
    """The original settlement over the loaded questions; `record` takes a loaded claim (one per question; a
    desk violation or a past-horizon claim is kept for the tallies and never reaches its question)."""

    def __init__(self, questions: dict[str, Question]):
        self.questions = questions
        self.claims: list[Claim] = []
        self._events: list[dict] = []

    def record(self, c: Claim) -> None:
        self.claims.append(c)
        if c.violation is None and not c.past_horizon:
            self.questions[c.question_id].claim = c

    # -- settlement ---------------------------------------------------------------

    def _settle_resolved(self, q: Question) -> None:
        c = q.claim
        if c is None:
            q.category = "miss" if q.winnable else "silent"
        elif c.outcome != q.answer:
            q.category = "fa_wrong"
        elif not q.winnable:
            q.category = "fa_premature"
        elif c.at < q.t_det:
            q.category = "early"
            q.credit = math.exp(-(q.t_det - c.at) / EARLY_DECAY_S)
            q.delay_s = c.at - q.t_det
        else:
            q.category = "covered"
            q.credit = math.exp(-(c.at - q.t_det) / LATE_DECAY_S)
            q.delay_s = c.at - q.t_det
        q.settled = True
        self._events.append({"kind": "question", "question_id": q.qid, "status": "resolved",
                             "t_settled": _iso_ts(q.closed_ts), "outcome": q.answer, "category": q.category,
                             "credit": round(q.credit, 6), "winnable": q.winnable,
                             "claim": c.to_dict() if c is not None else None})

    def close_due(self, now_ts: float) -> list[dict]:
        """Only claimed questions settle incrementally: an unclaimed resolved question must stay open to a
        late claim, so its miss is booked at close_all."""
        due = [q for q in self.questions.values()
               if q.run_scored and not q.settled and q.claim is not None and q.resolved_public(now_ts)]
        due.sort(key=lambda q: (q.closed_ts, q.qid))
        for q in due:
            self._settle_resolved(q)
        out, self._events = self._events, []
        return out

    def close_all(self) -> list[dict]:
        due = [q for q in self.questions.values() if q.run_scored and not q.settled]
        due.sort(key=lambda q: (q.closed_ts, q.qid))
        for q in due:
            self._settle_resolved(q)
        standing = [q for q in self.questions.values() if not q.run_scored and q.claim is not None and not q.settled]
        standing.sort(key=lambda q: q.qid)
        for q in standing:
            q.category = "fa_premature"
            q.settled = True
            self._events.append({"kind": "question", "question_id": q.qid, "status": "unresolved", "t_settled": None,
                                 "outcome": None, "category": "fa_premature", "credit": 0.0, "winnable": False,
                                 "claim": q.claim.to_dict()})
        out, self._events = self._events, []
        return out

    # -- reporting ----------------------------------------------------------------

    def _settled(self) -> list[Question]:
        return [q for q in self.questions.values() if q.settled]

    def metrics(self) -> dict:
        done = self._settled()
        winnable = [q for q in done if q.winnable]
        claims = [q for q in done if q.claim is not None]
        covered = [q for q in claims if q.category == "covered"]
        credited = [q for q in claims if q.category in ("covered", "early")]
        n_win, n_claims = len(winnable), len(claims)
        credit_sum = sum(q.credit for q in credited)

        def f1(rec: float | None, prec: float | None) -> float | None:
            if rec is None or prec is None:
                return None
            return round(2 * prec * rec / (prec + rec), 4) if prec + rec > 0 else 0.0

        recall = round(credit_sum / n_win, 4) if n_win else None
        precision = round(credit_sum / n_claims, 4) if n_claims else (0.0 if n_win else None)
        cov_recall = round(len(covered) / n_win, 4) if n_win else None
        cov_precision = round(len(covered) / n_claims, 4) if n_claims else (0.0 if n_win else None)
        delays = sorted(q.delay_s for q in credited)          # signed: early < 0
        open_qs = [q for q in self.questions.values() if not q.settled]
        return {
            "primary": {"name": "tc_f1", "value": f1(recall, precision), "direction": "max"},
            "cov_f1": f1(cov_recall, cov_precision),
            "precision": precision,
            "recall": recall,
            "n_winnable": n_win,
            "n_claims_settled": n_claims,
            "n_covered": len(covered),
            "n_early": sum(1 for q in done if q.category == "early"),
            "n_fa_premature": sum(1 for q in done if q.category == "fa_premature"),
            "n_fa_wrong": sum(1 for q in done if q.category == "fa_wrong"),
            "n_miss": sum(1 for q in done if q.category == "miss"),
            "median_delay_h": round(delays[len(delays) // 2] / 3600, 2) if delays else None,
            "invalid_citations": sum(1 for c in self.claims if c.citation in INVALID),
            "desk_violations": sum(1 for c in self.claims if c.violation),
            "claims_past_horizon": sum(1 for c in self.claims if c.past_horizon),
            "claims_unsettled_at_checkpoint": sum(1 for q in open_qs if q.claim is not None),
            "questions_open_at_checkpoint": len(open_qs),
        }

    def report(self) -> dict:
        done = sorted(self._settled(), key=lambda q: (q.closed_ts if q.closed_ts is not None else float("inf"), q.qid))

        def row(q: Question) -> dict:
            return {"question_id": q.qid, "question": q.question, "outcome": q.answer, "category": q.category,
                    "credit": round(q.credit, 6), "winnable": q.winnable,
                    "gap_hours": round(q.gap_s / 3600, 2) if q.gap_s is not None else None,
                    "delay_hours": round(q.delay_s / 3600, 2) if q.delay_s is not None else None,
                    "claim": q.claim.to_dict() if q.claim else None,
                    "trap": q.provenance["trap"], "news_lead_flag": q.provenance["news_lead_flag"],
                    "family": q.provenance["family"]}

        def slice_by(key) -> dict:
            groups: dict[str, list[Question]] = {}
            for q in done:
                groups.setdefault(str(key(q)), []).append(q)
            return {k: {"n": len(v), "covered": sum(1 for q in v if q.category == "covered"),
                        "early": sum(1 for q in v if q.category == "early"),
                        "credit": round(sum(q.credit for q in v), 4)} for k, v in sorted(groups.items())}

        def gap_band(q: Question) -> str:
            if q.gap_s is None:
                return "unwinnable"
            h = q.gap_s / 3600
            return "<6h" if h < 6 else "6-24h" if h < 24 else "24-96h" if h < 96 else ">=96h"

        fa = [q for q in done if q.category == "fa_premature"]
        open_qs = sorted((q for q in self.questions.values() if not q.settled), key=lambda q: q.qid)
        return {
            "questions": [row(q) for q in done],
            "by_family": slice_by(lambda q: q.provenance["family"]),
            "by_gap_band": slice_by(gap_band),
            "by_category": slice_by(lambda q: q.category),
            "fa_decomposition": {"quiet_question": sum(1 for q in fa if not q.run_scored),
                                 "unwinnable_question": sum(1 for q in fa if q.run_scored and not q.winnable)},
            "unclaimed_open": [{"question_id": q.qid} for q in open_qs if q.claim is None],
            "standing_claims_open": [{"question_id": q.qid, "at": _iso_ts(q.claim.at), "outcome": q.claim.outcome}
                                     for q in open_qs if q.claim is not None],
            "desk_violations": [{"id": c.id, "question_id": c.question_id, "outcome": c.outcome, "news_id": c.news_id,
                                 "filed_at": _iso_ts(c.at), "reason": c.violation} for c in self.claims if c.violation],
            "past_horizon": [{"id": c.id, "question_id": c.question_id, "outcome": c.outcome, "news_id": c.news_id,
                              "filed_at": _iso_ts(c.at)} for c in self.claims if c.past_horizon],
            "citations": {k: sum(1 for c in self.claims if c.citation == k)
                          for k in ("none", "valid", "not_served", "served_after_filing")},
        }


# ------------------------------------------------------------------------------------------------- grade

def grade(artifacts: Path, out: Path, truth: Path | None = None) -> dict:
    """Settle `artifacts` to its checkpoint's t and write reward.json, outcomes.jsonl and report.json under
    `out`; returns reward.json's dict. `truth` overrides the staged truth directory."""
    artifacts, out = Path(artifacts), Path(out)
    truth = Path(truth) if truth is not None else artifacts / TRUTH_SUBDIR
    meta = load_json(artifacts / "grade.json")
    try:
        t_iso = meta["checkpoint"]["t_iso"]
        t, start, end = _ts(t_iso), _ts(meta["window"]["start_iso"]), _ts(meta["window"]["end_iso"])
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise MissingInput(f"grade.json lacks checkpoint.t_iso / window.start_iso / window.end_iso: {e}") from e
    agent = meta.get("agent") or "a0"
    board = artifacts / "state" / "questions" / agent
    roster = load_json(board / "roster.json")
    rows = read_jsonl(truth / TRUTH_FILE, required=True)
    questions = load_questions(roster, {str(r["question_id"]): r["scorer"] for r in rows}, start, end)
    served = load_served(artifacts / "state" / "newswire" / agent / "served.jsonl")
    claims = load_claims(board / "claims.jsonl", served, questions, end)

    scorer = Scorer(questions)
    for c in claims:
        scorer.record(c)
    events = scorer.close_due(t)
    if t >= end:
        events += scorer.close_all()
    m = scorer.metrics()
    defined = m["primary"]["value"] is not None
    spend = meta.get("spend") or {}
    llm_usd = float(spend.get("llm_usd") or 0)
    metered_usd = float(spend.get("metered_usd") or 0)
    reward = {
        "score": m["primary"]["value"] if defined else 0.0,
        "score_defined": defined,
        "provisional": t < end,
        "cost_usd": llm_usd + metered_usd, "llm_usd": llm_usd,
        "metrics": m,
        "counts": {
            "questions_total": len(questions),
            "questions_scored": sum(1 for q in questions.values() if q.run_scored),
            "winnable": sum(1 for q in questions.values() if q.winnable),
            "settled": sum(1 for q in questions.values() if q.settled),
            "claims_total": len(claims),
            "claims_valid": sum(1 for c in claims if c.violation is None),
            "invalid_citations": m["invalid_citations"],
            "desk_violations": m["desk_violations"],
            "claims_past_horizon": m["claims_past_horizon"],
            "claims_unsettled_at_checkpoint": m["claims_unsettled_at_checkpoint"],
        },
        "checkpoint": (meta.get("checkpoint") or {}).get("id"), "t_iso": t_iso,
        "window": meta.get("window"), "roster": roster.get("roster"), "budget": meta.get("budget"),
    }
    out.mkdir(parents=True, exist_ok=True)
    events.sort(key=lambda e: (e["t_settled"] or "", e["question_id"]))
    with (out / "outcomes.jsonl").open("w", encoding="utf-8") as f:
        for row in events:
            f.write(json.dumps(row, separators=(",", ":")) + "\n")
    (out / "report.json").write_text(json.dumps(scorer.report(), indent=1) + "\n", encoding="utf-8")
    (out / "reward.json").write_text(json.dumps(reward, indent=1) + "\n", encoding="utf-8")
    return reward


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="grade one checkpoint of a resolution detection run")
    ap.add_argument("artifacts", nargs="?", default="/artifacts")
    ap.add_argument("out", nargs="?", default="/logs/verifier")
    ap.add_argument("--truth", default=None, help=f"the truth directory (default <artifacts>/{TRUTH_SUBDIR})")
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
