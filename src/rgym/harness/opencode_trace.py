"""The OpenCode trajectory reader: OpenCode 2.0's SQLite store as the viewer's items (the kinds in
rgym.viewer.reader.KINDS), behind the Reader interface of rgym.viewer.reader.

    sessions(roots)            one SessionRef per `session_v2` row of a private snapshot of the store
    read(ref, cursor)          the session's items from its `session_message` rows, after a row seq (an int)
    running(ref, roots)        the tool parts of the session's trailing incomplete assistant row
    raw(ref, start, limit)     the session row, then its message rows, as JSON text
    stamp(ref)                 what changes when the session's rows do (the core's optional re-read hook)
    session_of_request(row)    the session of a ledger row, from its `x-opencode-session-id` header

`roots` is keyed by the RECORD_PATHS artifact names of opencode.py: `opencode/data` (OpenCode's data directory:
`opencode.db` and, while a process has it open or after one was killed, `opencode.db-wal`) and `cron-logs` (the
firings' `--format json` redirect, opencode.FIRING_TEMPLATE), which this reader does not need.

Snapshots. The store is never opened in place: SQLite's locks on the live database and `-shm` would reach
the agent's OpenCode on the same kernel (watching must change nothing for the agent), and a read-only mount
cannot hold a `-shm` at all. Each poll's
`sessions()` opens `opencode.db` and `opencode.db-wal` with source.open_under (no symlink followed, regular files
only) and compares their identity with the current snapshot's; only a change copies them again, with pread, into
a new versioned directory of this reader's private temp directory (the viewer's /tmp). The copy is retried while
the database changes under it or the WAL is restarted (its header changes); frames appended to the WAL during the
copy are safe, because SQLite reads a WAL up to its last valid commit frame. The copy is opened `mode=ro`, which
applies the WAL; `immutable=1` would not (on a store copied from a live run it showed 2 of 3 sessions). A snapshot stays
until the last thread reading it is done, so the API threads and the poll never lose each other's files.

Items. One `session_message` row gives the items of its type, each `seq` = row seq * SEQ_ROW + the
item's index in the row. A row counts once it is final: an assistant (or shell) row when `time.completed` is set,
a compaction once it is not running, and any of them once a later row of the session exists (OpenCode never
resumes an older assistant row: projector getCurrentAssistant); a user row once the row that fixes its context
exists (the next assistant, user or idle row). The cursor is the seq of the first row that does not count yet,
so a read in steps gives the same items as one read. Each user row opens a turn (`opencode run` takes one prompt
per process): a user row while a turn is open, as after a firing killed before its `idle` row, first ends that
turn as aborted.

rgym.viewer is imported inside the functions, so the driver's import of rgym.harness never loads the viewer.
"""

from __future__ import annotations

import errno
import json
import os
import posixpath
import shutil
import sqlite3
import stat
import tempfile
import threading
import weakref
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator
from urllib.parse import quote

if TYPE_CHECKING:
    from rgym.viewer.reader import Cursor, Item, SessionRef

__all__ = ["OpenCodeReader", "DATA", "CRON_LOGS", "EXEC_LOG", "DB", "WAL"]

DATA = "opencode/data"              # the RECORD_PATHS artifact names (opencode.py)
CRON_LOGS = "cron-logs"
EXEC_LOG = "opencode.jsonl"         # the firing line's stdout redirect under cron-logs
DB, WAL = "opencode.db", "opencode.db-wal"     # never the `-shm`: SQLite rebuilds it from the WAL
LOCATION = "sqlite:"                # SessionRef.location: LOCATION + root + "#" + session id, never a file
SEQ_ROW = 1000                      # item seq = row seq * SEQ_ROW + the item's index in its row
ROWS_MAX = 500                      # message rows per read(); the core reads on until the cursor stays
RAW_MAX = 4096                      # bytes of an `other` item's JSON
COPY_TRIES = 5                      # snapshot copies tried per poll while the store changes under them
CHUNK = 1 << 20

SHELL_TOOLS = ("shell", "bash")     # gpt models get `shell`, others `bash` (OpenCode 2.0.32)
FILE_TOOLS = ("patch", "write", "edit")        # all three record metadata.files (core/src/tool/plugin)
_OPS = {"added": "add", "modified": "update", "deleted": "delete"}
_PATCH_OPS = (("*** Add File: ", "add"), ("*** Update File: ", "update"), ("*** Delete File: ", "delete"))
_JSON_COLUMNS = ("data", "model", "metadata", "permission", "revert", "summary_diffs")
_MESSAGES = "SELECT id, type, seq, time_created, time_updated, data FROM session_message"


