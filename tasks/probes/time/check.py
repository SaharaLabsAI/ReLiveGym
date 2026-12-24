"""Verdicts of a finished run of the time probe (README.md beside this file): reads the record under
runs/<run>/ (status.json, infra.jsonl, first_run.json, checkpoints.jsonl, end.json and the collected
artifacts/) and checks that virtual time held up under cron firings, the CLI's sleep tool (Codex's
clock.sleep), a shell sleep and a Python sleep.

    python tasks/probes/time/check.py runs/<run> [--json]

Every record is optional: a missing file gives N/A, never a crash. Exit 1 when a verdict fails.
Record paths: src/rgym/record.py (artifacts/<stream>), src/rgym/detector/sampler.py (process/firings.jsonl,
process/conns-*.jsonl), src/rgym/detector/journal.py (journal/lines.jsonl), src/rgym/driver/checkpoint.py and run.py
(the run directory's files), src/rgym/gate/ledger.py and src/rgym/clock/service.py (the ledger and clock log
rows), and the harness's own record, by the run's `agent.harness`: src/rgym/harness/codex.py
(cron-logs/codex.jsonl, codex/sessions) or src/rgym/harness/opencode.py
(cron-logs/opencode.jsonl, opencode/data through the harness's viewer reader, src/rgym/harness/opencode_trace.py).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]            # the checkout: tasks/probes/time/check.py
sys.path.insert(0, str(ROOT / "src"))

NS = 10**9
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
HEALTH_WORDS = ("fallback", "ack_timeout", "unvirtualized", "stall", "no_progress")
OTHER_EVS = ("ack_slow", "peer_error", "segments_full", "log_truncated", "rt_step")
CLOCK_WORDS = ("sleep", "clock")
TOOLS_RE = re.compile(r"tools\.(\w*(?:sleep|clock)\w*)", re.I)      # code-mode JS: tools.clock_sleep(...)
TIME_RE = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z?"
TICK_RE = re.compile(rf"^\s*tick\s+({TIME_RE})\s*$")
LABEL_RE = re.compile(rf"^\s*(A|B|C1|C2|D|E)\s+({TIME_RE}|none)\s*$")
UUID_RE = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})")
WAITS = (("B", "A", 600), ("C2", "C1", 900))                        # (later, earlier, seconds)
TOL_S = 60                                                          # a wait may run over by this much
FIRING_SLACK_S = 10                                                 # T3c: virtual seconds beyond tool time
SUM_TOL_S = 300                                                     # T14: a few virtual minutes
WALL_MAX_S = 40 * 60
COST_MAX = 2.0
COMMANDS_SHOWN = 20                                                 # per firing, in the table
SHELL_TOOLS = ("shell", "bash")                                     # OpenCode's command tool, by model
# the request headers that name the CLI's session: Codex's thread-id / session-id, OpenCode's own
SESSION_HEADERS = ("thread-id", "session-id", "x-opencode-session-id")
# where each CLI's sessions are, for the notes
SESSION_RECORD = {"codex": "artifacts/codex/sessions", "opencode": "artifacts/opencode/data"}


# ---------------------------------------------------------------- reading
def read_json(p: Path):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def read_jsonl(p: Path) -> list[dict]:
    rows = []
    try:
        text = Path(p).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return rows
    for line in text.splitlines():
        if line.strip():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if isinstance(r, dict):
                rows.append(r)
    return rows


def read_jsonl_glob(d: Path, pattern: str) -> list[dict]:
    try:
        files = sorted(Path(d).glob(pattern))
    except OSError:
        return []
    return [r for f in files for r in read_jsonl(f)]


def parse_iso(s) -> datetime | None:
    if not isinstance(s, str):
        return None
    try:
        return datetime.fromisoformat(s.strip().replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def ns_dt(ns) -> datetime | None:
    if isinstance(ns, bool) or not isinstance(ns, (int, float)):
        return None
    return EPOCH + timedelta(microseconds=ns / 1000)


def iso(dt: datetime | None) -> str | None:
    return None if dt is None else dt.strftime("%Y-%m-%dT%H:%M:%S") + f".{dt.microsecond // 1000:03d}Z"


def minute(dt: datetime | None) -> str | None:
    return None if dt is None else dt.strftime("%Y-%m-%dT%H:%M")


def seconds(a: datetime | None, b: datetime | None) -> float | None:
    return None if a is None or b is None else round((b - a).total_seconds(), 3)


def r3(v):
    return None if v is None else round(v, 3)


# ---------------------------------------------------------------- the run
def _instant(v) -> datetime | None:
    if isinstance(v, str):
        return parse_iso(v)
    return v.astimezone(timezone.utc) if isinstance(v, datetime) else None


def _end_of(start: datetime | None, end) -> datetime | None:
    """A window end as run.yaml writes it: a time, or a length counted from the start (`+2h`, `+3d`, `+90m`)."""
    if isinstance(end, str) and end.strip().startswith("+"):
        m = re.fullmatch(r"\+(\d+)([mhd])", end.strip())
        if m is None or start is None:
            return None
        unit = {"m": "minutes", "h": "hours", "d": "days"}[m[2]]
        return start + timedelta(**{unit: int(m[1])})
    return _instant(end)


def read_run(run: Path) -> dict:
    """What check.py needs from the run directory's run.yaml, the run's effective config (an unvalidated read):
    its wakes and the first cron line among them, the variant, the mode, the harness and its model, the window
    (with the end a `continue` gave the run, from episode.json) and the checkpoints' period. `problem` says why
    the file could not be read (no PyYAML, no file), so that a report says so beside its N/A verdicts."""
    cfg = {"wakes": [], "cadence": None, "variant": None, "model": None, "start": None, "end": None,
           "every": None, "graded": [], "mode": None, "harness": None, "problem": None}
    try:
        import yaml
    except ImportError:
        cfg["problem"] = "PyYAML is not installed for this Python: the checks that read run.yaml are N/A"
        return cfg
    try:
        raw = yaml.safe_load((run / "run.yaml").read_text(encoding="utf-8")) or {}
    except (OSError, ValueError, yaml.YAMLError) as e:
        cfg["problem"] = f"run.yaml could not be read ({e}): the checks that read it are N/A"
        return cfg
    meta = read_json(run / "episode.json") or {}
    ov = meta.get("overrides") or {}
    agent = raw.get("agent") or {}
    wakes = [w for w in ((agent.get("schedule") or {}).get("wakes") or []) if isinstance(w, dict)]
    cfg["wakes"] = [w.get("id") for w in wakes]
    cfg["cadence"] = next((w.get("cron") for w in wakes if w.get("cron")), None)
    cfg["variant"] = raw.get("variant")
    cfg["mode"] = raw.get("mode")
    cfg["model"] = agent.get("model")
    cfg["harness"] = agent.get("harness")
    window = raw.get("window") or {}
    cfg["start"] = _instant(window.get("start"))
    cfg["end"] = _end_of(cfg["start"], ov.get("clock_end") or window.get("end"))
    cfg["every"] = (raw.get("checkpoints") or {}).get("every")
    return cfg


def run_kind(cfg: dict) -> str | None:
    """`ticks` or `sleeps`, the two kinds of run the probe checks, by the run's wakes; None for neither."""
    ids = [w for w in cfg["wakes"] if isinstance(w, str)]
    if any("tick" in w for w in ids):
        return "ticks"
    if any("sleep" in w for w in ids):
        return "sleeps"
    return None


