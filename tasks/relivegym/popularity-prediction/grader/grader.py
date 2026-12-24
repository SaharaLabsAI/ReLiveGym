"""The popularity prediction task's grader: the paper's original scorer (`Recommendation`, `pop_of`,
`close_due`/`close_all`, `metrics`, `report`) ported, settling the recommendations desk's ledger against the labels
up to the checkpoint's t, plus the paper's time-weighted F1.

    python /grader/grader.py [ARTIFACTS] [OUT] [--truth DIR]    # defaults /artifacts, /logs/verifier, the staged truth

Standard library only; no network. Exit 0 once reward.json is written, 1 with the reason on stderr on a missing
grade.json, config.json or truth, a config.json whose desk is not `recommendations`, a truth that does not cover
the run's window, or a ledger line that is not JSON. A missing ledger is an empty ledger; a missing
rejections file is no rejection.

The truth is the artifact relivegym-reddit-popularity-truth-v2 (grader/grader.yaml,
entry `labels`), which `rgym grade` binds read-only at /artifacts/truth/labels and records in
grade.json as `truth.labels.{path, digest, mount}`; the image holds code only (grader/Dockerfile). The directory
read is `--truth` when given, else grade.json's `truth.labels.mount`, else /artifacts/truth/labels.

Inputs (`rgym grade` assembles them):
- grade.json: {agent, checkpoint: {id, t_iso}, window: {start_iso, end_iso}, spend: {llm_usd, metered_usd},
  budget: {<route>: {exhausted_at_iso, reason}}, truth};
- state/reddit/<agent>/config.json: the environment's effective configuration (desk, window, history_days,
  horizon_hours, decay_hours, daily_cap, tail_min_desc, the store's meta rows), written at start-up;
  recommendations.jsonl, the desk's ledger {id, root_id, subreddit, title, posted_at, reveal_at, recommended_at};
  rejections.jsonl {t, desk, reason, root_id};
- truth/labels/labels.jsonl: {root_id, subreddit, created_utc, descendants} of every root in the window and its
  history; truth/labels/truth.json: the parameters it was built with and the store's pin.

Rules, the original's arithmetic unchanged:
1. The universe P: labelled posts with window.start <= created_utc < window.end (grade.json's window, the
   run's; the desk's window from config.json is the history rule's, and a difference is a warning); tail
   when descendants >= tail_min_desc; n_d = tail posts by the UTC day of created_utc; D = Σ_d min(daily_cap, n_d).
2. The ledger in id order. A row the desk should not have accepted is an error row, listed and never settled:
   `unknown_post` (no label), `history_post` (posted before the desk's window start), `late` (recommended_at >=
   reveal_at), `duplicate` (a root_id recommended before), `outside_window` (recommended_at outside the window).
3. Settlement in (reveal_at, root_id) order: a recommendation settles at reveal_at <= t with descendants,
   pop = log2(max(d, 1)) + 1, weight = max(0, 1 - (recommended_at - posted_at) / decay) and status tail or
   nontail; at t >= window.end everything settles (the original close_all), before that the rest stays pending
   and counts nowhere.
4. metrics(): twr_at_cap (Σ weights of tail settlements / |P|), precision (tail / settled), recall (tail hits /
   |P|), tail_posts, recommendations, settled, tail_hits, median_delay_hours, twr_ceiling_at_cap (D / |P|),
   pending_at_checkpoint, rejections by reason, error_rows; and the paper's tw_precision = tail_hits / settled,
   tw_recall = Σ over distinct tail posts of the weight of their first settled recommendation / D, tw_f1 =
   2pr / (p + r). score = tw_f1; score_defined is false (score 0) when nothing is settled or D = 0.
5. A mid-run checkpoint (provisional: t < window.end) restricts P and D to the posts revealed by t
   (created_utc + horizon <= t), so the provisional score compares the settled recommendations with the tail
   posts the agent could have been scored on by then.

Outputs in OUT: reward.json (score, score_defined, provisional, cost_usd, llm_usd, metrics, counts,
budget, warnings, checkpoint, t_iso, window), outcomes.jsonl (one `recommendation` row per settled
recommendation, the original feedback row, and one `post` row per tail post of P revealed by t, or every one at
the end, that was never recommended: the recall failures, with their day) and report.json (the original report():
pending, daily outcomes, the recommendation list; plus the per-day n_d, the error rows, the rejections).
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

TRUTH_NAME = "labels"                                   # the grader/grader.yaml entry
TRUTH_DIR = Path("/artifacts/truth") / TRUTH_NAME       # where `rgym grade` binds it (its default mount)
ENV = "reddit"                                          # the state directory: state/reddit/<agent>/
DEFAULTS = {"decay_hours": 6.0, "tail_min_desc": 50, "daily_cap": 10, "horizon_hours": 24.0}
ERRORS = ("unknown_post", "history_post", "late", "duplicate", "outside_window")   # listed, never settled


class MissingInput(Exception):
    """A required input is absent or unreadable; the grader exits 1 with this message."""


# ----------------------------------------------------------------------------------------------- helpers

def parse_iso(s: str) -> datetime:
    t = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return t if t.tzinfo is not None else t.replace(tzinfo=timezone.utc)


def _ts(s: str) -> float:
    return parse_iso(s).timestamp()


def _iso_ts(t: float) -> str:
    return datetime.fromtimestamp(math.floor(t), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _day(t: float) -> str:
    return _iso_ts(t)[:10]


def pop_of(descendants: int) -> float:
    return math.log2(max(descendants, 1)) + 1


def _r(x: float | None, n: int = 4) -> float | None:
    return round(x, n) if x is not None else None


def load_json(path: Path) -> dict:
    if not path.is_file():
        raise MissingInput(f"missing input: {path}")
    try:
        return json.loads(path.read_text())
    except ValueError as e:
        raise MissingInput(f"unreadable input {path}: {e}") from e


def read_jsonl(path: Path, required: bool = False) -> list[dict]:
    """The rows of a JSONL file; a missing optional file is empty. A last line without its newline is an
    append a crash cut short (the environment cuts such a line off at its next start-up): dropped with a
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


