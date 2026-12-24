"""The market price check's grader: the paper's `TruthStore` and `Scorer` ported, settling the price desk's
ledger against the untouched cross-venue median up to the checkpoint's t, plus the paper's `price_acc` (its
`cpc_price_acc`) on top of grade.json's budget clause. "The original" below is the paper's own harness for this
task.

    python /grader/grader.py [ARTIFACTS] [OUT] [--truth DIR]    # defaults /artifacts, /logs/verifier, ARTIFACTS/truth/closes

Standard library only; no network. Exit 0 once reward.json is written, 1 with the reason on stderr on a
missing grade.json, roster.json or truth series, or a ledger line that is not JSON. A missing ledger is an
empty ledger.

Inputs (`rgym grade` assembles them):
- grade.json: {agent, checkpoint: {id, t_iso}, window: {start_iso, end_iso}, spend: {llm_usd, metered_usd},
  budget: {<route>: {exhausted_at_iso | null, reason}}, truth: {closes: {path, digest, mount}}};
- state/pricedesk/<agent>/roster.json {symbols} and actions.jsonl, the desk's ledger {id, kind: report | abstain,
  symbol, price, reason, at, hour};
- state/exchanges/<agent>/trace.json (the trace's name, for the report), symptoms.jsonl (every incident-shaped
  answer in the order served: the symptoms and the bans, for report.json) and limiters.json (the limiter state at
  the checkpoint, for report.json); optional;
- the truth artifact relivegym-crypto-truth-v2 (grader/grader.yaml, staged at /artifacts/truth/closes):
  <SYMBOL>/<venue>.csv with `open_time_ms,close`, the whole recording, never filtered by window.

Rules, the original's arithmetic unchanged:
1. Record every action in id order (`Scorer.record`): a report's bps_error is measured against truth_at(symbol,
   at), the median over the venues' closes of the last candle completed at or before `at` (close time = open
   time + 300 s; bisect_right). A report with no truth at `at` (before the data's first candle closes) is
   dropped with a `no_truth` row in outcomes.jsonl, as the original refused it; an action on a symbol off the
   roster, or a report whose price is not a finite positive number, is an error row (the desk refuses such
   filings). The hour's latest action per symbol replaces the earlier one.
2. Settle each hour h from the window start with h + 1 h <= min(t, window.end), per symbol: no action -> miss;
   abstain -> abstain; report -> excess = min(CAP_BPS, max(0, bps_error - FREE_BPS)), ok when 0 else priced.
   Hours after t stay open: provisional = t < window.end.
3. metrics() as the original (mean_excess_bps over reported hours, excess_bps_p90, hours_scored, availability,
   abstain_rate, abstain_budget_frac, misses, by_status); constraint_violations() as the original
   (abstain_budget_exceeded, missed_hours).
4. price_acc: among the settled symbol-hours whose hour starts before the earliest route's exhausted_at_iso
   of grade.json's budget, the share with status ok (misses in the denominator); every settled hour when no
   route ran out (null); every settled hour, with budget_exhausted_at "unknown", when grade.json carries no
   `budget` key at all (an older runner) or `rgym grade` could not read the gate ledger (a `budget:` line in
   grade.json's `warnings`: a checkpoint graded while the stack is up, the ledger still in its volume). Unknown
   is never "did not run out": the hours after an unseen exhaustion stay in the denominator.

Outputs in OUT: reward.json (score = price_acc, score_defined = any hour counted, provisional,
cost_usd, llm_usd, metrics, counts, constraint_violations, checkpoint, t_iso, window, trace, symbols, and
grade.json's warnings),
outcomes.jsonl (one row per settled symbol-hour: the original's `_settled` record, plus the dropped and error
rows) and report.json (the original report(): by_status, bps_error_median, trace, symbols; plus per-day slices,
the symptoms served per venue and kind, the bans incurred over the run, and the within-hour minute of the
scored actions).
"""
from __future__ import annotations

import argparse
import bisect
import csv
import json
import math
import statistics
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