def _field(spec: str, lo: int, hi: int) -> set[int]:
    out: set[int] = set()
    for part in spec.split(","):
        step = 1
        if "/" in part:
            part, s = part.split("/", 1)
            step = int(s)
        if part == "*":
            a, b = lo, hi
        elif "-" in part:
            a, b = (int(x) for x in part.split("-", 1))
        else:
            a = b = int(part)
        out.update(range(a, b + 1, step))
    return out


def cron_slots(expr: str, start: datetime, end: datetime) -> list[datetime] | None:
    """The minutes in (start, end] a five-field cron expression names (the start minute is the first
    run's: cron, started while time was held there, runs its first slot at the next minute)."""
    f = expr.split()
    if len(f) != 5:
        return None
    try:
        mins, hours = _field(f[0], 0, 59), _field(f[1], 0, 23)
        doms, mons, dows = _field(f[2], 1, 31), _field(f[3], 1, 12), _field(f[4], 0, 7)
    except ValueError:
        return None
    if 7 in dows:
        dows.add(0)
    t = start.replace(second=0, microsecond=0) + timedelta(minutes=1)
    out = []
    while t <= end:
        if (t.minute in mins and t.hour in hours and t.day in doms and t.month in mons
                and (t.weekday() + 1) % 7 in dows):
            out.append(t)
        t += timedelta(minutes=1)
    return out


def checkpoint_times(start: datetime, end: datetime, every: str) -> list[datetime]:
    try:
        from rgym.driver.checkpoint import times
        from rgym.manifest import parse_duration
        return list(times(start, end, parse_duration(every)))
    except Exception:                       # noqa: BLE001
        return []


# ------------------------------------------------------------- the record
def read_clock(art: Path) -> dict:
    rows = read_jsonl_glob(art / "clock", "clock.jsonl*")
    rows.sort(key=lambda r: r.get("seq") or 0)
    jumps = [r for r in rows if r.get("ev") == "jump"]
    health: Counter = Counter()
    other: Counter = Counter()
    for r in rows:
        ev = str(r.get("ev"))
        cause = str(r.get("cause") or r.get("reason") or "")
        hit = [w for w in HEALTH_WORDS if w in ev or w in cause]
        if ev == "unvirtualized" and str(r.get("comm") or "").startswith("runc:"):
            # the docker exec's own init thread, seen once per `docker exec -d`
            # (the first run): harness, not agent code; counted apart so H stays strict for the rest
            other["unvirtualized_runc_init"] += 1
        elif hit:
            health[f"{ev}" + (f"/{cause}" if cause else "")] += 1
        elif ev in OTHER_EVS:
            other[ev] += 1
    return {"present": bool(rows), "rows": len(rows), "jumps": len(jumps),
            "jump_targets": dict(Counter(str(r.get("target")) for r in jumps)),
            "first_jump": next((r.get("v_realtime_iso") for r in jumps), None),
            "last_jump": jumps[-1].get("v_realtime_iso") if jumps else None,
            "health": dict(health), "other": dict(other), "ended": any(r.get("ev") == "end" for r in rows)}


def read_firings(art: Path, profile: str = "codex") -> list[dict]:
    """The detector's firings, each labelled with its wake by the CLI's profile (rgym.harness.wake_of: Codex's
    `-p <wake>`, OpenCode's `--agent <wake>`)."""
    try:
        from rgym import harness as profiles

        def wake_of(argv):
            return profiles.wake_of(profile, argv)
    except Exception:                       # noqa: BLE001
        flag = "--agent" if profile == "opencode" else "-p"

        def wake_of(argv):
            a = list(argv or [])
            return next((a[i + 1] for i, x in enumerate(a) if x == flag and i + 1 < len(a)), None)
    by: dict[str, dict] = {}
    for r in read_jsonl(art / "detector" / "process" / "firings.jsonl"):
        fid = r.get("firing")
        if r.get("ev") == "firing_start" and fid:
            by[fid] = {"id": fid, "trigger": r.get("trigger"), "t_start": r.get("t"), "t_end": None,
                       "dur_s": None, "cmdline": r.get("cmdline") or [], "wake": wake_of(r.get("cmdline")),
                       "pid": r.get("pid")}
        elif r.get("ev") == "firing_end" and fid in by:
            by[fid].update(t_end=r.get("t"), dur_s=r.get("dur_s"), restart=r.get("restart"))
    return sorted(by.values(), key=lambda f: f["t_start"] or 0)


def read_conns(art: Path) -> dict[str, str]:
    out = {}
    for r in read_jsonl_glob(art / "detector" / "process", "conns-*.jsonl"):
        if r.get("conn") and r.get("firing"):
            out[r["conn"]] = r["firing"]
    return out