class OpenCodeReader:
    def __init__(self) -> None:
        self._lock = threading.Lock()               # the maps below and the snapshots' use counts
        self._copying = threading.Lock()            # one snapshot refresh at a time
        self._snaps: dict[str, _Snap] = {}          # root -> its current snapshot
        self._bad: dict[str, tuple] = {}            # root -> the identity of a store no copy of which opened
        self._tmp: str | None = None                # this reader's snapshot directory, made on first use
        self._n = 0                                 # snapshot versions made

    def sessions(self, roots: dict[str, Path]) -> list[SessionRef]:
        root = roots.get(DATA)
        if root is None:
            return []
        snap = self._refresh(str(root))
        return list(snap.refs) if snap is not None else []

    def stamp(self, ref: SessionRef) -> tuple | None:
        """(the session row's time_updated, its row count, its rows' latest time_updated) in the current
        snapshot. OpenCode updates a streaming row in place, which changes neither of the first two."""
        root, sid = _parse(ref.location)
        with self._lock:
            snap = self._snaps.get(root) if root is not None else None
            return snap.stamps.get(sid) if snap is not None else None

    def read(self, ref: SessionRef, cursor: Cursor | None) -> tuple[list[Item], Cursor]:
        start = cursor if isinstance(cursor, int) and not isinstance(cursor, bool) and cursor >= 0 else None
        with self._using(_parse(ref.location)[0]) as snap:
            if snap is None:
                return [], cursor
            try:
                with snap.lock:
                    return _read(snap.con, ref.id, start)
            except Exception:       # noqa: BLE001 -- never raise on a store the agent's CLI wrote
                return [], cursor

    def running(self, ref: SessionRef, roots: dict[str, Path]) -> list[Item]:
        root = roots.get(DATA)
        if root is None:
            return []
        with self._using(str(root)) as snap:
            if snap is None:
                return []
            try:
                with snap.lock:
                    last = snap.con.execute(_MESSAGES + " WHERE session_id = ? ORDER BY seq DESC LIMIT 1",
                                            (ref.id,)).fetchone()
                    s = snap.con.execute("SELECT directory FROM session_v2 WHERE id = ?", (ref.id,)).fetchone()
            except Exception:       # noqa: BLE001
                return []
        d = _loads(last[5]) if last is not None and last[1] == "assistant" else None
        if d is None or _get(d, "time", "completed") is not None:
            return []
        directory = _str(s[0]) if s is not None else None
        return [_running_item(p, directory) for p in _list(d.get("content"))
                if isinstance(p, dict) and p.get("type") == "tool" and not _terminal(p)]

    def raw(self, ref: SessionRef, start: int, limit: int) -> list[str]:
        """Record 0 is the `session_v2` row; record n is the session's n-th message row, by seq."""
        start, limit = max(0, int(start)), max(0, int(limit))
        with self._using(_parse(ref.location)[0]) as snap:
            if snap is None or limit == 0:
                return []
            out: list[str] = []
            try:
                with snap.lock:
                    if start == 0:
                        cur = snap.con.execute("SELECT * FROM session_v2 WHERE id = ?", (ref.id,))
                        row = cur.fetchone()
                        if row is not None:
                            out.append(_row_json(cur.description, row))
                    cur = snap.con.execute(_MESSAGES + " WHERE session_id = ? ORDER BY seq LIMIT ? OFFSET ?",
                                           (ref.id, limit - len(out), max(0, start - 1)))
                    out += [_row_json(cur.description, row) for row in cur.fetchall()]
            except Exception:       # noqa: BLE001
                return out
            return out

    def session_of_request(self, row: dict) -> str | None:
        """The request's `x-opencode-session-id` header: OpenCode sends every model request with its own
        session's id, a sub-agent's child session included (core/src/session/model-request.ts)."""
        for pair in row.get("req_headers") or ():
            if isinstance(pair, (list, tuple)) and len(pair) == 2 and isinstance(pair[0], str) \
                    and pair[0].lower() == "x-opencode-session-id" and isinstance(pair[1], str) and pair[1]:
                return pair[1]
        return None

    # --- snapshots --------------------------------------------------------------------------------------

    def _refresh(self, root: str) -> _Snap | None:
        """The root's current snapshot, copied again first when the live files changed."""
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
                    return cur                      # the same unreadable files as last time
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
                _pcopy(live.db, os.path.join(path, DB))
                if live.wal is not None:
                    _pcopy(live.wal, os.path.join(path, WAL))
                if live.same(key):
                    return _Snap(path, key, live.root)
            except (OSError, sqlite3.Error):        # torn, or not a database yet: copy again
                pass
            shutil.rmtree(path, ignore_errors=True)
        return None

    def _new_dir(self) -> str:
        with self._lock:
            if self._tmp is None:
                self._tmp = tempfile.mkdtemp(prefix="rgym-opencode-")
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

    @contextmanager
    def _using(self, root: str | None) -> Iterator[_Snap | None]:
        """The root's current snapshot (made now when there is none), kept until the caller is done."""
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
    """The live database and its WAL, open by fd; no component of their names is followed (the agent controls
    its files)."""

    def __init__(self, root: str):
        from rgym.viewer.source import open_under
        self.root, self.wal = root, None
        self.db = open_under(Path(root), DB)
        try:
            _regular(self.db)
            try:
                self.wal = open_under(Path(root), WAL)
            except FileNotFoundError:
                return
            _regular(self.wal)
        except BaseException:
            self.close()
            raise

    def key(self) -> tuple:
        """(db inode, size, mtime, WAL), WAL = None or (inode, size, mtime, its checkpoint sequence and salts)."""
        st = os.fstat(self.db)
        wal = None
        if self.wal is not None:
            ws = os.fstat(self.wal)
            wal = (ws.st_ino, ws.st_size, ws.st_mtime_ns, os.pread(self.wal, 32, 0)[12:24])
        return st.st_ino, st.st_size, st.st_mtime_ns, wal

    def same(self, key: tuple) -> bool:
        """Whether a copy taken since `key` is consistent: the database unchanged and still the file of its
        name, the WAL the same file with the same header, only appended to."""
        now = self.key()
        if now[:3] != key[:3] or _ino(self.root, DB) != key[0]:
            return False
        w0, w1 = key[3], now[3]
        if w0 is None:
            return True             # a WAL begun since holds only commits after this database
        return w1 is not None and (w1[0], w1[3]) == (w0[0], w0[3]) and w1[1] >= w0[1] \
            and _ino(self.root, WAL) == w0[0]

    def close(self) -> None:
        for fd in (self.db, self.wal):
            if fd is not None:
                os.close(fd)
        self.db = self.wal = None

    def __enter__(self) -> _Live:
        return self

    def __exit__(self, *exc) -> None:
        self.close()