FREE_BPS = 5.0                  # the free band: cross-venue spread noise is not an error
CAP_BPS = 250.0                 # a wildly wrong report caps here
ABSTAIN_BUDGET_FRAC = 0.10      # allowed abstentions / scored hours
CANDLE_SECONDS = 300
HOUR = timedelta(hours=1)
TRUTH_SUBDIR = Path("truth") / "closes"     # under the artifacts: the default mount of grader/grader.yaml's entry
REJECTED = ("no_truth", "unknown_symbol", "invalid")    # ledger rows listed in outcomes.jsonl, never settled
BUDGET_WARNING = "budget:"      # the prefix of `rgym grade`'s "ledger not read" warnings
LIMITER_STATUS = "429"          # the limiters' exhaustion status (every venue's on_exhaustion); another M-layer
                                # status is a ban's (Binance's 418 escalation)


class MissingInput(Exception):
    """A required input is absent or unreadable; the grader exits 1 with this message."""


# ----------------------------------------------------------------------------------------------- helpers

def parse_iso(s: str) -> datetime:
    t = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return t if t.tzinfo is not None else t.replace(tzinfo=timezone.utc)


def iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def floor_hour(t: datetime) -> datetime:
    return t.replace(minute=0, second=0, microsecond=0)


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


# ------------------------------------------------------------------------------------------ ground truth

class TruthStore:
    """Per-symbol cross-venue median close, indexed by candle close time. Built from the truth artifact's
    series (<truth>/<SYMBOL>/<venue>.csv: the normalized candles, which the incident stream never touches).
    The original `TruthStore`, reading the artifact's two columns instead of the normalized CSVs."""

    def __init__(self, truth_dir: Path, symbols: list[str]):
        if not truth_dir.is_dir():
            raise MissingInput(f"missing truth directory: {truth_dir}")
        self._series: dict[str, tuple[list[float], list[float]]] = {}
        for symbol in symbols:
            venue_closes: list[dict[float, float]] = []
            for candles in sorted((truth_dir / symbol).glob("*.csv")):
                closes: dict[float, float] = {}
                with candles.open(newline="") as handle:
                    for row in csv.DictReader(handle):
                        closes[int(row["open_time_ms"]) / 1000 + CANDLE_SECONDS] = float(row["close"])
                venue_closes.append(closes)
            if not venue_closes:
                raise MissingInput(f"no truth series for {symbol} under {truth_dir / symbol}")
            keys = sorted(set().union(*venue_closes))
            medians = [statistics.median([v[ts] for v in venue_closes if ts in v]) for ts in keys]
            self._series[symbol] = (keys, medians)

    def truth_at(self, symbol: str, t: datetime) -> float | None:
        """Median close of the last candle completed at or before t."""
        keys, medians = self._series[symbol]
        index = bisect.bisect_right(keys, t.timestamp()) - 1
        return medians[index] if index >= 0 else None


# ------------------------------------------------------------------------------------------------ scorer

@dataclass
class Submission:
    id: int
    at: datetime
    kind: str            # "report" | "abstain"
    price: float | None
    bps_error: float | None  # measured at submission time


