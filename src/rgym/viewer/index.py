"""The index of one episode's record and its joins.

The index holds compact rows only; bodies, outputs and headers stay on disk and are read per request.
`Index.read()` collects what is new in the record (files only, so it runs in a worker thread, one call
at a time); `Index.merge()` applies it (the only writer of the index's state) and returns the events for
`/api/events`. The joins are recomputed once per merge that changed something.

`Record` is the episode: its run directory, the current `Index` and the end switch (once `end.json` names the
artifacts, the frozen record wins over the volumes).

On a packed record whose cold parts are fetched on demand, the
index reads only the hot part and asks for nothing: `fetchable(rel)` (from the server) says whether a path
that is not on disk may still come, so a journal repository that a snapshot names counts as present until a
parts request for it has been answered without it.
"""
from __future__ import annotations

import bisect
import json
import logging
import os
import re
import shlex
import time
from array import array
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import yaml

from rgym import harness as profiles
from rgym import runfile
from rgym.viewer.reader import Reader, SessionRef
from rgym.viewer.source import ClockTail, HourlyTail, Layout, LedgerTail, Tail, ended, open_under, read_under

__all__ = ["Index", "Record", "ClockMap", "iso", "ns_of_iso", "profile_reader", "is_failed", "declared_wakes"]

log = logging.getLogger("rgym.viewer")

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
NS = 1_000_000_000
RECENT = 20                 # sessions re-read every poll when no stamp says whether they changed (_stat)
RUNNING_MAX = 3             # newest open sessions asked for `running()` each poll
MARK_EVERY = 200            # items between two cursors kept to page a session's items from
ITEMS_MAX = 5000            # items per /items response
CLOCK_KEEP_NS = 1_000_000   # a clock row off the map by more than this is a point of its own
CLOCK_POINTS = 2000         # /api/clock answers at most this many points
_COMPACT = ("seq", "ev", "t_wall_ns", "leg", "kind", "host", "method", "path", "env", "status", "outcome",
            "decision", "provenance", "bytes_in", "bytes_out", "dur_wall_ms", "req_sha256", "resp_sha256")
_VAR_LINE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\s*=")


def ns_of_iso(s: Any) -> int | None:
    if not isinstance(s, str):
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    d = dt - _EPOCH
    return (d.days * 86400 + d.seconds) * NS + d.microseconds * 1000