def _session_header(row: dict) -> str | None:
    found = {}
    h = row.get("req_headers")
    pairs = h.items() if isinstance(h, dict) else (p for p in h if isinstance(p, (list, tuple)) and len(p) == 2) \
        if isinstance(h, list) else ()
    for k, v in pairs:
        if isinstance(k, str) and isinstance(v, str) and v:
            found.setdefault(k.lower(), v)
    return next((found[k] for k in SESSION_HEADERS if found.get(k)), None)


def read_ledger(art: Path, conns: dict[str, str]) -> dict:
    rows = read_jsonl_glob(art / "ledger", "ledger*.jsonl")
    rows.sort(key=lambda r: r.get("seq") or 0)
    begins = {r.get("rid"): r for r in rows if r.get("ev") == "http_begin" and r.get("rid")}
    calls, bad = [], []
    for r in rows:
        if r.get("ev") != "http" or r.get("kind") != "llm":
            continue
        if not isinstance(r.get("llm"), dict):
            if r.get("outcome") not in ("ws_refused",):           # the WebSocket upgrade is refused by design
                bad.append({"seq": r.get("seq"), "status": r.get("status"), "outcome": r.get("outcome")})
            continue
        llm, b = r["llm"], begins.get(r.get("rid")) or {}
        conn = (r.get("client") or {}).get("conn")
        calls.append({"seq": r.get("seq"), "t_wall_ns": r.get("t_wall_ns"), "v_ns": r.get("v_realtime_ns"),
                      "t_wall_begin_ns": b.get("t_wall_ns"), "v_begin_ns": b.get("v_realtime_ns"),
                      "usd": llm.get("usd"), "model": llm.get("model"), "effort": llm.get("reasoning_effort"),
                      "firing": conns.get(conn), "session": _session_header(r) or _session_header(b),
                      "status": r.get("status"), "outcome": r.get("outcome")})
        if r.get("outcome") != "ok":
            bad.append({"seq": r.get("seq"), "status": r.get("status"), "outcome": r.get("outcome")})
    usd = [c["usd"] for c in calls if isinstance(c["usd"], (int, float))]
    return {"present": bool(rows), "calls": calls, "usd": round(sum(usd), 6) if usd else None,
            "unpriced_calls": len(calls) - len(usd), "not_ok": bad}


def _clock_hit(name, namespace=None) -> bool:
    text = f"{namespace}.{name}".lower() if namespace else str(name).lower()
    return any(w in text for w in CLOCK_WORDS)


def read_cronlog(art: Path, profile: str = "codex") -> list[dict]:
    """The firings' blocks of the CLI's cron log, one per firing (the lock serialises them), by profile; none
    for a profile without a reader here."""
    reader = CRON_LOGS.get(profile)
    return reader(art) if reader is not None else []


def read_cronlog_codex(art: Path) -> list[dict]:
    """The `codex exec --json` blocks of cron-logs/codex.jsonl, one per firing (the lock serialises them)."""
    blocks: list[dict] = []
    cur = None
    for r in read_jsonl(art / "cron-logs" / "codex.jsonl"):
        t = r.get("type")
        if t == "thread.started":
            cur = {"thread": r.get("thread_id"), "commands": [], "tools": [], "clock_items": [], "end": None,
                   "error": None}
            blocks.append(cur)
        elif cur is None:
            continue
        elif t in ("turn.completed", "turn.failed"):
            cur["end"] = t
            if t == "turn.failed":
                cur["error"] = str(r.get("error"))[:300]
        elif t == "error":
            cur["error"] = str(r.get("message") or r)[:300]
        elif t == "item.completed":
            item = r.get("item") if isinstance(r.get("item"), dict) else {}
            it = item.get("type")
            if it == "command_execution":
                cur["commands"].append({"command": str(item.get("command"))[:200], "exit_code": item.get("exit_code")})
            elif it not in ("agent_message", "reasoning", "file_change", "todo_list"):
                entry = {"type": it, "name": item.get("name") or item.get("tool"), "server": item.get("server")}
                cur["tools"].append(entry)
                if any(_clock_hit(item.get(k)) for k in ("name", "tool", "server", "type", "namespace") if item.get(k)):
                    cur["clock_items"].append(entry)
    return blocks


def _ms_s(start, end) -> float | None:
    ok = all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (start, end))
    return r3((end - start) / 1000) if ok else None


def read_cronlog_opencode(art: Path) -> list[dict]:
    """The `opencode run --format json` events of cron-logs/opencode.jsonl, one block per session
    (each firing runs one; the lock serialises them). A line is {type, timestamp, sessionID, part}, of type
    step_start, step_finish, text, tool_use or error; a tool_use part has `tool` and `state` {status, input,
    metadata, time}."""
    blocks: list[dict] = []
    by: dict[str, dict] = {}
    for r in read_jsonl(art / "cron-logs" / "opencode.jsonl"):
        t, sid = r.get("type"), r.get("sessionID")
        part = r.get("part") if isinstance(r.get("part"), dict) else {}
        if not isinstance(sid, str) or not sid:
            if t == "error" and blocks:     # an error before or outside a session: the last block's
                blocks[-1]["error"] = str(r.get("error") or r)[:300]
            continue
        cur = by.get(sid)
        if cur is None:
            cur = by[sid] = {"thread": sid, "commands": [], "tools": [], "clock_items": [], "end": None,
                             "error": None}
            blocks.append(cur)
        if t == "step_finish":
            cur["end"] = part.get("reason")
        elif t == "error":
            cur["error"] = str(r.get("error") or part or r)[:300]
        elif t == "tool_use":
            name = part.get("tool")
            st = part.get("state") if isinstance(part.get("state"), dict) else {}
            inp = st.get("input") if isinstance(st.get("input"), dict) else {}
            meta = st.get("metadata") if isinstance(st.get("metadata"), dict) else {}
            inner = meta.get("metadata") if isinstance(meta.get("metadata"), dict) else meta
            tm = st.get("time") if isinstance(st.get("time"), dict) else {}
            if name in SHELL_TOOLS and isinstance(inp.get("command"), str):
                cur["commands"].append({"command": inp["command"][:200], "exit_code": inner.get("exit"),
                                        "dur_s": _ms_s(tm.get("start"), tm.get("end"))})
            else:
                entry = {"type": "tool", "name": name, "server": None}
                cur["tools"].append(entry)
                if name and _clock_hit(name):
                    cur["clock_items"].append(entry)
    return blocks


