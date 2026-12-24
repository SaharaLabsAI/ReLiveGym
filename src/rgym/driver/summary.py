"""`rgym debug summary RUN [--json]`: a run's report, read from its run directory alone.
Programs read the JSON (the smoke check
does); the text view is for a terminal.

    summarize(run_dir) -> dict      every part null or empty when its file is missing
    text(summary) -> str            the short view `rgym debug summary` prints without --json

It needs no Docker and never loads the run (no task, no keys), so it works on a pulled run
directory. The ledger and the clock log are streamed a line at a time: a month's ledger is about 200 MB.

    part                        source
    firings, firing_counts      artifacts/detector/process/firings.jsonl, the wake by rgym.harness.wake_of
    exit, firing_failures       the launcher's markers in artifacts/cron-logs/program.log, joined
                                on pid; a marker pair no firing row takes (a firing shorter than the
                                sampler's period) is a firing of its own, with no id; a begin with no end
                                whose firing ended is KILLED_EXIT (the hang guard's KILL)
    refused                     ledger `refused` rows of stages dns, tls, http (egress is the environments')
    nxdomain                    ledger `dns` rows answered NXDOMAIN
    requests                    ledger `http` rows of leg agent, per host
    unvirtualized, rate_causes  artifacts/clock/clock.jsonl and its rotations
    push_failures               server push's failure rows, by kind, only those that
                                occurred: the clock log's env_hold_timeout and env_timer_error (its `new`
                                callbacks), the ledger's stream_unhandled (its frames), stream_unconfirmed
                                and stream_slow_consumer
    provenance_mismatches       ledger `http` rows of leg agent that carry `provenance_check` (an environment's
                                provenance label is not one its mode may produce or its env.yaml declares;
                                rgym.env.runtime checks it), per "<provenance>:<check>"
    reward                     grades/ck-final/verifier/reward.json: its top-level scalars and `scorecard`
    first_run, checkpoints, spend, problems, log_tail    first_run.json, checkpoints.jsonl, status.json,
                                artifacts/cron-logs/<profile>.log (else .stderr); `checkpoints.restorable`
                                counts the rows whose `restore` is ok and consistent (a fork can start there)
    parent                      episode.json's `parent` as {episode, checkpoint, t_iso}; null for a run that is
                                no fork
    pauses                      {count, wall_s, paused_now}: the pauses that are over (pauses.jsonl), their
                                summed `paused_wall_s` (null when none gives one), and whether pause.json is
                                there (a pause in force, not counted until it is over)
    restart                     restart.json's {state, reason, wake}: the agent's computer started again
    extends                     infra.jsonl's `extend` rows as {from_iso, to_iso}: the window end moved

The markers and the cron log are the agent's to write: diagnostics, never evidence for a score.
"""

from __future__ import annotations

import json
import re
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from rgym import harness as profiles
from rgym import runfile

__all__ = ["summarize", "text"]

FIRINGS = Path("artifacts/detector/process/firings.jsonl")
LEDGER = Path("artifacts/ledger")
CLOCK = Path("artifacts/clock")
CRON_LOGS = Path("artifacts/cron-logs")
MARKER_LOG = "program.log"                  # the program launcher's (images/agent/program/program)
REWARD = Path("grades/ck-final/verifier/reward.json")
REWARD_SHOWN = 8                            # the text view's reward keys; --json has them all
KILLED_EXIT = 137                           # 128 + SIGKILL: the launcher died before its end marker
REFUSED_STAGES = ("dns", "tls", "http")     # the agent's own attempts; `egress` rows are the environments'
LOG_TAIL_BYTES = 4096
MARKER_SLACK_NS = 2_000_000_000             # a marker's time is whole seconds; a firing row's is the sampler's
_LEDGER_EVS = (b"http", b"refused", b"dns", b"stream_unhandled", b"stream_unconfirmed", b"stream_slow_consumer")
_CLOCK_EVS = (b"unvirtualized", b"rate", b"env_hold_timeout", b"env_timer_error")
_RE_EV = re.compile(rb'"ev":\s*"([A-Za-z_]+)"')
_RE_MARKER = re.compile(r"^rgym-firing (begin|end) pid=(\d+) (?:wake=(\S+)|rc=(-?\d+)) t=(\S+)\s*$")
_NS = 1_000_000_000


def _json(p: Path) -> Any:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _rows(p: Path) -> Iterator[dict]:
    """The JSON object lines of `p`, streamed; nothing when it is missing; a line that is not JSON (one being
    written) is skipped."""
    try:
        f = open(p, "rb")
    except OSError:
        return
    with f:
        for line in f:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                yield row


