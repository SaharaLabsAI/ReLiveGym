"""The Hermes Agent trajectory reader:
Hermes's SQLite session store as the viewer's items (the kinds in rgym.viewer.reader.KINDS), behind the Reader
interface of rgym.viewer.reader.

    sessions(roots)            one SessionRef per `sessions` row with a message, of a private snapshot of the store
    read(ref, cursor)          the session's items from its `messages` rows, after a cursor [row id, turn open, gap]
    running(ref, roots)        the tool calls of the session's trailing assistant row that have no result yet
    raw(ref, start, limit)     the session row, then its message rows, as JSON text
    stamp(ref)                 what changes when the session's rows do (the core's optional re-read hook)
    session_of_request(row)    None: no Hermes request carries its session (below)

`roots` is keyed by the RECORD_PATHS artifact names of hermes.py: `hermes/home` (the Hermes home: `state.db` and,
while the gateway has it open, `state.db-wal`; `cron/executions.db`; `skills/.curator_ledger.jsonl`;
`logs/agent.log`; `pending/`) and `cron-logs` (the firings' redirect), which this reader does not need.

Snapshots, as opencode_trace.py: the store is never opened in place (SQLite's locks would reach the agent's gateway on
the same kernel). Each poll compares the identity of `state.db`, its WAL and `cron/executions.db` (+ WAL) with the
current snapshot's and only on a change copies them again, with pread, into a private temp directory, retried while
they change under the copy; the copy is opened `mode=ro`, which applies the WAL.

Sessions (Hermes 88a1c1f, schema 33; read from recorded runs of 2026-11-22). Every turn runs in the gateway: a
one-shot CLI turn (`hermes chat --oneshot`) is a `sessions` row with source `local` (created_source `cli`), cwd NULL,
title the `-c` name; its admission (`session_admissions`, the CLI's submission id as request_id, `"finite": true` in
its payload) is the user row's platform_message_id. A resume by name appends a turn to the same row (no child row). A
Hermes cron fire is a row with source `cron`, cwd the job's workdir, and one admission whose request_id is
`cron:<job id>:<execution id>` (the execution of `cron/executions.db`). The session item's source is `oneshot` (a
local session whose first admission is finite), `cli` (another local one), `cron:<job id>`, or Hermes's own source.
The cwd is the row's, else the cron job's workdir (`cron/jobs.json`), else the "Current working directory:" line of
the session's system prompt. A row with no message yet (a placeholder) is not a session here.

Items. A read starts with the header once the session has a message and its system prompt is known (or an assistant
row exists, or the session ended): `session`, `context` (model; effort when model_config has it), `instruction` (the
system prompt, path None: Hermes folds the AGENTS.md chain into it) and, for a cron fire, `other` `cron_fire` (job,
execution, scheduled instant). Then each message row, by id, its items numbered `id * SEQ_ROW + i`:
- user: `turn_start` (turn_id the admission's request id) and `prompt`; a user row while a turn is open first ends
  that turn as aborted;
- assistant: `reasoning` (the summary text; encrypted when Codex reasoning items carry encrypted content),
  `message` (phase from the Codex message item), one `tool_call` per call except `terminal`, `write_file` and
  `patch`, a `model_call` (Hermes keeps no per-call usage or response id), and, when it has no tool call,
  `turn_end`;
- tool: the call's result, matched by tool_call_id: `command` for `terminal` (argv, workdir, exit code, output),
  `file_change` for `write_file` / `patch` (paths from the result), `tool_output` otherwise;
- a compaction summary row `other` `compaction`; a clone of an earlier row (same message_uid: compaction copies the
  tail under new ids) nothing.
A terminal or file call whose result never comes is shown as a `tool_call` at the next assistant or user row, or at
the end of its turn.

The gap after a row takes the seqs from `id * SEQ_ROW + GAP_END`: when the session's last row, or the row before a
new user row, leaves a turn open and the turn's admission is terminal (no admission: the session ended), a
`turn_end` (aborted unless the admission completed; last_message the reason, as Codex's turn_aborted). Post-turn
reviews (`origin=background_review`) are not stored as messages: each
`session_model_usage` row with task `background_review` is an `other` `background_review` item at `GAP_REVIEW`
after the last row before its first_seen, once the session ended or a later row exists, with its usage, the skill
ledger entries of actor `curator` whose evidence.session_id is the session, the staged proposals of origin
`background_review` made while it ran, and its agent.log lines. The cursor is [next row id, 1 if a turn is open,
the gap items already given (1 end, 2 reviews)], so a read in steps gives the same items as one read.

Not joined to the ledger: Hermes's requests carry no session header (the gate ledger rows of a recorded run have only the
OpenAI SDK's headers; the body's `prompt_cache_key` is a hash), and state.db keeps no response id, so model calls
get no USD and requests join a session only through the firing.

rgym.viewer is imported inside the functions, so the driver's import of rgym.harness never loads the viewer.
"""

from __future__ import annotations

import errno
import json
import os
import posixpath
import re
import shutil
import sqlite3
import stat
import tempfile
import threading
import weakref
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator
from urllib.parse import quote

if TYPE_CHECKING:
    from rgym.viewer.reader import Cursor, Item, SessionRef

__all__ = ["HermesReader", "HOME", "CRON_LOGS", "DB", "WAL", "EXEC_DB", "LEDGER", "AGENT_LOG", "PENDING"]

HOME = "hermes/home"                # the RECORD_PATHS artifact names (hermes.py)
CRON_LOGS = "cron-logs"
DB, WAL = "state.db", "state.db-wal"            # never the `-shm`: SQLite rebuilds it from the WAL
EXEC_DB, EXEC_WAL = "cron/executions.db", "cron/executions.db-wal"
JOBS = "cron/jobs.json"
LEDGER = "skills/.curator_ledger.jsonl"
AGENT_LOG = "logs/agent.log"        # rotated to agent.log.1, .2, ...
PENDING = "pending"                 # pending/{memory,skills}/<id>.json, staged writes
LOCATION = "sqlite:"                # SessionRef.location: LOCATION + root + "#" + session id, never a file
SEQ_ROW = 1000                      # item seq = row id * SEQ_ROW + the item's index in its row
ROW_ITEMS = 900                     # a row's own items take indexes below this
GAP_END = 900                       # the gap after a row: unanswered calls and the turn_end of a turn left open
GAP_REVIEW = 980                    # ... and the reviews that followed it
ROWS_MAX = 500                      # message rows per read(); the core reads on until the cursor stays
RAW_MAX = 4096                      # bytes of an `other` item's JSON
TEXT_MAX = 16384                    # characters of a written file's content in a file_change
COPY_TRIES = 5
CHUNK = 1 << 20
AUX_MAX = 32 << 20                  # bytes read of the ledger or of one agent.log file
LOG_LINE_MAX = 400
REVIEW = "background_review"        # session_model_usage.task, agent.log origin, pending origin