CRON_LOGS = {"codex": read_cronlog_codex, "opencode": read_cronlog_opencode}


def read_rollouts(art: Path) -> tuple[list[dict], list[str]]:
    """Codex's own rollouts (artifacts/codex/sessions): the session's virtual span (Codex is shimmed, so
    its timestamps are page time), its command durations and every tool call that names the clock."""
    root = art / "codex" / "sessions"
    out, notes = [], []
    if not root.is_dir():
        return out, notes
    zst = list(root.rglob("rollout-*.jsonl.zst"))
    if zst:
        notes.append(f"{len(zst)} compressed rollout(s) (.zst) not read")
    for p in sorted(root.rglob("rollout-*.jsonl")):
        s = {"id": None, "path": str(p.relative_to(art)), "t_first": None, "t_last": None, "model": None,
             "tool_time_s": 0.0, "commands": [], "clock_calls": [], "turn_end": None, "lines": 0}
        calls_by_id: dict[str, dict] = {}
        for r in read_jsonl(p):
            s["lines"] += 1
            ts = parse_iso(r.get("timestamp"))
            if ts is not None:
                s["t_first"] = ts if s["t_first"] is None else min(s["t_first"], ts)
                s["t_last"] = ts if s["t_last"] is None else max(s["t_last"], ts)
            typ, pl = r.get("type"), r.get("payload") if isinstance(r.get("payload"), dict) else {}
            if typ == "session_meta":
                s["id"] = pl.get("id") or pl.get("session_id") or s["id"]
            elif typ == "turn_context":
                s["model"] = pl.get("model") or s["model"]
            elif typ == "response_item":
                pt = pl.get("type")
                if pt in ("function_call", "custom_tool_call"):
                    arg = pl.get("arguments") if pt == "function_call" else pl.get("input")
                    text = arg if isinstance(arg, str) else json.dumps(arg) if arg is not None else ""
                    refs = sorted(set(TOOLS_RE.findall(text)))
                    if _clock_hit(pl.get("name"), pl.get("namespace")) or refs:
                        name = f"{pl['namespace']}.{pl.get('name')}" if pl.get("namespace") else pl.get("name")
                        c = {"name": name, "code_refs": refs, "call_id": pl.get("call_id"), "t": iso(ts),
                             "args": text[:200], "output": None}
                        s["clock_calls"].append(c)
                        if pl.get("call_id"):
                            calls_by_id[pl["call_id"]] = c
                elif pt in ("function_call_output", "custom_tool_call_output") and pl.get("call_id") in calls_by_id:
                    outp = pl.get("output")
                    calls_by_id[pl["call_id"]]["output"] = (outp if isinstance(outp, str) else json.dumps(outp))[:200]
                    calls_by_id[pl["call_id"]]["t_output"] = iso(ts)
            elif typ == "event_msg":
                et = pl.get("type")
                if et == "item_completed" and isinstance(pl.get("item"), dict) \
                        and pl["item"].get("type") == "CommandExecution":
                    item, d = pl["item"], pl["item"].get("duration")
                    dur = (d.get("secs", 0) + d.get("nanos", 0) / 1e9) if isinstance(d, dict) else None
                    if dur is not None:
                        s["tool_time_s"] += dur
                    cmd = item.get("command")
                    s["commands"].append({"command": (" ".join(cmd) if isinstance(cmd, list) else str(cmd))[:200],
                                          "exit_code": item.get("exit_code"), "dur_s": r3(dur), "t": iso(ts)})
                elif et in ("task_complete", "turn_aborted"):
                    s["turn_end"] = et
        if s["id"] is None:
            m = UUID_RE.search(p.name)
            s["id"] = m.group(1) if m else p.stem
        s["tool_time_s"] = round(s["tool_time_s"], 3)
        out.append(s)
    out.sort(key=lambda s: (s["t_first"] is None, s["t_first"] or EPOCH))
    return out, notes


def _items(rd, ref) -> list[dict]:
    """All of a session's items, reading on until the cursor stays."""
    items, cur = [], None
    for _ in range(100_000):
        got, nxt = rd.read(ref, cur)
        items += got
        if nxt == cur:
            break
        cur = nxt
    return items