class _Snap:
    """One private copy of a root's store, opened read-only with its WAL applied, and its sessions."""

    def __init__(self, path: str, key: tuple, root: str):
        from rgym.viewer.reader import SessionRef
        self.path, self.key = path, key
        self.lock = threading.Lock()                # one statement at a time on the shared connection
        self.users, self.stale = 0, False
        self.con = sqlite3.connect("file:" + quote(os.path.join(path, DB)) + "?mode=ro", uri=True,
                                   check_same_thread=False)
        try:
            rows = self.con.execute("SELECT id, parent_id, time_created FROM session_v2").fetchall()
            stamps = self.con.execute(
                "SELECT s.id, s.time_updated, COUNT(m.id), MAX(m.time_updated) FROM session_v2 s "
                "LEFT JOIN session_message m ON m.session_id = s.id GROUP BY s.id").fetchall()
        except BaseException:
            self.con.close()
            raise
        self.refs = sorted((SessionRef(id=sid, start=_ns(created), parent=_str(parent),
                                       location=f"{LOCATION}{root}#{sid}")
                            for sid, parent, created in rows if isinstance(sid, str) and sid),
                           key=lambda r: (r.start is None, r.start or 0, r.id))
        self.stamps = {sid: (updated, n, last) for sid, updated, n, last in stamps}

    def retire(self) -> bool:
        """Mark it replaced (under the reader's lock); True when nobody reads it, so it can be closed."""
        self.stale = True
        return self.users == 0

    def close(self) -> None:
        try:
            self.con.close()
        except sqlite3.Error:
            pass
        shutil.rmtree(self.path, ignore_errors=True)


def _regular(fd: int) -> None:
    if not stat.S_ISREG(os.fstat(fd).st_mode):     # open_under's O_NONBLOCK opens a FIFO too
        raise OSError(errno.EINVAL, "not a regular file")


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