SHELL_TOOLS = ("terminal",)
FILE_TOOLS = ("write_file", "patch")
_PATCH_OPS = (("*** Add File: ", "add"), ("*** Update File: ", "update"), ("*** Delete File: ", "delete"))
_JSON_COLUMNS = ("tool_calls", "reasoning_details", "codex_reasoning_items", "codex_message_items", "display_metadata",
                 "absorbed_message_uids", "tool_call_uids", "model_config", "origin_json", "api_content")
_MSG_COLS = ("id", "role", "content", "tool_call_id", "tool_calls", "tool_name", "timestamp", "finish_reason",
             "reasoning", "reasoning_content", "reasoning_details", "codex_reasoning_items", "codex_message_items",
             "platform_message_id", "_compressed_summary", "display_metadata", "message_uid")
_MESSAGES = f"SELECT {', '.join(_MSG_COLS)} FROM messages"
_CWD_LINE = re.compile(r"^Current working directory: (\S.*)$", re.M)
_LOG_SESSION = re.compile(r"\bsession=(\S+)")


class HermesReader:
    def __init__(self) -> None:
        self._lock = threading.Lock()               # the maps below and the snapshots' use counts
        self._copying = threading.Lock()            # one snapshot refresh at a time
        self._snaps: dict[str, _Snap] = {}          # root -> its current snapshot
        self._bad: dict[str, tuple] = {}            # root -> the identity of a store no copy of which opened
        self._aux: dict[str, _Aux] = {}             # root -> its ledger, log and pending caches
        self._tmp: str | None = None
        self._n = 0

    def sessions(self, roots: dict[str, Path]) -> list[SessionRef]:
        root = roots.get(HOME)
        if root is None:
            return []
        snap = self._refresh(str(root))
        return list(snap.refs) if snap is not None else []

    def stamp(self, ref: SessionRef) -> tuple | None:
        """The session row's revision, end and prompt, its rows' count and last id, its admissions' terminal
        count and its reviews' calls and last_seen, in the current snapshot."""
        root, sid = _parse(ref.location)
        with self._lock:
            snap = self._snaps.get(root) if root is not None else None
            return snap.stamps.get(sid) if snap is not None else None

    def read(self, ref: SessionRef, cursor: Cursor | None) -> tuple[list[Item], Cursor]:
        start = _cursor(cursor)
        root = _parse(ref.location)[0]
        with self._using(root) as snap:
            if snap is None:
                return [], cursor
            try:
                with snap.lock:
                    return _Walk(snap, ref.id, self._aux_of(root)).read(start, cursor)
            except Exception:       # noqa: BLE001 -- never raise on a store the agent's CLI wrote
                return [], cursor

    def running(self, ref: SessionRef, roots: dict[str, Path]) -> list[Item]:
        root = roots.get(HOME)
        if root is None:
            return []
        with self._using(str(root)) as snap:
            if snap is None:
                return []
            try:
                with snap.lock:
                    return _running(snap.con, ref.id)
            except Exception:       # noqa: BLE001
                return []

    def raw(self, ref: SessionRef, start: int, limit: int) -> list[str]:
        """Record 0 is the `sessions` row; record n is the session's n-th message row, by id."""
        start, limit = max(0, int(start)), max(0, int(limit))
        with self._using(_parse(ref.location)[0]) as snap:
            if snap is None or limit == 0:
                return []
            out: list[str] = []
            try:
                with snap.lock:
                    if start == 0:
                        cur = snap.con.execute("SELECT * FROM sessions WHERE id = ?", (ref.id,))
                        row = cur.fetchone()
                        if row is not None:
                            out.append(_row_json(cur.description, row))
                    cur = snap.con.execute("SELECT * FROM messages WHERE session_id = ? ORDER BY id LIMIT ? OFFSET ?",
                                           (ref.id, limit - len(out), max(0, start - 1)))
                    out += [_row_json(cur.description, row) for row in cur.fetchall()]
            except Exception:       # noqa: BLE001
                return out
            return out

    def session_of_request(self, row: dict) -> str | None:
        """None: Hermes sends its model requests with the OpenAI SDK's headers only (no session id, read from the
        gate ledger of a recorded run), and state.db stores no response id to join by."""
        return None

    # --- snapshots (as opencode_trace.py, with the cron executions database beside the store) ---------------

    def _refresh(self, root: str) -> _Snap | None:
        with self._copying:
            with self._lock:
                cur, bad = self._snaps.get(root), self._bad.get(root)
            try:
                live = _Live(root)
            except OSError:                         # no store yet, or not a regular file: no sessions
                self._swap(root, None)
                return None
            with live:
                try:
                    key = live.key()
                except OSError:
                    return cur
                if cur is not None and key == cur.key:
                    return cur
                if key == bad:
                    return cur
                snap = self._copy(live)
            if snap is None:
                with self._lock:
                    self._bad[root] = key
                return cur
            self._swap(root, snap)
            return snap

    def _copy(self, live: _Live) -> _Snap | None:
        for _ in range(COPY_TRIES):
            path = self._new_dir()
            try:
                key = live.key()
                for name, fd in live.files():
                    _pcopy(fd, os.path.join(path, posixpath.basename(name)))
                if live.same(key):
                    return _Snap(path, key, live.root)
            except (OSError, sqlite3.Error):        # torn, or not a database yet: copy again
                pass
            shutil.rmtree(path, ignore_errors=True)
        return None

    def _new_dir(self) -> str:
        with self._lock:
            if self._tmp is None:
                self._tmp = tempfile.mkdtemp(prefix="rgym-hermes-")
                weakref.finalize(self, shutil.rmtree, self._tmp, True)
            self._n += 1
            path = os.path.join(self._tmp, str(self._n))
        os.mkdir(path, 0o700)
        return path

    def _swap(self, root: str, snap: _Snap | None) -> None:
        with self._lock:
            old = self._snaps.pop(root, None)
            if snap is not None:
                self._snaps[root] = snap
                self._bad.pop(root, None)
            done = old is not None and old is not snap and old.retire()
        if done:
            old.close()

    def _aux_of(self, root: str | None) -> _Aux | None:
        if root is None:
            return None
        with self._lock:
            aux = self._aux.get(root)
            if aux is None:
                aux = self._aux[root] = _Aux(root)
            return aux

    @contextmanager
    def _using(self, root: str | None) -> Iterator[_Snap | None]:
        snap = None
        if root is not None:
            with self._lock:
                have = root in self._snaps
            if not have:
                self._refresh(root)
            with self._lock:
                snap = self._snaps.get(root)
                if snap is not None:
                    snap.users += 1
        try:
            yield snap
        finally:
            if snap is not None:
                with self._lock:
                    snap.users -= 1
                    done = snap.stale and snap.users == 0
                if done:
                    snap.close()