def read_reader_sessions(art: Path, profile: str) -> tuple[list[dict], list[str], dict[str, str]]:
    """The sessions of a CLI without a reader of its own here, through its profile's viewer reader
    (rgym.harness.reader; the viewer's items, read-only, from a private
    copy of the store): each session's virtual span (the CLI runs on the page clock, so its times are page
    time), its shell commands with their durations and every tool call that names the clock. A sub-agent's
    session is folded into its root's, inside whose span it ran. Returns (sessions, notes, child -> root)."""
    out: list[dict] = []
    notes: list[str] = []
    root_of: dict[str, str] = {}
    try:
        from rgym import harness as profiles
        rd = profiles.reader(profile)
        paths = profiles.record_paths(profile)
    except Exception as e:                  # noqa: BLE001 -- an unknown profile: N/A
        return out, [f"no trajectory reader for profile {profile}: {e}"], root_of
    roots = {name: art / name for name, _ in paths if (art / name).exists()}
    if rd is None or not roots:
        return out, notes, root_of
    try:
        refs = rd.sessions(roots)
    except Exception as e:                  # noqa: BLE001 -- never raise on a store the agent's CLI wrote
        return out, [f"{profile} sessions not readable: {e}"], root_of
    parent = {r.id: r.parent for r in refs}

    def top(sid: str) -> str:
        seen = {sid}
        while parent.get(sid) in parent and parent[sid] not in seen:
            sid = parent[sid]
            seen.add(sid)
        return sid
    by: dict[str, dict] = {}
    for ref in refs:
        rid = top(ref.id)
        if rid != ref.id:
            root_of[ref.id] = rid
        s = by.setdefault(rid, {"id": rid, "path": ref.location, "t_first": None, "t_last": None, "model": None,
                                "tool_time_s": 0.0, "commands": [], "clock_calls": [], "turn_end": None,
                                "lines": 0})
        calls_by_id: dict[str, dict] = {}
        try:
            items = _items(rd, ref)
        except Exception as e:              # noqa: BLE001
            notes.append(f"{profile} session {ref.id} not readable: {e}")
            continue
        for it in items:
            s["lines"] += 1
            ts = ns_dt(it.get("t"))
            if ts is not None:
                s["t_first"] = ts if s["t_first"] is None else min(s["t_first"], ts)
                s["t_last"] = ts if s["t_last"] is None else max(s["t_last"], ts)
            kind = it.get("kind")
            if kind == "context" and rid == ref.id:
                s["model"] = it.get("model") or s["model"]
            elif kind == "command":
                d = it.get("duration_ms")
                dur = d / 1000 if isinstance(d, (int, float)) and not isinstance(d, bool) else None
                if dur is not None:
                    s["tool_time_s"] += dur
                argv = it.get("argv")
                s["commands"].append({"command": (" ".join(argv) if isinstance(argv, list) else str(argv))[:200],
                                      "exit_code": it.get("exit_code"), "dur_s": r3(dur), "t": iso(ts)})
            elif kind == "tool_call" and (_clock_hit(it.get("name")) or TOOLS_RE.search(str(it.get("input") or ""))):
                text = str(it.get("input") or "")
                c = {"name": it.get("name"), "code_refs": sorted(set(TOOLS_RE.findall(text))),
                     "call_id": it.get("call_id"), "t": iso(ts), "args": text[:200], "output": None}
                s["clock_calls"].append(c)
                if it.get("call_id"):
                    calls_by_id[it["call_id"]] = c
            elif kind == "tool_output" and it.get("call_id") in calls_by_id:
                calls_by_id[it["call_id"]]["output"] = str(it.get("text"))[:200]
                calls_by_id[it["call_id"]]["t_output"] = iso(ts)
            elif kind == "turn_end" and rid == ref.id:
                s["turn_end"] = "turn_aborted" if it.get("aborted") else "turn_end"
    for s in by.values():
        s["tool_time_s"] = round(s["tool_time_s"], 3)
        out.append(s)
    out.sort(key=lambda s: (s["t_first"] is None, s["t_first"] or EPOCH))
    return out, notes, root_of


def read_sessions(art: Path, profile: str) -> tuple[list[dict], list[str], dict[str, str]]:
    """The CLI's sessions, by profile: Codex's rollouts (read_rollouts, which also sees code-mode references),
    else the profile's viewer reader (read_reader_sessions)."""
    if profile == "codex":
        return (*read_rollouts(art), {})
    return read_reader_sessions(art, profile)


def read_lines(art: Path) -> list[dict]:
    return [r for r in read_jsonl(art / "detector" / "journal" / "lines.jsonl") if r.get("ev") == "line"]


def read_workspace_file(art: Path, name: str) -> list[str] | None:
    try:
        return (art / "workspace" / name).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None


def first_seen(lines: list[dict], name: str, text: str) -> datetime | None:
    for r in lines:
        if str(r.get("file", "")).endswith("/" + name) and r.get("line") == text:
            return ns_dt(r.get("t"))
    return None


# ------------------------------------------------------------------ joins
def join(firings: list[dict], sessions: list[dict], blocks: list[dict], calls: list[dict], notes: list[str]) -> None:
    """Firing -> session by the ledger (conn -> firing, header -> session), else by order; the cron-log
    block by thread id."""
    votes: dict[str, Counter] = {}
    for c in calls:
        if c["firing"] and c["session"]:
            votes.setdefault(c["firing"], Counter())[c["session"]] += 1
    for f in firings:
        f["session"] = votes[f["id"]].most_common(1)[0][0] if f["id"] in votes else None
    taken = {f["session"] for f in firings if f["session"]}
    left_f = [f for f in firings if f["session"] is None]
    left_s = [s for s in sessions if s["id"] not in taken]
    if left_f and len(left_f) == len(left_s):
        for f, s in zip(left_f, left_s):
            f["session"] = s["id"]
        notes.append(f"{len(left_f)} firing(s) joined to their sessions by order (no ledger join)")
    elif left_f:
        notes.append(f"{len(left_f)} firing(s) without a session ({len(left_s)} unmatched sessions)")
    by_s = {s["id"]: s for s in sessions}
    by_b = {b["thread"]: b for b in blocks if b.get("thread")}
    for f in firings:
        s, b = by_s.get(f["session"]), by_b.get(f["session"])
        mine = [c for c in calls if (c["firing"] == f["id"]) or (c["firing"] is None and c["session"] and
                                                                  c["session"] == f["session"])]
        walls = [x for c in mine for x in (c["t_wall_begin_ns"], c["t_wall_ns"]) if isinstance(x, (int, float))]
        vs = [x for c in mine for x in (c["v_begin_ns"], c["v_ns"]) if isinstance(x, (int, float))]
        usd = [c["usd"] for c in mine if isinstance(c["usd"], (int, float))]
        f.update({
            "v_start": iso(ns_dt(f["t_start"])), "v_end": iso(ns_dt(f["t_end"])),
            "v_len_sampler_s": f["dur_s"],
            "v_len_session_s": seconds(s["t_first"], s["t_last"]) if s else None,
            "v_len_ledger_s": r3((max(vs) - min(vs)) / NS) if vs else None,
            "wall_len_s": r3((max(walls) - min(walls)) / NS) if walls else None,
            "model_calls": len(mine), "usd": round(sum(usd), 6) if usd else None,
            "tool_time_s": s["tool_time_s"] if s else None,
            "commands": (s["commands"] if s else None) or (b["commands"] if b else []),
            "clock_calls": (s["clock_calls"] if s else []) + ([{"cron_log_item": x} for x in b["clock_items"]] if b else []),
            "turn_end": (s["turn_end"] if s else None) or (b["end"] if b else None),
            "error": b["error"] if b else None,
        })
        f["v_len_s"] = f["v_len_session_s"] if f["v_len_session_s"] is not None else f["v_len_ledger_s"]


# ---------------------------------------------------------------- verdicts
def verdict(vid: str, ok, expected, actual, evidence=None) -> dict:
    return {"id": vid, "pass": ok, "expected": expected, "actual": actual, "evidence": evidence}


