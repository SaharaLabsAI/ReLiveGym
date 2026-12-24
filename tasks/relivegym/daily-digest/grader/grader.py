"""The daily digest task's grader: the paper's
`DigestScorer` ported (`_scored_days`, `window_for`, `delivery_for`, `settle_at`, `_settle_day`, `metrics`,
`report`), settling the digest desk's ledger against the popular posts' labels up to the checkpoint's t, plus
the paper's `digest_acc` (its primary metric: the daily score averaged over the days whose
delivery window opened before the first LLM call refused for budget).

    python /grader/grader.py [ARTIFACTS] [OUT] [--truth DIR]    # defaults /artifacts, /logs/verifier, grade.json's truth mount

Standard library only; no network. Exit 0 once reward.json is written, 1 with the reason on stderr on a
missing grade.json, config.json or truth, a truth not built for the scored calendar, or a ledger line that is not
JSON. A missing ledger is an empty ledger.

Inputs (`rgym grade` assembles them; the truth is bound by grader/grader.yaml):
- grade.json: {agent, checkpoint: {id, t_iso}, window: {start_iso, end_iso}, spend: {llm_usd, metered_usd},
  budget: {<route>: {exhausted_at_iso, reason}}, warnings} (null when the budget never ran out, and
  also null, with a `budget: ...` warning, when `rgym grade` could not read the gate ledger, which reaches the run
  directory only at the run's end: a mid-run checkpoint's budget is unknown; the key absent on an older
  runner);
- state/reddit/<agent>/config.json: the desk's effective configuration (window, digest_hour_utc,
  delivery_window_hours, lookback_hours, horizon_hours, digest_size, popular_min_desc, scored_days);
  digests.jsonl, the desk's ledger {id, day, delivered_at, n_ids, root_ids, seen: {id: posted_at | null}};
  rejections.jsonl {t, desk, reason};
- truth/truth/labels.jsonl: {root_id, subreddit, created_utc, descendants, day} for every popular post of the
  window; meta.json beside it says what it was built for: the window, popular_min_desc and
  horizon_hours. A truth that does not cover the scored days' candidate windows, was labelled at another horizon
  or with a higher threshold than the desk's is refused (exit 1): its labels would score popular picks as misses.

Rules, the original's arithmetic unchanged:
1. Scored days: the original's calendar (a = digest_hour_utc; a(d) - lookback >= start, a(d) < end) over the
   window the run covered, the intersection of config.json's window (the desk's calendar) and grade.json's (the
   clock): the original's sim_start/sim_end. The two coincide for the variant apr; the variant quickstart runs two
   days of the desk's April window, and only the days inside the clock are scored.
2. Digests in id order. One for a day that is not scored, or delivered outside its day's delivery window, or a
   second row for a day, is a grader error row (the desk refuses such a filing): `outside_window` / `duplicate_day`,
   counted and listed, never scored. picks = the first digest_size distinct ids in list order.
3. A day settles when settle_at(d) = a(d) + horizon <= t; at t >= window.end everything settles (the original's
   close_all: the labels exist). Per pick: a popular post's in_window comes from the truth's created_utc, any
   other id's from the ledger's `seen` (null = unknown or not yet posted at delivery: not in the window); hit =
   in the window and popular. score(d) = hits / digest_size; a day without a digest is a miss (0).
4. metrics() as the original (digest_score, days, days_settled, days_delivered, days_full, mean_hits,
   delivery_latency_min_mean, rejections) plus rejections_by_reason, pending_days, error_rows, and the paper's
   digest_acc with death_rule: `budget_exhausted` (the earliest route's exhausted_at_iso cuts the days whose
   a(d) is not before it), `never_exhausted` (every route null and the ledger read) or `unavailable` (no
   `budget` in grade.json, or a `budget:` warning in it, the exhaustion times unknown: digest_acc =
   digest_score, and the rule says it is not the paper's cut).

Outputs in OUT: reward.json (score = digest_acc, score_defined, provisional = t < window end, cost_usd,
llm_usd, metrics, counts, checkpoint, t_iso, window, calendar, warnings: grade.json's), outcomes.jsonl (one row
per settled day: the original oracle_outcomes row) and report.json (report(): days, pending days, daily
outcomes, the digests, the error rows, the rejections, the death rule).
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ENV = "reddit"                                   # the environment whose state holds the desk's ledger
TRUTH_NAME = "truth"                             # grader/grader.yaml's entry; bound at /artifacts/truth/truth
TRUTH_DIR = Path("/artifacts/truth") / TRUTH_NAME
LABELS, META = "labels.jsonl", "meta.json"
CONFIG_KEYS = ("window", "digest_hour_utc", "delivery_window_hours", "lookback_hours", "horizon_hours", "digest_size",
               "popular_min_desc")
ERROR_ROWS = ("outside_window", "duplicate_day")   # ledger rows the scorer lists but never settles
BUDGET_WARNING = "budget:"                         # `rgym grade`'s budget record: the ledger was not read


class MissingInput(Exception):
    """A required input is absent or unreadable; the grader exits 1 with this message."""


# ----------------------------------------------------------------------------------------------- helpers

def parse_iso(s: str) -> datetime:
    t = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return t if t.tzinfo is not None else t.replace(tzinfo=timezone.utc)


def _ts(s: str) -> float:
    return parse_iso(s).timestamp()


def _iso_ts(t: float) -> str:
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _at(d: date, hour: int) -> float:
    return datetime(d.year, d.month, d.day, hour, tzinfo=timezone.utc).timestamp()


def load_json(path: Path) -> dict:
    if not path.is_file():
        raise MissingInput(f"missing input: {path}")
    try:
        doc = json.loads(path.read_text())
    except ValueError as e:
        raise MissingInput(f"unreadable input {path}: {e}") from e
    if not isinstance(doc, dict):
        raise MissingInput(f"unreadable input {path}: not a JSON object")
    return doc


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
                raise MissingInput(f"unreadable input {path}: line {n}: {e}") from e
    return rows


# ---------------------------------------------------------------------------------------------- calendar

class Calendar:
    """The original DigestScorer's calendar: clock-only."""

    def __init__(self, start: float, end: float, hour: int, lookback_s: float, delivery_s: float, horizon_s: float):
        self.start, self.end, self.hour = start, end, hour
        self.lookback_s, self.delivery_s, self.horizon_s = lookback_s, delivery_s, horizon_s
        self.days: list[date] = []
        d = datetime.fromtimestamp(start, tz=timezone.utc).date()
        while _at(d, hour) < end:
            if _at(d, hour) - lookback_s >= start:
                self.days.append(d)
            d += timedelta(days=1)

    def window_for(self, d: date) -> tuple[float, float]:
        return _at(d, self.hour) - self.lookback_s, _at(d, self.hour)

    def delivery_for(self, d: date) -> tuple[float, float]:
        return _at(d, self.hour), _at(d, self.hour) + self.delivery_s

    def settle_at(self, d: date) -> float:
        return _at(d, self.hour) + self.horizon_s