class _Live:
    """The live store, its WAL and the cron executions database (+ WAL), open by fd; no name component followed."""

    def __init__(self, root: str):
        from rgym.viewer.source import open_under
        self.root = root
        self.fds: dict[str, int] = {}
        try:
            self.fds[DB] = _open_regular(open_under, root, DB)
            for name in (WAL, EXEC_DB, EXEC_WAL):
                if name == EXEC_WAL and EXEC_DB not in self.fds:
                    break
                try:
                    self.fds[name] = _open_regular(open_under, root, name)
                except (FileNotFoundError, NotADirectoryError):
                    pass
                except OSError:
                    if name != WAL:         # the cron store is optional: a bad one is left out
                        continue
                    raise
        except BaseException:
            self.close()
            raise

    def files(self) -> list[tuple[str, int]]:
        return list(self.fds.items())

    def key(self) -> tuple:
        """Per file (inode, size, mtime) and, for a WAL, its checkpoint sequence and salts."""
        out = []
        for name in (DB, WAL, EXEC_DB, EXEC_WAL):
            fd = self.fds.get(name)
            if fd is None:
                out.append(None)
                continue
            st = os.fstat(fd)
            hdr = os.pread(fd, 32, 0)[12:24] if name.endswith("-wal") else b""
            out.append((st.st_ino, st.st_size, st.st_mtime_ns, hdr))
        return tuple(out)

    def same(self, key: tuple) -> bool:
        """Whether a copy taken since `key` is consistent: each database unchanged and still the file of its name,
        each WAL the same file with the same header, only appended to (a WAL begun since holds later commits)."""
        now = self.key()
        for i, name in enumerate((DB, WAL, EXEC_DB, EXEC_WAL)):
            k0, k1 = key[i], now[i]
            if name.endswith("-wal"):
                if k0 is None:
                    continue
                if k1 is None or (k1[0], k1[3]) != (k0[0], k0[3]) or k1[1] < k0[1] or _ino(self.root, name) != k0[0]:
                    return False
            elif k0 != k1 or (k0 is not None and _ino(self.root, name) != k0[0]):
                return False
        return True

    def close(self) -> None:
        for fd in self.fds.values():
            os.close(fd)
        self.fds = {}

    def __enter__(self) -> _Live:
        return self

    def __exit__(self, *exc) -> None:
        self.close()


class _Snap:
    """One private copy of a root's store, opened read-only with its WAL applied, and its sessions."""

    def __init__(self, path: str, key: tuple, root: str):
        from rgym.viewer.reader import SessionRef
        self.path, self.key, self.root = path, key, root
        self.lock = threading.Lock()                # one statement at a time on the shared connections
        self.users, self.stale = 0, False
        self.con = _open_ro(os.path.join(path, DB))
        self.exec_con: sqlite3.Connection | None = None
        try:
            rows = self.con.execute(
                "SELECT s.id, s.parent_session_id, s.started_at FROM sessions s WHERE COALESCE(s.source, '') != "
                "'unknown' AND EXISTS (SELECT 1 FROM messages m WHERE m.session_id = s.id)").fetchall()
            self.stamps = _stamps(self.con)
        except BaseException:
            self.con.close()
            raise
        if os.path.exists(os.path.join(path, posixpath.basename(EXEC_DB))):
            try:
                self.exec_con = _open_ro(os.path.join(path, posixpath.basename(EXEC_DB)))
                self.exec_con.execute("SELECT 1 FROM executions LIMIT 1").fetchall()
            except sqlite3.Error:
                if self.exec_con is not None:
                    self.exec_con.close()
                self.exec_con = None
        self.refs = sorted((SessionRef(id=sid, start=_ns(started), parent=_str(parent),
                                       location=f"{LOCATION}{root}#{sid}")
                            for sid, parent, started in rows if isinstance(sid, str) and sid),
                           key=lambda r: (r.start is None, r.start or 0, r.id))

    def retire(self) -> bool:
        self.stale = True
        return self.users == 0

    def close(self) -> None:
        for con in (self.con, self.exec_con):
            try:
                if con is not None:
                    con.close()
            except sqlite3.Error:
                pass
        shutil.rmtree(self.path, ignore_errors=True)


def _open_ro(path: str) -> sqlite3.Connection:
    return sqlite3.connect("file:" + quote(path) + "?mode=ro", uri=True, check_same_thread=False)


def _stamps(con: sqlite3.Connection) -> dict[str, tuple]:
    msgs = {sid: (n, last) for sid, n, last in
            con.execute("SELECT session_id, COUNT(*), MAX(id) FROM messages GROUP BY session_id")}
    adm = _try_rows(con, "SELECT target_session_id, COUNT(*), SUM(status = 'terminal') FROM session_admissions "
                         "GROUP BY target_session_id")
    rev = _try_rows(con, "SELECT session_id, SUM(api_call_count), MAX(last_seen) FROM session_model_usage "
                         f"WHERE task = '{REVIEW}' GROUP BY session_id")
    adm_d = {r[0]: r[1:] for r in adm}
    rev_d = {r[0]: r[1:] for r in rev}
    out = {}
    for sid, rev_n, ended, reason, ph, sp in con.execute(
            "SELECT id, transcript_revision, ended_at, end_reason, system_prompt_hash, system_prompt IS NOT NULL "
            "FROM sessions"):
        out[sid] = (rev_n, ended, reason, ph, sp, msgs.get(sid), adm_d.get(sid), rev_d.get(sid))
    return out


def _try_rows(con: sqlite3.Connection, sql: str, args: tuple = ()) -> list:
    try:
        return con.execute(sql, args).fetchall()
    except sqlite3.Error:           # a table this Hermes does not have
        return []


def _open_regular(open_under, root: str, name: str) -> int:
    fd = open_under(Path(root), name)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):     # open_under's O_NONBLOCK opens a FIFO too
            raise OSError(errno.EINVAL, "not a regular file")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _ino(root: str, name: str) -> int | None:
    try:
        return os.stat(os.path.join(root, name), follow_symlinks=False).st_ino
    except OSError:
        return None


def _pcopy(fd: int, dst: str) -> None:
    out = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        off = 0
        while True:
            b = os.pread(fd, CHUNK, off)
            if not b:
                return
            view = memoryview(b)
            while view:
                view = view[os.write(out, view):]
            off += len(b)
    finally:
        os.close(out)


def _parse(location: str) -> tuple[str | None, str | None]:
    if not isinstance(location, str) or not location.startswith(LOCATION):
        return None, None
    root, sep, sid = location[len(LOCATION):].rpartition("#")
    return (root, sid) if sep and root else (None, None)