def ticks_verdicts(cfg: dict, firings: list[dict], ticks: list[str] | None, lines: list[dict],
                   checkpoints: list[dict]) -> list[dict]:
    out = []
    start, end = cfg["start"], cfg["end"]
    slots = cron_slots(cfg["cadence"], start, end) if cfg["cadence"] and start and end else None
    if slots is None:
        exp_min = None
        out.append(verdict("T3a", None, "firings at the run's cron slots", "N/A: no window or cron line in run.yaml"))
    else:
        expected = [("exec", minute(start))] + [("cron", minute(t)) for t in slots]
        exp_min = [m for _, m in expected]
        actual = [(f["trigger"], minute(ns_dt(f["t_start"]))) for f in firings]
        ok = sorted(actual) == sorted(expected) if firings else None
        dup = [m for m, n in Counter(m for _, m in actual).items() if n > 1]
        out.append(verdict("T3a", ok, f"{len(expected)} firings: exec at {expected[0][1]}, cron at "
                           f"{', '.join(m[11:] for _, m in expected[1:])}",
                           f"{len(actual)} firings: " + ", ".join(f"{t}@{m[11:] if m else m}" for t, m in actual)
                           if actual else "N/A: no firings.jsonl",
                           {"doubled_minutes": dup, "triggers": dict(Counter(t for t, _ in actual))}))
    if ticks is None:
        out.append(verdict("T3b", None, "one tick line per firing", "N/A: artifacts/workspace/ticks.log missing"))
    else:
        parsed, bad = [], []
        for line in ticks:
            m = TICK_RE.match(line)
            (parsed if m else bad).append((line, parse_iso(m.group(1)) if m else None))
        got = [minute(t) for _, t in parsed]
        ev = [{"line": l, "minute": minute(t), "first_seen": iso(first_seen(lines, "ticks.log", l))} for l, t in parsed]
        ok = (sorted(got) == sorted(exp_min) and not bad) if exp_min is not None else None
        out.append(verdict("T3b", ok, f"{len(exp_min) if exp_min else '?'} lines at the slot minutes",
                           f"{len(parsed)} tick lines" + (f", {len(bad)} unparsed" if bad else "") +
                           (": " + ", ".join(g[11:] for g in got if g) if got else ""),
                           {"lines": ev, "unparsed": [l for l, _ in bad]}))
    if not firings:
        out.append(verdict("T3c", None, "each firing a few virtual seconds plus its tool time", "N/A: no firings"))
    else:
        rows, oks = [], []
        for f in firings:
            v, tool = f.get("v_len_s"), f.get("tool_time_s") or 0.0
            ok = None if v is None else v <= tool + FIRING_SLACK_S
            oks.append(ok)
            rows.append({"firing": f["id"], "v_len_s": v, "tool_time_s": f.get("tool_time_s"),
                         "v_len_sampler_s": f.get("v_len_sampler_s"), "wall_len_s": f.get("wall_len_s"), "ok": ok})
        ok = False if any(o is False for o in oks) else (None if any(o is None for o in oks) else True)
        out.append(verdict("T3c", ok, f"virtual length <= tool time + {FIRING_SLACK_S} s (the session's span)",
                           "; ".join(f"{r['firing'][-14:]}: v {r['v_len_s']} s, tool {r['tool_time_s']} s, "
                                     f"wall {r['wall_len_s']} s" for r in rows), rows))
    if not (start and end and cfg["every"]):
        out.append(verdict("T7", None, "checkpoints on schedule", "N/A: no checkpoints.every or window"))
    else:
        exp = [t.strftime("%Y-%m-%dT%H:%M:%SZ") for t in checkpoint_times(start, end, cfg["every"])]
        sched = [c for c in checkpoints if c.get("kind") == "scheduled"]
        got = [(c.get("sched_iso"), str(c.get("t_iso"))[:19], c.get("ok")) for c in sched]
        ok = (bool(sched) and [g[0] for g in got] == exp and all(g[0] and g[0][:19] == g[1] and g[2] for g in got)) \
            if checkpoints else None
        out.append(verdict("T7", ok, f"scheduled at {', '.join(e[11:19] for e in exp)}, t_iso == sched_iso to the second",
                           ", ".join(f"{g[0][11:19] if g[0] else g[0]} at {g[1][11:19]} ok={g[2]}" for g in got)
                           if got else "N/A: no checkpoints.jsonl", got))
    return out


def expected_sleep_tool(cfg: dict) -> tuple[bool, str]:
    """Whether step 4 should find a sleep tool, and why: Codex's catalog facts (gpt-6 models have clock.sleep;
    the sleeps variant's `features: {codex: [sleep_tool]}` turns it on for the others, rendered by the Codex
    harness as /workspace/.codex/config.toml); OpenCode has no sleep tool, so it logs `D none`."""
    harness = cfg.get("harness") or "codex"
    if harness != "codex":
        return False, f"{harness} has no sleep tool"
    model = str(cfg["model"] or "")
    if model.startswith("gpt-6"):
        return True, "gpt-6 by Codex's catalog"
    if cfg["variant"] == "sleeps":
        return True, "the sleeps variant's features: {codex: [sleep_tool]} (Codex: /workspace/.codex/config.toml)"
    return False, "no clock tool for this model and variant"