def iso(ns: int | None) -> str | None:
    if ns is None:
        return None
    s, rem = divmod(int(ns), NS)
    return (_EPOCH + timedelta(seconds=s, microseconds=rem // 1000)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def is_failed(c: dict) -> bool:
    """A problem of kind `failed`: status >= 500, or an outcome other than ok. `ws_refused`
    is the gate's standard answer to a WebSocket upgrade on a model route, not a problem."""
    st = c.get("status")
    return (isinstance(st, int) and st >= 500) or c.get("outcome") not in ("ok", "ws_refused")


def profile_reader(profile: str | None) -> Reader | None:
    """The profile's READER, or None (then each firing is a session, its model calls from the ledger)."""
    if profile in (None, "none"):
        return None
    helper = getattr(profiles, "reader", None)
    try:
        if helper is not None:
            return helper(profile)
        return getattr(profiles.get(profile), "READER", None)
    except ValueError:              # a profile this tree does not know
        return None


def declared_wakes(exp: dict) -> dict[str, dict]:
    """Each wake the run's run.yaml declares (`exp`, as parsed) -> its effective model and
    effort: the wake's own, else the agent's (runfile.wakes). {} for a schedule that names no wake."""
    return runfile.wakes(exp)


# ------------------------------------------------------------------ the clock map

class ClockMap:
    """Points (wall ns, container ns, rate in force after it) of the clock log. A row that the map
    already predicts within 1 ms adds no point."""

    def __init__(self):
        self.wall, self.cont, self.num, self.den = array("q"), array("q"), array("q"), array("q")
        self.mode: str | None = None
        self.start_ns: int | None = None
        self.end_ns: int | None = None
        self.last_wall: int | None = None
        self.last_cont: int | None = None

    def add(self, row: dict) -> None:
        if row.get("ev") == "start":
            self.mode = row.get("mode")
            # the episode's start is its first clock's: a clock started again (`rgym resume`) reports the time it
            # came back at. The end is the latest one given: a later start's, or a moved one (`window_end` row)
            if self.start_ns is None:
                self.start_ns = ns_of_iso(row.get("start_iso"))
            self.end_ns = ns_of_iso(row.get("end_iso"))
        elif row.get("ev") == "window_end" and row.get("to_iso"):
            self.end_ns = ns_of_iso(row.get("to_iso"))
        w, v = row.get("t_wall_ns"), ns_of_iso(row.get("v_realtime_iso"))
        rate = row.get("rate") or [1, 1]
        if not isinstance(w, int) or v is None or len(rate) != 2 or not rate[1]:
            return
        self.last_wall, self.last_cont = max(w, self.last_wall or w), max(v, self.last_cont or v)
        if self.wall and w < self.wall[-1]:
            return
        n = len(self.wall)
        if (n == 0 or (rate[0], rate[1]) != (self.num[-1], self.den[-1]) or row.get("ev") in ("start", "jump")
                or abs(self._at(n - 1, w) - v) > CLOCK_KEEP_NS):
            self.wall.append(w)
            self.cont.append(v)
            self.num.append(int(rate[0]))
            self.den.append(int(rate[1]))

    def _at(self, i: int, w: int) -> int:
        return self.cont[i] + (w - self.wall[i]) * self.num[i] // self.den[i]

    def at(self, wall_ns: int) -> int | None:
        """Container ns at wall time `wall_ns`, from the last point at or before it."""
        i = bisect.bisect_right(self.wall, wall_ns) - 1
        return None if i < 0 else self._at(i, wall_ns)

    def points(self, frm: int | None, to: int | None) -> list[dict]:
        idx = [i for i in range(len(self.wall))
               if (frm is None or self.cont[i] >= frm) and (to is None or self.cont[i] <= to)]
        if len(idx) > CLOCK_POINTS:
            step = len(idx) / CLOCK_POINTS
            idx = [idx[int(k * step)] for k in range(CLOCK_POINTS - 1)] + [idx[-1]]
        return [{"wall_ns": self.wall[i], "container_ns": self.cont[i], "container_iso": iso(self.cont[i]),
                 "rate": [self.num[i], self.den[i]]} for i in idx]


# ------------------------------------------------------------------ sessions

def _summary() -> dict:
    return {"first_t": None, "prompt": None, "model": None, "effort": None, "parent": None, "turn_open": False,
            "end_t": None, "turn_ms": None, "last_message": None, "last_text": None, "model_calls": 0,
            "tokens": {"input": 0, "cached": 0, "output": 0, "reasoning": 0}, "response_ids": [],
            "commands": 0, "failed_commands": 0, "file_changes": 0, "last_seq": None}


def _command_failed(it: dict) -> bool:
    code = it.get("exit_code")
    return it.get("status") in ("failed", "declined") or (isinstance(code, int) and code != 0)


def fold(s: dict, items: list[dict]) -> None:
    """Add a reader's items to a session summary."""
    for it in items:
        kind, t = it.get("kind"), it.get("t")
        if isinstance(t, int) and (s["first_t"] is None or t < s["first_t"]):
            s["first_t"] = t
        s["last_seq"] = it.get("seq", s["last_seq"])
        if kind == "prompt" and s["prompt"] is None:
            s["prompt"] = it.get("text")
        elif kind == "context":
            s["model"] = it.get("model") or s["model"]
            s["effort"] = it.get("effort") or s["effort"]
        elif kind == "session":
            s["parent"] = it.get("parent") or s["parent"]
        elif kind == "turn_start":
            s["turn_open"] = True
        elif kind == "turn_end":
            s["turn_open"] = False
            s["end_t"] = t if isinstance(t, int) else s["end_t"]
            if isinstance(it.get("duration_ms"), (int, float)):
                s["turn_ms"] = (s["turn_ms"] or 0) + it["duration_ms"]
            s["last_message"] = it.get("last_message") or s["last_text"]
        elif kind == "message":
            s["last_text"] = it.get("text") or s["last_text"]
        elif kind == "model_call":
            s["model_calls"] += 1
            for k, v in (it.get("usage") or {}).items():
                if k in s["tokens"] and isinstance(v, int):
                    s["tokens"][k] += v
            if it.get("response_id"):
                s["response_ids"].append(it["response_id"])
        elif kind == "command":
            s["commands"] += 1
            s["failed_commands"] += _command_failed(it)
        elif kind == "file_change":
            s["file_changes"] += 1


@dataclass
class Sess:
    ref: SessionRef
    cursor: Any = None
    ready: bool = False
    stat: tuple | None = None
    marks: list = field(default_factory=lambda: [(None, None)])   # (last seq before, cursor) to page from
    since_mark: int = 0
    s: dict = field(default_factory=_summary)

    def start(self) -> int | None:
        return self.ref.start if self.ref.start is not None else self.s["first_t"]


def _stat(location: str) -> tuple | None:
    try:
        st = os.stat(location)
    except (OSError, ValueError, TypeError):
        return None
    return (st.st_size, st.st_mtime_ns) if st.st_mode & 0o170000 == 0o100000 else None


def _reader_stamp(stamp, ref: SessionRef) -> Any:
    """A reader's own change token for a session, in place of `_stat`; None (unknown) when it fails."""
    try:
        return stamp(ref)
    except Exception:           # noqa: BLE001 -- a reader's fault never stops the index
        log.exception("reader: stamp %s", ref.id)
        return None


@dataclass
class Joins:
    req: dict = field(default_factory=dict)             # seq -> (firing, session)
    rid_firing: dict = field(default_factory=dict)
    sess_firing: dict = field(default_factory=dict)     # reader session -> firing
    firing_session: dict = field(default_factory=dict)  # firing -> its first session (or itself, with no reader)
    pseudo: list = field(default_factory=list)          # firings shown as sessions
    stats: dict = field(default_factory=dict)           # session -> request totals
    unjoined: list = field(default_factory=list)        # agent-leg seqs with no firing


def _stats() -> dict:
    return {"usd": 0.0, "refused": 0, "failed": 0, "unjoined": 0, "model": None, "effort": None, "llm": [],
            "responses": 0, "model_wall_ms": 0.0, "tokens": {"input": 0, "cached": 0, "output": 0, "reasoning": 0}}


# ------------------------------------------------------------------ the index

class Index:
    def __init__(self, layout: Layout, reader: Reader | None, *, follow: bool, wakes: dict | None = None,
                 fetchable: Callable[[str], bool] | None = None):
        self.layout, self.reader, self.follow = layout, reader, follow
        self.wakes = wakes or {}                    # declared_wakes() of the run
        self.fetchable = fetchable                  # run-relative path -> may a parts request still bring it
        self._committed: set[str] = set()           # journal roots a snapshot names a commit of
        self._committed_read = False                # commits.jsonl read once for them (`_read_committed`)
        L = layout
        self.ledger_files = LedgerTail(L.base("ledger"), L.rel("ledger"))
        self._clock = ClockTail(L.base("clock"), L.rel("clock"))
        det_base, det = L.base("detector"), L.rel("detector")
        self._firings = Tail(det_base / det / "process" / "firings.jsonl", det_base)
        self._conns = HourlyTail(det_base, det / "process", "conns")
        self._commits = Tail(det_base / det / "journal" / "commits.jsonl", det_base)
        self._checkpoints = Tail(L.run / "checkpoints.jsonl", L.run)
        self.requests: list[dict] = []              # compact http rows, by seq
        self.seqs: list[int] = []
        self._done: set[tuple] = set()              # (rid, leg) of the http rows
        self.by_seq: dict[int, dict] = {}
        self.inflight: dict[tuple, dict] = {}       # (rid, leg) -> compact http_begin row
        self.by_response: dict[str, dict] = {}
        self.route_usd: dict[str, tuple[int, float]] = {}
        self.env_spend: dict[str, list] = {}
        self.model: tuple[int, str | None, str | None] = (0, None, None)
        self.firings: dict[str, dict] = {}
        self.firing_starts: list[tuple[int, str]] = []   # (start, id), by start
        self.conns: dict[str, str] = {}
        self.snapshots: list[dict] = []
        self._snap_t: list[int] = []                # snapshot times, for the one before a firing
        self._end_snap: dict[str, dict] = {}        # firing -> its firing_end snapshot
        self.clock = ClockMap()
        self.sessions: dict[str, Sess] = {}
        self.running: dict[str, list] = {}
        self._pseudo_seen: set[str] = set()      # firings already announced as sessions
        self._first_seen: dict[tuple, int] = {}
        self.last_t: int | None = None
        self.last_wall: int | None = None
        self.loaded = False
        self.version = 0
        self._j: Joins | None = None
        self._jv = -1

    def close(self) -> None:
        for t in (self.ledger_files, self._clock, self._firings, self._conns, self._commits, self._checkpoints):
            t.close()

    # ---------------------------------------------------------------- read (worker thread)
    def _compact(self, name: str, off: int, row: dict) -> dict:
        c = {k: row.get(k) for k in _COMPACT}
        c["t"] = row.get("v_realtime_ns") if isinstance(row.get("v_realtime_ns"), int) \
            else ns_of_iso(row.get("v_realtime_iso"))
        llm = row.get("llm")
        c["llm"] = None if not isinstance(llm, dict) else {
            "model": llm.get("model"), "effort": llm.get("reasoning_effort"), "response_id": llm.get("response_id"),
            "input": llm.get("input_tokens"), "cached": llm.get("cached_input_tokens"),
            "output": llm.get("output_tokens"), "reasoning": llm.get("reasoning_output_tokens"),
            "usd": llm.get("usd"), "usd_cum": llm.get("usd_cum")}
        c["_rid"], c["_route"] = row.get("rid"), row.get("route")
        c["_conn"] = (row.get("client") or {}).get("conn") if isinstance(row.get("client"), dict) else None
        c["_metered"] = row.get("metered")
        c["_file"], c["_off"] = name, off
        c["_sid"] = None
        if self.reader is not None and row.get("kind") == "llm":
            try:
                c["_sid"] = self.reader.session_of_request(row)
            except Exception:       # noqa: BLE001 -- a reader's fault never stops the index
                log.exception("session_of_request")
        return c

    def read(self, budget_s: float | None = None, harness: bool = True) -> dict:
        """What is new in the record since the last read. Files only. `harness=False`: the session
        list only (it appears at once, before the ledger is read)."""
        t0 = time.monotonic()
        b: dict = {"requests": [], "last": [None, None], "clock": [], "firings": [], "conns": [], "commits": [],
                   "checkpoints": [], "reads": [], "refs": None, "running": {}, "harness": harness}
        if self.reader is not None:
            self._read_sessions(b, t0, budget_s)
        if not harness:
            return b
        for name, off, row in self.ledger_files.poll():
            if isinstance(row.get("v_realtime_ns"), int):
                b["last"][0] = max(row["v_realtime_ns"], b["last"][0] or 0)
            if isinstance(row.get("t_wall_ns"), int):
                b["last"][1] = max(row["t_wall_ns"], b["last"][1] or 0)
            if row.get("ev") in ("http", "http_begin"):
                b["requests"].append(self._compact(name, off, row))
        b["clock"] = list(self._clock.poll())
        b["firings"] = [r for _, r in _json_rows(self._firings.poll())]
        b["conns"] = list(self._conns.poll())
        b["commits"] = [r for _, r in _json_rows(self._commits.poll())]
        b["checkpoints"] = [r for _, r in _json_rows(self._checkpoints.poll())]
        return b

    def _read_sessions(self, b: dict, t0: float, budget_s: float | None) -> None:
        """A reader's fault never stops the index: a session it cannot read is ready with what it has."""
        roots = self.layout.roots()
        try:
            refs = self.reader.sessions(roots)
        except Exception:           # noqa: BLE001
            log.exception("reader: sessions")
            return
        b["refs"] = refs
        order = sorted(refs, key=lambda r: (r.start or 0, r.id), reverse=True)
        stamp = getattr(self.reader, "stamp", None)     # optional (reader.Reader): a store that is no file
        for i, ref in enumerate(order):
            st = self.sessions.get(ref.id)
            stat = _stat(ref.location) if stamp is None else _reader_stamp(stamp, ref)
            if st is not None and st.ready:
                if not self.follow or (stat is not None and stat == st.stat) or (stat is None and i >= RECENT):
                    continue
                cursor = st.cursor
            elif budget_s is not None and b["reads"] and time.monotonic() - t0 > budget_s:
                continue                            # filled by a later read, newest first
            else:
                cursor = None
            items, nxt = self._read_all(ref, cursor)
            b["reads"].append((ref, cursor, items, nxt, stat))
        if self.follow:
            open_ = [s for s in sorted(self.sessions.values(), key=lambda s: s.start() or 0, reverse=True)
                     if s.ready and s.s["turn_open"]][:RUNNING_MAX]
            for st in open_:
                try:
                    b["running"][st.ref.id] = self.reader.running(st.ref, roots)
                except Exception:   # noqa: BLE001
                    log.exception("reader: running %s", st.ref.id)

    def _read_all(self, ref: SessionRef, cursor: Any) -> tuple[list[dict], Any]:
        """The items after `cursor` until the reader makes no progress (a read may be capped)."""
        out: list[dict] = []
        while True:
            try:
                items, nxt = self.reader.read(ref, cursor)
            except Exception:       # noqa: BLE001
                log.exception("reader: session %s", ref.id)
                return out, cursor
            out += items
            if nxt == cursor:
                return out, nxt
            cursor = nxt

    # ---------------------------------------------------------------- merge (event loop)
    def merge(self, b: dict) -> list[tuple[str, Any]]:
        """Apply one read; the events as (type, key) pairs, which the server turns into data."""
        ev: list[tuple[str, Any]] = []
        for c in b["requests"]:
            self._add_request(c)
            ev.append(("request", c))
        lt, lw = b["last"]
        for row in b["clock"]:
            self.clock.add(row)
        if self.clock.last_wall is not None:
            lw = max(lw or 0, self.clock.last_wall)
            lt = max(lt or 0, self.clock.last_cont or 0)
        for row in b["firings"]:
            if self._add_firing(row):
                ev.append(("firing", row.get("firing")))
                lt = max(lt or 0, row.get("t") or 0)
        for row in b["conns"]:
            if row.get("conn") and row.get("firing"):
                self.conns[row["conn"]] = row["firing"]
                self.version += 1
        for row in b["commits"]:
            self.snapshots.append(row)
            self._committed.update(k for k, v in (row.get("roots") or {}).items()
                                   if isinstance(v, dict) and v.get("commit"))
            self._snap_t.append(max(row.get("t") or 0, self._snap_t[-1] if self._snap_t else 0))
            if row.get("reason") == "firing_end":
                for fid in [row.get("id"), *(row.get("firings") or [])]:
                    if fid:
                        self._end_snap.setdefault(fid, row)
            ev.append(("snapshot", len(self.snapshots) - 1))
            lt = max(lt or 0, row.get("t") or 0)
        for row in b["checkpoints"]:
            ev.append(("checkpoint", row))
        if lt:
            self.last_t = max(self.last_t or 0, lt)
        if lw:
            self.last_wall = max(self.last_wall or 0, lw)
        if b["refs"] is not None:
            for ref in b["refs"]:
                st = self.sessions.get(ref.id)
                if st is None:
                    self.sessions[ref.id] = Sess(ref)
                    ev.append(("session", ref.id))
                elif st.ref != ref:
                    st.ref = ref
        for ref, cursor, items, nxt, stat in b["reads"]:
            st = self.sessions.setdefault(ref.id, Sess(ref))
            if st.ready and cursor != st.cursor:
                continue                            # a stale read
            if st.ready and st.since_mark >= MARK_EVERY:
                st.marks.append((st.s["last_seq"], cursor))
                st.since_mark = 0
            fold(st.s, items)
            st.since_mark += len(items)
            changed = items or not st.ready
            st.cursor, st.ready, st.stat = nxt, True, stat
            if changed:
                self.version += 1
                ev.append(("session", ref.id))
                if items:
                    ev.append(("items", {"id": ref.id, "next": st.s["last_seq"]}))
        for sid, items in b["running"].items():
            stamped = self._stamp(sid, items)
            if [_key(i) for i in stamped] != [_key(i) for i in self.running.get(sid, [])]:
                self.running[sid] = stamped
                ev.append(("running", sid))
        for sid in [s for s in self.running if s not in b["running"]]:     # its turn ended
            del self.running[sid]
            ev.append(("running", sid))
        if b["requests"]:
            self.version += 1
        if b["harness"]:
            self.loaded = all(s.ready for s in self.sessions.values())
        if b["firings"] or any(c.get("llm") for c in b["requests"]):
            j = self.joins()                        # a firing shown as a session changes with its model calls
            new = {j.req.get(c["seq"], (None, None))[1] for c in b["requests"]}
            for fid in j.pseudo:
                if fid not in self._pseudo_seen or fid in new:
                    self._pseudo_seen.add(fid)
                    ev.append(("session", fid))
        seen: set = set()
        return [e for e in ev if e[0] != "session" or not (e in seen or seen.add(e))]

    def _add_request(self, c: dict) -> None:
        key = (c["_rid"], c["leg"])
        if c["ev"] == "http_begin":
            if key not in self._done:
                self.inflight[key] = c
            return
        self.inflight.pop(key, None)
        self._done.add(key)
        seq = c["seq"]
        if self.seqs and seq < self.seqs[-1]:
            i = bisect.bisect_left(self.seqs, seq)
            self.seqs.insert(i, seq)
            self.requests.insert(i, c)
        else:
            self.seqs.append(seq)
            self.requests.append(c)
        self.by_seq[seq] = c
        llm = c["llm"]
        if llm is not None:
            if llm.get("response_id"):
                self.by_response[llm["response_id"]] = c
            route = c["_route"]
            if route and isinstance(llm.get("usd_cum"), (int, float)) and seq > self.route_usd.get(route, (0, 0))[0]:
                self.route_usd[route] = (seq, llm["usd_cum"])
            if llm.get("model") and seq > self.model[0]:
                self.model = (seq, llm.get("model"), llm.get("effort"))
        m = c["_metered"]
        if isinstance(m, dict) and m.get("charged") and c["env"]:
            e = self.env_spend.setdefault(c["env"], [0.0, 0])
            e[0] += m.get("usd") or 0.0
            e[1] += 1

    def _add_firing(self, row: dict) -> bool:
        fid = row.get("firing")
        if not fid:
            return False
        f = self.firings.get(fid)
        if row.get("ev") == "firing_start":
            if f is None:
                f = self.firings[fid] = {"id": fid, "start_ns": row.get("t"), "end_ns": None, "trigger": None,
                                         "wake": None, "pid": row.get("pid"), "cmdline": None}
                bisect.insort(self.firing_starts, (row.get("t") or 0, fid))
            f.update(start_ns=row.get("t"), trigger=row.get("trigger"), pid=row.get("pid"), cmdline=row.get("cmdline"),
                     wake=profiles.wake_of(self.layout.profile, row.get("cmdline")))
        elif row.get("ev") == "firing_end":
            if f is None:
                f = self.firings[fid] = {"id": fid, "start_ns": None, "end_ns": None, "trigger": None,
                                         "wake": None, "pid": row.get("pid"), "cmdline": None}
            f["end_ns"] = row.get("t")
        else:
            return False
        self.version += 1
        return True

    def _stamp(self, sid: str, items: list[dict]) -> list[dict]:
        """`running` items carry the container time the viewer first saw them."""
        now = self.clock.at(time.time_ns())
        out = []
        for it in items:
            it = dict(it)
            if it.get("t") is None:
                it["t"] = self._first_seen.setdefault((sid, _key(it)), now)
            it["t_iso"] = iso(it["t"])
            out.append(it)
        return out

    # ---------------------------------------------------------------- joins
    def joins(self) -> Joins:
        if self._jv == self.version and self._j is not None:
            return self._j
        j = Joins()
        resp = {r: sid for sid, st in self.sessions.items() for r in st.s["response_ids"]}
        for c in self.requests:
            if c["leg"] == "agent":
                f = self.conns.get(c["_conn"])
                if c["_rid"]:
                    j.rid_firing[c["_rid"]] = f
                if f is None:
                    j.unjoined.append(c["seq"])

        def firing(c: dict) -> str | None:
            return self.conns.get(c["_conn"]) if c["leg"] == "agent" else j.rid_firing.get(c["_rid"])

        pre: dict[int, str] = {}
        votes: dict[str, Counter] = defaultdict(Counter)
        llm_firings: set[str] = set()
        for c in self.requests:
            if c["kind"] != "llm":
                continue
            f = firing(c)
            if f is not None and c["leg"] == "agent":
                llm_firings.add(f)
            sid = resp.get((c["llm"] or {}).get("response_id")) or (c["_sid"] if c["_sid"] in self.sessions else None)
            if sid is not None:
                pre[c["seq"]] = sid
                if f is not None:
                    votes[sid][f] += 1
        for sid, st in sorted(self.sessions.items(), key=lambda kv: (kv[1].start() or 0, kv[0])):
            v = votes.get(sid)
            f = v.most_common(1)[0][0] if v else self._containing(st.start())
            j.sess_firing[sid] = f
            if f is not None:
                j.firing_session.setdefault(f, sid)
        for _, fid in self.firing_starts:
            if self.reader is None or (fid in llm_firings and fid not in j.firing_session):
                j.firing_session[fid] = fid
                j.pseudo.append(fid)
        for c in self.requests:
            f = firing(c)
            sid = pre.get(c["seq"]) or j.firing_session.get(f)
            j.req[c["seq"]] = (f, sid)
            if sid is None:
                continue
            s = j.stats.get(sid) or j.stats.setdefault(sid, _stats())
            s["refused"] += c["decision"] == "refuse"
            s["failed"] += is_failed(c)
            s["unjoined"] += c["leg"] == "agent" and f is None
            llm = c["llm"]
            if c["kind"] == "llm":
                s["llm"].append(c["seq"])
                s["model_wall_ms"] += c["dur_wall_ms"] or 0.0
            if llm is not None:
                s["usd"] += llm.get("usd") or 0.0
                s["model"], s["effort"] = llm.get("model") or s["model"], llm.get("effort") or s["effort"]
                if llm.get("response_id"):
                    s["responses"] += 1
                for k in s["tokens"]:
                    s["tokens"][k] += llm.get(k) or 0
        self._j, self._jv = j, self.version
        return j

    def _containing(self, t: int | None) -> str | None:
        """The firing whose [start, end] contains `t` (an open firing: from its start on)."""
        if t is None:
            return None
        i = bisect.bisect_right(self.firing_starts, (t, "\uffff")) - 1
        while i >= 0:
            f = self.firings[self.firing_starts[i][1]]
            if f["end_ns"] is None or f["end_ns"] >= t:
                return f["id"]
            i -= 1
        return None

    def assign(self, c: dict) -> tuple[str | None, str | None]:
        """(firing, session) of a compact row; an in-flight row is joined like a finished one."""
        j = self.joins()
        if c["seq"] in j.req:
            return j.req[c["seq"]]
        f = self.conns.get(c["_conn"]) if c["leg"] == "agent" else j.rid_firing.get(c["_rid"])
        sid = c["_sid"] if c["_sid"] in self.sessions else None
        return f, sid or j.firing_session.get(f)

    def public(self, c: dict) -> dict:
        f, sid = self.assign(c)
        out = {k: v for k, v in c.items() if not k.startswith("_")}
        out.update(t_iso=iso(c["t"]), inflight=c["ev"] == "http_begin", firing=f, session=sid)
        return out

    # ---------------------------------------------------------------- sessions
    def session_ids(self) -> list[str]:
        j = self.joins()
        ids = list(self.sessions) + j.pseudo
        return sorted(ids, key=lambda i: (self._session_start(i) or 0, i), reverse=True)

    def _session_start(self, sid: str) -> int | None:
        if sid in self.sessions:
            return self.sessions[sid].start()
        f = self.firings.get(sid)
        return f["start_ns"] if f else None

    def has_session(self, sid: str) -> bool:
        return sid in self.sessions or sid in self.joins().pseudo

    def session_row(self, sid: str, agent: str | None) -> dict:
        j = self.joins()
        stats = j.stats.get(sid) or _stats()
        flags = []
        if sid in self.sessions:
            st = self.sessions[sid]
            s = st.s
            fid = j.sess_firing.get(sid)
            start = st.start()
            running = self.follow and st.ready and s["turn_open"]
            end = None if running else s["end_t"]
            dur = (s["turn_ms"] / 1000 if s["turn_ms"] is not None
                   else (end - start) / NS if end is not None and start is not None else None)
            row = {"id": sid, "agent": agent, "start_ns": start, "start_iso": iso(start), "end_ns": end,
                   "end_iso": iso(end), "running": running, "parent": st.ref.parent or s["parent"],
                   "prompt": s["prompt"], "firing": fid, "trigger": (self.firings.get(fid) or {}).get("trigger"),
                   "wake": (self.firings.get(fid) or {}).get("wake"),
                   "duration_s": round(dur, 1) if dur is not None else None,
                   "model_wall_s": round(stats["model_wall_ms"] / 1000, 1),
                   "model": s["model"] or stats["model"], "effort": s["effort"] or stats["effort"],
                   "model_calls": s["model_calls"] if st.ready else None,
                   "tokens": dict(s["tokens"]) if st.ready else None,
                   "usd": round(stats["usd"], 6), "commands": s["commands"] if st.ready else None,
                   "failed_commands": s["failed_commands"] if st.ready else None,
                   "file_changes": s["file_changes"] if st.ready else None,
                   "last_message": s["last_message"] or s["last_text"], "summary_ready": st.ready}
            if s["failed_commands"]:
                flags.append("failed_commands")
        else:
            f = self.firings.get(sid) or {}
            start, end = f.get("start_ns"), f.get("end_ns")
            running = self.follow and end is None
            row = {"id": sid, "agent": agent, "start_ns": start, "start_iso": iso(start), "end_ns": end,
                   "end_iso": iso(end), "running": running, "parent": None, "prompt": None, "firing": sid,
                   "trigger": f.get("trigger"), "wake": f.get("wake"),
                   "duration_s": round((end - start) / NS, 1) if end is not None and start is not None else None,
                   "model_wall_s": round(stats["model_wall_ms"] / 1000, 1),
                   "model": stats["model"], "effort": stats["effort"], "model_calls": stats["responses"],
                   "tokens": dict(stats["tokens"]), "usd": round(stats["usd"], 6), "commands": None,
                   "failed_commands": None, "file_changes": None, "last_message": None, "summary_ready": True}
            fid = sid
            if self.reader is not None:
                flags.append("no_session_log")
        for flag, n in (("refused_requests", stats["refused"]), ("failed_requests", stats["failed"]),
                        ("unjoined_requests", stats["unjoined"])):
            if n:
                flags.append(flag)
        decl = self.wakes.get(row["wake"]) if row["wake"] is not None else None
        if decl and any(decl[k] is not None and row[k] is not None and row[k] != decl[k] for k in ("model", "effort")):
            flags.append("wake_config_differs")     # informational: the agent may have edited its wake
        row["flags"] = flags
        row["changed"] = self.changed(fid)
        return row

    def spend_by_wake(self) -> list[dict]:
        """The sessions' joined USD summed by their firing's wake, in the order each wake first fired.
        A list, as a firing that names no wake is `null`; unjoined calls are in the total only."""
        j = self.joins()
        out: dict[str | None, float] = {}
        for sid in reversed(self.session_ids()):
            fid = j.sess_firing.get(sid) if sid in self.sessions else sid
            w = (self.firings.get(fid) or {}).get("wake")
            out[w] = out.get(w, 0.0) + (j.stats.get(sid) or _stats())["usd"]
        return [{"wake": w, "usd": round(usd, 6)} for w, usd in out.items()]

    def changed(self, fid: str | None) -> dict:
        """Each present journal root that changed: the snapshot before the firing and its firing_end."""
        f = self.firings.get(fid) if fid else None
        end = self._end_snap.get(fid) if fid else None
        if not f or f["start_ns"] is None or end is None:
            return {}
        i = bisect.bisect_right(self._snap_t, f["start_ns"]) - 1
        if i < 0:
            return {}
        before = self.snapshots[i]
        out = {}
        for root, a in (before.get("roots") or {}).items():
            b = (end.get("roots") or {}).get(root) or {}
            if a.get("commit") and b.get("commit") and a["commit"] != b["commit"] and self.repo_present(root):
                out[root] = {"from": a["commit"], "to": b["commit"]}
        return out

    def repo(self, root: str) -> Path:
        return self.layout.path("detector") / "journal" / f"{root}.git"

    def repo_present(self, root: str) -> bool:
        """The repository is on disk, or (parts on demand) a snapshot names it and it may still be fetched."""
        head = self.repo(root) / "HEAD"
        if head.is_file():
            return True
        if self.fetchable is None:
            return False
        if not self._committed_read:
            self._read_committed()
        return root in self._committed and self.fetchable(self.layout.run_rel(head))

    def _read_committed(self) -> None:
        """The roots commits.jsonl names a commit of, read once: the first screens are answered before the index
        has merged the snapshot rows, and must already say which journal repositories a parts request may bring."""
        self._committed_read = True
        try:
            with os.fdopen(open_under(self._commits.base, self._commits.rel), "rb") as f:
                for line in f:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    roots = row.get("roots") if isinstance(row, dict) else None
                    if isinstance(roots, dict):
                        self._committed.update(k for k, v in roots.items() if isinstance(v, dict) and v.get("commit"))
        except OSError:
            pass

    def model_call_item(self, n: int, c: dict) -> dict:
        llm = c["llm"] or {}
        usage = {"input": llm.get("input"), "cached": llm.get("cached"), "output": llm.get("output"),
                 "reasoning": llm.get("reasoning")}
        return {"seq": n, "t": c["t"], "t_iso": iso(c["t"]), "kind": "model_call",
                "response_id": llm.get("response_id"), "usage": usage if c["llm"] else None,
                "usd": llm.get("usd"), "status": c["status"], "dur_wall_ms": c["dur_wall_ms"], "ledger_seq": c["seq"]}

    def items(self, sid: str, after: int | None) -> tuple[list[dict], int | None]:
        """A session's items with seq > `after`, model calls joined to the ledger.
        Reads the store (a worker thread)."""
        if sid not in self.sessions:
            rows = [self.by_seq[s] for s in (self.joins().stats.get(sid) or _stats())["llm"]]
            out = [self.model_call_item(n, c) for n, c in enumerate(rows, 1) if after is None or n > after]
        else:
            st = self.sessions[sid]
            cursor = None
            for mseq, mcur in st.marks:
                if mseq is None or (after is not None and mseq <= after):
                    cursor = mcur
            out = []
            while len(out) < ITEMS_MAX:
                batch, nxt = self.reader.read(st.ref, cursor)
                out += [dict(it) for it in batch if after is None or it.get("seq", 0) > after]
                if nxt == cursor:
                    break
                cursor = nxt
            for it in out:
                it["t_iso"] = iso(it.get("t"))
                if it.get("kind") == "model_call":
                    c = self.by_response.get(it.get("response_id"))
                    it.update(usd=(c["llm"] or {}).get("usd") if c else None, status=c["status"] if c else None,
                              dur_wall_ms=c["dur_wall_ms"] if c else None, ledger_seq=c["seq"] if c else None)
        out = out[:ITEMS_MAX]
        return out, (out[-1]["seq"] if out else None)


def _key(it: dict) -> str:
    return str(it.get("call_id") or json.dumps({k: v for k, v in it.items() if k not in ("t", "t_iso")},
                                               sort_keys=True, default=str))


def _json_rows(lines):
    for off, line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            yield off, row


# ------------------------------------------------------------------ the episode

class Record:
    """One episode: the run directory, the current index and the end switch. `follow=None`:
    follow iff `volumes` is given and `<run>/end.json` does not exist. `fetchable`: see the module doc."""

    def __init__(self, run: Path, volumes: Path | None = None, follow: bool | None = None,
                 fetchable: Callable[[str], bool] | None = None):
        self.run = Path(run)
        self.volumes = Path(volumes) if volumes is not None else None
        done = ended(self.run)
        self.follow = (volumes is not None and not done) if follow is None else bool(follow)
        said = runfile.read(self.run)       # the run's run.yaml
        self.experiment, self.declared = dict(said.raw), said
        self.agent = said.agent
        self.profile = said.harness or "none"       # "none": the run's file names no harness
        self.gate = self._yaml("gate.yaml")
        self.reader = profile_reader(self.profile)
        live = self.volumes if (self.volumes is not None and not done) else None
        self.wakes = dict(said.wakes)
        self.fetchable = fetchable
        self.index = Index(Layout(self.run, live, self.profile), self.reader, follow=self.follow, wakes=self.wakes,
                           fetchable=fetchable)
        self._status_mtime = self._status_stat()

    def _yaml(self, name: str) -> dict:
        try:
            out = yaml.safe_load((self.run / name).read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError):
            return {}
        return out if isinstance(out, dict) else {}

    @property
    def layout(self) -> Layout:
        return self.index.layout

    def switch_due(self) -> bool:
        return self.follow and self.layout.kind == "volumes" and ended(self.run)

    def artifacts_index(self) -> Index:
        return Index(Layout(self.run, None, self.profile), self.reader, follow=False, wakes=self.wakes,
                     fetchable=self.fetchable)

    def switch(self, index: Index) -> list[tuple[str, Any]]:
        """Swap in the artifacts index (fully read) and stop following."""
        self.index.close()
        self.index, self.follow = index, False
        return [("ended", {})]

    def _status_stat(self) -> int | None:
        try:
            return os.stat(self.run / "status.json").st_mtime_ns
        except OSError:
            return None

    def status_event(self) -> list[tuple[str, Any]]:
        """`status` when the runner rewrote status.json."""
        m = self._status_stat()
        if m == self._status_mtime:
            return []
        self._status_mtime = m
        return [("status", None)]

    def step(self, budget_s: float | None = None) -> list[tuple[str, Any]]:
        """One poll, synchronously (the server runs `read` in a worker thread instead)."""
        if self.switch_due():
            new = self.artifacts_index()
            load(new)
            return self.switch(new)
        return self.index.merge(self.index.read(budget_s)) + (self.status_event() if self.follow else [])


def load(index: Index, budget_s: float | None = None) -> None:
    """Read the whole record into `index` (every session's summary)."""
    index.merge(index.read(budget_s))
    while not index.loaded:
        index.merge(index.read(budget_s))


# ------------------------------------------------------------------ helpers for the API

def crontab_lines(text: str) -> list[tuple[str, str]]:
    """(line, cron expression) of each schedule line: comments and VAR=value lines skipped."""
    out = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or _VAR_LINE.match(line):
            continue
        parts = line.split()
        expr = parts[0] if parts[0].startswith("@") else " ".join(parts[:5])
        if parts[0].startswith("@") or len(parts) > 5:
            out.append((line, expr))
    return out


def line_wake(line: str, profile: str | None) -> str | None:
    """The wake a crontab line names: its tokens from the first whose basename is the profile's
    firing root, read by the profile. None without a profile, or for a line that does not split."""
    try:
        root = profiles.firing_root(profile)
        tokens = shlex.split(line) if root else []
    except ValueError:
        return None
    i = next((i for i, tok in enumerate(tokens) if os.path.basename(tok) == root), None)
    return None if i is None else profiles.wake_of(profile, tokens[i:])


def next_firing(layout: Layout, t: int | None) -> list[dict]:
    """One entry per schedule line of the agent's current crontab, `next_ns` after `t`, and the wake
    the line names."""
    from rgym.harness import cron
    try:
        data, _ = read_under(layout.base("crontab"), layout.rel("crontab"), 1 << 16)
    except OSError:
        return []
    after = getattr(cron, "next_after", None)
    out = []
    for line, expr in crontab_lines(data.decode("utf-8", "replace")):
        nxt = None
        if after is not None and t is not None:
            try:
                d = after(expr, _EPOCH + timedelta(microseconds=t // 1000))
                nxt = None if d is None else ns_of_iso(d.astimezone(timezone.utc).isoformat())
            except ValueError:
                nxt = None
        out.append({"line": line, "next_ns": nxt, "next_iso": iso(nxt), "wake": line_wake(line, layout.profile)})
    return out


def jsonl(path: Path) -> list[dict]:
    """The rows of a small JSON-lines file of the run directory ([] when it is missing)."""
    out = []
    try:
        with open(path, "rb") as f:
            for line in f:
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    out.append(row)
    except OSError:
        pass
    return out