def _cursor(cursor: Any) -> tuple[int, int, int] | None:
    if isinstance(cursor, (list, tuple)) and len(cursor) == 3 and all(_int(x) is not None for x in cursor):
        return int(cursor[0]), int(cursor[1]), int(cursor[2])
    return None


# --- the files beside the store: skill ledger, agent.log, staged proposals ----------------------------------

class _Aux:
    """The review evidence outside state.db, read again only when a file's identity changes."""

    def __init__(self, root: str):
        self.root = root
        self.lock = threading.Lock()
        self._keys: dict[str, Any] = {}
        self._vals: dict[str, Any] = {}

    def _cached(self, name: str, key: Any, build) -> Any:
        with self.lock:
            if self._keys.get(name) == key and name in self._vals:
                return self._vals[name]
        val = build()
        with self.lock:
            self._keys[name], self._vals[name] = key, val
        return val

    def ledger(self) -> dict[str, list[dict]]:
        """session id -> the curator-actor ledger entries whose evidence names it (before/after left out)."""
        return self._cached("ledger", _file_key(self.root, LEDGER), lambda: _ledger(self.root))

    def log(self) -> dict[str, list[str]]:
        """session id -> its agent.log lines tagged origin=background_review, oldest file first."""
        names = [f"{AGENT_LOG}.{i}" for i in range(9, 0, -1)] + [AGENT_LOG]
        return self._cached("log", tuple(_file_key(self.root, n) for n in names), lambda: _review_log(self.root, names))

    def pending(self) -> list[tuple[float, dict]]:
        """(created_at, summary) of the staged writes of origin background_review."""
        key = tuple(_file_key(self.root, f"{PENDING}/{sub}") for sub in ("memory", "skills"))
        return self._cached("pending", key, lambda: _pending(self.root))


def _file_key(root: str, rel: str) -> tuple | None:
    try:
        st = os.stat(os.path.join(root, rel), follow_symlinks=False)
    except OSError:
        return None
    return st.st_ino, st.st_size, st.st_mtime_ns


def _read_text(root: str, rel: str) -> str | None:
    from rgym.viewer.source import read_under
    try:
        data, _ = read_under(Path(root), rel, AUX_MAX)
    except OSError:
        return None
    return data.decode("utf-8", "replace")


def _ledger(root: str) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for line in (_read_text(root, LEDGER) or "").splitlines():
        e = _loads(line)
        sid = _str(_get(e, "evidence", "session_id")) if e is not None else None
        if not sid or e.get("actor") != "curator":
            continue
        ev = _dict(e.get("evidence"))
        out.setdefault(sid, []).append(_clean_none({
            "ts": _str(e.get("ts")), "action": _str(e.get("action")), "skill": _str(e.get("skill")),
            "file_path": _str(ev.get("file_path")), "absorbed_into": _str(ev.get("absorbed_into")),
            "paths": [p for p in (_str(_dict(x).get("path")) for x in _list(e.get("after")) + _list(e.get("before")))
                      if p][:8] or None}))
    return out