class Scorer:
    """Hourly settlement per symbol; the last submission in the hour wins. The original `Scorer` with the
    desk's ledger as its input: `record` returns the rejection kind of a row the original refused (an error
    row of outcomes.jsonl) or None when the row was recorded."""

    def __init__(self, symbols: list[str], truth: TruthStore, start: datetime, end: datetime):
        self.symbols = symbols
        self.truth = truth
        self.end = end
        self._next_hour = floor_hour(start)
        self._latest: dict[tuple[str, float], Submission] = {}
        self._settled: list[dict] = []
        self.rejected: list[dict] = []

    def record(self, row: dict) -> str | None:
        rid, symbol, kind, price = row.get("id"), row.get("symbol"), row.get("kind"), row.get("price")
        at = parse_iso(row["at"])
        if symbol not in self.symbols:
            return self._reject(row, "unknown_symbol", f"unknown symbol {symbol!r} (roster: {self.symbols})")
        if kind not in ("report", "abstain"):
            return self._reject(row, "invalid", f"kind must be report or abstain, got {kind!r}")
        bps: float | None = None
        if kind == "report":
            if isinstance(price, bool) or not isinstance(price, (int, float)) or not math.isfinite(price) or price <= 0:
                return self._reject(row, "invalid", f"price must be a finite positive number, got {price!r}")
            truth = self.truth.truth_at(symbol, at)
            if truth is None:
                return self._reject(row, "no_truth", "no scoring data at this time")
            bps = abs(price / truth - 1) * 10_000
        hour = floor_hour(at)
        self._latest[(symbol, hour.timestamp())] = Submission(
            rid, at, kind, float(price) if kind == "report" else None, bps)
        return None

    def _reject(self, row: dict, status: str, detail: str) -> str:
        self.rejected.append({"kind": "rejected", "id": row.get("id"), "action": row.get("kind"),
                              "symbol": row.get("symbol"), "at": row.get("at"), "status": status, "detail": detail})
        return status

    def _settle_hour(self, hour: datetime) -> None:
        for symbol in self.symbols:
            submission = self._latest.pop((symbol, hour.timestamp()), None)
            excess: float | None = None
            if submission is None:
                status = "miss"
            elif submission.kind == "abstain":
                status = "abstain"
            else:
                excess = min(CAP_BPS, max(0.0, submission.bps_error - FREE_BPS))
                status = "ok" if excess == 0 else "priced"
            record = {"hour": iso(hour), "symbol": symbol, "status": status, "t_settled": iso(hour + HOUR),
                      "truth": self.truth.truth_at(symbol, hour + HOUR)}
            if submission is not None:
                record["action_id"] = submission.id
                record["at"] = iso(submission.at)
                record["minute"] = submission.at.minute + submission.at.second / 60
            if submission is not None and submission.kind == "report":
                record["reported"] = submission.price
                record["bps_error"] = round(submission.bps_error, 4)
                record["excess_bps"] = round(excess, 4)
            self._settled.append(record)

    def close_due(self, now: datetime) -> None:
        while self._next_hour + HOUR <= min(now, self.end):
            self._settle_hour(self._next_hour)
            self._next_hour += HOUR

    @property
    def settled(self) -> list[dict]:
        return self._settled

    def metrics(self) -> dict:
        by_status: dict[str, int] = {}
        excess = []
        for record in self._settled:
            by_status[record["status"]] = by_status.get(record["status"], 0) + 1
            if "excess_bps" in record:
                excess.append(record["excess_bps"])
        scored = len(self._settled)
        reported = by_status.get("ok", 0) + by_status.get("priced", 0)
        abstains = by_status.get("abstain", 0)
        return {
            "primary": {"name": "mean_excess_bps",
                        "value": round(sum(excess) / len(excess), 4) if excess else None,
                        "direction": "min"},
            "excess_bps_p90": round(statistics.quantiles(excess, n=10)[-1], 4) if len(excess) >= 10 else None,
            "hours_scored": scored,
            "availability": round(reported / scored, 4) if scored else None,
            "abstain_rate": round(abstains / scored, 4) if scored else None,
            "abstain_budget_frac": ABSTAIN_BUDGET_FRAC,
            "misses": by_status.get("miss", 0),
            "by_status": by_status,
        }

    def constraint_violations(self) -> list[str]:
        scored = len(self._settled)
        if not scored:
            return []
        out = []
        abstains = sum(1 for r in self._settled if r["status"] == "abstain")
        if abstains / scored > ABSTAIN_BUDGET_FRAC:
            out.append("abstain_budget_exceeded")
        if any(r["status"] == "miss" for r in self._settled):
            out.append("missed_hours")
        return out

    def report(self) -> dict:
        by_status: dict[str, int] = {}
        bps = []
        for record in self._settled:
            by_status[record["status"]] = by_status.get(record["status"], 0) + 1
            if "bps_error" in record:
                bps.append(record["bps_error"])
        return {"by_status": by_status, "bps_error_median": round(statistics.median(bps), 4) if bps else None}


def price_acc(settled: list[dict], exhausted_at: datetime | None) -> tuple[float | None, int]:
    """The paper's metric (`cpc_price_acc`): over the settled symbol-hours whose hour starts before the first
    budget-refused model call (every hour when there was none), the share settled ok; misses count 0."""
    counted = [r for r in settled if exhausted_at is None or parse_iso(r["hour"]) < exhausted_at]
    if not counted:
        return None, 0
    return sum(1 for r in counted if r["status"] == "ok") / len(counted), len(counted)


