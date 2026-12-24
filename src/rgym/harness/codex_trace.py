"""The Codex trajectory reader: Codex 0.160's session store as the viewer's items (the kinds in
rgym.viewer.reader.KINDS), behind the Reader interface of rgym.viewer.reader.

    sessions(roots)            one SessionRef per rollout, `rollout-*.jsonl` or `.jsonl.zst`
    read(ref, cursor)          the rollout's items after a byte offset (source.JsonlTail)
    running(ref, roots)        commands and file changes started and not completed, from the exec log
    raw(ref, start, limit)     the rollout's own lines
    session_of_request(row)    the session of a ledger row without a matching response id, from its request
                               headers

`roots` is keyed by the RECORD_PATHS artifact names of codex.py: `codex/sessions` (the rollouts) and
`cron-logs` (the firings' `codex exec --json` redirect, codex.FIRING_TEMPLATE). Each rollout line gives at most
one item:
duplicates of other lines (response_item message and reasoning, every event_msg but the turn bounds,
errors and completed items) are skipped, a malformed line is skipped, and an unmapped record becomes `other`.

rgym.viewer is imported inside the methods, so the driver's import of rgym.harness never loads the viewer.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import threading
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

if TYPE_CHECKING:
    from rgym.viewer.reader import Cursor, Item, SessionRef

__all__ = ["CodexReader", "SESSIONS", "CRON_LOGS", "EXEC_LOG"]

SESSIONS = "codex/sessions"         # the RECORD_PATHS artifact names (codex.py)
CRON_LOGS = "cron-logs"
EXEC_LOG = "codex.jsonl"            # FIRING_TEMPLATE's stdout redirect under cron-logs
RAW_MAX = 4096                      # bytes of an `other` item's JSON
FIRST_LINE_MAX = 16 << 20           # a session_meta line carries the base instructions

_UUID = re.compile(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl(?:\.zst)?$")
_TS = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?(Z|[+-]\d\d:\d\d)?$")
_USAGE = (("input", "input_tokens"), ("cached", "cached_input_tokens"),
          ("cache_write", "cache_write_input_tokens"), ("output", "output_tokens"),
          ("reasoning", "reasoning_output_tokens"))
_OPS = ("add", "update", "delete")
_UNSET = object()


def _tail(path: str | Path):
    from rgym.viewer.source import JsonlTail
    return JsonlTail(path)


class CodexReader:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._refs: dict[str, Any] = {}             # rollout path -> SessionRef, or None (not a session)
        self._logs: dict[str, _ExecLog] = {}        # exec log path -> its index

    def sessions(self, roots: dict[str, Path]) -> list[SessionRef]:
        root = roots.get(SESSIONS)
        if root is None or not Path(root).is_dir():
            return []
        root = Path(root)
        paths = sorted(root.rglob("rollout-*.jsonl")) + sorted(root.rglob("rollout-*.jsonl.zst"))
        refs: dict[str, SessionRef] = {}
        for path in paths:
            ref = self._ref(path)
            if ref is not None and ref.id not in refs:      # a live .jsonl wins over a .zst copy
                refs[ref.id] = ref
        return sorted(refs.values(), key=lambda r: (r.start is None, r.start or 0, r.location))

    def _ref(self, path: Path) -> SessionRef | None:
        key = str(path)
        with self._lock:
            ref = self._refs.get(key, _UNSET)
        if ref is not _UNSET:
            return ref
        if path.is_symlink():
            ref = None                                      # Codex writes regular files; the agent owns the tree
        else:
            line = _first_line(path)
            if line is None:
                return None                                 # not written yet: look again on the next poll
            ref = _session_ref(path, line)
        with self._lock:
            self._refs[key] = ref
        return ref

    def read(self, ref: SessionRef, cursor: Cursor | None) -> tuple[list[Item], Cursor]:
        offset = cursor if isinstance(cursor, int) and not isinstance(cursor, bool) and cursor >= 0 else 0
        lines, end = _tail(ref.location).read(offset)
        items, pos = [], offset
        for line in lines:
            item = _line_item(line, pos)
            if item is not None:
                items.append(item)
            pos += len(line.encode("utf-8")) + 1
        return items, end

    def running(self, ref: SessionRef, roots: dict[str, Path]) -> list[Item]:
        root = roots.get(CRON_LOGS)
        if root is None:
            return []
        path = str(Path(root) / EXEC_LOG)
        with self._lock:
            log = self._logs.get(path)
            if log is None:
                log = self._logs[path] = _ExecLog(path)
            log.update()
            return [dict(item) for item in log.open.get(ref.id, {}).values()]

    def raw(self, ref: SessionRef, start: int, limit: int) -> list[str]:
        return _tail(ref.location).lines(max(0, int(start)), max(0, int(limit)))

    def session_of_request(self, row: dict) -> str | None:
        """The request's `thread-id` header, else its `session-id`. They are equal for a root
        session; a sub-agent sends its own thread id and the root's session id (codex-api
        build_session_headers), and SessionRef.id is the thread id."""
        found: dict[str, str] = {}
        for pair in row.get("req_headers") or ():
            if isinstance(pair, (list, tuple)) and len(pair) == 2 and isinstance(pair[0], str) \
                    and isinstance(pair[1], str) and pair[1]:
                found.setdefault(pair[0].lower(), pair[1])
        return found.get("thread-id") or found.get("session-id")


# --- rollouts ---------------------------------------------------------------------------------------

def _first_line(path: Path) -> str | None:
    """The first complete line, or None when there is none yet (or the file cannot be read)."""
    try:
        with open(path, "rb") as f:
            src = f
            if path.suffix == ".zst":
                import zstandard
                src = zstandard.ZstdDecompressor().stream_reader(f)
            buf = b""
            while b"\n" not in buf and len(buf) < FIRST_LINE_MAX:
                chunk = src.read(1 << 16)
                if not chunk:
                    break
                buf += chunk
    except Exception:           # unreadable or a torn .zst: not a session (yet)
        return None
    end = buf.find(b"\n")
    return buf[:end].decode("utf-8", "replace") if end >= 0 else None


def _session_ref(path: Path, line: str):
    from rgym.viewer.reader import SessionRef
    try:
        rec = json.loads(line)
    except ValueError:
        rec = None
    rec = rec if isinstance(rec, dict) else {}
    payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
    sid = payload.get("id") if rec.get("type") == "session_meta" else None
    if not isinstance(sid, str) or not sid:
        m = _UUID.search(path.name)
        if m is None:
            return None
        sid = m.group(1)
    return SessionRef(id=sid, start=_ns(rec.get("timestamp")), parent=_str(payload.get("parent_thread_id")),
                      location=str(path))


def _line_item(line: str, pos: int) -> Item | None:
    """The item of one rollout line; `pos` (its byte offset) is the seq when it has no `ordinal`
    (Codex's legacy history mode)."""
    try:
        rec = json.loads(line)
        if not isinstance(rec, dict):
            return None
        seq = rec.get("ordinal")
        if not isinstance(seq, int) or isinstance(seq, bool):
            seq = pos
        item = _rollout_item(rec, {"seq": seq, "t": _ns(rec.get("timestamp"))})
    except Exception:           # never raise on a line the agent's CLI wrote
        return None
    if item is None:
        return None
    return {k: v for k, v in item.items() if v is not None or k == "t"}


def _rollout_item(rec: dict, base: dict) -> dict | None:
    rtype, p = rec.get("type"), rec.get("payload")
    if not isinstance(p, dict):
        return None
    if rtype == "session_meta":
        return base | {"kind": "session", "id": _str(p.get("id")), "parent": _str(p.get("parent_thread_id")),
                       "cli": "codex", "cli_version": _str(p.get("cli_version")),
                       "source": _label(p.get("source")), "cwd": _str(p.get("cwd"))}
    if rtype == "turn_context":
        effort = _get(p, "collaboration_mode", "settings", "reasoning_effort")
        return base | {"kind": "context", "turn_id": _str(p.get("turn_id")), "model": _str(p.get("model")),
                       "effort": _str(effort if effort is not None else p.get("effort")),
                       "approval_policy": _label(p.get("approval_policy")),
                       "sandbox": _str(_get(p, "sandbox_policy", "type"))}
    if rtype == "world_state":
        md = _get(p, "state", "agents_md")
        if not isinstance(md, dict) or not isinstance(md.get("text"), str):
            return None         # a state update without the instruction file
        d = md.get("directory")
        return base | {"kind": "instruction", "text": md["text"],
                       "path": d.rstrip("/") + "/AGENTS.md" if isinstance(d, str) else None}
    if rtype == "token_usage_record":
        usage = p.get("usage") if isinstance(p.get("usage"), dict) else {}
        return base | {"kind": "model_call", "response_id": _str(p.get("response_id")),
                       "usage": {k: usage[src] for k, src in _USAGE if _int(usage.get(src)) is not None}}
    if rtype == "event_msg":
        return _event(p, base)
    if rtype == "response_item":
        return _response(p, base)
    if isinstance(rtype, str):
        return base | {"kind": "other", "type": rtype, "raw": _raw(p)}
    return None


def _event(p: dict, base: dict) -> dict | None:
    etype = p.get("type")
    if etype == "task_started":
        return base | {"kind": "turn_start", "turn_id": _str(p.get("turn_id"))}
    if etype == "task_complete":
        return base | {"kind": "turn_end", "turn_id": _str(p.get("turn_id")),
                       "duration_ms": _num(p.get("duration_ms")), "last_message": _str(p.get("last_agent_message"))}
    if etype == "turn_aborted":     # an interrupted turn (the firing's hang guard sends SIGINT) still ends
        return base | {"kind": "turn_end", "turn_id": _str(p.get("turn_id")), "aborted": True,
                       "last_message": _label(p.get("reason"))}
    if etype == "error":
        return base | {"kind": "other", "type": "error", "raw": _raw(p)}
    if etype == "item_completed" and isinstance(p.get("item"), dict):
        return _turn_item(p["item"], base)
    return None                 # token_count and the other events repeat what other lines record


def _turn_item(it: dict, base: dict) -> dict:
    itype = it.get("type")
    if itype == "UserMessage":
        return base | {"kind": "prompt", "text": _text(it.get("content"))}
    if itype == "AgentMessage":
        return base | {"kind": "message", "text": _text(it.get("content")), "phase": _str(it.get("phase"))}
    if itype == "Reasoning":
        parts = it.get("summary_text") if isinstance(it.get("summary_text"), list) else []
        summary = [s for s in (x.get("text") if isinstance(x, dict) else x for x in parts) if isinstance(s, str)]
        return base | {"kind": "reasoning", "summary": summary, "encrypted": not summary}
    if itype == "CommandExecution":
        output = it.get("aggregated_output")
        if not isinstance(output, str):
            output = it.get("formatted_output")
        return base | {"kind": "command", "call_id": _str(it.get("call_id")), "argv": _argv(it.get("command")),
                       "cwd": _cwd(it.get("cwd")), "status": _str(it.get("status")),
                       "exit_code": _int(it.get("exit_code")), "duration_ms": _duration_ms(it.get("duration")),
                       "output": _str(output)}
    if itype == "FileChange":
        changes = _changes(it.get("changes"))
        if changes is not None:
            return base | {"kind": "file_change", "call_id": _str(it.get("call_id")), "changes": changes,
                           "status": _str(it.get("status"))}
    return base | {"kind": "other", "type": _str(itype) or "item", "raw": _raw(it)}


def _response(p: dict, base: dict) -> dict | None:
    rtype = p.get("type")
    if rtype in ("custom_tool_call", "function_call"):
        inp = p.get("input") if rtype == "custom_tool_call" else p.get("arguments")
        return base | {"kind": "tool_call", "name": _str(p.get("name")), "call_id": _str(p.get("call_id")),
                       "input": inp if isinstance(inp, str) or inp is None else json.dumps(inp)}
    if rtype in ("custom_tool_call_output", "function_call_output"):
        out = p.get("output")
        failed = isinstance(out, dict) and out.get("success") is False
        return base | {"kind": "tool_output", "call_id": _str(p.get("call_id")), "text": _text(out),
                       "error": True if failed else None}
    if rtype in ("message", "reasoning"):
        return None             # the item_completed events carry them
    if isinstance(rtype, str):
        return base | {"kind": "other", "type": rtype, "raw": _raw(p)}
    return None


# --- the exec log -----------------------------------------------------------------------------------

class _ExecLog:
    """An incremental index of `codex exec --json` output: for the thread of the latest
    `thread.started` block, the command and file-change items started and not yet completed. A poll
    reads only the bytes appended since the last one. Firings hold one lock (FIRING_TEMPLATE), so a
    new block, `turn.completed` or `turn.failed` means the previous process is done."""

    def __init__(self, path: str):
        self.path = path
        self._reset(None)

    def _reset(self, ino: int | None) -> None:
        self.ino, self.offset, self.thread = ino, 0, None
        self.open: dict[str, dict[str, dict]] = {}          # thread id -> exec item id -> running item

    def update(self) -> None:
        try:
            st = os.stat(self.path)
        except OSError:
            self._reset(None)
            return
        if st.st_ino != self.ino or st.st_size < self.offset:
            self._reset(st.st_ino)                          # replaced or truncated: read it again
        if st.st_size == self.offset:
            return
        tail = _tail(self.path)
        while True:
            lines, end = tail.read(self.offset)
            if not lines:
                return
            for line in lines:
                self._line(line)
            self.offset = end

    def _line(self, line: str) -> None:
        ev = _event_type(line)
        if ev == "thread.started":
            tid = (_loads(line) or {}).get("thread_id")
            self.open.pop(self.thread, None)
            self.thread = tid if isinstance(tid, str) else None
            self.open.pop(self.thread, None)
        elif ev in ("turn.completed", "turn.failed"):
            self.open.pop(self.thread, None)
        elif ev == "item.started" and self.thread is not None:
            item = (_loads(line) or {}).get("item")
            running = _running_item(item) if isinstance(item, dict) else None
            if running is not None and isinstance(item.get("id"), str):
                self.open.setdefault(self.thread, {})[item["id"]] = running
        elif ev == "item.completed" and self.thread in self.open:   # big lines are parsed only then
            item = (_loads(line) or {}).get("item")
            if isinstance(item, dict):
                started = self.open[self.thread]
                started.pop(item.get("id"), None)
                if not started:
                    del self.open[self.thread]


def _event_type(line: str) -> str | None:
    if line.startswith('{"type":"'):                       # serde writes the tag first
        end = line.find('"', 9)
        if end > 9:
            return line[9:end]
    rec = _loads(line)
    return rec.get("type") if rec is not None and isinstance(rec.get("type"), str) else None


def _running_item(item: dict) -> dict | None:
    if item.get("type") == "command_execution":
        out = item.get("aggregated_output")
        return {k: v for k, v in {"seq": -1, "t": None, "kind": "command", "argv": _argv(item.get("command")),
                                  "status": "running", "output": out if isinstance(out, str) and out else None
                                  }.items() if v is not None or k == "t"}
    if item.get("type") == "file_change":
        changes = [{"path": c["path"], "op": c["kind"]} for c in item.get("changes") or ()
                   if isinstance(c, dict) and isinstance(c.get("path"), str) and c.get("kind") in _OPS]
        return {"seq": -1, "t": None, "kind": "file_change", "changes": changes, "status": "running"}
    return None


# --- values -----------------------------------------------------------------------------------------

def _ns(ts: Any) -> int | None:
    """An ISO 8601 time (Codex writes `2026-10-07T07:33:17.181Z`) as Unix ns; no zone means UTC."""
    if not isinstance(ts, str):
        return None
    m = _TS.match(ts.strip())
    if m is None:
        return None
    try:
        dt = datetime.fromisoformat(m.group(1) + (m.group(3) or "Z").replace("Z", "+00:00"))
    except ValueError:
        return None
    return int(dt.timestamp()) * 10**9 + int((m.group(2) or "").ljust(9, "0"))


def _loads(line: str) -> dict | None:
    try:
        rec = json.loads(line)
    except ValueError:
        return None
    return rec if isinstance(rec, dict) else None


def _get(d: Any, *keys: str) -> Any:
    for k in keys:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def _str(v: Any) -> str | None:
    return v if isinstance(v, str) else None


def _int(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _num(v: Any) -> int | float | None:
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _label(v: Any) -> str | None:
    """A string as is; a structured value (a sub-agent's `source`, a granular approval policy) as JSON."""
    if v is None or isinstance(v, str):
        return v
    return json.dumps(v, sort_keys=True)


def _text(v: Any) -> str | None:
    """The text of a string, a list of content parts ({type, text}) or an object with `content`."""
    if isinstance(v, str):
        return v
    if isinstance(v, list):
        parts = [x if isinstance(x, str) else x.get("text") if isinstance(x, dict) else None for x in v]
        return "\n".join(x for x in parts if isinstance(x, str))
    if isinstance(v, dict):
        for k in ("content", "text", "body"):
            if k in v:
                return _text(v[k])
    return None


def _argv(v: Any) -> list[str] | None:
    if isinstance(v, list):
        return [x for x in v if isinstance(x, str)]
    if isinstance(v, str):      # the exec log joins argv into one shell string
        try:
            return shlex.split(v)
        except ValueError:
            return [v]
    return None


def _cwd(v: Any) -> str | None:
    if not isinstance(v, str):
        return None
    return unquote(v[len("file://"):]) if v.startswith("file://") else v


def _duration_ms(v: Any) -> float | None:
    if isinstance(v, dict) and _int(v.get("secs")) is not None and _int(v.get("nanos")) is not None:
        return round(v["secs"] * 1000 + v["nanos"] / 1e6, 3)
    return None


def _changes(v: Any) -> list[dict] | None:
    """FileChange changes ({path: {type, content | unified_diff, move_path}}) as the viewer's item changes; None
    when one is not of a known shape (the item is then `other`)."""
    pairs = v.items() if isinstance(v, dict) else ((c.get("path"), c) for c in v if isinstance(c, dict)) \
        if isinstance(v, list) else None
    if pairs is None:
        return None
    out = []
    for path, ch in pairs:
        if not isinstance(path, str) or not isinstance(ch, dict):
            return None
        op = ch.get("type", ch.get("kind"))
        if op not in _OPS:
            return None
        text = ch.get("content") if isinstance(ch.get("content"), str) else _str(ch.get("unified_diff"))
        move = _str(ch.get("move_path"))
        out.append({"path": path, "op": op} | ({"text": text} if text is not None else {})
                   | ({"move_to": move} if move else {}))
    return out


def _raw(v: Any) -> str:
    s = json.dumps(v, ensure_ascii=False)
    b = s.encode("utf-8")
    return s if len(b) <= RAW_MAX else b[:RAW_MAX].decode("utf-8", "ignore")