def load_config(path: Path) -> dict:
    """config.json's calendar fields, checked."""
    cfg = load_json(path)
    missing = [k for k in CONFIG_KEYS if cfg.get(k) is None]
    if missing:
        raise MissingInput(f"{path} lacks {', '.join(missing)}")
    w = cfg["window"]
    if not isinstance(w, dict) or "start" not in w or "end" not in w:
        raise MissingInput(f"{path}: window must be {{start, end}}")
    return cfg


def calendar(cfg: dict, meta: dict) -> Calendar:
    """Rule 1: the original's calendar over the window the run covered, the intersection of the desk's window and
    the clock's."""
    try:
        start = max(_ts(cfg["window"]["start"]), _ts(meta["window"]["start_iso"]))
        end = min(_ts(cfg["window"]["end"]), _ts(meta["window"]["end_iso"]))
    except (KeyError, TypeError, ValueError) as e:
        raise MissingInput(f"grade.json lacks window.start_iso / window.end_iso: {e}") from e
    return Calendar(start, end, int(cfg["digest_hour_utc"]), float(cfg["lookback_hours"]) * 3600,
                    float(cfg["delivery_window_hours"]) * 3600, float(cfg["horizon_hours"]) * 3600)


# ------------------------------------------------------------------------------------------ ground truth