def _review_log(root: str, names: list[str]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for name in names:
        for line in (_read_text(root, name) or "").splitlines():
            if f"origin={REVIEW}" not in line:
                continue
            m = _LOG_SESSION.search(line)
            if m:
                out.setdefault(m.group(1), []).append(line[:LOG_LINE_MAX])
    return out


def _pending(root: str) -> list[tuple[float, dict]]:
    from rgym.viewer.source import walk_under
    out = []
    for sub in ("memory", "skills"):
        try:
            fd, _ = walk_under(Path(root), f"{PENDING}/{sub}/x")      # no directory on the way followed
        except OSError:
            continue
        try:
            names = sorted(os.listdir(fd))
        except OSError:
            continue
        finally:
            os.close(fd)
        for fname in names:
            if not fname.endswith(".json"):
                continue
            rec = _loads(_read_text(root, f"{PENDING}/{sub}/{fname}"))
            if rec is None or rec.get("origin") != REVIEW or _num(rec.get("created_at")) is None:
                continue
            out.append((float(rec["created_at"]), _clean_none({
                "subsystem": _str(rec.get("subsystem")) or sub, "action": _str(rec.get("action")),
                "summary": _str(rec.get("summary")), "id": _str(rec.get("id"))})))
    return sorted(out, key=lambda x: x[0])


# --- items ----------------------------------------------------------------------------------------------------

class _Walk:
    """One read over a session's message rows, from a cursor."""

    def __init__(self, snap: _Snap, sid: str, aux: _Aux | None):
        self.con, self.exec_con, self.sid, self.aux = snap.con, snap.exec_con, sid, aux
        cur = self.con.execute("SELECT * FROM sessions WHERE id = ?", (sid,))
        row = cur.fetchone()
        self.s = dict(zip([c[0] for c in cur.description], row)) if row is not None else None
        self.turn: dict | None = None               # the open turn: turn_id, t (row timestamp), row id, adm
        self.pending: dict[str, dict] = {}          # call id -> a terminal or file call waiting for its result
        self.calls: dict[str, dict] = {}            # call id -> name, args, t of the calls seen in this read
        self.uids: set[str] = set()
        self._adm: list[dict] | None = None
        self._reviews: list[tuple] | None = None
        self._cwd: str | None = None

    # the read --------------------------------------------------------------------------------------------
    def read(self, start: tuple[int, int, int] | None, cursor: Any) -> tuple[list[dict], Any]:
        if self.s is None:
            return [], cursor
        items: list[dict] = []
        if start is None:
            head = self.header()
            if head is None:
                return [], cursor
            items += head
            n, done, prev = 0, 0, None
        else:
            n, open_, done = start
            prev = self.restore(n, open_)
        rows = [dict(zip(_MSG_COLS, r)) for r in self.con.execute(
            _MESSAGES + " WHERE session_id = ? AND id >= ? ORDER BY id LIMIT ?", (self.sid, n, ROWS_MAX + 1))]
        for row in rows[:ROWS_MAX]:
            if prev is not None:
                gap, done = self.gap(prev, done, row)
                items += gap
            items += _numbered(row["id"], self.row(row))
            prev, n, done = row, row["id"] + 1, 0
        if len(rows) <= ROWS_MAX and prev is not None:
            gap, done = self.gap(prev, done, None)
            items += gap
        return items, [n, 1 if self.turn is not None else 0, done]

    def restore(self, n: int, open_: int) -> dict | None:
        """The state before row `n`: the open turn, the unanswered calls of the last assistant row, the uids seen;
        the row before `n` (None: none)."""
        prev = self.con.execute(_MESSAGES + " WHERE session_id = ? AND id < ? ORDER BY id DESC LIMIT 1",
                                (self.sid, n)).fetchone()
        prev = dict(zip(_MSG_COLS, prev)) if prev is not None else None
        self.uids = {u for (u,) in self.con.execute("SELECT message_uid FROM messages WHERE session_id = ? AND id < ? "
                                                    "AND message_uid IS NOT NULL", (self.sid, n))}
        if not open_:
            return prev
        u = self.con.execute(_MESSAGES + " WHERE session_id = ? AND id < ? AND role = 'user' AND "
                             "COALESCE(_compressed_summary, 0) = 0 ORDER BY id DESC LIMIT 1", (self.sid, n)).fetchone()
        if u is not None:
            u = dict(zip(_MSG_COLS, u))
            self.turn = {"turn_id": self.turn_id(u), "t": u["timestamp"], "row": u["id"], "adm": self.admission(u)}
        else:
            self.turn = {"turn_id": None, "t": None, "row": 0, "adm": None}
        a = self.con.execute(_MESSAGES + " WHERE session_id = ? AND id < ? AND id > ? AND role = 'assistant' "
                             "ORDER BY id DESC LIMIT 1", (self.sid, n, self.turn["row"])).fetchone()
        if a is not None:
            a = dict(zip(_MSG_COLS, a))
            answered = {c for (c,) in self.con.execute(
                "SELECT tool_call_id FROM messages WHERE session_id = ? AND role = 'tool' AND id > ? AND id < ?",
                (self.sid, a["id"], n)) if c}
            for call in _calls(a):
                call["t"] = a["timestamp"]
                self.calls[call["call_id"]] = call
                if call["name"] in SHELL_TOOLS + FILE_TOOLS and call["call_id"] not in answered:
                    self.pending[call["call_id"]] = call
        return prev

    # the header ------------------------------------------------------------------------------------------
    def header(self) -> list[dict] | None:
        s = self.s
        first = self.con.execute("SELECT MIN(id), SUM(role = 'assistant') FROM messages WHERE session_id = ?",
                                 (self.sid,)).fetchone()
        if first is None or first[0] is None:
            return None
        prompt = self.system_prompt()
        if prompt is None and not first[1] and s.get("ended_at") is None:
            return None                 # the turn's system prompt is not stored yet
        t = _ns(s.get("started_at"))
        cfg = _dict(_loads(s.get("model_config")))
        job, execution = self.cron_job()
        src = _str(s.get("source"))
        if src == "cron":
            source = f"cron:{job}" if job else "cron"
        elif src == "local":
            adm = self.admissions()
            source = "oneshot" if adm and _dict(_loads(adm[0].get("payload_json"))).get("finite") is True else "cli"
        else:
            source = src
        cwd = self.session_cwd(job)
        rc = _dict(cfg.get("reasoning_config"))
        effort = _str(rc.get("effort")) or _str(cfg.get("reasoning_effort"))
        out = [{"t": t, "kind": "session", "id": self.sid, "parent": _str(s.get("parent_session_id")), "cli": "hermes",
                "source": source, "cwd": cwd},
               {"t": t, "kind": "context", "model": _str(s.get("model")) or _str(_get(cfg, "gateway_runtime", "model")),
                "effort": effort}]
        if prompt is not None:
            out.append({"t": t, "kind": "instruction", "path": None, "text": prompt})
        if execution is not None:
            out.append({"t": t, "kind": "other", "type": "cron_fire", "raw": _raw(execution)})
        return [_clean({"seq": i} | it) for i, it in enumerate(out)]

    def system_prompt(self) -> str | None:
        if _str(self.s.get("system_prompt")):
            return self.s["system_prompt"]
        h = _str(self.s.get("system_prompt_hash"))
        if not h:
            return None
        r = _try_rows(self.con, "SELECT prompt FROM system_prompts WHERE hash = ?", (h,))
        return _str(r[0][0]) if r else None

    def admissions(self) -> list[dict]:
        if self._adm is None:
            cur = None
            try:
                cur = self.con.execute("SELECT * FROM session_admissions WHERE target_session_id = ? ORDER BY seq",
                                       (self.sid,))
                cols = [c[0] for c in cur.description]
                self._adm = [dict(zip(cols, r)) for r in cur.fetchall()]
            except sqlite3.Error:
                self._adm = []
        return self._adm

    def cron_job(self) -> tuple[str | None, dict | None]:
        """(job id, the execution's immutable fields) of a cron fire: from its admission's request id
        `cron:<job>:<execution>`, else the one execution that started within 5 s before the session."""
        if self.s.get("source") != "cron":
            return None, None
        job = ex_id = None
        for a in self.admissions():
            parts = str(a.get("request_id") or "").split(":")
            if len(parts) >= 3 and parts[0] == "cron" and parts[1]:
                job, ex_id = parts[1], parts[2] or None
                break
        rows = []
        if self.exec_con is not None:
            if ex_id is not None:
                rows = _try_rows(self.exec_con, "SELECT id, job_id, scheduled_instant, started_at FROM executions "
                                                "WHERE id = ?", (ex_id,))
            elif _num(self.s.get("started_at")) is not None:
                t0 = float(self.s["started_at"])
                cands = [r for r in _try_rows(self.exec_con, "SELECT id, job_id, scheduled_instant, started_at FROM "
                                                             "executions WHERE started_at IS NOT NULL")
                         if (st := _iso_s(r[3])) is not None and 0 <= t0 - st <= 5]
                rows = cands if len(cands) == 1 else []
        if rows:
            ex_id, job = rows[0][0], job or _str(rows[0][1])
            return job, _clean_none({"job_id": job, "execution_id": ex_id, "scheduled_instant": _str(rows[0][2])})
        if job is not None:
            return job, _clean_none({"job_id": job, "execution_id": ex_id})
        return None, None

    def job_workdir(self, job: str) -> str | None:
        if self.aux is None:
            return None
        jobs = _loads(_read_text(self.aux.root, JOBS))
        for j in _list(_dict(jobs).get("jobs")):
            if isinstance(j, dict) and j.get("id") == job:
                return _str(j.get("workdir"))
        return None

    def session_cwd(self, job: str | None = None) -> str | None:
        """The row's cwd, else the cron job's workdir, else the system prompt's "Current working directory:"."""
        if self._cwd is None:
            if job is None and self.s.get("source") == "cron":
                job = self.cron_job()[0]
            self._cwd = _str(self.s.get("cwd")) or (self.job_workdir(job) if job else None)
            if self._cwd is None:
                p = self.system_prompt()
                m = _CWD_LINE.search(p) if p else None
                self._cwd = m.group(1).strip() if m else None
        return self._cwd

    # turns -----------------------------------------------------------------------------------------------
    def admission(self, u: dict) -> dict | None:
        """The admission of the turn a user row opens: its platform_message_id, else its submission id, else (a
        cron fire, one turn) the cron admission of the session's first user row."""
        adm = self.admissions()
        pid = _str(u.get("platform_message_id"))
        sub = _str(_dict(_loads(u.get("display_metadata"))).get("submission_id"))
        for a in adm:
            if (pid and a.get("admission_id") == pid) or (sub and a.get("request_id") == sub):
                return a
        crons = [a for a in adm if str(a.get("request_id") or "").startswith("cron:")]
        if crons:
            first = self.con.execute("SELECT MIN(id) FROM messages WHERE session_id = ? AND role = 'user'",
                                     (self.sid,)).fetchone()
            if first is not None and first[0] == u["id"]:
                return crons[0]
        return None

    def turn_id(self, u: dict) -> str | None:
        a = self.admission(u)
        return _str(a.get("request_id")) if a else _str(u.get("message_uid")) or str(u["id"])

    def end(self, t: Any, *, aborted: bool, last: str | None) -> dict:
        turn, self.turn = self.turn, None
        dur = int(round((t - turn["t"]) * 1000)) if turn and _num(t) is not None and _num(turn["t"]) is not None \
            else None
        return {"t": _ns(t), "kind": "turn_end", "turn_id": turn["turn_id"] if turn else None, "duration_ms": dur,
                "last_message": last, "aborted": True if aborted else None}

    def closing(self, at_tail: bool) -> tuple[bool, str | None, Any] | None:
        """(completed, reason, t) when the open turn has ended without its closing row: its admission is terminal,
        or, with no admission, the session ended (at the session's last row only)."""
        adm = self.turn.get("adm") if self.turn else None
        if adm is not None:
            if adm.get("status") != "terminal":
                return None
            return adm.get("outcome") in ("completed", "steered"), _str(adm.get("outcome")), None
        if at_tail and self.s.get("ended_at") is not None:
            return False, _str(self.s.get("end_reason")), self.s["ended_at"]
        return None

    def flush(self, t: Any) -> list[dict]:
        """The terminal and file calls that never got a result, as plain tool calls."""
        out = [{"t": _ns(c["t"]) if c.get("t") is not None else _ns(t), "kind": "tool_call", "call_id": c["call_id"],
                "name": c["name"], "input": c["input"]} for c in self.pending.values()]
        self.pending = {}
        return out

    def gap(self, prev: dict, done: int, nxt: dict | None) -> tuple[list[dict], int]:
        """The items after row `prev` and before `nxt` (None: the session's last row so far)."""
        out: list[dict] = []
        base = prev["id"] * SEQ_ROW
        last_turn_row = nxt is None or (nxt["role"] == "user" and not nxt.get("_compressed_summary"))
        if self.turn is not None and not done & 1 and last_turn_row:
            c = self.closing(nxt is None)
            if c is not None:
                completed, reason, t = c
                t = t if t is not None else prev["timestamp"]
                ends = self.flush(t) + [self.end(t, aborted=not completed,
                                                 last=self.last_text(prev["id"] + 1) if completed else reason)]
                out += [_clean({"seq": base + GAP_END + i} | it) for i, it in enumerate(ends[:GAP_REVIEW - GAP_END])]
                done |= 1
        if not done & 2:
            revs = self.reviews_after(prev, nxt)
            if revs:
                out += [_clean({"seq": base + GAP_REVIEW + i} | it) for i, it in enumerate(revs[:SEQ_ROW - GAP_REVIEW])]
                done |= 2
        return out, done

    def last_text(self, before: int) -> str | None:
        lo = self.turn["row"] if self.turn else 0
        r = self.con.execute("SELECT content FROM messages WHERE session_id = ? AND role = 'assistant' AND id > ? AND "
                             "id < ? AND content IS NOT NULL AND content != '' ORDER BY id DESC LIMIT 1",
                             (self.sid, lo, before)).fetchone()
        return _str(r[0]) if r else None

    # rows ------------------------------------------------------------------------------------------------
    def row(self, r: dict) -> list[dict]:
        uid = _str(r.get("message_uid"))
        if uid is not None:
            if uid in self.uids:
                return []               # a compaction clone of an earlier row
            self.uids.add(uid)
        t, role = r["timestamp"], r["role"]
        if r.get("_compressed_summary"):
            return [{"t": _ns(t), "kind": "other", "type": "compaction",
                     "raw": _raw({"role": role, "content": _str(r.get("content"))})}]
        if role == "user":
            out: list[dict] = []
            if self.turn is not None:
                out += self.flush(t) + [self.end(t, aborted=True, last=None)]
            self.turn = {"turn_id": self.turn_id(r), "t": t, "row": r["id"], "adm": self.admission(r)}
            return out + [{"t": _ns(t), "kind": "turn_start", "turn_id": self.turn["turn_id"]},
                          {"t": _ns(t), "kind": "prompt", "text": _text(r.get("content"))}]
        if role == "assistant":
            return self.assistant(r)
        if role == "tool":
            return self.tool(r)
        return [{"t": _ns(t), "kind": "other", "type": _str(role) or "row",
                 "raw": _raw({"role": role, "content": _str(r.get("content"))})}]

    def assistant(self, r: dict) -> list[dict]:
        t = r["timestamp"]
        out = self.flush(t)
        text = _str(r.get("reasoning")) or _str(r.get("reasoning_content"))
        enc = any(isinstance(x, dict) and x.get("encrypted_content")
                  for x in _list(_loads(r.get("codex_reasoning_items"), any_type=True))) or \
            any(isinstance(x, dict) and str(x.get("type", "")).endswith("encrypted")
                for x in _list(_loads(r.get("reasoning_details"), any_type=True)))
        if text or enc:
            out.append({"t": _ns(t), "kind": "reasoning", "summary": [text] if text else [],
                        "encrypted": True if enc else None})
        content = _text(r.get("content"))
        if content:
            phases = [x.get("phase") for x in _list(_loads(r.get("codex_message_items"), any_type=True))
                      if isinstance(x, dict) and isinstance(x.get("phase"), str)]
            out.append({"t": _ns(t), "kind": "message", "text": content, "phase": phases[-1] if phases else None})
        calls = _calls(r)
        for c in calls:
            c["t"] = t
            self.calls[c["call_id"]] = c
            if c["name"] in SHELL_TOOLS + FILE_TOOLS:
                self.pending[c["call_id"]] = c
            else:
                out.append({"t": _ns(t), "kind": "tool_call", "call_id": c["call_id"], "name": c["name"],
                            "input": c["input"]})
        out.append({"t": _ns(t), "kind": "model_call"})
        if not calls and self.turn is not None:
            out.append(self.end(t, aborted=False, last=content or self.last_text(r["id"])))
        return out

    def tool(self, r: dict) -> list[dict]:
        t, cid = r["timestamp"], _str(r.get("tool_call_id"))
        call = self.pending.pop(cid, None) if cid else None
        if call is None and cid and cid not in self.calls:
            call = self.lookup(cid, r["id"])
            if call is not None and call["name"] not in SHELL_TOOLS + FILE_TOOLS:
                call = None
        content = _str(r.get("content"))
        res = _loads(content)
        dur = int(round((t - call["t"]) * 1000)) if call and _num(call.get("t")) is not None and _num(t) is not None \
            else None
        if call is not None and call["name"] in SHELL_TOOLS:
            args = _dict(_loads(call["input"]))
            if isinstance(args.get("command"), str):
                code = _int(_dict(res).get("exit_code"))
                err = _err(_dict(res).get("error"))
                output = _str(res.get("output")) if isinstance(res, dict) and "output" in res else content
                return [{"t": _ns(t), "kind": "command", "call_id": cid, "argv": [args["command"]],
                         "cwd": _str(args.get("workdir")) or self.session_cwd(),
                         "status": "failed" if err or code not in (None, 0) else "completed", "exit_code": code,
                         "error": err, "duration_ms": dur, "output": output}]
        if call is not None and call["name"] in FILE_TOOLS:
            fc = self.file_change(call, res, t)
            if fc is not None:
                return [fc]
        out = []
        if call is not None:            # a terminal or file call not of a known shape: shown as a plain call
            out.append({"t": _ns(call["t"]), "kind": "tool_call", "call_id": cid, "name": call["name"],
                        "input": call["input"]})
        err = None
        if isinstance(res, dict):
            err = _err(res.get("error")) or (True if res.get("success") is False else None)
        return out + [{"t": _ns(t), "kind": "tool_output", "call_id": cid, "text": content, "error": err}]

    def file_change(self, call: dict, res: Any, t: Any) -> dict | None:
        args = _dict(_loads(call["input"]))
        res = _dict(res)
        err = _err(res.get("error"))
        changes: list[dict] = []
        if call["name"] == "write_file":
            path = _str(res.get("resolved_path")) or (_list(res.get("files_modified")) or [None])[0] or \
                self.abspath(_str(args.get("path")))
            if isinstance(path, str):
                text = _str(args.get("content"))
                changes.append(_clean_none({"path": path, "op": "update",
                                            "text": text[:TEXT_MAX] if text is not None else None}))
        else:
            for key, op in (("files_created", "add"), ("files_modified", "update"), ("files_deleted", "delete")):
                changes += [{"path": p, "op": op} for p in _list(res.get(key)) if isinstance(p, str)]
            if not changes:
                if args.get("mode") == "patch" and isinstance(args.get("patch"), str):
                    changes = [{"path": self.abspath(line[len(prefix):].strip()), "op": op}
                               for line in args["patch"].splitlines()
                               for prefix, op in _PATCH_OPS if line.startswith(prefix)]
                elif isinstance(args.get("path"), str):
                    changes = [{"path": self.abspath(args["path"]), "op": "update"}]
            diff = _str(res.get("diff"))
            if diff and len(changes) == 1:
                changes[0]["text"] = diff
        if not changes or not all(isinstance(c.get("path"), str) for c in changes):
            return None
        return {"t": _ns(t), "kind": "file_change", "call_id": call["call_id"], "changes": changes,
                "status": "failed" if err or res.get("success") is False else "completed"}

    def abspath(self, p: str | None) -> str | None:
        if p is None or p.startswith("/"):
            return p
        cwd = self.session_cwd()
        return posixpath.normpath(posixpath.join(cwd, p)) if cwd else p

    def lookup(self, cid: str, before: int) -> dict | None:
        """The call `cid` of an earlier assistant row of the session (a result read after the cursor moved on)."""
        for r in self.con.execute(_MESSAGES + " WHERE session_id = ? AND role = 'assistant' AND id < ? AND tool_calls "
                                  "LIKE ? ORDER BY id DESC LIMIT 4", (self.sid, before, f"%{cid}%")):
            r = dict(zip(_MSG_COLS, r))
            for c in _calls(r):
                if c["call_id"] == cid:
                    c["t"] = r["timestamp"]
                    return c
        return None

    # reviews ---------------------------------------------------------------------------------------------
    def reviews(self) -> list[tuple]:
        """(usage row, first_seen, last_seen, the id of the row it follows) of each review usage row."""
        if self._reviews is None:
            self._reviews = []
            sql = ("SELECT model, api_call_count, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, "
                   "reasoning_tokens, estimated_cost_usd, first_seen, last_seen FROM session_model_usage "
                   f"WHERE session_id = ? AND task = '{REVIEW}' ORDER BY first_seen, model")
            for r in _try_rows(self.con, sql, (self.sid,)):
                fs, ls = _num(r[8]), _num(r[9])
                at = self.con.execute("SELECT MAX(id) FROM messages WHERE session_id = ? AND timestamp <= ?",
                                      (self.sid, fs if fs is not None else float("inf"))).fetchone()[0]
                if at is None:
                    at = self.con.execute("SELECT MIN(id) FROM messages WHERE session_id = ?",
                                          (self.sid,)).fetchone()[0]
                self._reviews.append((r, fs, ls, at))
        return self._reviews

    def reviews_after(self, prev: dict, nxt: dict | None) -> list[dict]:
        """The review items placed after row `prev` (the session's last row before their first_seen), once each of
        them is final: the session ended, or a row of the session came after its last call."""
        mine = [(r, fs, ls) for r, fs, ls, at in self.reviews() if at == prev["id"]]
        if not mine:
            return []
        if self.s.get("ended_at") is None:
            if nxt is None:
                return []
            later = self.con.execute("SELECT MAX(timestamp) FROM messages WHERE session_id = ?", (self.sid,)).fetchone()
            if not all(ls is not None and later[0] is not None and later[0] > ls for _, _, ls in mine):
                return []
        ledger = self.aux.ledger().get(self.sid, []) if self.aux else []
        log = self.aux.log().get(self.sid, []) if self.aux else []
        pending = self.aux.pending() if self.aux else []
        out = []
        for i, (r, fs, ls) in enumerate(mine):
            last = i == len(mine) - 1
            props = [p for ct, p in pending if fs is not None and ls is not None and fs - 2 <= ct <= ls + 2]
            rec = _clean_none({
                "model": _str(r[0]), "api_calls": _int(r[1]),
                "usage": _clean_none({"input": _int(r[2]), "output": _int(r[3]), "cached": _int(r[4]),
                                      "cache_write": _int(r[5]), "reasoning": _int(r[6])}),
                "estimated_cost_usd": _num(r[7]), "first_seen": _iso(fs), "last_seen": _iso(ls),
                # the session's ledger entries and log lines go with its last review (they are not per model)
                "skills": ledger if last and ledger else None, "proposals": props or None,
                "log": log if last and log else None})
            out.append({"t": _ns(fs), "kind": "other", "type": REVIEW, "raw": _fit(rec)})
        return out


def _calls(r: dict) -> list[dict]:
    out = []
    for i, tc in enumerate(_list(_loads(r.get("tool_calls"), any_type=True))):
        if not isinstance(tc, dict):
            continue
        fn = _dict(tc.get("function"))
        cid = _str(tc.get("call_id")) or _str(tc.get("id")) or f"{r['id']}:{i}"
        args = fn.get("arguments")
        out.append({"call_id": cid, "name": _str(fn.get("name")) or _str(tc.get("name")),
                    "input": args if isinstance(args, str) or args is None else json.dumps(args, ensure_ascii=False)})
    return out


def _running(con: sqlite3.Connection, sid: str) -> list[dict]:
    s = con.execute("SELECT ended_at, cwd, system_prompt, system_prompt_hash FROM sessions WHERE id = ?",
                    (sid,)).fetchone()
    if s is None or s[0] is not None:
        return []
    a = con.execute(_MESSAGES + " WHERE session_id = ? AND role = 'assistant' ORDER BY id DESC LIMIT 1",
                    (sid,)).fetchone()
    if a is None:
        return []
    a = dict(zip(_MSG_COLS, a))
    if con.execute("SELECT 1 FROM messages WHERE session_id = ? AND id > ? AND role = 'user' LIMIT 1",
                   (sid, a["id"])).fetchone():
        return []
    answered = {c for (c,) in con.execute("SELECT tool_call_id FROM messages WHERE session_id = ? AND role = 'tool' "
                                          "AND id > ?", (sid, a["id"])) if c}
    cwd = _str(s[1])
    if cwd is None:
        prompt = _str(s[2])
        if prompt is None and _str(s[3]):
            r = _try_rows(con, "SELECT prompt FROM system_prompts WHERE hash = ?", (s[3],))
            prompt = _str(r[0][0]) if r else None
        m = _CWD_LINE.search(prompt) if prompt else None
        cwd = m.group(1).strip() if m else None
    out = []
    for c in _calls(a):
        if c["call_id"] in answered:
            continue
        args = _dict(_loads(c["input"]))
        base = {"seq": -1, "t": _ns(a["timestamp"]), "call_id": c["call_id"]}
        if c["name"] in SHELL_TOOLS and isinstance(args.get("command"), str):
            item = base | {"kind": "command", "argv": [args["command"]], "cwd": _str(args.get("workdir")) or cwd,
                           "status": "running"}
        elif c["name"] == "write_file" and isinstance(args.get("path"), str):
            item = base | {"kind": "file_change", "changes": [{"path": args["path"], "op": "update"}],
                           "status": "running"}
        else:
            item = base | {"kind": "tool_call", "name": c["name"], "input": c["input"]}
        out.append(_clean(item))
    return out


def _numbered(row_id: int, out: list[dict]) -> list[dict]:
    if len(out) > ROW_ITEMS:        # never in practice: a row's seqs must stay below its gap's
        out = out[:ROW_ITEMS - 1] + [{"t": out[ROW_ITEMS - 1].get("t"), "kind": "other", "type": "truncated",
                                      "raw": json.dumps({"items_dropped": len(out) - ROW_ITEMS + 1})}]
    return [_clean({"seq": row_id * SEQ_ROW + i} | it) for i, it in enumerate(out)]


def _clean(item: dict) -> dict:
    return {k: v for k, v in item.items() if v is not None or k == "t"}


def _clean_none(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None}


def _fit(rec: dict) -> str:
    """`rec` as JSON of at most RAW_MAX bytes: log lines, proposals, then ledger entries dropped from the end."""
    rec = dict(rec)
    dropped: dict[str, int] = {}
    for key in ("log", "proposals", "skills"):
        while isinstance(rec.get(key), list) and rec[key] and \
                len(json.dumps(rec | ({"dropped": dropped} if dropped else {}), ensure_ascii=False).encode()) > RAW_MAX:
            rec[key] = rec[key][:-1]
            dropped[key] = dropped.get(key, 0) + 1
    if dropped:
        rec["dropped"] = dropped
    return _raw(rec)


def _row_json(description: Any, row: tuple) -> str:
    rec = {}
    for (name, *_), v in zip(description, row):
        if isinstance(v, bytes):
            v = v.hex()
        elif name in _JSON_COLUMNS and isinstance(v, str):
            parsed = _loads(v, any_type=True)
            v = parsed if parsed is not None else v
        rec[name] = v
    return json.dumps(rec, ensure_ascii=False)


# --- values -----------------------------------------------------------------------------------------------------

def _ns(s: Any) -> int | None:
    """Hermes's times (time.time() seconds, container time) as Unix ns, to the microsecond."""
    return int(round(s * 1_000_000)) * 1000 if _num(s) is not None else None


def _iso(s: Any) -> str | None:
    if _num(s) is None:
        return None
    return datetime.fromtimestamp(float(s), tz=timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _iso_s(v: Any) -> float | None:
    if not isinstance(v, str):
        return None
    try:
        d = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()


def _text(v: Any) -> str | None:
    """A message's content: a string, or (a multimodal row) the text of its JSON parts."""
    if not isinstance(v, str):
        return None
    if v.startswith("["):
        parts = _loads(v, any_type=True)
        if isinstance(parts, list):
            texts = [p.get("text") for p in parts if isinstance(p, dict) and isinstance(p.get("text"), str)]
            if texts:
                return "\n".join(texts)
    return v


def _err(v: Any) -> str | None:
    if isinstance(v, str) and v:
        return v
    if isinstance(v, dict):
        return _str(v.get("message")) or json.dumps(v, ensure_ascii=False)[:500]
    return None


def _loads(v: Any, any_type: bool = False) -> Any:
    if not isinstance(v, (str, bytes)):
        return None
    try:
        out = json.loads(v)
    except ValueError:
        return None
    return out if any_type or isinstance(out, dict) else None


def _get(d: Any, *keys: str) -> Any:
    for k in keys:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def _dict(v: Any) -> dict:
    return v if isinstance(v, dict) else {}


def _list(v: Any) -> list:
    return v if isinstance(v, list) else []


def _str(v: Any) -> str | None:
    return v if isinstance(v, str) else None


def _int(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _num(v: Any) -> float | int | None:
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _raw(v: Any) -> str:
    s = json.dumps(v, ensure_ascii=False)
    b = s.encode("utf-8")
    return s if len(b) <= RAW_MAX else b[:RAW_MAX].decode("utf-8", "ignore")