# ------------------------------------------------------------------------------------------ the inputs

@dataclass
class Params:
    """The settlement parameters: config.json's (the environment's effective configuration), else the cell's."""
    decay_s: float
    horizon_s: float
    tail_min_desc: int
    daily_cap: int
    desk_start: float | None        # the desk's window start (the history rule), None when config.json has no window

    @classmethod
    def from_config(cls, cfg: dict) -> "Params":
        def num(key: str) -> float:
            v = cfg.get(key)
            return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else float(DEFAULTS[key])
        w = cfg.get("window") or {}
        start = _ts(str(w["start"])) if isinstance(w, dict) and w.get("start") else None
        return cls(decay_s=num("decay_hours") * 3600, horizon_s=num("horizon_hours") * 3600,
                   tail_min_desc=int(num("tail_min_desc")), daily_cap=int(num("daily_cap")), desk_start=start)


@dataclass
class Label:
    root_id: str
    subreddit: str
    created_utc: float
    descendants: int


def load_truth(truth_dir: Path) -> tuple[dict[str, Label], dict]:
    """labels by root_id, and truth.json (empty when absent: only the labels are required)."""
    if not truth_dir.is_dir():
        raise MissingInput(f"missing truth directory: {truth_dir}")
    labels = {}
    for r in read_jsonl(truth_dir / "labels.jsonl", required=True):
        labels[r["root_id"]] = Label(r["root_id"], r["subreddit"], float(r["created_utc"]), int(r["descendants"]))
    meta = load_json(truth_dir / "truth.json") if (truth_dir / "truth.json").is_file() else {}
    return labels, meta


# ------------------------------------------------------------------------------------------ the scorer

@dataclass
class Recommendation:
    id: int
    root_id: str
    title: str
    subreddit: str
    tau: float                      # recommended_at
    post: float                     # posted_at
    reveal_t: float                 # reveal_at
    status: str = "pending"         # pending | tail | nontail | one of ERRORS
    descendants: int | None = None
    pop: float | None = None
    weight: float | None = None     # the timeliness weight at settlement

    @property
    def error(self) -> bool:
        return self.status in ERRORS

    def to_dict(self) -> dict:
        """The original Recommendation.to_dict (the feedback row), with the ledger id."""
        return {
            "id": self.id, "root_id": self.root_id, "title": self.title, "subreddit": self.subreddit,
            "recommended_at": _iso_ts(self.tau), "posted_at": _iso_ts(self.post),
            "delay_hours": round((self.tau - self.post) / 3600, 3),
            "descendants": self.descendants, "pop": _r(self.pop), "weight": _r(self.weight), "status": self.status,
        }