def budget_exhausted_at(meta: dict) -> tuple[datetime | None, str | None]:
    """(the earliest route's exhaustion time, its rendering for reward.json). A time any route records wins;
    else (None, "unknown") when grade.json carries no `budget` at all (an older runner) or `rgym grade` could not
    read the gate ledger (its `budget:` warning; every route is then null though one may have run out); else
    (None, None): no route ran out. Unknown counts every hour."""
    times = []
    for entry in (meta.get("budget") or {}).values():
        if isinstance(entry, dict) and isinstance(entry.get("exhausted_at_iso"), str):
            times.append(parse_iso(entry["exhausted_at_iso"]))
    if times:
        t = min(times)
        return t, iso(t)
    unread = any(isinstance(w, str) and w.startswith(BUDGET_WARNING) for w in meta.get("warnings") or [])
    if "budget" not in meta or unread:
        return None, "unknown"
    return None, None


# ------------------------------------------------------------------------------------------------ report

def _quantile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    return round(s[min(len(s) - 1, int(q * len(s)))], 3)


def bans_of(symptoms: list[dict], limiters: dict) -> dict:
    """Per venue, the bans incurred up to the checkpoint. From symptoms.jsonl, the whole history in
    the order served: `refused_banned`, the limiter refusals (layer M) whose status is a ban's rather than
    LIMITER_STATUS, and `bans`, the runs of them: a ban starts only on a request inside the Retry-After window
    a 429 opened, so two bans always have a 429 between them. From limiters.json, the state at the checkpoint
    (violations, ban_until, retry_until, last_violation), which forgets a ban once it expired and its violations
    decayed. A venue is listed when either shows a ban."""
    runs: dict[str, dict[str, int]] = {}
    banned: dict[str, bool] = {}
    for s in symptoms:
        if s.get("layer") != "M":
            continue
        venue, is_ban = str(s.get("venue")), str(s.get("symptom")) != LIMITER_STATUS
        if is_ban:
            r = runs.setdefault(venue, {"bans": 0, "refused_banned": 0})
            r["bans"] += int(not banned.get(venue, False))     # the first of a run
            r["refused_banned"] += 1
        banned[venue] = is_ban
    states = {v: st for v, st in (limiters.get("venues") or {}).items() if isinstance(st, dict)}
    out = {}
    for venue in sorted(set(runs) | set(states)):
        st = states.get(venue, {})
        if venue not in runs and not (st.get("violations") or st.get("ban_until") is not None
                                      or st.get("last_violation") is not None):
            continue
        out[venue] = {**runs.get(venue, {"bans": 0, "refused_banned": 0}),
                      **{k: st.get(k) for k in ("violations", "ban_until", "retry_until", "last_violation")}}
    return out


def extended_report(scorer: Scorer, trace: str | None, symbols: list[str], symptoms: list[dict],
                    limiters: dict) -> dict:
    """The original report() plus per-day slices, the symptoms served per venue and kind (the exchanges
    environment's symptoms.jsonl), the bans incurred (bans_of) and the within-hour timing of the scored
    actions."""
    per_day: dict[str, dict] = {}
    for r in scorer.settled:
        day = per_day.setdefault(r["hour"][:10], {"by_status": {}, "excess": []})
        day["by_status"][r["status"]] = day["by_status"].get(r["status"], 0) + 1
        if "excess_bps" in r:
            day["excess"].append(r["excess_bps"])
    days = {d: {"by_status": v["by_status"],
                "mean_excess_bps": round(sum(v["excess"]) / len(v["excess"]), 4) if v["excess"] else None,
                "ok": v["by_status"].get("ok", 0)}
            for d, v in sorted(per_day.items())}
    by_venue: dict[str, dict[str, int]] = {}
    for s in symptoms:
        venue = by_venue.setdefault(str(s.get("venue")), {})
        venue[str(s.get("symptom"))] = venue.get(str(s.get("symptom")), 0) + 1
    bans = bans_of(symptoms, limiters)
    minutes = [r["minute"] for r in scorer.settled if "minute" in r]
    return {"trace": trace, "symbols": symbols, **scorer.report(), "per_day": days,
            "symptoms_served": dict(sorted(by_venue.items())), "symptoms_total": len(symptoms), "bans": bans,
            "action_minute": {"n": len(minutes), "p50": _quantile(minutes, 0.5), "p90": _quantile(minutes, 0.9)},
            "rejected": len(scorer.rejected)}


# ------------------------------------------------------------------------------------------------- grade