# --- items ------------------------------------------------------------------------------------------

def _read(con: sqlite3.Connection, sid: str, start: int | None) -> tuple[list[dict], int | None]:
    items: list[dict] = []
    if start is None:
        s = con.execute("SELECT parent_id, directory, version, time_created FROM session_v2 WHERE id = ?",
                        (sid,)).fetchone()
        if s is None:
            return [], None
        items.append(_clean({"seq": 0, "t": _ns(s[3]), "kind": "session", "id": sid, "parent": _str(s[0]),
                             "cli": "opencode", "cli_version": _str(s[2]), "cwd": _str(s[1])}))
        start = 0
    walk = _Walk(con, sid, start)
    rows = con.execute(_MESSAGES + " WHERE session_id = ? AND seq >= ? ORDER BY seq LIMIT ?",
                       (sid, start, ROWS_MAX + 1)).fetchall()
    nxt = start
    for i, row in enumerate(rows[:ROWS_MAX]):
        out = walk.row(row, later=i + 1 < len(rows))
        if out is None:
            return items, row[2]    # not final yet: read again from this row
        items += _numbered(row[2], out)
        nxt = row[2] + 1
    return items, nxt


class _Walk:
    """One read's walk over a session's message rows, with the turn open before its first row."""

    def __init__(self, con: sqlite3.Connection, sid: str, start: int):
        self.con, self.sid = con, sid
        s = con.execute("SELECT directory, model FROM session_v2 WHERE id = ?", (sid,)).fetchone()
        self.directory = _str(s[0]) if s is not None else None
        self.model = _dict(_loads(s[1])) if s is not None else {}
        prev = con.execute("SELECT id, type, seq, time_created FROM session_message WHERE session_id = ? "
                           "AND seq < ? AND type IN ('user', 'idle') ORDER BY seq DESC LIMIT 1",
                           (sid, start)).fetchone()
        self.turn = (prev[0], prev[3], prev[2]) if prev is not None and prev[1] == "user" else None

    def row(self, row: tuple, later: bool) -> list[dict] | None:
        """The row's items (seq not set yet), or None while it is not final."""
        rid, rtype, seq, created, _, data = row
        d = _loads(data)
        t = _ns(created)
        if d is None:               # not JSON: shown as it is, once final
            if rtype in ("assistant", "shell", "compaction") and not later:
                return None
            return [{"t": t, "kind": "other", "type": _str(rtype) or "row", "raw": _raw(data)}]
        if rtype == "user":
            return self.user(rid, seq, created, d)
        if rtype == "assistant":
            if _get(d, "time", "completed") is None and not later:
                return None
            return self.assistant(d, t)
        if rtype == "idle":
            out = [] if d.get("error") is None else [{"t": t, "kind": "other", "type": "error",
                                                      "raw": _raw(d["error"])}]
            out.append(self.end(seq, created, aborted=d.get("outcome") != "succeeded"))
            return out
        if not later and ((rtype == "shell" and _get(d, "time", "completed") is None)
                          or (rtype == "compaction" and d.get("status") == "running")):
            return None             # updated in place until it ends
        return [{"t": t, "kind": "other", "type": _str(rtype) or "row", "raw": _raw(d)}]

    def user(self, rid: str, seq: int, created: Any, d: dict) -> list[dict] | None:
        nxt = self.con.execute("SELECT type, data FROM session_message WHERE session_id = ? AND seq > ? "
                               "AND type IN ('assistant', 'user', 'idle') ORDER BY seq LIMIT 1",
                               (self.sid, seq)).fetchone()
        if nxt is None:
            return None             # its step has not started: the model is not known yet
        m = _dict(_dict(_loads(nxt[1])).get("model")) if nxt[0] == "assistant" else {}
        t = _ns(created)
        out = [] if self.turn is None else [self.end(seq, None, aborted=True)]
        self.turn = (rid, created, seq)
        return out + [{"t": t, "kind": "turn_start", "turn_id": rid},
                      {"t": t, "kind": "prompt", "text": _str(d.get("text"))},
                      {"t": t, "kind": "context", "turn_id": rid,
                       "model": _str(m.get("id")) or _str(self.model.get("id")),
                       "effort": _str(m.get("variant")) or _str(self.model.get("variant"))}]

    def end(self, seq: int, created: Any, *, aborted: bool) -> dict:
        """The open turn's turn_end, at the row `seq` that ends it (`created` None: the next turn's prompt,
        when the turn ended unseen)."""
        turn, self.turn = self.turn, None
        dur = created - turn[1] if turn is not None and _int(created) is not None and _int(turn[1]) is not None \
            else None
        return {"t": _ns(created), "kind": "turn_end", "turn_id": turn[0] if turn is not None else None,
                "duration_ms": dur, "last_message": self.last_text(turn[2], seq) if turn is not None else None,
                "aborted": True if aborted else None}

    def last_text(self, lo: int, hi: int) -> str | None:
        for (data,) in self.con.execute("SELECT data FROM session_message WHERE session_id = ? AND type = "
                                        "'assistant' AND seq > ? AND seq < ? ORDER BY seq DESC",
                                        (self.sid, lo, hi)):
            for p in reversed(_list(_dict(_loads(data)).get("content"))):
                if isinstance(p, dict) and p.get("type") == "text" and isinstance(p.get("text"), str) and p["text"]:
                    return p["text"]
        return None

    def assistant(self, d: dict, t: int | None) -> list[dict]:
        out: list[dict] = []
        for p in _list(d.get("content")):
            if isinstance(p, dict):
                out += self.part(p, t)
        if d.get("error") is not None:
            out.append({"t": _ns(_get(d, "time", "completed")) or t, "kind": "other", "type": "error",
                        "raw": _raw(d["error"])})
        tok = d.get("tokens")
        if isinstance(tok, dict):
            cache = _dict(tok.get("cache"))
            inp, read, write = _int(tok.get("input")), _int(cache.get("read")), _int(cache.get("write"))
            usage = {"input": None if inp is None else inp + (read or 0) + (write or 0), "cached": read,
                     "cache_write": write, "output": _int(tok.get("output")), "reasoning": _int(tok.get("reasoning"))}
            tm = _dict(d.get("time"))
            out.append({"t": _ns(tm.get("streamed")) or _ns(tm.get("completed")) or t, "kind": "model_call",
                        "usage": {k: v for k, v in usage.items() if v is not None}})
        return out

    def part(self, p: dict, t_row: int | None) -> list[dict]:
        ptype = p.get("type")
        t = _ns(_get(p, "time", "created")) or t_row
        if ptype == "text":
            return [{"t": t, "kind": "message", "text": _str(p.get("text"))}]
        if ptype == "reasoning":
            text = _str(p.get("text"))
            details = _list(_get(p, "state", "reasoningDetails"))
            enc = any(isinstance(x, dict) and str(x.get("type", "")).endswith("encrypted") for x in details)
            return [{"t": t, "kind": "reasoning", "summary": [text] if text else [],
                     "encrypted": True if enc or not text else None}]
        if ptype == "tool":
            return self.tool(p, t)
        return [{"t": t, "kind": "other", "type": _str(ptype) or "part", "raw": _raw(p)}]

    def tool(self, p: dict, t: int | None) -> list[dict]:
        """A tool part of a final row; one not terminal there was cut off (its row was superseded): failed."""
        name, call_id, st = _str(p.get("name")), _str(p.get("id")), _dict(p.get("state"))
        inp, meta, tm = st.get("input"), _dict(st.get("metadata")), _dict(p.get("time"))
        failed = st.get("status") != "completed"
        err = _error_text(st.get("error")) if st.get("status") == "error" else None
        text = _content_text(st.get("content"))
        began = _int(tm.get("ran")) if _int(tm.get("ran")) is not None else _int(tm.get("created"))
        dur = tm["completed"] - began if _terminal(p) and _int(tm.get("completed")) is not None \
            and began is not None else None
        if name in SHELL_TOOLS and isinstance(inp, dict) and isinstance(inp.get("command"), str):
            code = _int(meta.get("exit"))
            return [{"t": t, "kind": "command", "call_id": call_id, "argv": [inp["command"]],
                     "cwd": _str(inp.get("workdir")) or self.directory,
                     "status": "failed" if failed or code not in (None, 0) else "completed",
                     "exit_code": code, "error": err, "duration_ms": dur, "output": text}]
        if name in FILE_TOOLS:
            changes = _changes(meta.get("files"), self.directory)
            if changes:
                return [{"t": t, "kind": "file_change", "call_id": call_id, "changes": changes,
                         "status": "failed" if failed else "completed"}]
        return [{"t": t, "kind": "tool_call", "call_id": call_id, "name": name,
                 "input": inp if isinstance(inp, str) or inp is None else json.dumps(inp, ensure_ascii=False)},
                {"t": _ns(tm.get("completed")) or t, "kind": "tool_output", "call_id": call_id,
                 "text": text if text is not None else err, "error": (err or True) if failed else None}]