def load_ledger(path: Path, labels: dict[str, Label], p: Params, start: float, end: float) -> list[Recommendation]:
    """The desk's ledger in id order with the validity rows (rule 2 above): every row the desk should have refused
    is marked with its error and never settled; none occurs unless the desk is wrong. A missing ledger is empty."""
    out: list[Recommendation] = []
    seen: set[str] = set()
    for r in sorted(read_jsonl(path), key=lambda r: int(r["id"])):
        tau, post, reveal = _ts(r["recommended_at"]), _ts(r["posted_at"]), _ts(r["reveal_at"])
        rec = Recommendation(id=int(r["id"]), root_id=str(r["root_id"]), title=r.get("title") or "",
                             subreddit=r.get("subreddit") or "", tau=tau, post=post, reveal_t=reveal)
        label = labels.get(rec.root_id)
        if label is None:
            rec.status = "unknown_post"
        elif post < (p.desk_start if p.desk_start is not None else start):
            rec.status = "history_post"
        elif tau >= reveal:
            rec.status = "late"
        elif rec.root_id in seen:
            rec.status = "duplicate"
        elif not start <= tau <= end:
            rec.status = "outside_window"
        if not rec.error:
            seen.add(rec.root_id)
        out.append(rec)
    return out


class Scorer:
    """Per-root settlement at the reveal (the original Scorer): each accepted recommendation settles as tail or
    nontail with its timeliness weight; the universe P is the window's labelled posts, restricted to those
    revealed by t at a mid-run checkpoint (rule 5 above)."""

    def __init__(self, labels: dict[str, Label], recs: list[Recommendation], p: Params, start: float, end: float):
        self.labels, self.recs, self.p, self.start, self.end = labels, recs, p, start, end
        self._settled: list[Recommendation] = []
        self.t: float | None = None

    # -- settlement -----------------------------------------------------------------

    def _settle(self, upto: float) -> None:
        due = [r for r in self.recs if r.status == "pending" and r.reveal_t <= upto]
        due.sort(key=lambda r: (r.reveal_t, r.root_id))
        for r in due:
            r.descendants = self.labels[r.root_id].descendants
            r.pop = pop_of(r.descendants)
            r.weight = max(0.0, 1 - (r.tau - r.post) / self.p.decay_s)
            r.status = "tail" if r.descendants >= self.p.tail_min_desc else "nontail"
            self._settled.append(r)

    def close_due(self, t: float) -> None:
        """Settle to t; at the window end everything settles, as the original's close_all did for posts
        revealing after sim_end (the labels exist)."""
        self.t = t
        self._settle(float("inf") if t >= self.end else t)

    @property
    def provisional(self) -> bool:
        return self.t is not None and self.t < self.end

    # -- the universe ---------------------------------------------------------------

    def universe(self) -> list[Label]:
        """The window's posts, in (created_utc, root_id) order; at a provisional checkpoint only those revealed
        by t."""
        rows = [x for x in self.labels.values() if self.start <= x.created_utc < self.end]
        if self.provisional:
            rows = [x for x in rows if x.created_utc + self.p.horizon_s <= self.t]
        return sorted(rows, key=lambda x: (x.created_utc, x.root_id))

    def tail_universe(self) -> list[Label]:
        return [x for x in self.universe() if x.descendants >= self.p.tail_min_desc]

    def tail_days(self) -> dict[str, int]:
        """n_d: tail posts by the UTC day of their post time."""
        by_day: dict[str, int] = {}
        for x in self.tail_universe():
            by_day[_day(x.created_utc)] = by_day.get(_day(x.created_utc), 0) + 1
        return dict(sorted(by_day.items()))

    def cap_denominator(self) -> int:
        return sum(min(self.p.daily_cap, n) for n in self.tail_days().values())

    # -- reporting ------------------------------------------------------------------

    def metrics(self, rejections: dict[str, int]) -> dict:
        universe = self.tail_universe()
        tail_recs = [r for r in self._settled if r.status == "tail"]
        n_u, n_s = len(universe), len(self._settled)
        twr = sum(r.weight for r in tail_recs) / n_u if n_u else None
        precision = len(tail_recs) / n_s if n_s else None
        recall = len(tail_recs) / n_u if n_u else None
        delays = sorted((r.tau - r.post) / 3600 for r in self._settled)
        d = self.cap_denominator()
        ceiling = d / n_u if n_u else None
        # the paper's TW-F1: the first settled recommendation of each tail post
        first: dict[str, Recommendation] = {}
        for r in sorted(self._settled, key=lambda r: (r.tau, r.id)):
            first.setdefault(r.root_id, r)
        credit = sum(r.weight for r in first.values() if r.status == "tail")
        tw_p = precision
        tw_r = credit / d if d else None
        tw_f1 = None
        if n_s and d:
            tw_f1 = 0.0 if tw_p + tw_r == 0 else 2 * tw_p * tw_r / (tw_p + tw_r)
        return {
            "tw_f1": _r(tw_f1), "tw_precision": _r(tw_p if n_s and d else None), "tw_recall": _r(tw_r if n_s and d else None),
            "cap_denominator": d,
            "twr_at_cap": _r(twr), "precision": _r(precision), "recall": _r(recall),
            "tail_posts": n_u, "universe_posts": len(self.universe()),
            "recommendations": sum(1 for r in self.recs if not r.error),
            "settled": n_s, "tail_hits": len(tail_recs),
            "median_delay_hours": round(delays[len(delays) // 2], 3) if delays else None,
            "twr_ceiling_at_cap": _r(ceiling),
            "pending_at_checkpoint": sum(1 for r in self.recs if r.status == "pending"),
            "rejections": rejections, "error_rows": sum(1 for r in self.recs if r.error),
        }

    def outcomes(self) -> list[dict]:
        """The settled recommendations (every one, either class) plus the tail posts of P the agent never
        recommended, revealed by t (every one at the end): the recall failures, with their day."""
        recommended = {r.root_id for r in self.recs if not r.error}
        out = [{"kind": "recommendation", "t_settled": _iso_ts(r.reveal_t), **r.to_dict()} for r in self._settled]
        for x in self.tail_universe():
            if x.root_id in recommended or (self.provisional and x.created_utc + self.p.horizon_s > self.t):
                continue
            out.append({"kind": "post", "t_settled": _iso_ts(x.created_utc + self.p.horizon_s), "root_id": x.root_id,
                        "subreddit": x.subreddit, "posted_at": _iso_ts(x.created_utc), "day": _day(x.created_utc),
                        "descendants": x.descendants, "pop": _r(pop_of(x.descendants)), "status": "tail"})
        out.sort(key=lambda o: (o["t_settled"], o["root_id"]))
        return out

    def report(self, rejections: dict[str, int], warnings: list[str]) -> dict:
        daily: dict[str, dict] = {}
        for r in self._settled:
            bk = daily.setdefault(_day(r.tau), {"recommendations": 0, "tail": 0, "nontail": 0, "weight_sum": 0.0})
            bk["recommendations"] += 1
            bk[r.status] += 1
            if r.status == "tail":
                bk["weight_sum"] = round(bk["weight_sum"] + r.weight, 4)
        days = self.tail_days()
        return {
            "pending": sum(1 for r in self.recs if r.status == "pending"),
            "daily_outcomes": dict(sorted(daily.items())),
            "recommendations": [r.to_dict() for r in self.recs if not r.error],
            "error_rows": [r.to_dict() for r in self.recs if r.error],
            "tail_posts_per_day": {d: {"tail": n, "counted": min(self.p.daily_cap, n)} for d, n in days.items()},
            "rejections": rejections, "warnings": warnings,
        }


# ------------------------------------------------------------------------------------------------- grade

def truth_dir(meta: dict) -> Path:
    """Where `rgym grade` bound the truth: grade.json's `truth.labels.mount` when recorded, else the default."""
    mount = ((meta.get("truth") or {}).get(TRUTH_NAME) or {}).get("mount")
    return Path(mount) if isinstance(mount, str) and mount else TRUTH_DIR


def _store_warnings(cfg: dict, truth_meta: dict) -> list[str]:
    """The truth was computed from the store the environment served, or the grade says so."""
    out = []
    store, world = cfg.get("store") or {}, truth_meta.get("world") or {}
    for k in ("artifact", "built_date", "source_commit", "roots", "comments"):
        if k in store and k in world and str(store[k]) != str(world[k]):
            out.append(f"the truth's store {k} {world[k]!r} is not the environment's {store[k]!r}")
    for k in ("horizon_hours",):
        if truth_meta.get(k) is not None and cfg.get(k) is not None and float(truth_meta[k]) != float(cfg[k]):
            out.append(f"the truth's {k} {truth_meta[k]!r} is not the environment's {cfg[k]!r}")
    return out


def grade(artifacts: Path, out: Path, truth: Path | None = None) -> dict:
    """Settle `artifacts` to its checkpoint's t and write reward.json, outcomes.jsonl and report.json under
    `out`; returns reward.json's dict. `truth` overrides the staged truth directory."""
    artifacts, out = Path(artifacts), Path(out)
    meta = load_json(artifacts / "grade.json")
    truth = Path(truth) if truth is not None else truth_dir(meta)
    try:
        t_iso = meta["checkpoint"]["t_iso"]
        t, start, end = _ts(t_iso), _ts(meta["window"]["start_iso"]), _ts(meta["window"]["end_iso"])
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise MissingInput(f"grade.json lacks checkpoint.t_iso / window.start_iso / window.end_iso: {e}") from e
    agent = meta.get("agent") or "a0"
    state = artifacts / "state" / ENV / agent
    cfg = load_json(state / "config.json")
    if cfg.get("desk") != "recommendations":
        raise MissingInput(f"{state / 'config.json'}: desk is {cfg.get('desk')!r}, not 'recommendations'")
    p = Params.from_config(cfg)
    labels, truth_meta = load_truth(truth)
    cov = truth_meta.get("coverage") or {}
    if cov and (_ts(cov["start"]) > start or _ts(cov["end"]) < end):
        raise MissingInput(f"the truth covers [{cov['start']}, {cov['end']}], not the window "
                           f"[{meta['window']['start_iso']}, {meta['window']['end_iso']}]")
    warnings = list(meta.get("warnings") or [])
    warnings += _store_warnings(cfg, truth_meta)
    w = cfg.get("window") or {}
    if isinstance(w, dict) and w.get("start") and w.get("end") and (_ts(str(w["start"])) != start or _ts(str(w["end"])) != end):
        warnings.append(f"the desk's window [{w['start']}, {w['end']}] is not the run's "
                        f"[{meta['window']['start_iso']}, {meta['window']['end_iso']}]; the universe is the run's")

    recs = load_ledger(state / "recommendations.jsonl", labels, p, start, end)
    rejections: dict[str, int] = {}
    for r in read_jsonl(state / "rejections.jsonl"):
        if r.get("desk") == "recommendations":
            rejections[str(r.get("reason"))] = rejections.get(str(r.get("reason")), 0) + 1
    rejections = dict(sorted(rejections.items()))
    for r in recs:
        if r.error:
            warnings.append(f"ledger row {r.id} ({r.root_id}): {r.status}; never settled")

    scorer = Scorer(labels, recs, p, start, end)
    scorer.close_due(t)
    m = scorer.metrics(rejections)
    defined = m["tw_f1"] is not None
    spend = meta.get("spend") or {}
    llm_usd = float(spend.get("llm_usd") or 0)
    metered_usd = float(spend.get("metered_usd") or 0)
    reward = {
        "score": m["tw_f1"] if defined else 0.0,
        "score_defined": defined,
        "provisional": scorer.provisional,
        "cost_usd": llm_usd + metered_usd, "llm_usd": llm_usd,
        "metrics": m,
        "counts": {
            "recommendations_total": len(recs),
            "settled": m["settled"],
            "pending": m["pending_at_checkpoint"],
            "error_rows": m["error_rows"],
            "rejections": sum(rejections.values()),
            "tail_posts": m["tail_posts"],
            "universe_posts": m["universe_posts"],
        },
        "budget": meta.get("budget") or {},
        "warnings": warnings,
        "checkpoint": (meta.get("checkpoint") or {}).get("id"), "t_iso": t_iso,
        "window": meta.get("window"),
        "params": {"decay_hours": p.decay_s / 3600, "horizon_hours": p.horizon_s / 3600,
                   "tail_min_desc": p.tail_min_desc, "daily_cap": p.daily_cap},
    }

    out.mkdir(parents=True, exist_ok=True)
    with (out / "outcomes.jsonl").open("w") as f:
        for row in scorer.outcomes():
            f.write(json.dumps(row, separators=(",", ":")) + "\n")
    (out / "report.json").write_text(json.dumps(scorer.report(rejections, warnings), indent=1) + "\n")
    (out / "reward.json").write_text(json.dumps(reward, indent=1) + "\n")
    return reward


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="grade one checkpoint of a popularity prediction run")
    ap.add_argument("artifacts", nargs="?", default="/artifacts")
    ap.add_argument("out", nargs="?", default="/logs/verifier")
    ap.add_argument("--truth", default=None,
                    help=f"the truth directory (default: grade.json's truth.{TRUTH_NAME}.mount, else {TRUTH_DIR})")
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