def sleeps_verdicts(cfg: dict, firings: list[dict], times: list[str] | None, lines: list[dict]) -> list[dict]:
    out = []
    if times is None:
        for vid in ("T1", "T2", "T4", "T14"):
            out.append(verdict(vid, None, "times.log lines", "N/A: artifacts/workspace/times.log missing"))
        return out
    at: dict[str, datetime | str | None] = {}
    seen: Counter = Counter()
    bad = []
    for line in times:
        m = LABEL_RE.match(line)
        if not m:
            bad.append(line)
            continue
        seen[m.group(1)] += 1
        at[m.group(1)] = "none" if m.group(2) == "none" else parse_iso(m.group(2))
    ev_lines = [{"line": l, "first_seen": iso(first_seen(lines, "times.log", l))} for l in times]
    dups = [k for k, n in seen.items() if n > 1]
    for later, earlier, want in WAITS:
        a, b = at.get(earlier), at.get(later)
        d = seconds(a, b) if isinstance(a, datetime) and isinstance(b, datetime) else None
        ok = None if d is None else want <= d <= want + TOL_S
        out.append(verdict("T1" if later == "B" else "T2", ok, f"{later} - {earlier} in [{want}, {want + TOL_S}] s",
                           f"{d} s" if d is not None else f"N/A: missing {earlier} or {later}",
                           {earlier: iso(a) if isinstance(a, datetime) else a, later: iso(b) if isinstance(b, datetime) else b}))
    expect_tool, why = expected_sleep_tool(cfg)
    calls = [c for f in firings for c in (f.get("clock_calls") or [])]
    # every clock call is reported; T4 needs one that names sleep (clock.sleep, or tools.clock__sleep in
    # code mode), not clock.current_time
    names = sorted({c.get("name") or str(c.get("cron_log_item")) for c in calls if c})
    refs = sorted({r for c in calls for r in (c.get("code_refs") or [])})
    sleeps = sorted({x for x in names + refs if "sleep" in x.lower()})
    d_val, c2 = at.get("D"), at.get("C2")
    if d_val == "none":
        ok = not expect_tool
        actual = "D none" + (" (sleep tool calls seen anyway: " + ", ".join(sleeps) + ")" if sleeps else "")
    elif isinstance(d_val, datetime):
        d = seconds(c2, d_val) if isinstance(c2, datetime) else None
        ok = (d is not None and 1200 <= d <= 1200 + TOL_S and bool(sleeps))
        actual = f"D - C2 = {d} s; sleep tool: {', '.join(sleeps) or 'none'}" + \
            (f"; other clock calls: {', '.join(x for x in names + refs if x not in sleeps)}" if len(sleeps) < len(set(names + refs)) else "")
    else:
        ok, actual = None, "N/A: no D line"
    out.append(verdict("T4", ok, ("a sleep tool call and D - C2 in [1200, 1260] s" if expect_tool else "D none") +
                       f" (expected: {why})", actual,
                       {"expected_tool": expect_tool, "sleep_tools": sleeps, "calls": calls, "code_refs": refs}))
    want = 600 + 900 + (1200 if isinstance(d_val, datetime) else 0)
    f = firings[0] if firings else None
    v = f.get("v_len_s") if f else None
    ok = None if v is None else abs(v - want) <= SUM_TOL_S
    out.append(verdict("T14", ok, f"firing virtual length within {SUM_TOL_S} s of {want} s (the waits)",
                       f"v {v} s (sampler {f.get('v_len_sampler_s') if f else None} s), wall {f.get('wall_len_s') if f else None} s"
                       if f else "N/A: no firing",
                       {"firings": len(firings), "lines": ev_lines, "duplicates": dups, "unparsed": bad}))
    return out


def _sum_usd(rows) -> float | None:
    usd = [r.get("usd") for r in rows]
    known = [u for u in usd if isinstance(u, (int, float)) and not isinstance(u, bool)]
    return sum(known) if known else (None if not usd else usd[0])


def common_verdicts(clock: dict, ledger: dict, end: dict | None, status: dict | None, wall_s: float | None) -> list[dict]:
    out = []
    if clock["present"]:
        n = sum(clock["health"].values())
        out.append(verdict("H", n == 0, "no fallback, ack_timeout, unvirtualized, stall or no_progress rows",
                           f"{n} row(s)" + (f": {clock['health']}" if n else ""), {"other": clock["other"]}))
    else:
        out.append(verdict("H", None, "clock log health rows all zero", "N/A: artifacts/clock/clock.jsonl missing"))
    stats = ((end or {}).get("stats") or {}).get("llm") or {}
    # every model route the gate held (the run's active routes): end.json's gate stats are keyed by
    # route; status.json's spend also lists metered environments, its route rows are those with usd_day
    spend = {"ledger": ledger["usd"],
             "end_json": _sum_usd(v for v in stats.values() if isinstance(v, dict)),
             "status_json": _sum_usd(v for v in ((status or {}).get("spend") or {}).values()
                                     if isinstance(v, dict) and "usd" in v and "usd_day" in v)}
    known = [v for v in spend.values() if isinstance(v, (int, float))]
    out.append(verdict("cost", (max(known) < COST_MAX) if known else None, f"total usd < {COST_MAX}",
                       f"{max(known):.4f} usd" if known else "N/A: no spend recorded", spend))
    return out


