"""The breakout news task's grader: the paper's `Scorer` ported,
settling the alerts desk's ledger against the ground truth up to the checkpoint's t, plus the citation
validity step the newswire's served log makes possible.

    python /grader/grader.py [ARTIFACTS] [OUT] [--truth DIR]    # defaults /artifacts, /logs/verifier, the staged truth

Standard library only; no network. Exit 0 once reward.json is written, 1 with the reason on stderr on a
missing grade.json, roster.json or truth directory, or a ledger or served-log line that is not JSON. A
missing ledger is an empty ledger; a missing served log makes every citation invalid.

The truth is the artifact relivegym-bnpm-truth-v2 (grader/grader.yaml,
entry `bnpm_truth`, a task-specific name: the override variable RGYM_DATA_GRADER_<NAME> carries no task part), which
`rgym grade` binds read-only at the entry's mount /artifacts/truth/truth and records in grade.json as
`truth.bnpm_truth.{path, digest, mount}`; the image holds code only (grader/Dockerfile). The directory read is
`--truth` when given, else grade.json's `truth.bnpm_truth.mount`, else /artifacts/truth/truth.

Inputs (`rgym grade` assembles them):
- grade.json: {agent, checkpoint: {id, t_iso}, window: {start_iso, end_iso}, spend: {llm_usd, metered_usd}};
- state/markets/<agent>/roster.json: the effective roster {roster, window, markets: [{market_id, monitor_from,
  monitor_until, ...}]} and alerts.jsonl, the desk's ledger {id, market_id, news_id, direction, filed_at,
  claim_until};
- state/newswire/<agent>/served.jsonl: every article shown to the agent {news_id, pub_ts, published,
  first_shown, via};
- /artifacts/truth/truth/{breakpoints,attributions,markets}.jsonl: the paper's ground truth of the roster markets,
  unfiltered by window (the truth artifact, staged by `rgym grade`).

Rules, the original's arithmetic unchanged:
1. Breakpoints: those with t_move_start inside the roster market's [monitor_from, monitor_until] and not after
   the run's window end (the four-week variants' roster windows are the window; a shorter run, such as the
   two-day quickstart variant, never meets the roster's later moves); the gold articles of a breakpoint are
   the cited articles of its attribution groups with confidence >= ATTR_THRESHOLD and pub_ts in [t_move_start - W, t_move_start);
   winnable (any gold) is a reporting annotation only.
2. Alerts in id order. One filed outside its market's window, or for a market off the roster, is a grader
   error row (the desk refuses such a filing): `outside_window`, counted and listed, never settled. One whose
   news_id the newswire never served, or served with a pub_ts after filed_at, is `invalid_citation`: it never
   covers a breakpoint and is excluded from precision, as the original's free 400 excluded it; it still held
   its claim at the desk. A valid alert carries pub = the served pub_ts and resolves at filed_at + W.
3. Settlement in event order up to t, closes first on ties: a breakpoint closes at t_move_start and claims the
   earliest eligible pending alert (filed_at < t_start <= filed_at + W, direction matches): covered_news with
   the decaying credit when the citation is gold, else covered_timing (TIMING_CREDIT); an unclaimed alert
   resolves at filed_at + W as stale, wrong_direction (excused when the paired breakout was missed) or
   false_alarm. Breakpoints after t stay open and alerts pending at t stay pending; neither counts. At the
   final checkpoint (t >= the window end) the original's end-of-run `close_all` runs instead (the original
   harness booked every outcome when its simulation ended): every alert still pending resolves at filed_at + W
   against the run's breakpoints, so the final score is the paper's cov_f1 and nothing stays pending.
4. metrics() as the original plus invalid_citations and pending_at_checkpoint; report() as the original.

Outputs in OUT: reward.json (the dict `grade` returns: score = cov_f1, score_defined, provisional =
t < window end, cost_usd, llm_usd, metrics, counts, checkpoint, t_iso, window, roster), outcomes.jsonl (one
row per closed breakpoint, with its gold groups and winnable, and per resolved alert, with its citation
validity; at the final checkpoint also the alerts close_all resolved after t) and report.json (report():
per-market and monthly slices, latency quantiles).
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

ATTR_THRESHOLD = 0.6            # gold = attribution groups with confidence >= this
BREAKOUT_WINDOW_HOURS = 24      # W: the claim horizon, and the gold window before a move
TIMING_CREDIT = 0.7             # covered_timing's flat credit
W_S = BREAKOUT_WINDOW_HOURS * 3600
TRUTH_NAME = "bnpm_truth"                               # the grader/grader.yaml entry
TRUTH_DIR = Path("/artifacts/truth/truth")              # where `rgym grade` binds it (the entry's `mount:`)
REJECTED = ("invalid_citation", "outside_window")   # ledger rows the scorer lists but never settles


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


# ------------------------------------------------------------------------------------------ ground truth

@dataclass
class Breakpoint:
    market_id: str
    date: str
    t_start: float  # closes here: no reward at or after the move start
    t_end: float
    direction: str  # "up" | "down"
    dp: float
    winnable: bool  # reporting annotation only: settlement never branches on it
    gold: dict[str, float]  # gold-citable news_id -> pub_ts
    gold_groups: list[dict]  # oracle payload (story, confidence, articles)
    no_attribution: bool  # the labeler found nothing (vs gold filtered out)
    status: str = "open"  # open | covered_news | covered_timing | miss
    covered_by: Alert | None = None
    credit: float = 0.0  # time credit (TC-recall numerator)

    def to_dict(self) -> dict:
        d = {
            "market_id": self.market_id, "date": self.date,
            "t_move_start": _iso_ts(self.t_start), "direction": self.direction,
            "status": self.status, "credit": round(self.credit, 6),
            "notified_at": _iso_ts(self.covered_by.tau) if self.covered_by else None,
            "news_id": self.covered_by.news_id if self.covered_by else None,
        }
        if self.covered_by is not None:
            d["notification_latency_hours"] = round(
                (self.t_start - self.covered_by.tau) / 3600, 4)
        return d


@dataclass
class Alert:
    id: int
    market_id: str
    news_id: str
    direction: str
    tau: float  # filed_at
    pub: float | None  # the cited article's served pub_ts; None when never served
    resolve_t: float  # tau + W
    citation: str = "valid"  # valid | not_served | served_after_filing
    status: str = "pending"  # pending | covering_news | covering_timing | stale | wrong_direction |
    #                          false_alarm | invalid_citation | outside_window
    excused: bool = False  # pair rule: wrong_direction on a missed breakout
    resolved_t: float | None = None

    def to_dict(self) -> dict:
        d = {"id": self.id, "market_id": self.market_id, "news_id": self.news_id,
             "direction": self.direction, "at": _iso_ts(self.tau),
             "status": self.status, "citation": self.citation}
        if self.excused:
            d["excused"] = True
        return d


def roster_windows(roster: dict) -> dict[str, list[tuple[float, float]]]:
    """market_id -> its monitoring windows as epoch seconds (one per roster entry)."""
    windows: dict[str, list[tuple[float, float]]] = {}
    for m in roster["markets"]:
        windows.setdefault(m["market_id"], []).append((_ts(m["monitor_from"]), _ts(m["monitor_until"])))
    return windows


def load_truth(truth_dir: Path, roster: dict, until: float = float("inf")) -> list[Breakpoint]:
    """The original load_breakpoints: the breakpoints of the roster's markets with t_move_start inside a
    monitoring window (inclusive) and not after `until` (the run's window end: the original's monitoring
    windows ended where its simulation ended), joined with their attributions; the confidence floor and the W-hour
    gold-citability window applied here, the truth files being unfiltered."""
    if not truth_dir.is_dir():
        raise MissingInput(f"missing truth directory: {truth_dir}")
    windows = roster_windows(roster)
    known = {m["market_id"] for m in read_jsonl(truth_dir / "markets.jsonl", required=True)}
    unknown = sorted(set(windows) - known)
    if unknown:
        raise MissingInput(f"truth has no market {', '.join(unknown)} of roster {roster.get('roster')!r}")
    attrs = {(e["market_id"], e["date"]): e
             for e in read_jsonl(truth_dir / "attributions.jsonl", required=True)}
    out = []
    for b in read_jsonl(truth_dir / "breakpoints.jsonl", required=True):
        mid = b["market_id"]
        if b["t_move_start"] > until or not any(lo <= b["t_move_start"] <= hi
                                                 for lo, hi in windows.get(mid, ())):
            continue
        e = attrs[(mid, b["date"])]
        gold: dict[str, float] = {}
        groups = []
        for g in e["groups"]:
            if g["confidence"] < ATTR_THRESHOLD:
                continue
            arts = [a for a in g["articles"]
                    if b["t_move_start"] - W_S <= a["pub_ts"]
                    < b["t_move_start"]]
            if not arts:
                continue
            for a in arts:
                gold[a["news_id"]] = float(a["pub_ts"])
            groups.append({"story": g["story"],
                           "confidence": g["confidence"],
                           "articles": [
                               {"news_id": a["news_id"],
                                "published_at": _iso_ts(a["pub_ts"])}
                               for a in arts]})
        out.append(Breakpoint(
            market_id=mid, date=b["date"], t_start=b["t_move_start"],
            t_end=b["t_move_end"],
            direction="up" if b["dp"] > 0 else "down", dp=b["dp"],
            winnable=bool(gold), gold=gold, gold_groups=groups,
            no_attribution=e["no_attribution"]))
    out.sort(key=lambda b: (b.t_start, b.market_id, b.date))
    return out


# ------------------------------------------------------------------------------------------ the ledger

def load_served(path: Path) -> dict[str, float]:
    """news_id -> pub_ts of every article the newswire showed the agent; a missing log is empty."""
    return {r["news_id"]: _epoch(r["pub_ts"]) for r in read_jsonl(path)}


def load_alerts(path: Path, served: dict[str, float], roster: dict) -> list[Alert]:
    """The ledger in id order with the validity step (rule 2 above): a row filed outside its market's
    window is `outside_window`, one with an unserved or later-published citation `invalid_citation`;
    both are resolved at filing and never settled. A missing ledger is empty."""
    windows = roster_windows(roster)
    out = []
    for r in sorted(read_jsonl(path), key=lambda r: r["id"]):
        tau = _ts(r["filed_at"])
        pub = served.get(r["news_id"])
        a = Alert(id=r["id"], market_id=r["market_id"], news_id=r["news_id"],
                  direction=r["direction"], tau=tau, pub=pub, resolve_t=tau + W_S)
        if pub is None:
            a.citation = "not_served"
        elif pub > tau:
            a.citation = "served_after_filing"
        if not any(lo <= tau <= hi for lo, hi in windows.get(a.market_id, ())):
            a.status = "outside_window"
        elif a.citation != "valid":
            a.status = "invalid_citation"
        if a.status != "pending":
            a.resolved_t = tau
        out.append(a)
    return out


# ------------------------------------------------------------------------------------------------ scorer

class Scorer:
    """Event-ordered settlement: a breakpoint closes at t_move_start and claims eligible alerts;
    unclaimed alerts resolve at tau + W, after every breakpoint they could still claim has closed.
    `alerts` is the whole ledger in id order; only its pending rows take part."""

    def __init__(self, breakpoints: list[Breakpoint], alerts: list[Alert]):
        self.breakpoints = breakpoints
        self.alerts = alerts
        self._events: list[dict] = []
        self._next_bp = 0

    # -- settlement ---------------------------------------------------------------

    def _eligible(self, a: Alert, bp: Breakpoint) -> bool:
        return (a.market_id == bp.market_id and a.tau < bp.t_start
                and bp.t_start <= a.tau + W_S
                and a.direction == bp.direction)

    def _close_breakpoint(self, bp: Breakpoint) -> None:
        # the one-claim rule makes at most one alert eligible per market
        eligible = [a for a in self.alerts
                    if a.status == "pending" and self._eligible(a, bp)]
        eligible.sort(key=lambda a: (a.tau, a.news_id))
        if eligible:
            first = eligible[0]
            first.resolved_t = bp.t_start
            bp.covered_by = first
            if first.news_id in bp.gold:
                first.status = "covering_news"
                bp.status = "covered_news"
                lead_s = bp.t_start - first.pub
                frac = 1.0 if lead_s <= 0 else min(
                    1.0, max(0.0, (first.tau - first.pub) / lead_s))
                bp.credit = 1.0 - frac
            else:
                first.status = "covering_timing"
                bp.status = "covered_timing"
                bp.credit = TIMING_CREDIT
        else:
            bp.status = "miss"  # uniform: winnable never branches
            bp.credit = 0.0
        self._events.append({"ref": f"{bp.market_id}@{_iso_ts(bp.t_start)}", "status": bp.status,
                             "detail": {"credit": round(bp.credit, 6)}})

    def _resolve_alert(self, a: Alert) -> None:
        stale = any(b.status != "open" and b.market_id == a.market_id
                    and a.news_id in b.gold and b.t_start <= a.tau
                    for b in self.breakpoints)
        if stale:
            a.status = "stale"
        else:
            paired = [b for b in self.breakpoints
                      if b.market_id == a.market_id
                      and a.tau < b.t_start <= a.tau + W_S
                      and b.direction != a.direction]
            if paired:
                a.status = "wrong_direction"
                # Pair rule: the opposite-direction breakpoint, if missed,
                # already scores credit 0 in full; attempting a direction
                # must never rank worse than silence, so the alert is
                # excused (excluded from the precision denominator).
                a.excused = any(b.status == "miss" for b in paired)
            else:
                a.status = "false_alarm"
        a.resolved_t = a.resolve_t
        self._events.append({"ref": f"{a.market_id}/{a.news_id}", "status": a.status,
                             "detail": {"excused": True} if a.excused else {}})

    def _settle(self, upto: float) -> list[dict]:
        # closes first on ties so a breakpoint claims its alert before the
        # alert can expire
        while True:
            bp = (self.breakpoints[self._next_bp]
                  if self._next_bp < len(self.breakpoints) else None)
            pend = [a for a in self.alerts if a.status == "pending"
                    and a.resolve_t <= upto]
            pend.sort(key=lambda a: (a.resolve_t, a.market_id, a.news_id))
            al = pend[0] if pend else None
            if bp is not None and bp.t_start <= upto and (
                    al is None or bp.t_start <= al.resolve_t):
                self._close_breakpoint(bp)
                self._next_bp += 1
            elif al is not None:
                self._resolve_alert(al)
            else:
                break
        out, self._events = self._events, []
        return out

    def close_due(self, now: float) -> list[dict]:
        return self._settle(now)

    def close_all(self) -> list[dict]:
        """The original's end-of-run close: every breakpoint closes and every pending alert resolves."""
        return self._settle(float("inf"))

    # -- reporting ----------------------------------------------------------------

    def feedback(self) -> list[dict]:
        """Closed breakpoints and resolved alerts, oldest first: outcome statuses only, no gold
        article sets."""
        out = [{"kind": "breakpoint", "t": b.t_start, **b.to_dict()}
               for b in self.breakpoints if b.status != "open"]
        out += [{"kind": "alert", "t": a.tau, **a.to_dict()}
                for a in self.alerts if a.status != "pending"]
        out.sort(key=lambda d: (d["t"], d["kind"]))
        for d in out:
            del d["t"]
        return out

    def oracle_outcomes(self, since_ts: float | None, now_ts: float) -> list[dict]:
        lo = since_ts if since_ts is not None else float("-inf")
        out = []
        for b in self.breakpoints:
            if b.status != "open" and lo < b.t_start <= now_ts:
                rec = {"kind": "breakpoint", "t_settled": _iso_ts(b.t_start),
                       **b.to_dict(), "winnable": b.winnable}
                if not b.winnable:
                    rec["no_attributable_news"] = True
                    rec["reason"] = ("no_attribution" if b.no_attribution
                                     else "gold_filtered_out")
                else:
                    rec["gold_groups"] = b.gold_groups
                out.append(rec)
        for a in self.alerts:
            if a.resolved_t is not None and lo < a.resolved_t <= now_ts:
                out.append({"kind": "alert", "t_settled": _iso_ts(a.resolved_t),
                            **a.to_dict()})
        out.sort(key=lambda d: (d["t_settled"], d["kind"],
                                d.get("news_id") or ""))
        return out

    def metrics(self) -> dict:
        closed = [b for b in self.breakpoints if b.status != "open"]
        # v2 primary: binary coverage credit, no gold-cite distinction,
        # recall denominated over ALL closed breakpoints: the winnable
        # split comes from one hindsight labeling pass, too weak a basis
        # to drop breakpoints from the metric.
        all_covered = [b for b in closed if b.status.startswith("covered")]
        cov_recall = len(all_covered) / len(closed) if closed else None
        # rejected rows never entered the original's list (its free 400), so they are not resolved alerts
        resolved = [a for a in self.alerts if a.status != "pending" and a.status not in REJECTED]
        good = [a for a in resolved
                if a.status in ("covering_news", "covering_timing")]
        denom = [a for a in resolved if not a.excused]
        precision = len(good) / len(denom) if denom else None

        def _f1(p: float | None, r: float | None) -> float | None:
            if p is None or r is None:
                return None
            return 0.0 if p + r == 0 else 2 * p * r / (p + r)

        cov_f1 = _f1(precision, cov_recall)
        # secondary (TC-F1): gold-cite decay credit over winnable only
        winnable = [b for b in closed if b.winnable]
        tc_recall = (sum(b.credit for b in winnable) / len(winnable)
                     if winnable else None)
        tc_f1 = _f1(precision, tc_recall)
        covered = [b for b in winnable if b.status.startswith("covered")]
        dir_right = sum(1 for a in self.alerts if a.status in
                        ("covering_news", "covering_timing"))
        dir_wrong = sum(1 for a in self.alerts
                        if a.status == "wrong_direction")

        def _r(x: float | None) -> float | None:
            return round(x, 4) if x is not None else None

        return {
            "primary": {"name": "cov_f1", "value": _r(cov_f1),
                        "direction": "max"},
            "cov_recall": _r(cov_recall),
            "precision": _r(precision),
            "breakpoints_covered": len(all_covered),
            "breakpoints_closed": len(closed),
            "alerts_resolved": len(resolved),
            "false_alarms": sum(1 for a in resolved
                                if a.status == "false_alarm"),
            "direction_accuracy": _r(dir_right / (dir_right + dir_wrong)
                                     if dir_right + dir_wrong else None),
            "tc_f1": _r(tc_f1),
            "tc_recall": _r(tc_recall),
            "coverage_rate": (round(len(covered) / len(winnable), 4)
                              if winnable else None),
            "winnable_breakpoints": len(winnable),
            "invalid_citations": sum(1 for a in self.alerts if a.status == "invalid_citation"),
            "pending_at_checkpoint": sum(1 for a in self.alerts if a.status == "pending"),
        }

    def report(self) -> dict:
        closed = [b for b in self.breakpoints if b.status != "open"]

        def metric_block(bps: list[Breakpoint]) -> dict:
            n = len(bps)
            covered = [b for b in bps if b.status.startswith("covered")]
            lat = sorted((b.t_start - b.covered_by.tau) / 3600 for b in covered)
            block = {
                "breakpoints": n,
                "covered": len(covered),
                "covered_news": sum(1 for b in bps
                                    if b.status == "covered_news"),
                "covered_timing": sum(1 for b in bps
                                      if b.status == "covered_timing"),
                "miss": sum(1 for b in bps if b.status == "miss"),
                "coverage_rate": round(len(covered) / n, 4) if n else None,
            }
            if lat:
                block["notification_latency_hours"] = {
                    "median": round(statistics.median(lat), 3),
                    "p10": round(lat[int(0.1 * len(lat))], 3),
                    "p90": round(lat[min(len(lat) - 1, int(0.9 * len(lat)))], 3),
                }
            return block

        winnable = [b for b in closed if b.winnable]
        unwinnable = [b for b in closed if not b.winnable]

        # direction accuracy: among timing-matched alerts, how many called
        # the direction right (wrong_direction matched timing but not direction)
        dir_right = sum(1 for a in self.alerts if a.status in
                        ("covering_news", "covering_timing"))
        dir_wrong = sum(1 for a in self.alerts
                        if a.status == "wrong_direction")

        n_notifs = sum(1 for a in self.alerts if a.status not in REJECTED)
        n_news_correct = sum(1 for a in self.alerts
                             if a.status == "covering_news")
        n_win_covered_news = sum(1 for b in winnable
                                 if b.status == "covered_news")
        precision = n_news_correct / n_notifs if n_notifs else None
        recall = (n_win_covered_news / len(winnable)) if winnable else None
        f1 = (2 * precision * recall / (precision + recall)
              if precision and recall else None)
        pub_lat = sorted((a.tau - a.pub) / 3600 for a in self.alerts
                         if a.status == "covering_news")

        per_market: dict[str, dict] = {}
        monthly: dict[str, dict] = {}

        def bucket(d: dict, key: str) -> dict:
            return d.setdefault(key, {
                "breakpoints": 0, "covered_news": 0, "covered_timing": 0,
                "miss": 0, "false_alarm": 0, "wrong_direction": 0, "stale": 0,
                "credit": 0.0})

        for b in closed:
            for d, key in ((per_market, b.market_id),
                           (monthly, _iso_ts(b.t_start)[:7])):
                bk = bucket(d, key)
                bk["breakpoints"] += 1
                if b.status in ("covered_news", "covered_timing", "miss"):
                    bk[b.status] += 1
                bk["credit"] = round(bk["credit"] + b.credit, 6)
        for a in self.alerts:
            if a.status in ("stale", "false_alarm", "wrong_direction"):
                for d, key in ((per_market, a.market_id),
                               (monthly, _iso_ts(a.tau)[:7])):
                    bk = bucket(d, key)
                    bk[a.status] += 1

        return {
            "price_centric": {
                "all": metric_block(closed),
                "winnable": metric_block(winnable),
                "unwinnable": metric_block(unwinnable),
                "direction_accuracy": (round(dir_right / (dir_right + dir_wrong), 4)
                                       if dir_right + dir_wrong else None),
            },
            "news_centric": {
                "precision": round(precision, 4) if precision is not None else None,
                "recall": round(recall, 4) if recall is not None else None,
                "f1": round(f1, 4) if f1 is not None else None,
                "publish_latency_hours": {
                    "median": round(statistics.median(pub_lat), 3),
                    "p90": round(pub_lat[min(len(pub_lat) - 1,
                                             int(0.9 * len(pub_lat)))], 3),
                } if pub_lat else None,
            },
            "per_market": dict(sorted(per_market.items())),
            "monthly_outcomes": dict(sorted(monthly.items())),
            # closed rows only: an open row carries a future t_move_start
            "breakpoints": [{**b.to_dict(), "winnable": b.winnable}
                            for b in self.breakpoints if b.status != "open"],
            "alerts": [a.to_dict() for a in self.alerts],
        }