def check_truth(meta: dict, path: Path, cfg: dict, cal: Calendar) -> None:
    """The truth must be the one for this calendar: its window covers every scored day's candidate window, its
    labels counted at the desk's horizon_hours, its threshold no higher than the desk's (a higher one lacks
    rows). Anything else would score every pick it lacks as not popular, silently (a new variant window
    needs no new world data, but it needs its own truth)."""
    try:
        lo, hi = _ts(meta["window"]["start"]), _ts(meta["window"]["end"])
        horizon, built_with = float(meta["horizon_hours"]), int(meta["popular_min_desc"])
    except (KeyError, TypeError, ValueError) as e:
        raise MissingInput(f"{path}: lacks window {{start, end}}, horizon_hours or popular_min_desc: {e}") from e
    if built_with > int(cfg["popular_min_desc"]):
        raise MissingInput(f"{path}: built with popular_min_desc {built_with}, the desk's is "
                           f"{cfg['popular_min_desc']}: the truth lacks rows")
    if horizon != float(cfg["horizon_hours"]):
        raise MissingInput(f"{path}: labelled at horizon_hours {horizon:g}, the desk's is {float(cfg['horizon_hours']):g}")
    if cal.days:
        need_lo, need_hi = cal.window_for(cal.days[0])[0], cal.window_for(cal.days[-1])[1]
        if need_lo < lo or need_hi > hi:
            raise MissingInput(f"{path}: covers [{_iso_ts(lo)}, {_iso_ts(hi)}), the scored days' candidate windows "
                               f"span [{_iso_ts(need_lo)}, {_iso_ts(need_hi)}): build the truth for this window")


def load_truth(truth_dir: Path, cfg: dict, cal: Calendar) -> dict[str, dict]:
    """root_id -> the truth row of every popular post (descendants >= the desk's popular_min_desc), after
    check_truth()."""
    if not truth_dir.is_dir():
        raise MissingInput(f"missing truth directory: {truth_dir}")
    check_truth(load_json(truth_dir / META), truth_dir / META, cfg, cal)
    min_desc = int(cfg["popular_min_desc"])
    out = {}
    for r in read_jsonl(truth_dir / LABELS, required=True):
        if int(r["descendants"]) >= min_desc:
            out[r["root_id"]] = {"created_utc": int(r["created_utc"]), "descendants": int(r["descendants"]),
                                 "subreddit": r.get("subreddit")}
    return out


# ------------------------------------------------------------------------------------------- the ledger

@dataclass
class Digest:
    id: int
    day: date
    delivered_at: float
    root_ids: list[str]
    seen: dict[str, str | None]
    picks: list[str] = field(default_factory=list)
    status: str = "pending"               # pending | ok | outside_window | duplicate_day
    hits: int | None = None
    score: float | None = None
    per_id: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"id": self.id, "day": self.day.isoformat(), "delivered_at": _iso_ts(self.delivered_at),
                "root_ids": list(self.root_ids), "picks": list(self.picks), "hits": self.hits, "score": self.score,
                "status": self.status, "per_id": list(self.per_id)}


def load_digests(path: Path, cal: Calendar, digest_size: int) -> list[Digest]:
    """Rule 2: every ledger row in id order; the day's digest is the first valid row for it, the rest are error
    rows."""
    out: list[Digest] = []
    taken: set[date] = set()
    scored = set(cal.days)
    for n, r in enumerate(read_jsonl(path), 1):
        try:
            d = date.fromisoformat(r["day"])
            g = Digest(int(r.get("id", n)), d, _ts(r["delivered_at"]), [str(x) for x in r["root_ids"]],
                       {str(k): v for k, v in (r.get("seen") or {}).items()})
        except (KeyError, TypeError, ValueError) as e:
            raise MissingInput(f"unreadable input {path}: row {n}: {e}") from e
        lo, hi = cal.delivery_for(d)
        if d not in scored or not lo <= g.delivered_at < hi:
            g.status = "outside_window"
        elif d in taken:
            g.status = "duplicate_day"
        else:
            taken.add(d)
            for rid in g.root_ids:
                if rid not in g.picks:
                    g.picks.append(rid)
                if len(g.picks) == digest_size:
                    break
        out.append(g)
    return out


# ---------------------------------------------------------------------------------------------- scorer