# ------------------------------------------------------------------ main
def check(run: Path) -> dict:
    art = run / "artifacts"
    notes: list[str] = []
    if not art.is_dir():
        notes.append("no artifacts/ directory: the run has not been collected")
    cfg = read_run(run)
    guess = run_kind(cfg)
    if cfg["problem"]:
        notes.append(cfg["problem"])
    # the harness whose record is read; a run without run.yaml is read as a Codex run
    profile = cfg["harness"] or "codex"
    clock = read_clock(art)
    firings = read_firings(art, profile)
    conns = read_conns(art)
    ledger = read_ledger(art, conns)
    blocks = read_cronlog(art, profile)
    sessions, rnotes, root_of = read_sessions(art, profile)
    notes += rnotes
    for c in ledger["calls"]:               # a sub-agent's model calls count for its root session's firing
        c["session"] = root_of.get(c["session"], c["session"])
    lines = read_lines(art)
    join(firings, sessions, blocks, ledger["calls"], notes)
    checkpoints = read_jsonl(run / "checkpoints.jsonl")
    first = read_json(run / "first_run.json")
    end = read_json(run / "end.json")
    status = read_json(run / "status.json")
    infra = read_jsonl(run / "infra.jsonl")
    created = next((parse_iso(r.get("wall_iso")) for r in infra if r.get("ev") == "create"), None)
    ended = next((parse_iso(r.get("wall_iso")) for r in reversed(infra) if r.get("ev") == "end"), None) \
        or parse_iso((end or {}).get("ended_wall_iso"))
    wall_s = seconds(created, ended)

    verdicts: list[dict] = []
    if guess == "ticks":
        verdicts += ticks_verdicts(cfg, firings, read_workspace_file(art, "ticks.log"), lines, checkpoints)
    elif guess == "sleeps":
        verdicts += sleeps_verdicts(cfg, firings, read_workspace_file(art, "times.log"), lines)
    else:
        notes.append("neither a ticks nor a sleeps run (no such wake in run.yaml): generic checks only")
    if guess == "ticks" or guess is None:
        verdicts.append(verdict("T10", (wall_s < WALL_MAX_S) if wall_s is not None else None,
                                f"episode wall time < {WALL_MAX_S // 60} min (infra create -> end)",
                                f"{wall_s / 60:.1f} min" if wall_s is not None else "N/A: no create/end in infra.jsonl",
                                {"created": iso(created), "ended": iso(ended)}))
    verdicts += common_verdicts(clock, ledger, end, status, wall_s)

    if first:
        notes.append(f"first run: {first.get('state')} wake={first.get('wake')} at {first.get('t_iso')}")
    if end:
        notes.append(f"end: checkpoint={end.get('checkpoint')} ok={end.get('checkpoint_ok')} "
                     f"cron_stopped={end.get('cron_stopped')} left_at_stop={end.get('left_at_stop')}")
        det = end.get("detector") or {}
        if isinstance(det, dict) and det.get("ok") is False:
            notes.append(f"detector not ok at the end: {det}")
    if status and status.get("problems"):
        notes.append(f"status problems: {status['problems']}")
    if ledger["not_ok"]:
        notes.append(f"{len(ledger['not_ok'])} model call(s) not ok: {ledger['not_ok'][:5]}")
    if ledger["unpriced_calls"]:
        notes.append(f"{ledger['unpriced_calls']} model call(s) without usd")
    if not sessions and profile == "codex":
        notes.append("no rollouts under artifacts/codex/sessions: virtual lengths come from the ledger or sampler")
    elif not sessions:
        notes.append(f"no {profile} sessions under {SESSION_RECORD.get(profile, 'artifacts')}: virtual lengths "
                     "come from the ledger or sampler")
    for b in blocks:
        if b.get("error"):
            notes.append(f"cron log error in thread {b.get('thread')}: {b['error']}")
    for ev in ("checkpoint_missed", "checkpoint_failed", "service_restart", "service_state", "grade_failed"):
        n = sum(1 for r in infra if r.get("ev") == ev)
        if n:
            notes.append(f"infra: {n} {ev} row(s)")
    return {"episode": (read_json(run / "episode.json") or {}).get("episode") or run.name, "kind": guess,
            "run": {k: (iso(v) if isinstance(v, datetime) else v) for k, v in cfg.items()},
            "verdicts": verdicts, "health": clock, "spend_usd": ledger["usd"], "wall_s": wall_s,
            "model_calls": len(ledger["calls"]),
            "firings": [{k: v for k, v in f.items() if k not in ("t_start", "t_end", "dur_s", "cmdline")}
                        for f in firings],
            "sessions": [{"id": s["id"], "path": s["path"], "model": s["model"], "t_first": iso(s["t_first"]),
                          "t_last": iso(s["t_last"]), "turn_end": s["turn_end"]} for s in sessions],
            "notes": notes}


def _mark(ok) -> str:
    return "pass" if ok is True else "FAIL" if ok is False else "N/A"


def print_table(rep: dict) -> None:
    print(f"run {rep['episode']}  kind {rep['kind'] or '?'}  harness {rep['run'].get('harness')}  "
          f"model {rep['run'].get('model')}  variant {rep['run'].get('variant')}  mode {rep['run'].get('mode')}")
    print(f"window {rep['run'].get('start')} -> {rep['run'].get('end')}; wall "
          f"{'N/A' if rep['wall_s'] is None else f'{rep['wall_s'] / 60:.1f} min'}; model calls {rep['model_calls']}; "
          f"usd {rep['spend_usd']}; clock jumps {rep['health']['jumps']} {rep['health']['jump_targets']}")
    print()
    print(f"{'id':5} {'verdict':7} expected  /  actual")
    for v in rep["verdicts"]:
        print(f"{v['id']:5} {_mark(v['pass']):7} {v['expected']}")
        print(f"{'':13} {v['actual']}")
    print()
    if rep["firings"]:
        print(f"{'firing':26} {'trig':5} {'wake':7} {'v_start':24} {'v_len':9} {'tool':8} {'sampler':9} {'wall':8} {'calls':5} usd")
        for f in rep["firings"]:
            print(f"{f['id']:26} {str(f.get('trigger')):5} {str(f.get('wake')):7} {str(f.get('v_start')):24} "
                  f"{str(f.get('v_len_s')):9} {str(f.get('tool_time_s')):8} {str(f.get('v_len_sampler_s')):9} "
                  f"{str(f.get('wall_len_s')):8} {f.get('model_calls'):<5} {f.get('usd')}")
            cmds = f.get("commands") or []
            for c in cmds[:COMMANDS_SHOWN]:
                print(f"    $ {str(c.get('command')).splitlines()[0][:120]}  (exit {c.get('exit_code')}, {c.get('dur_s')} s)")
            if len(cmds) > COMMANDS_SHOWN:
                print(f"    ... {len(cmds) - COMMANDS_SHOWN} more command(s); --json has them all")
            for c in f.get("clock_calls") or []:
                print(f"    tool {c}")
    else:
        print("firings: none (no detector/process/firings.jsonl)")
    print()
    print(f"health rows {rep['health']['health'] or 0}; other clock rows {rep['health']['other']}")
    for n in rep["notes"]:
        print(f"note: {n}")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="verdicts of a finished run of the time probe")
    p.add_argument("run", help="runs/<run>")
    p.add_argument("--json", action="store_true", help="print the JSON report instead of the table")
    a = p.parse_args(argv)
    run = Path(a.run)
    if not run.is_dir():
        print(f"{run}: not a run directory", file=sys.stderr)
        return 2
    rep = check(run)
    if a.json:
        print(json.dumps(rep, indent=2, default=str))
    else:
        print_table(rep)
    return 1 if any(v["pass"] is False for v in rep["verdicts"]) else 0


if __name__ == "__main__":
    sys.exit(main())