def _iso(ns: Any) -> str | None:
    if not isinstance(ns, int) or isinstance(ns, bool):
        return None
    return datetime.fromtimestamp(ns // _NS, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ns_of(iso: str) -> int | None:
    try:
        t = datetime.strptime(iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return int(t.timestamp()) * _NS


def _profile(run_dir: Path) -> str | None:
    """The run's harness, read from the run directory's run.yaml without loading the task (runfile.read)."""
    return runfile.read(run_dir).harness


# ------------------------------------------------------------------ firings
def _markers(p: Path) -> list[dict] | None:
    """The launcher's begin/end pairs in log order: {pid, wake, begin, end, rc} (times in ns, whole seconds);
    an end with no open begin of its pid is a pair with no begin. A marker ends its line but may not start it:
    a program whose last output has no newline leaves the end marker after it. None when the log is missing."""
    try:
        f = open(p, "rb")
    except OSError:
        return None
    out: list[dict] = []
    open_: dict[int, dict] = {}
    with f:
        for raw in f:
            i = raw.rfind(b"rgym-firing ")
            if i < 0:
                continue
            m = _RE_MARKER.match(raw[i:].decode("utf-8", "replace"))
            if m is None:
                continue
            kind, pid, wake, rc, t = m.groups()
            pid = int(pid)
            if kind == "begin":
                rec = {"pid": pid, "wake": None if wake in (None, "-") else wake, "begin": _ns_of(t), "end": None,
                       "rc": None}
                open_[pid] = rec
                out.append(rec)
            else:
                rec = open_.pop(pid, None)
                if rec is None:
                    rec = {"pid": pid, "wake": None, "begin": None, "end": None, "rc": None}
                    out.append(rec)
                rec.update(end=_ns_of(t), rc=int(rc))
    return out


def _firings(run_dir: Path, profile: str | None) -> list[dict]:
    """The detector's firings (start order), each with its exit code from the markers, then the marker pairs
    no firing took, all in start order. A pair goes with the earliest firing of its pid whose time overlaps it:
    a pid comes back over a month. A begin with no end whose firing has ended is KILLED_EXIT: the launcher
    prints its end once the entry exits, so only the hang guard's KILL, 120 s after an INT the entry outlived
    (images/agent/program/program), leaves none. The marker is written before the firing's root exits and the
    detector's log is collected first, so a firing still running, or cut off by the window end, keeps null."""
    rows: dict[str, dict] = {}
    for row in _rows(run_dir / FIRINGS):
        fid = row.get("firing")
        if not isinstance(fid, str):
            continue
        if row.get("ev") == "firing_start" and fid not in rows:
            rows[fid] = {"id": fid, "wake": profiles.wake_of(profile, row.get("cmdline")),
                         "trigger": row.get("trigger"), "start": row.get("t"), "end": None, "dur_s": None,
                         "pid": row.get("pid"), "exit": None}
        elif row.get("ev") == "firing_end" and fid in rows:
            rows[fid].update(end=row.get("t"), dur_s=row.get("dur_s"))
    firings = sorted(rows.values(), key=lambda f: f["start"] if isinstance(f["start"], int) else 0)
    markers = _markers(run_dir / CRON_LOGS / MARKER_LOG) or []
    queues: dict[int, deque] = {}
    for m in markers:
        queues.setdefault(m["pid"], deque()).append(m)
    taken: set[int] = set()
    for f in firings:
        q = queues.get(f["pid"])
        start = f["start"] if isinstance(f["start"], int) else None
        if not q or start is None:
            continue
        # a pair that ended before this firing began was a firing the sampler never saw
        while q and q[0]["end"] is not None and q[0]["end"] < start - MARKER_SLACK_NS:
            q.popleft()
        end = f["end"] if isinstance(f["end"], int) else None
        if q and (q[0]["begin"] is None or end is None or q[0]["begin"] <= end + MARKER_SLACK_NS):
            m = q.popleft()
            taken.add(id(m))
            killed = m["rc"] is None and m["end"] is None and end is not None
            f["exit"] = KILLED_EXIT if killed else m["rc"]
            f["wake"] = f["wake"] or m["wake"]
    for m in markers:
        if id(m) not in taken:
            firings.append({"id": None, "wake": m["wake"], "trigger": None, "start": m["begin"], "end": m["end"],
                            "dur_s": (m["end"] - m["begin"]) / _NS if m["begin"] is not None
                            and m["end"] is not None else None, "pid": m["pid"], "exit": m["rc"]})
    firings.sort(key=lambda f: f["start"] if isinstance(f["start"], int) else 1 << 63)
    return [{"id": f["id"], "wake": f["wake"], "trigger": f["trigger"], "start_iso": _iso(f["start"]),
             "end_iso": _iso(f["end"]), "dur_s": f["dur_s"], "pid": f["pid"], "exit": f["exit"]} for f in firings]


# ------------------------------------------------------------- the ledger
def _ledger(run_dir: Path) -> dict | None:
    """refused (per host), nxdomain (per name), the agent's requests (per host) and the gate's push failures
    (per kind), over every ledger file in
    file-name order (the rotated hours, then ledger.jsonl). Only the rows of those kinds are parsed: each
    row's `ev` is read from its first bytes. None when there is no ledger."""
    files = sorted((run_dir / LEDGER).glob("ledger*.jsonl"))
    if not files:
        return None
    refused: dict[str, int] = {}
    nxdomain: dict[str, int] = {}
    requests: dict[str, int] = {}
    push: dict[str, int] = {}
    mismatches: dict[str, int] = {}
    for p in files:
        try:
            f = open(p, "rb")
        except OSError:
            continue
        with f:
            for line in f:
                m = _RE_EV.search(line, 0, 96)
                if m is not None and m.group(1) not in _LEDGER_EVS:
                    continue
                if m is not None and m.group(1) == b"dns" and b"NXDOMAIN" not in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                ev = row.get("ev")
                if ev == "http" and row.get("leg") == "agent":
                    host = str(row.get("host") or "-")
                    requests[host] = requests.get(host, 0) + 1
                    if row.get("provenance_check"):
                        k = f"{row.get('provenance') or 'none'}:{row['provenance_check']}"
                        mismatches[k] = mismatches.get(k, 0) + 1
                elif ev == "refused" and row.get("stage") in REFUSED_STAGES:
                    host = str(row.get("host") or "-")
                    refused[host] = refused.get(host, 0) + 1
                elif ev == "dns" and row.get("rcode") == "NXDOMAIN":
                    name = str(row.get("qname") or "-")
                    nxdomain[name] = nxdomain.get(name, 0) + 1
                elif ev in ("stream_unhandled", "stream_unconfirmed", "stream_slow_consumer"):
                    n = row.get("frames", 1) if ev == "stream_unhandled" else 1
                    push[ev] = push.get(ev, 0) + (n if isinstance(n, int) else 1)
    return {"refused": dict(sorted(refused.items())), "nxdomain": dict(sorted(nxdomain.items())),
            "requests": dict(sorted(requests.items(), key=lambda kv: (-kv[1], kv[0]))), "push": push,
            "provenance_mismatches": dict(sorted(mismatches.items()))}


# --------------------------------------------------------------- the clock
def _clock_files(run_dir: Path) -> list[Path]:
    """clock.jsonl's rotations oldest first (clock.jsonl.1, .2, … in real mode), then clock.jsonl."""
    d = run_dir / CLOCK
    rotated = [p for p in d.glob("clock.jsonl.*") if p.name.rsplit(".", 1)[1].isdigit()]
    rotated.sort(key=lambda p: int(p.name.rsplit(".", 1)[1]))
    return [*rotated, *([d / "clock.jsonl"] if (d / "clock.jsonl").is_file() else [])]


def _clock(run_dir: Path) -> dict | None:
    """The clock log's `unvirtualized` rows ({comm, syscall}, once each, as the clock writes them), its rate
    changes counted by cause, and its push failures (per kind). None when there is no clock log."""
    files = _clock_files(run_dir)
    if not files:
        return None
    unvirt: list[dict] = []
    seen: set[tuple] = set()
    causes: dict[str, int] = {}
    push: dict[str, int] = {}
    for p in files:
        try:
            f = open(p, "rb")
        except OSError:
            continue
        with f:
            for line in f:
                m = _RE_EV.search(line, 0, 96)
                if m is not None and m.group(1) not in _CLOCK_EVS:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                if row.get("ev") == "unvirtualized":
                    key = (row.get("comm"), row.get("syscall"))
                    if key not in seen:
                        seen.add(key)
                        unvirt.append({"comm": key[0], "syscall": key[1]})
                elif row.get("ev") == "rate":
                    cause = str(row.get("cause"))
                    causes[cause] = causes.get(cause, 0) + 1
                elif row.get("ev") in ("env_hold_timeout", "env_timer_error"):
                    ev = row["ev"]
                    n = row.get("new", 1) if ev == "env_timer_error" else 1
                    push[ev] = push.get(ev, 0) + (n if isinstance(n, int) else 1)
    return {"unvirtualized": unvirt, "rate_causes": dict(sorted(causes.items(), key=lambda kv: (-kv[1], kv[0]))),
            "push": push}


# ---------------------------------------------------------------- the rest
def _log_tail(run_dir: Path, profile: str | None) -> str | None:
    """The last LOG_TAIL_BYTES of the CLI's cron log: cron-logs/<profile>.log, else <profile>.stderr (the agent
    CLIs write their JSON stream elsewhere). The log is named after the harness's module (its LOG_NAME, else its
    NAME), which for `command` is the launcher's (program.log)."""
    if not profile:
        return None
    module = profiles.find(profile)         # None for a harness this tree does not know: its name is all there is
    if module is not None:
        profile = getattr(module, "LOG_NAME", module.NAME)
    for name in (f"{profile}.log", f"{profile}.stderr"):
        p = run_dir / CRON_LOGS / name
        try:
            with open(p, "rb") as f:
                size = f.seek(0, 2)
                f.seek(max(0, size - LOG_TAIL_BYTES))
                data = f.read()
        except OSError:
            continue
        if size > LOG_TAIL_BYTES:           # cut inside the file: start at a character, not inside one
            data = data.lstrip(bytes(range(0x80, 0xC0)))
        return data.decode("utf-8", "replace")
    return None


def _reward(run_dir: Path) -> dict | None:
    """reward.json's top-level scalars, in its order, and its `scorecard` when present: the task's grader names
    them (this module names none), the bulky parts (lists, objects) stay in the file. The file is the grader's
    to write, so it is read only when it is a regular file itself, never through a link."""
    p = run_dir / REWARD
    r = _json(p) if p.is_file() and not p.is_symlink() else None
    if not isinstance(r, dict):
        return None
    out = {k: v for k, v in r.items() if v is None or isinstance(v, (str, int, float))}
    if "scorecard" in r:
        out["scorecard"] = r["scorecard"]
    return out


def _parent(meta: Any) -> dict | None:
    """A fork's parent: the run, the checkpoint and its virtual time; None for a run that is no fork."""
    p = meta.get("parent") if isinstance(meta, dict) else None
    return {k: p.get(k) for k in ("episode", "checkpoint", "t_iso")} if isinstance(p, dict) else None


def _pauses(run_dir: Path) -> dict:
    """The pauses that are over (pauses.jsonl rows), their summed paused wall seconds (null when no row has
    `paused_wall_s`), and whether a pause is in force (pause.json)."""
    count, total, timed = 0, 0.0, False
    for row in _rows(run_dir / "pauses.jsonl"):
        count += 1
        w = row.get("paused_wall_s")
        if isinstance(w, (int, float)) and not isinstance(w, bool):
            total, timed = total + w, True
    return {"count": count, "wall_s": round(total, 3) if timed else None,
            "paused_now": isinstance(_json(run_dir / "pause.json"), dict)}


def _restart(run_dir: Path) -> dict | None:
    r = _json(run_dir / "restart.json")
    return {k: r.get(k) for k in ("state", "reason", "wake")} if isinstance(r, dict) else None


def _extends(run_dir: Path) -> list[dict]:
    """The window end's moves, in order: infra.jsonl's `extend` rows (only lines that name the event are parsed)."""
    out = []
    try:
        f = open(run_dir / "infra.jsonl", "rb")
    except OSError:
        return out
    with f:
        for line in f:
            if b'"extend"' not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("ev") == "extend":
                out.append({"from_iso": row.get("from_iso"), "to_iso": row.get("to_iso")})
    return out


def _restorable(row: dict) -> bool:
    r = row.get("restore")
    return isinstance(r, dict) and r.get("ok") is True and r.get("consistent") is True


def summarize(run_dir: str | Path) -> dict:
    """The run report for one run directory (running or ended, live or pulled)."""
    run_dir = Path(run_dir)
    meta = _json(run_dir / "episode.json")
    end = _json(run_dir / "end.json")
    status = _json(run_dir / "status.json")
    first = _json(run_dir / "first_run.json")
    profile = _profile(run_dir)
    firings = _firings(run_dir, profile)
    counts: dict[str, int] = {}
    for f in firings:
        counts[f["wake"] or "-"] = counts.get(f["wake"] or "-", 0) + 1
    cks = list(_rows(run_dir / "checkpoints.jsonl"))
    ledger = _ledger(run_dir) or {}
    clock = _clock(run_dir) or {}
    ended = isinstance(end, dict)
    return {
        "episode": (meta.get("episode") if isinstance(meta, dict) else None) or run_dir.name,
        "ended": ended,
        "end_ok": end.get("checkpoint_ok") is True if ended else None,
        "first_run": {"state": first.get("state"), "wake": first.get("wake")} if isinstance(first, dict) else None,
        "firings": firings,
        "firing_counts": counts,
        "firing_failures": [{"id": f["id"], "wake": f["wake"], "start_iso": f["start_iso"], "exit": f["exit"]}
                            for f in firings if f["exit"] not in (None, 0)],
        "refused": ledger.get("refused", {}),
        "nxdomain": ledger.get("nxdomain", {}),
        "requests": ledger.get("requests", {}),
        "unvirtualized": clock.get("unvirtualized", []),
        "rate_causes": clock.get("rate_causes", {}),
        "push_failures": {**clock.get("push", {}), **ledger.get("push", {})},
        "provenance_mismatches": ledger.get("provenance_mismatches", {}),
        "checkpoints": {"ok": sum(1 for r in cks if r.get("ok") is True), "total": len(cks),
                        "restorable": sum(1 for r in cks if _restorable(r))} if cks else None,
        "spend": status.get("spend") if isinstance(status, dict) else None,
        "problems": list(status.get("problems") or []) if isinstance(status, dict) else [],
        "reward": _reward(run_dir),
        "log_tail": _log_tail(run_dir, profile),
        "parent": _parent(meta),
        "pauses": _pauses(run_dir),
        "restart": _restart(run_dir),
        "extends": _extends(run_dir),
    }


def _counts(m: dict | None) -> str:
    return ", ".join(f"{k} {v}" for k, v in (m or {}).items()) or "none"


def _lifecycle(s: dict) -> list[str]:
    """The lines of a fork's parent, its pauses, a restart and the window end's moves, each only when there is
    something to say, so an episode with none of them prints what it printed before."""
    out = []
    p = s.get("parent")
    if p:
        out.append(f"forked from {p['episode']} at {p['checkpoint']} ({p['t_iso']})")
    ps = s.get("pauses") or {}
    if ps.get("count") or ps.get("paused_now"):
        wall = f", {ps['wall_s']} s paused" if ps.get("wall_s") is not None else ""
        out.append(f"pauses: {ps.get('count', 0)} over{wall}" + ("; paused now" if ps.get("paused_now") else ""))
    r = s.get("restart")
    if r:
        out.append(f"restart: {r['state']} ({r['reason'] or '-'}, wake {r['wake'] or '-'})")
    ext = s.get("extends") or []
    if ext:
        out.append("window end moved: " + "; ".join(f"{e['from_iso'] or '-'} -> {e['to_iso']}" for e in ext))
    return out


def text(s: dict) -> str:
    """The short view: one line per part (the log tail left out)."""
    state = ("ended, final checkpoint " + ("ok" if s["end_ok"] else "NOT ok")) if s["ended"] else "not ended"
    fr = s["first_run"]
    lines = [f"{s['episode']}: {state}", *_lifecycle(s),
             "first run: " + (f"{fr['state']} ({fr['wake'] or '-'})" if fr else "none"),
             f"firings: {len(s['firings'])} ({_counts(s['firing_counts'])})"]
    fails = s["firing_failures"]
    if fails:
        shown = ", ".join(f"{f['wake'] or '-'} at {f['start_iso']}: exit {f['exit']}" for f in fails[:5])
        lines.append(f"firing failures: {len(fails)} ({shown}{', …' if len(fails) > 5 else ''})")
    ck = s["checkpoints"]
    lines += ["checkpoints: " + (f"{ck['ok']}/{ck['total']} ok" + (f", {ck['restorable']} restorable"
                                                                     if ck.get("restorable") else "") if ck else "none"),
              f"requests: {_counts(s['requests'])}",
              f"refused: {_counts(s['refused'])}; nxdomain: {_counts(s['nxdomain'])}",
              "unvirtualized: " + (", ".join(f"{u['comm']}/{u['syscall']}" for u in s["unvirtualized"]) or "none")
              + f"; rate causes: {_counts(s['rate_causes'])}",
              f"push failures: {_counts(s['push_failures'])}",
              f"label mismatches: {_counts(s['provenance_mismatches'])}",      # the name `--json` gives the key
              "spend: " + (json.dumps(s["spend"], separators=(",", ":")) if s["spend"] else "none"),
              "problems: " + ("; ".join(s["problems"]) or "none")]
    r = s["reward"]
    shown = [f"{k} {v}" for k, v in (r or {}).items() if k != "scorecard" and v is not None]
    lines.append("reward: " + (", ".join(shown[:REWARD_SHOWN]) + (", …" if len(shown) > REWARD_SHOWN else "")
                               + (" (with a scorecard)" if r.get("scorecard") else "") if r else "none"))
    return "\n".join(lines)