class DigestScorer:
    """Per-day settlement at a(d) + horizon: the day's digest (if any) is scored against the frozen labels of
    its candidate window (the original DigestScorer)."""

    def __init__(self, cal: Calendar, truth: dict[str, dict], digests: list[Digest], digest_size: int,
                 rejections: list[dict]):
        self.cal = cal
        self.days = cal.days
        self.truth = truth
        self.size = digest_size
        self.rows = digests
        self.digests: dict[date, Digest] = {g.day: g for g in digests if g.status not in ERROR_ROWS}
        self.errors: list[Digest] = [g for g in digests if g.status in ERROR_ROWS]
        self.rejections: dict[str, int] = {}
        for r in rejections:
            reason = str(r.get("reason"))
            self.rejections[reason] = self.rejections.get(reason, 0) + 1
        self._settled: dict[date, dict] = {}

    def _settle_day(self, d: date) -> dict:
        lo, hi = self.cal.window_for(d)
        g = self.digests.get(d)
        if g is None:
            detail = {"score": 0.0, "hits": 0, "delivered_at": None}
            self._settled[d] = detail
            return detail
        hits = 0
        for rid in g.picks:
            r = self.truth.get(rid)
            if r is not None:
                in_window = lo <= r["created_utc"] < hi
                desc = r["descendants"]
            else:
                seen = g.seen.get(rid)
                in_window = isinstance(seen, str) and lo <= _ts(seen) < hi
                desc = None
            popular = in_window and r is not None
            hits += popular
            g.per_id.append({"root_id": rid, "in_window": bool(in_window), "descendants": desc if in_window else None,
                             "seen": seen if r is None else _iso_ts(r["created_utc"]), "hit": bool(popular)})
        g.hits = hits
        g.score = round(hits / self.size, 4)
        g.status = "ok"
        detail = {"score": g.score, "hits": hits, "delivered_at": _iso_ts(g.delivered_at), "picks": list(g.picks)}
        self._settled[d] = detail
        return detail

    def _settle(self, upto: float) -> None:
        for d in self.days:
            if d not in self._settled and self.cal.settle_at(d) <= upto:
                self._settle_day(d)

    def close_due(self, now: float) -> None:
        self._settle(now)

    def close_all(self) -> None:
        self._settle(float("inf"))

    # -- reporting ----------------------------------------------------------------

    def oracle_outcomes(self) -> list[dict]:
        out = []
        for d, detail in self._settled.items():
            g = self.digests.get(d)
            out.append({"kind": "digest", "day": d.isoformat(), "t_settled": _iso_ts(self.cal.settle_at(d)),
                        "status": "ok" if g else "miss", **(g.to_dict() if g else {"score": 0.0, "hits": 0})})
        out.sort(key=lambda o: (o["t_settled"], o["day"]))
        return out

    def metrics(self, death: float | None, death_rule: str) -> dict:
        settled_days = [d for d in self.days if d in self._settled]
        settled = [self._settled[d] for d in settled_days]
        scores = [s["score"] for s in settled]
        delivered = [self.digests[d] for d in self.days if d in self.digests]
        latency = [(g.delivered_at - _at(g.day, self.cal.hour)) / 60 for g in delivered]
        before = [self._settled[d]["score"] for d in settled_days if death is None or _at(d, self.cal.hour) < death]
        mean = (round(sum(scores) / len(scores), 4) if scores else None)
        return {
            "primary": {"name": "digest_acc", "value": round(sum(before) / len(before), 4) if before else None,
                        "direction": "max"},
            "digest_acc": round(sum(before) / len(before), 4) if before else None,
            "digest_score": mean,
            "days": len(self.days),
            "days_settled": len(settled),
            "days_scored_before_death": len(before),
            "days_delivered": len(delivered),
            "days_full": sum(1 for s in scores if s >= 1.0),
            "mean_hits": (round(sum(s["hits"] for s in settled) / len(settled), 3) if settled else None),
            "delivery_latency_min_mean": (round(sum(latency) / len(latency), 2) if latency else None),
            "rejections": sum(self.rejections.values()),
            "rejections_by_reason": dict(sorted(self.rejections.items())),
            "pending_days": len(self.days) - len(settled),
            "error_rows": len(self.errors),
            "death_rule": death_rule,
            "budget_exhausted_at": _iso_ts(death) if death is not None else None,
        }

    def report(self, death: dict) -> dict:
        return {
            "days": [d.isoformat() for d in self.days],
            "pending_days": [d.isoformat() for d in self.days if d not in self._settled],
            "daily_outcomes": {d.isoformat(): self._settled[d] for d in self.days if d in self._settled},
            "digests": [self.digests[d].to_dict() for d in self.days if d in self.digests],
            "error_rows": [g.to_dict() for g in self.errors],
            "rejections": dict(sorted(self.rejections.items())),
            "death": death,
        }


# ------------------------------------------------------------------------------------------------- grade

def truth_dir(meta: dict) -> Path:
    """Where `rgym grade` bound the truth: grade.json's `truth.truth.mount` when recorded, else the default."""
    mount = ((meta.get("truth") or {}).get(TRUTH_NAME) or {}).get("mount")
    return Path(mount) if isinstance(mount, str) and mount else TRUTH_DIR