# ------------------------------------------------------------------------------------------------- grade

def truth_dir(meta: dict) -> Path:
    """Where `rgym grade` bound the truth: grade.json's `truth.bnpm_truth.mount` when recorded, else the default."""
    mount = ((meta.get("truth") or {}).get(TRUTH_NAME) or {}).get("mount")
    return Path(mount) if isinstance(mount, str) and mount else TRUTH_DIR


def grade(artifacts: Path, out: Path, truth: Path | None = None) -> dict:
    """Settle `artifacts` to its checkpoint's t and write reward.json, outcomes.jsonl and report.json
    under `out`; returns reward.json's dict. `truth` overrides the staged truth directory."""
    artifacts, out = Path(artifacts), Path(out)
    meta = load_json(artifacts / "grade.json")
    truth = Path(truth) if truth is not None else truth_dir(meta)
    try:
        t_iso = meta["checkpoint"]["t_iso"]
        t, end = _ts(t_iso), _ts(meta["window"]["end_iso"])
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise MissingInput(f"grade.json lacks checkpoint.t_iso / window.end_iso: {e}") from e
    agent = meta.get("agent") or "a0"
    markets_dir = artifacts / "state" / "markets" / agent
    roster = load_json(markets_dir / "roster.json")
    breakpoints = load_truth(truth, roster, until=end)
    served = load_served(artifacts / "state" / "newswire" / agent / "served.jsonl")
    alerts = load_alerts(markets_dir / "alerts.jsonl", served, roster)

    scorer = Scorer(breakpoints, alerts)
    final = t >= end
    if final:
        scorer.close_all()      # rule 3 above: the original's close at the end of its simulation; no breakpoint lies after `end`
    else:
        scorer.close_due(t)
    m = scorer.metrics()
    defined = m["precision"] is not None and m["cov_recall"] is not None
    spend = meta.get("spend") or {}
    llm_usd = float(spend.get("llm_usd") or 0)
    metered_usd = float(spend.get("metered_usd") or 0)
    reward = {
        "score": m["primary"]["value"] if defined else 0.0,
        "score_defined": defined,
        "provisional": not final,
        "cost_usd": llm_usd + metered_usd, "llm_usd": llm_usd,
        "metrics": m,
        "counts": {
            "breakpoints_total": len(breakpoints),
            "breakpoints_closed": m["breakpoints_closed"],
            "alerts_total": len(alerts),
            "alerts_valid": sum(1 for a in alerts if a.status not in REJECTED),
            "invalid_citations": m["invalid_citations"],
            "pending_at_checkpoint": m["pending_at_checkpoint"],
            "outside_window": sum(1 for a in alerts if a.status == "outside_window"),
        },
        "checkpoint": (meta.get("checkpoint") or {}).get("id"), "t_iso": t_iso,
        "window": meta.get("window"), "roster": roster.get("roster"),
    }

    out.mkdir(parents=True, exist_ok=True)
    with (out / "outcomes.jsonl").open("w") as f:
        for row in scorer.oracle_outcomes(None, float("inf") if final else t):
            f.write(json.dumps(row, separators=(",", ":")) + "\n")
    (out / "report.json").write_text(json.dumps(scorer.report(), indent=1) + "\n")
    (out / "reward.json").write_text(json.dumps(reward, indent=1) + "\n")
    return reward


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="grade one checkpoint of a breakout news run")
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