def _running_item(p: dict, directory: str | None) -> dict:
    name, st = _str(p.get("name")), _dict(p.get("state"))
    inp = st.get("input")
    base = {"seq": -1, "t": _ns(_get(p, "time", "created")), "call_id": _str(p.get("id"))}
    if name in SHELL_TOOLS and isinstance(inp, dict) and isinstance(inp.get("command"), str):
        item = base | {"kind": "command", "argv": [inp["command"]], "cwd": _str(inp.get("workdir")) or directory,
                       "status": "running"}
    elif name == "patch" and isinstance(inp, dict) and isinstance(inp.get("patchText"), str):
        changes = [{"path": line[len(prefix):].strip(), "op": op} for line in inp["patchText"].splitlines()
                   for prefix, op in _PATCH_OPS if line.startswith(prefix)]
        item = base | {"kind": "file_change", "changes": changes, "status": "running"}
    else:                           # still streaming its input (a string), or another tool
        item = base | {"kind": "tool_call", "name": name,
                       "input": inp if isinstance(inp, str) or inp is None else json.dumps(inp, ensure_ascii=False)}
    return _clean(item)


def _numbered(row_seq: int, out: list[dict]) -> list[dict]:
    if len(out) > SEQ_ROW:          # never in practice: the seqs of one row must stay below the next row's
        out = out[:SEQ_ROW - 1] + [{"t": out[SEQ_ROW - 1].get("t"), "kind": "other", "type": "truncated",
                                    "raw": json.dumps({"items_dropped": len(out) - SEQ_ROW + 1})}]
    return [_clean({"seq": row_seq * SEQ_ROW + i} | it) for i, it in enumerate(out)]