def budget_death(meta: dict) -> tuple[float | None, str, dict]:
    """The paper's death rule: the earliest exhausted_at_iso over the model routes of grade.json's `budget`
    (death ts | None, death_rule, the detail for the report). `rgym grade` writes null for every route,
    with a `budget:` warning, when it could not read the gate ledger (a mid-run checkpoint, before the end
    procedure collects it, or a run directory without it): the times are then unknown, not never."""
    budget = meta.get("budget")
    if not isinstance(budget, dict):
        return None, "unavailable", {"rule": "unavailable", "detail": "grade.json carries no budget field; digest_acc = digest_score"}
    unknown = [w for w in meta.get("warnings") or () if isinstance(w, str) and w.startswith(BUDGET_WARNING)]
    if unknown:
        return None, "unavailable", {"rule": "unavailable", "warnings": unknown,
                                     "detail": "the gate ledger was not read, the exhaustion times are unknown; "
                                               "digest_acc = digest_score"}
    hits = []
    for route, b in budget.items():
        iso = (b or {}).get("exhausted_at_iso") if isinstance(b, dict) else None
        if isinstance(iso, str) and iso:
            try:
                hits.append((_ts(iso), route, iso, (b or {}).get("reason")))
            except ValueError:
                continue
    if not hits:
        return None, "never_exhausted", {"rule": "never_exhausted", "routes": sorted(budget)}
    t, route, iso, reason = min(hits)
    return t, "budget_exhausted", {"rule": "budget_exhausted", "route": route, "exhausted_at_iso": iso, "reason": reason}


def grade(artifacts: Path, out: Path, truth: Path | None = None) -> dict:
    """Settle `artifacts` to its checkpoint's t and write reward.json, outcomes.jsonl and report.json under
    `out`; returns reward.json's dict. `truth` overrides the bound truth directory."""
    artifacts, out = Path(artifacts), Path(out)
    meta = load_json(artifacts / "grade.json")
    truth = Path(truth) if truth is not None else truth_dir(meta)
    try:
        t_iso = meta["checkpoint"]["t_iso"]
        t, end = _ts(t_iso), _ts(meta["window"]["end_iso"])
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise MissingInput(f"grade.json lacks checkpoint.t_iso / window.end_iso: {e}") from e
    agent = meta.get("agent") or "a0"
    state = artifacts / "state" / ENV / agent
    cfg = load_config(state / "config.json")
    cal = calendar(cfg, meta)
    size = int(cfg["digest_size"])
    labels = load_truth(truth, cfg, cal)
    digests = load_digests(state / "digests.jsonl", cal, size)
    rejections = read_jsonl(state / "rejections.jsonl")
    death, death_rule, death_detail = budget_death(meta)

    scorer = DigestScorer(cal, labels, digests, size, rejections)
    if t >= end:
        scorer.close_all()
    else:
        scorer.close_due(t)
    m = scorer.metrics(death, death_rule)
    defined = m["digest_acc"] is not None
    spend = meta.get("spend") or {}
    llm_usd = float(spend.get("llm_usd") or 0)
    metered_usd = float(spend.get("metered_usd") or 0)
    reward = {
        "score": m["digest_acc"] if defined else 0.0,
        "score_defined": defined,
        "provisional": t < end,
        "cost_usd": llm_usd + metered_usd, "llm_usd": llm_usd,
        "metrics": m,
        "counts": {"digests": len(scorer.digests), "error_rows": len(scorer.errors), "ledger_rows": len(digests),
                   "popular_posts": len(labels), "rejections": len(rejections)},
        "checkpoint": (meta.get("checkpoint") or {}).get("id"), "t_iso": t_iso,
        "window": meta.get("window"),
        "calendar": {"start": _iso_ts(cal.start), "end": _iso_ts(cal.end), "digest_hour_utc": cal.hour,
                     "days": len(cal.days), "first_day": cal.days[0].isoformat() if cal.days else None,
                     "last_day": cal.days[-1].isoformat() if cal.days else None,
                     "desk_window": cfg["window"]},
        "warnings": [w for w in meta.get("warnings") or () if isinstance(w, str)],
    }

    out.mkdir(parents=True, exist_ok=True)
    with (out / "outcomes.jsonl").open("w") as f:
        for row in scorer.oracle_outcomes():
            f.write(json.dumps(row, separators=(",", ":")) + "\n")
    (out / "report.json").write_text(json.dumps(scorer.report(death_detail), indent=1) + "\n")
    (out / "reward.json").write_text(json.dumps(reward, indent=1) + "\n")
    return reward


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="grade one checkpoint of a daily digest run")
    ap.add_argument("artifacts", nargs="?", default="/artifacts")
    ap.add_argument("out", nargs="?", default="/logs/verifier")
    ap.add_argument("--truth", default=None,
                    help=f"the truth directory (default: grade.json's truth.truth.mount, else {TRUTH_DIR})")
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
