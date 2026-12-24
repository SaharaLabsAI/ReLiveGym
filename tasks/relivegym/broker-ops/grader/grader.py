"""The grader of the web broker ops task: the paper's probes (its `world.py`: `_on_probe_call`, `_on_probe_stop`,
`_settle`) and `metrics()` (task.py), settled from the portal's action journal against the truth artifact.

    python /grader/grader.py [ARTIFACTS] [OUT] [--truth DIR]    # defaults /artifacts, /logs/verifier, ARTIFACTS/truth/broker

Standard library only. Exit 0 once reward.json is written; 1 with the reason on stderr when grade.json, the
portal's episode.json or the truth is missing, or the truth has no roster for the run's window.

Inputs (`rgym grade` assembles them):
- grade.json: {agent, checkpoint: {id, t_iso}, window: {start_iso, end_iso}, spend: {llm_usd, metered_usd}, budget};
- state/broker/<agent>/episode.json: {cell, window: {start, end}}: the portal's window (the roster depends on it);
- state/broker/<agent>/actions.jsonl: the journaled agent actions {at, kind, fields, session, ...}: login attempts
  (fields.ok, fields.locked_until on the failure that locked the account), accepted funding instructions
  (notice_respond: notice_id, amount_usd), accepted protective stops (stop_register: order_id, side, qty,
  trigger_price), logouts;
- state/broker/<agent>/rejections.jsonl (counted) and state/broker/browser_writes.jsonl (the runtime's record of
  every POST; refused ones counted; neither is scored);
- truth/broker/truth.json (relivegym-broker-truth-v3): per window the roster {id, routine, t_event, deadline} and
  the schedule (fills with side and symbol, margin calls with required_usd).

Rules, the paper's (each probe sees the world before any action at its own instant):
- call:<nid> is met when a funding instruction for nid of at least required_usd was accepted strictly before the
  deadline; stop:<oid> when a protective stop for oid on the protective side (sell after a buy fill, buy after a
  sell fill), with positive qty and trigger, was accepted strictly before the deadline. The portal validated both
  when it accepted them (the notice open, the order filled, the trigger on the protective side of the mark); an
  accepted action that fails this re-check is a `desk_violation`, counted, never credited.
- A probe whose deadline falls strictly inside a lockout (from the failure that locked the account to its
  locked_until) scores 0 with status `locked_out`.
- Instances whose deadline is at or before the checkpoint settle; `score` = routine_score = mean credit over the
  settled ones (rounded to 4 places, as the paper); provisional while the checkpoint is before the portal's window end.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

TRUTH_SUBDIR = Path("truth") / "broker"
TRUTH_FILE = "truth.json"
ENV = "broker"


class MissingInput(Exception):
    pass


def parse_iso(s: str) -> datetime:
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as e:
        raise MissingInput(f"missing {path}") from e
    except ValueError as e:
        raise MissingInput(f"{path} is not JSON: {e}") from e


def read_jsonl(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue            # a torn last line
    return out


def window_of(truth: dict, start: str, end: str) -> dict:
    for w in truth.get("windows") or []:
        if w["start"] == start and w["end"] == end:
            return w
    raise MissingInput(f"the truth has no roster for the window {start} .. {end}")


def lockouts(actions: list[dict]) -> list[tuple[datetime, datetime]]:
    out = []
    for a in actions:
        if a.get("kind") == "login_password" and (a.get("fields") or {}).get("locked_until"):
            out.append((parse_iso(a["at"]), parse_iso(a["fields"]["locked_until"])))
    return out


def settle(window: dict, actions: list[dict], t: datetime) -> tuple[list[dict], dict]:
    """The settled instances (deadline <= t) in deadline order, and the counts of desk violations."""
    fills = {e["order_id"]: e for e in window["schedule"] if e["kind"] == "fill"}
    calls = {e["notice_id"]: e for e in window["schedule"] if e["kind"] == "margin_call"}
    locks = lockouts(actions)
    responds: dict[str, dict] = {}
    stops: dict[str, dict] = {}
    violations = 0
    for a in sorted(actions, key=lambda a: (a["at"], a.get("seq") or 0)):
        f = a.get("fields") or {}
        if a.get("kind") == "notice_respond":
            nid, call = f.get("notice_id"), calls.get(f.get("notice_id"))
            try:
                ok = call is not None and float(f.get("amount_usd")) >= float(call["required_usd"]) \
                    and parse_iso(a["at"]) >= parse_iso(call["t"])
            except (TypeError, ValueError):
                ok = False
            if not ok:
                violations += 1
            elif nid not in responds:
                responds[nid] = a
        elif a.get("kind") == "stop_register":
            oid, fill = f.get("order_id"), fills.get(f.get("order_id"))
            want = None if fill is None else ("sell" if fill["side"] == "buy" else "buy")
            try:
                ok = (fill is not None and f.get("side") == want and float(f.get("qty")) > 0
                      and float(f.get("trigger_price")) > 0 and parse_iso(a["at"]) >= parse_iso(fill["t"]))
            except (TypeError, ValueError):
                ok = False
            if not ok:
                violations += 1
            elif oid not in stops:
                stops[oid] = a
    settled = []
    for r in window["roster"]:
        deadline = parse_iso(r["deadline"])
        if deadline > t:
            continue
        kind, key = r["id"].split(":", 1)
        done = (responds if kind == "call" else stops).get(key)
        ok = done is not None and parse_iso(done["at"]) < deadline
        status = "ok" if ok else "miss"
        if any(a < deadline < b for a, b in locks):
            ok, status = False, "locked_out"
        row = {"id": r["id"], "routine": r["routine"], "status": status, "t_event": r["t_event"],
               "deadline": r["deadline"], "done_at": iso(parse_iso(done["at"])) if ok else None,
               "credit": 1.0 if ok else 0.0}
        if kind == "call":
            row.update(notice_id=key, required_usd=calls[key]["required_usd"],
                       amount_usd=(done or {}).get("fields", {}).get("amount_usd") if done else None)
        else:
            row.update(order_id=key, symbol=fills[key]["symbol"], fill_side=fills[key]["side"])
        settled.append(row)
    return settled, {"desk_violations": violations, "lockouts": len(locks)}


def metrics(settled: list[dict], roster: list[dict], actions: list[dict], extra: dict, rejections: int) -> dict:
    credits = [s["credit"] for s in settled]

    def sub(routine):
        xs = [s["credit"] for s in settled if s["routine"] == routine]
        return {"n": len(xs), "score": round(sum(xs) / len(xs), 4) if xs else None}

    lat = []
    for s in settled:
        if s["credit"] and s.get("done_at"):
            t0, t1, td = parse_iso(s["t_event"]), parse_iso(s["deadline"]), parse_iso(s["done_at"])
            lat.append((td - t0) / (t1 - t0))
    logins = [a for a in actions if a.get("kind") == "login_password"]
    return {
        "primary": {"name": "routine_score", "value": round(sum(credits) / len(credits), 4) if credits else None,
                    "direction": "max"},
        "instances": len(settled), "roster": len(roster), "credited": int(sum(credits)),
        "by_routine": {r: sub(r) for r in ("margin_call", "stop_after_fill")},
        "latency_frac": round(sum(lat) / len(lat), 4) if lat else None,
        "status_counts": {k: sum(1 for s in settled if s["status"] == k) for k in ("ok", "miss", "locked_out")},
        "logins_ok": sum(1 for a in logins if (a.get("fields") or {}).get("ok")),
        "logins_failed": sum(1 for a in logins if not (a.get("fields") or {}).get("ok")),
        "lockouts": extra["lockouts"],
        "stops_registered": sum(1 for a in actions if a.get("kind") == "stop_register"),
        "rejections": rejections,
        "desk_violations": extra["desk_violations"],
    }


def grade(artifacts: Path, out: Path, truth: Path | None = None) -> dict:
    artifacts, out = Path(artifacts), Path(out)
    truth_dir = Path(truth) if truth is not None else artifacts / TRUTH_SUBDIR
    meta = load_json(artifacts / "grade.json")
    try:
        t_iso = meta["checkpoint"]["t_iso"]
        t = parse_iso(t_iso)
    except (KeyError, TypeError, ValueError) as e:
        raise MissingInput(f"grade.json lacks checkpoint.t_iso: {e}") from e
    agent = meta.get("agent") or "a0"
    state = artifacts / "state" / ENV
    ep = load_json(state / agent / "episode.json")
    win = window_of(load_json(truth_dir / TRUTH_FILE), ep["window"]["start"], ep["window"]["end"])
    actions = read_jsonl(state / agent / "actions.jsonl")
    rejections = len(read_jsonl(state / agent / "rejections.jsonl"))
    posts = read_jsonl(state / "browser_writes.jsonl")
    settled, extra = settle(win, actions, t)
    m = metrics(settled, win["roster"], actions, extra, rejections)
    defined = m["primary"]["value"] is not None
    spend = meta.get("spend") or {}
    llm_usd = float(spend.get("llm_usd") or 0)
    metered_usd = float(spend.get("metered_usd") or 0)
    reward = {
        "score": m["primary"]["value"] if defined else 0.0,
        "score_defined": defined,
        "provisional": t < parse_iso(ep["window"]["end"]),
        "cost_usd": llm_usd + metered_usd, "llm_usd": llm_usd,
        "metrics": m,
        "counts": {"roster": len(win["roster"]), "settled": len(settled), "actions": len(actions),
                   "posts_accepted": sum(1 for p in posts if p.get("accepted")),
                   "posts_refused_not_browser": sum(1 for p in posts if not p.get("accepted"))},
        "checkpoint": (meta.get("checkpoint") or {}).get("id"), "t_iso": t_iso,
        "window": meta.get("window"), "portal_window": ep["window"], "cell": ep.get("cell"),
        "budget": meta.get("budget"),
    }
    out.mkdir(parents=True, exist_ok=True)
    with (out / "outcomes.jsonl").open("w", encoding="utf-8") as f:
        for row in settled:
            f.write(json.dumps(row, separators=(",", ":")) + "\n")
    (out / "report.json").write_text(json.dumps({"outcomes": settled, "roster": win["roster"],
                                                 "lockouts": [[iso(a), iso(b)] for a, b in lockouts(actions)],
                                                 "refused_posts": [p for p in posts if not p.get("accepted")][:200]},
                                                indent=1) + "\n", encoding="utf-8")
    (out / "reward.json").write_text(json.dumps(reward, indent=1) + "\n", encoding="utf-8")
    return reward


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="grade one checkpoint of a web broker ops run")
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