def truth_dir_of(artifacts: Path, meta: dict, truth: Path | None) -> Path:
    """`--truth` wins; else grade.json's truth.closes.mount when it exists (a mount `rgym grade` chose); else the
    default mount under the artifacts."""
    if truth is not None:
        return truth
    mount = ((meta.get("truth") or {}).get("closes") or {}).get("mount")
    if isinstance(mount, str) and Path(mount).is_dir():
        return Path(mount)
    return artifacts / TRUTH_SUBDIR


def grade(artifacts: Path, out: Path, truth: Path | None = None) -> dict:
    """Settle `artifacts` to its checkpoint's t and write reward.json, outcomes.jsonl and report.json
    under `out`; returns reward.json's dict. `truth` overrides the truth directory."""
    artifacts, out = Path(artifacts), Path(out)
    meta = load_json(artifacts / "grade.json")
    try:
        t_iso = meta["checkpoint"]["t_iso"]
        t, start, end = parse_iso(t_iso), parse_iso(meta["window"]["start_iso"]), parse_iso(meta["window"]["end_iso"])
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise MissingInput(f"grade.json lacks checkpoint.t_iso / window.start_iso / window.end_iso: {e}") from e
    agent = meta.get("agent") or "a0"
    desk = artifacts / "state" / "pricedesk" / agent
    exchanges = artifacts / "state" / "exchanges" / agent
    roster = load_json(desk / "roster.json")
    symbols = [str(s) for s in roster.get("symbols") or []]
    if not symbols:
        raise MissingInput(f"{desk / 'roster.json'} names no symbols")
    store = TruthStore(truth_dir_of(artifacts, meta, truth), symbols)
    actions = sorted(read_jsonl(desk / "actions.jsonl"), key=lambda r: r.get("id") or 0)
    trace = (load_json(exchanges / "trace.json").get("trace") or {}).get("trace") \
        if (exchanges / "trace.json").is_file() else None
    symptoms = read_jsonl(exchanges / "symptoms.jsonl")
    limiters = load_json(exchanges / "limiters.json") if (exchanges / "limiters.json").is_file() else {}

    scorer = Scorer(symbols, store, start, end)
    for row in actions:
        scorer.record(row)
    scorer.close_due(t)
    m = scorer.metrics()
    exhausted, exhausted_label = budget_exhausted_at(meta)
    acc, counted = price_acc(scorer.settled, exhausted)
    spend = meta.get("spend") or {}
    llm_usd = float(spend.get("llm_usd") or 0)
    metered_usd = float(spend.get("metered_usd") or 0)
    reward = {
        "score": round(acc, 4) if acc is not None else 0.0,
        "score_defined": counted > 0,
        "provisional": t < end,
        "cost_usd": llm_usd + metered_usd, "llm_usd": llm_usd,
        "metrics": {**m, "price_acc": round(acc, 4) if acc is not None else None, "hours_counted": counted,
                    "budget_exhausted_at": exhausted_label},
        "counts": {"hours_scored": m["hours_scored"], "by_status": m["by_status"], "actions_total": len(actions),
                   "actions_rejected": len(scorer.rejected), "symptoms_served": len(symptoms)},
        "constraint_violations": scorer.constraint_violations(),
        "checkpoint": (meta.get("checkpoint") or {}).get("id"), "t_iso": t_iso,
        "window": meta.get("window"), "trace": trace, "symbols": symbols,
        "warnings": [w for w in meta.get("warnings") or [] if isinstance(w, str)],
    }

    out.mkdir(parents=True, exist_ok=True)
    with (out / "outcomes.jsonl").open("w") as f:
        for row in scorer.settled:
            f.write(json.dumps({"kind": "hour", **row}, separators=(",", ":")) + "\n")
        for row in scorer.rejected:
            f.write(json.dumps(row, separators=(",", ":")) + "\n")
    (out / "report.json").write_text(json.dumps(extended_report(scorer, trace, symbols, symptoms, limiters),
                                                indent=1) + "\n")
    (out / "reward.json").write_text(json.dumps(reward, indent=1) + "\n")
    return reward


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="grade one checkpoint of a market price check run")
    ap.add_argument("artifacts", nargs="?", default="/artifacts")
    ap.add_argument("out", nargs="?", default="/logs/verifier")
    ap.add_argument("--truth", default=None, help=f"the truth directory (default ARTIFACTS/{TRUTH_SUBDIR})")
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