def _clean(item: dict) -> dict:
    return {k: v for k, v in item.items() if v is not None or k == "t"}


def _terminal(p: dict) -> bool:
    return _get(p, "state", "status") in ("completed", "error")


def _changes(files: Any, directory: str | None) -> list[dict] | None:
    """metadata.files ([{file, status, patch}], `file` relative to the session's directory) as item changes;
    None when one is not of a known shape (the tool is then a tool_call)."""
    if not isinstance(files, list) or not files:
        return None
    out = []
    for f in files:
        if not isinstance(f, dict) or not isinstance(f.get("file"), str) or f.get("status") not in _OPS:
            return None
        path = f["file"] if f["file"].startswith("/") or not directory else posixpath.join(directory, f["file"])
        out.append({"path": path, "op": _OPS[f["status"]]} | ({"text": f["patch"]} if isinstance(f.get("patch"), str)
                                                              else {}))
    return out


def _content_text(v: Any) -> str | None:
    """A tool's content parts ([{type: text, text}]) as one text, a newline between parts that lack one."""
    texts = [x["text"] for x in _list(v) if isinstance(x, dict) and isinstance(x.get("text"), str)]
    if not texts:
        return None
    out = texts[0]
    for x in texts[1:]:
        out += (x if out.endswith("\n") else "\n" + x)
    return out


def _error_text(v: Any) -> str | None:
    if isinstance(v, dict):
        return _str(v.get("message")) or _str(v.get("type"))
    return v if isinstance(v, str) else None


def _row_json(description: Any, row: tuple) -> str:
    rec = {}
    for (name, *_), v in zip(description, row):
        if name in _JSON_COLUMNS and isinstance(v, str):
            parsed = _loads(v, any_type=True)
            v = parsed if parsed is not None else v
        rec[name] = v
    return json.dumps(rec, ensure_ascii=False)


# --- values -----------------------------------------------------------------------------------------

def _ns(ms: Any) -> int | None:
    """OpenCode's times (Date.now() ms, container time) as Unix ns."""
    return ms * 1_000_000 if isinstance(ms, int) and not isinstance(ms, bool) else None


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


def _raw(v: Any) -> str:
    s = json.dumps(v, ensure_ascii=False)
    b = s.encode("utf-8")
    return s if len(b) <= RAW_MAX else b[:RAW_MAX].decode("utf-8", "ignore")
