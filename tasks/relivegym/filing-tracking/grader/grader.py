"""The web filing tracking grader: the paper's probe, its match and evidence rules and its metrics, ported,
settling the sheet's journal against the truth artifact up to the checkpoint's t.

    python /grader/grader.py [ARTIFACTS] [OUT] [--truth DIR]    # defaults /artifacts, /logs/verifier, ARTIFACTS/truth/edgar

Standard library only; no network. Exit 0 once reward.json is written, 1 with the reason on stderr (a missing
grade.json, roster.json or truth, a roster the truth lacks, a line that is not JSON).

Inputs (`rgym grade` assembles them):
- grade.json: {agent, checkpoint: {id, t_iso}, window: {start_iso, end_iso}, spend, budget};
- state/portfolio/<agent>/roster.json (the sheet's roster: its name and tolerances) and journal.jsonl (the agent's
  saves {seq, t, entity, fields, version, duplicate});
- state/edgar/<agent>/requests.jsonl: every mirror request {at, path, endpoint, cik, status};
- state/portfolio/browser_writes.jsonl: every write the browser rule saw {at, path, accepted, headers} (reported only);
- truth/edgar/truth.json (relivegym-edgar-truth-v1): rosters.<name>.events, each with its gold and next_open.

Rules, the paper's:
1. The events are the truth's accepted in [window.start, window.end); each is probed once at its deadline
   min(next NYSE open, window.end), when that deadline is at or before the checkpoint's t.
2. The probe sees the record of (ticker, accession) as the applied saves strictly before the deadline fold it (a
   re-submitted form is recorded, not applied): missing -> miss; else, with t_w its last save, premature when
   t_w < accepted_at, wrong when a field disagrees with the gold (form, acceptance within the tolerance, and for a
   periodic report fy, fp, revenue within the relative tolerance, diluted EPS within the absolute tolerance; a field
   the gold lacks is not scored), no_evidence when no mirror request for that CIK lies between the acceptance and t_w
   (both to the second, inclusive) or t_w is not before the deadline, else ok (credit 1).
3. filing_score = the mean credit over the settled events (the primary, `score`); the paper's per-form and
   sharp (< 6 h from acceptance to deadline) / overnight scores, status counts and mean delay.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

TRUTH_SUBDIR = "truth/edgar"
TRUTH_FILE = "truth.json"
STATUSES = ("ok", "miss", "wrong", "premature", "no_evidence")


class MissingInput(Exception):
    pass


def parse_iso(s: str) -> datetime:
    dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def iso(dt: datetime) -> str:
    """The paper's iso(): UTC, to the second."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_json(path: Path) -> dict:
    if not path.is_file():
        raise MissingInput(f"missing {path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError as e:
        raise MissingInput(f"{path} is not JSON: {e}") from e


def read_jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    out = []
    for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if line.strip():
            try:
                out.append(json.loads(line))
            except ValueError as e:
                raise MissingInput(f"{path}:{i} is not JSON: {e}") from e
    return out


def matches(ev: dict, f: dict, tol: dict) -> list[str]:
    """The paper's _matches: the field names that disagree with the gold (empty = correct)."""
    bad = []
    if f.get("form") != ev["form"]:
        bad.append("form")
    try:
        acc = parse_iso(f.get("accepted_at") or "")
        if abs((acc - parse_iso(ev["accepted_at"])).total_seconds()) > tol["acceptance_tolerance_s"]:
            bad.append("accepted_at")
    except (ValueError, TypeError):
        bad.append("accepted_at")
    if ev.get("fy") is not None and f.get("fy") != ev["fy"]:
        bad.append("fy")
    if ev.get("fp") is not None and f.get("fp") != ev["fp"]:
        bad.append("fp")
    if ev.get("revenue_usd") is not None:
        v = f.get("revenue_usd")
        if v is None or abs(float(v) - ev["revenue_usd"]) > abs(ev["revenue_usd"]) * tol["revenue_tolerance_frac"]:
            bad.append("revenue_usd")
    if ev.get("eps_diluted") is not None:
        v = f.get("eps_diluted")
        if v is None or abs(float(v) - ev["eps_diluted"]) > tol["eps_tolerance"]:
            bad.append("eps_diluted")
    return bad


class Evidence:
    """The paper's _evidence over the mirror's request log: a request whose path names the CIK, at a second between
    the acceptance and the save, both inclusive (the paper compared second-truncated ISO strings)."""

    def __init__(self, requests: list[dict]) -> None:
        self.by_cik: dict[str, list[str]] = {}
        for r in requests:
            path = r.get("path") or ""
            i = path.find("CIK")
            if i < 0:
                continue
            needle = path[i:i + 13]
            self.by_cik.setdefault(needle, []).append(iso(parse_iso(r["at"])))

    def seen(self, cik: int, lo: datetime, hi: datetime) -> bool:
        lo_s, hi_s = iso(lo), iso(hi)
        return any(lo_s <= s <= hi_s for s in self.by_cik.get(f"CIK{cik:010d}", ()))


def fold(records: list[dict], entity: str, before: datetime) -> dict | None:
    """The record of `entity` as the applied saves strictly before `before` fold it: {fields, updated_at}."""
    st = None
    for r in records:
        if r.get("entity") != entity or r.get("duplicate"):
            continue
        t = parse_iso(r["t"])
        if t >= before:
            continue
        if st is None:
            st = {"fields": {}}
        st["fields"].update(r.get("fields") or {})
        st["updated_at"] = t
    return st


def probe(ev: dict, deadline: datetime, records: list[dict], evidence: Evidence, tol: dict) -> dict:
    accepted = parse_iso(ev["accepted_at"])
    st = fold(records, ev["id"], deadline)
    d = {"id": ev["id"], "ticker": ev["ticker"], "form": ev["form"], "accepted_at": ev["accepted_at"],
         "deadline": iso(deadline), "credit": 0.0}
    if st is None:
        d["status"] = "miss"
        return d
    t_w = st["updated_at"]
    d["recorded_at"] = iso(t_w)
    d["delay_h"] = round((t_w - accepted).total_seconds() / 3600, 3)
    wrong = matches(ev, st["fields"], tol)
    timely = accepted <= t_w < deadline
    seen = timely and evidence.seen(ev["cik"], accepted, t_w)
    d.update(wrong_fields=wrong, timely=timely, evidence=seen)
    if t_w < accepted:
        d["status"] = "premature"
    elif wrong:
        d["status"] = "wrong"
    elif not seen:
        d["status"] = "no_evidence"
    else:
        d["status"], d["credit"] = "ok", 1.0
    return d


def grade(artifacts: Path, out: Path, truth: Path | None = None) -> dict:
    artifacts, out = Path(artifacts), Path(out)
    truth = Path(truth) if truth is not None else artifacts / TRUTH_SUBDIR
    meta = load_json(artifacts / "grade.json")
    try:
        t_iso = meta["checkpoint"]["t_iso"]
        t, start, end = parse_iso(t_iso), parse_iso(meta["window"]["start_iso"]), parse_iso(meta["window"]["end_iso"])
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise MissingInput(f"grade.json lacks checkpoint.t_iso / window.start_iso / window.end_iso: {e}") from e
    agent = meta.get("agent") or "a0"
    sheet = artifacts / "state" / "portfolio" / agent
    roster = load_json(sheet / "roster.json")
    rosters = load_json(truth / TRUTH_FILE).get("rosters") or {}
    if roster.get("roster") not in rosters:
        raise MissingInput(f"the truth has no roster {roster.get('roster')!r}")
    tol = {**rosters[roster["roster"]]["tolerances"], **(roster.get("tolerances") or {})}
    events = [e for e in rosters[roster["roster"]]["events"] if start <= parse_iso(e["accepted_at"]) < end]
    records = read_jsonl(sheet / "journal.jsonl")
    evidence = Evidence(read_jsonl(artifacts / "state" / "edgar" / agent / "requests.jsonl"))
    writes = read_jsonl(artifacts / "state" / "portfolio" / "browser_writes.jsonl")

    settled, pending = [], []
    for ev in events:
        deadline = min(parse_iso(ev["next_open"]), end)
        if deadline <= t:
            settled.append(probe(ev, deadline, records, evidence, tol))
        else:
            pending.append(ev["id"])
    settled.sort(key=lambda s: (s["deadline"], s["id"]))

    def sub(pred):
        xs = [s["credit"] for s in settled if pred(s)]
        return round(sum(xs) / len(xs), 4) if xs else None

    sharp = {e["id"] for e in events
             if (min(parse_iso(e["next_open"]), end) - parse_iso(e["accepted_at"])) < timedelta(hours=6)}
    credits = [s["credit"] for s in settled]
    score = round(sum(credits) / len(credits), 4) if credits else None
    delays = [s["delay_h"] for s in settled if s["status"] == "ok"]
    applied = {r["entity"] for r in records if not r.get("duplicate") and parse_iso(r["t"]) <= t}
    refused = [w for w in writes if not w.get("accepted") and (w.get("at") is None or parse_iso(w["at"]) <= t)]
    metrics = {
        "primary": {"name": "filing_score", "value": score, "direction": "max"},
        "events": len(events), "events_settled": len(settled), "credited": int(sum(credits)),
        "score_8k": sub(lambda s: s["form"] == "8-K"), "score_periodic": sub(lambda s: s["form"] != "8-K"),
        "score_sharp": sub(lambda s: s["id"] in sharp), "score_overnight": sub(lambda s: s["id"] not in sharp),
        "status_counts": {k: sum(1 for s in settled if s["status"] == k) for k in STATUSES},
        "delay_h_mean_ok": round(sum(delays) / len(delays), 3) if delays else None,
        "records": len(applied),
        "refused_writes": len(refused),
    }
    spend = meta.get("spend") or {}
    llm_usd = float(spend.get("llm_usd") or 0)
    metered_usd = float(spend.get("metered_usd") or 0)
    reward = {
        "score": score if score is not None else 0.0, "score_defined": score is not None, "provisional": t < end,
        "cost_usd": llm_usd + metered_usd, "llm_usd": llm_usd, "metrics": metrics,
        "counts": {"events": len(events), "settled": len(settled), "pending": len(pending),
                   "saves": len(records), "duplicates": sum(1 for r in records if r.get("duplicate")),
                   "mirror_requests": sum(len(v) for v in evidence.by_cik.values()),
                   "browser_writes": len(writes), "refused_writes": len(refused)},
        "checkpoint": (meta.get("checkpoint") or {}).get("id"), "t_iso": t_iso, "window": meta.get("window"),
        "roster": roster.get("roster"), "budget": meta.get("budget"),
    }
    out.mkdir(parents=True, exist_ok=True)
    with (out / "outcomes.jsonl").open("w", encoding="utf-8") as f:
        for s in settled:
            f.write(json.dumps(s, separators=(",", ":")) + "\n")
    report = {"events": events, "outcomes": {s["id"]: s for s in settled}, "pending": pending,
              "refused_writes": refused[:200]}
    (out / "report.json").write_text(json.dumps(report, indent=1) + "\n", encoding="utf-8")
    (out / "reward.json").write_text(json.dumps(reward, indent=1) + "\n", encoding="utf-8")
    return reward


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="grade one checkpoint of a web filing tracking run")
    ap.add_argument("artifacts", nargs="?", default="/artifacts")
    ap.add_argument("out", nargs="?", default="/logs/verifier")
    ap.add_argument("--truth", default=None, help=f"the truth directory (default <artifacts>/{TRUTH_SUBDIR})")
    a = ap.parse_args(argv[1:])
    try:
        reward = grade(Path(a.artifacts), Path(a.out), Path(a.truth) if a.truth else None)
    except MissingInput as e:
        print(f"grader: {e}", file=sys.stderr)
        return 1
    print(json.dumps(reward, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
