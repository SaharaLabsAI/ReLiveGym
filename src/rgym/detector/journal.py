"""The workspace journal.

Two records, kept in the detector's volume where the agent cannot reach them:

- **Commits.** One bare git repository per root of ``RGYM_JOURNAL_ROOTS``,
  ``journal/<root>.git``, whose work tree is the root's read-only mount. A commit is taken
  at start, after a firing ends (at most one per 60 s of page time) and at checkpoints
  (``POST /journal/commit``). ``journal/commits.jsonl`` lists them. Files over the size limit
  are left out and listed with their sha256. The ``skip`` paths (``RGYM_JOURNAL_SKIP``: the
  profile's RECORD_PATHS, which ``collect`` copies whole at the end, and its JOURNAL_SKIP globs
  for the CLI's own files that change on every firing) are left out entirely: a CLI's session
  transcripts, the firings' logs and a CLI's database journals change on every firing, and a
  commit of each version cost gigabytes and minutes per run (measured on a news-trading task). A
  skip path with ``*``, ``?`` or ``[`` is a glob whose ``*`` stays within one path component
  (git's ``:(glob)``); any other is a literal path, a directory left out with all it holds.
- **Upkeep.** No git command repacks by itself (``gc.auto=0``): a repack inside a commit held
  checkpoints, and the clock with them, for minutes. Once a repository holds ``REPACK_LOOSE``
  loose objects, a background ``git repack -d`` packs them (deltas make a growing file's
  versions cheap); at ``REPACK_PACKS`` packs, ``git repack -a -d`` folds them into one. Upkeep
  never takes the commit lock.
- **Graded lines.** Each graded file is read whole whenever inotify or the 5 s rescan says it
  changed. Lines seen for the first time go to ``journal/lines.jsonl``; the record of what
  was seen (a sha256 per line) is ``journal/graded.json``, so a restart knows the gap.
- **A fork's base.** On a first start (neither
  ``lines.jsonl`` nor ``graded.json``) with a base file (``base_lines``, the driver's
  ``$RGYM_RESTORE_DIR/detector/lines.jsonl``), the base's rows become the first rows of
  ``lines.jsonl`` unchanged and the record of seen lines is rebuilt from them.

Every time is the page's ``v_realtime_ns`` (the ``now`` callable). Git runs as asyncio
subprocesses under ``nice -n 10`` and every file read runs in a worker thread: a commit
never delays a ``/scan`` answer. Nothing here writes to a work tree, and nothing knows a CLI
or a task: the roots and the graded files come from the environment.
"""

from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import json
import os
import stat
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Iterable

from . import inotify as ino

NS = 1_000_000_000
COMMIT_GAP_NS = 60 * NS           # at most one commit per 60 s, checkpoints excepted
RESCAN_S = 5.0                    # size and mtime, for lost events and IN_Q_OVERFLOW
TICK_S = 1.0                      # the loop's longest sleep between two looks at the pending commit
READ_GAP_S = 0.1                  # least wall time between two inotify-driven reads (a file written nonstop)
NICE = 10
_CHUNK = 1 << 20
REPACK_LOOSE = 1000               # loose objects in one repository before a background `git repack -d`
REPACK_PACKS = 20                 # packs before a background `git repack -a -d`

# The repository is the journal's, the work tree the agent's: nothing the agent writes there
# may change what is recorded. `-f` adds what a .gitignore in the tree ignores, and
# info/attributes (which outranks every .gitattributes in the tree) turns off every conversion.
_GIT_CONFIG = ("-c", "safe.directory=*", "-c", "user.name=rgym-journal", "-c", "user.email=journal@localhost",
               "-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0",
               "-c", "advice.addEmbeddedRepo=false")
_ATTRIBUTES = "* -text -ident -filter !eol !working-tree-encoding\n"


class JournalError(Exception):
    pass


def _log(text: str) -> None:
    print(f"detector: journal: {text}", file=sys.stderr, flush=True)


def _dumps(row: dict) -> str:
    return json.dumps(row, separators=(",", ":"))


class JsonlFile:
    """Append-only JSON lines, flushed after each batch. A file whose last line was cut
    (a crash mid-write) gets its newline first, so the next row starts a line of its own."""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self._f = None

    def write(self, rows: Iterable[dict]) -> None:
        text = "".join(_dumps(r) + "\n" for r in rows)
        if not text:
            return
        if self._f is None:
            self._f = open(self.path, "a+b")
            if self._f.tell() > 0:
                self._f.seek(-1, os.SEEK_END)
                if self._f.read(1) != b"\n":
                    self._f.write(b"\n")
        self._f.write(text.encode())
        self._f.flush()

    def sync(self) -> None:
        if self._f is not None:
            os.fsync(self._f.fileno())

    def close(self) -> None:
        if self._f is not None:
            self._f.close()
            self._f = None


def read_jsonl(path: Path | str) -> list[dict]:
    """Rows of a JSON-lines file; a line that does not parse (cut by a crash) is skipped."""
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
    except FileNotFoundError:
        pass
    return out


def read_base(path: Path | str) -> tuple[bytes, list[dict]]:
    """A graded-lines base (``$RGYM_RESTORE_DIR/detector/lines.jsonl``): its bytes, ending with a
    newline, and its rows. JournalError when a line is not a JSON object: a base is written whole
    by the driver, so a bad line means a wrong file, not a cut one."""
    data = Path(path).read_bytes()
    rows = []
    for n, line in enumerate(data.splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError as e:
            raise JournalError(f"{path}: line {n}: {e}") from None
        if not isinstance(row, dict):
            raise JournalError(f"{path}: line {n}: not a JSON object")
        rows.append(row)
    if data and not data.endswith(b"\n"):
        data += b"\n"
    return data, rows


def _write_json(path: Path, obj) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(_dumps(obj))
    os.replace(tmp, path)


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _prefix(a: list[str], b: list[str]) -> int:
    n = min(len(a), len(b))
    k = 0
    while k < n and a[k] == b[k]:
        k += 1
    return k


# --------------------------------------------------------------------------
# graded lines
# --------------------------------------------------------------------------
def _new_state() -> dict:
    # hashes: sha256 of each recorded line; open: the last one was recorded without its newline
    # (eol: false); last_t: page time of the last read (the `after` of the next new line)
    return {"hashes": [], "open": False, "last_t": None, "exists": False, "too_large": False,
            "size": None, "mtime_ns": None, "ino": None}


class GradedLines:
    """The line record of the graded files. Synchronous: the journal calls ``read`` in a
    worker thread, one call at a time."""

    def __init__(self, files: Iterable[str], state_path: Path, rows_path: Path, max_bytes: int,
                 now: Callable[[], int]):
        self.files = list(dict.fromkeys(files))
        self.state_path = Path(state_path)
        self.rows = JsonlFile(rows_path)
        self.max_bytes = max_bytes
        self._now = now
        self.state = {f: _new_state() for f in self.files}
        self.summary: dict = {f: {"lines": 0, "last_t": None} for f in self.files}   # for /journal/status
        self._lock = threading.Lock()

    def load(self) -> bool:
        """``graded.json`` of an earlier start; False on the journal's first start."""
        try:
            raw = json.loads(self.state_path.read_text())
        except FileNotFoundError:
            return False
        except ValueError as e:
            raise JournalError(f"{self.state_path}: {e}")
        for f, s in (raw.get("files") or {}).items():
            if f in self.state and isinstance(s, dict):
                self.state[f].update({k: s[k] for k in _new_state() if k in s})
        self._summarize()
        return True

    def save(self) -> None:
        _write_json(self.state_path, {"files": self.state})

    def adopt(self, base: Path) -> int:
        """The graded-lines base of a fork: the
        parent's rows become the first rows of ``lines.jsonl``, unchanged, and the record of seen
        lines is rebuilt from them, so a line the parent recorded is not recorded again and keeps
        its time. Called only on a first start (no ``lines.jsonl``, no ``graded.json``). A line
        recorded with invalid UTF-8 was stored with replacement characters; its hash then differs
        and the file shows a ``rewrite`` from that line on. Returns the number of rows."""
        data, rows = read_base(base)
        for row in rows:
            s = self.state.get(row.get("file"))
            if s is None:
                continue                              # a file this journal does not grade: kept, not tracked
            ev = row.get("ev")
            if ev == "line" and isinstance(row.get("n"), int) and isinstance(row.get("line"), str):
                s["hashes"] = s["hashes"][:row["n"] - 1] + [_sha(row["line"].encode("utf-8", "surrogatepass"))]
                s["open"] = row.get("eol") is False
                s["too_large"] = False
            elif ev == "rewrite" and isinstance(row.get("kept"), int):
                s["hashes"] = s["hashes"][:row["kept"]]
                s["open"] = s["too_large"] = False
            elif ev == "too_large":
                s["too_large"] = True
            if isinstance(row.get("t"), int):
                s["last_t"] = row["t"]
        tmp = self.rows.path.with_name(self.rows.path.name + ".tmp")
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.rows.path)               # rows first, then the state: as in read()
        self.save()
        self._summarize()
        return len(rows)

    def changed(self, file: str) -> bool:
        """The rescan's test: existence, size, mtime or inode differ from the last read."""
        s = self.state[file]
        try:
            st = os.stat(file)
        except OSError:
            return s["exists"]
        return (not s["exists"] or st.st_size != s["size"] or st.st_mtime_ns != s["mtime_ns"]
                or st.st_ino != s["ino"])

    def read(self, files: Iterable[str], *, at_commit: bool = False) -> list[dict]:
        """Read each file now, append the rows, save the state. ``at_commit`` also records an
        unterminated final line (``eol: false``)."""
        with self._lock:
            rows: list[dict] = []
            for f in files:
                rows += self._read(f, at_commit)
            self.rows.write(rows)                     # rows first: a crash in between repeats, never loses
            self.save()
            self._summarize()
            return rows

    def _summarize(self) -> None:
        self.summary = {f: {"lines": len(s["hashes"]), "last_t": s["last_t"]} for f, s in self.state.items()}

    def _read(self, file: str, at_commit: bool) -> list[dict]:
        s = self.state[file]
        after = s["last_t"]
        t0 = self._now()                              # absent lines were absent at t0
        try:
            fd = os.open(file, os.O_RDONLY | getattr(os, "O_CLOEXEC", 0))
        except (FileNotFoundError, NotADirectoryError):
            fd = None
        if fd is not None:
            try:
                st = os.fstat(fd)
                data = None
                if stat.S_ISREG(st.st_mode) and st.st_size <= self.max_bytes:
                    chunks, n = [], 0
                    while n <= self.max_bytes:
                        b = os.read(fd, _CHUNK)
                        if not b:
                            break
                        chunks.append(b)
                        n += len(b)
                    data = b"".join(chunks)
            finally:
                os.close(fd)
            if not stat.S_ISREG(st.st_mode):
                fd = None                             # a directory where the file was: not there
        t = self._now()                               # present lines were present at t
        if fd is None:
            rows = [{"t": t, "file": file, "ev": "delete"}] if s["exists"] else []
            s.update(exists=False, size=None, mtime_ns=None, ino=None, last_t=t0)
            return rows
        s.update(exists=True, size=st.st_size, mtime_ns=st.st_mtime_ns, ino=st.st_ino, last_t=t0)
        if data is None or len(data) > self.max_bytes:
            size = st.st_size if data is None else len(data)
            rows = [] if s["too_large"] else [{"t": t, "file": file, "ev": "too_large", "bytes": size}]
            s["too_large"] = True                     # hashed only, by the commits, until it shrinks
            return rows
        s["too_large"] = False
        parts = data.split(b"\n")
        partial = parts.pop()                         # b"" when the file ends with a newline
        seq = [_sha(p) for p in parts]
        rec = s["hashes"]
        r = len(rec)
        if s["open"] and not at_commit and len(seq) == r - 1 and seq == rec[:-1]:
            return []                                 # the line recorded without newline has not ended yet
        if at_commit and partial:
            seq.append(_sha(partial))
            parts.append(partial)
        k = _prefix(rec, seq)
        rows = []
        if k < r:                                     # not an append: the recorded content is not a prefix
            rows.append({"t": t, "after": after, "file": file, "ev": "rewrite", "kept": k, "removed": r - k})
        for i in range(k, len(seq)):
            row = {"t": t, "after": after, "file": file, "ev": "line", "n": i + 1,
                   "line": parts[i].decode("utf-8", "replace")}
            if at_commit and partial and i == len(seq) - 1:
                row["eol"] = False
            rows.append(row)
        s["hashes"] = seq
        s["open"] = bool(at_commit and partial)
        return rows

    def close(self) -> None:
        self.rows.close()


def _is_glob(p: str) -> bool:
    return any(c in p for c in "*?[")


def _glob_match(path: str, pattern: str) -> bool:
    """git's ``:(glob)`` for the patterns used here: component by component, ``*`` never
    crossing a ``/``."""
    a, b = path.split("/"), pattern.split("/")
    return len(a) == len(b) and all(fnmatch.fnmatchcase(x, y) for x, y in zip(a, b))


def _magic(p: str, exclude: bool) -> bytes:
    kind = "glob" if _is_glob(p) else "literal"
    return f":({'exclude,' if exclude else ''}{kind})".encode() + os.fsencode(p) + b"\0"


def skip_by_root(roots: dict[str, str], skip: Iterable[str]) -> dict[str, list[str]]:
    """``{root name: [path or glob relative to that root]}`` for each skip path strictly inside a
    root; a skip path outside every root, or a whole root, is left alone."""
    out: dict[str, set[str]] = {name: set() for name in roots}
    for s in skip:
        s = os.path.normpath(s)
        for name, root in roots.items():
            r = os.path.normpath(root)
            if s != r and s.startswith(r.rstrip("/") + "/"):
                out[name].add(os.path.relpath(s, r))
    return {name: sorted(v) for name, v in out.items()}


# --------------------------------------------------------------------------
# the journal
# --------------------------------------------------------------------------
class Journal:
    """Commits and graded lines for the roots ``{name: path}``. ``now`` is the page time.

    The background loop (``run``) is ``start`` then ``tick`` on every inotify wake-up and at
    least once per second. Tests drive ``start``, ``read_now``, ``rescan``, ``commit`` and
    ``tick`` directly."""

    def __init__(self, base_dir: Path | str, roots: dict[str, str], graded: Iterable[str], *,
                 max_file_bytes: int, now: Callable[[], int], inotify: ino.Inotify | None = None,
                 commit_gap_ns: int = COMMIT_GAP_NS, rescan_s: float = RESCAN_S, skip: Iterable[str] = (),
                 repack_loose: int = REPACK_LOOSE, repack_packs: int = REPACK_PACKS,
                 base_lines: Path | str | None = None):
        self.dir = Path(base_dir) / "journal"
        self.base_lines = Path(base_lines) if base_lines is not None else None   # a fork's graded lines
        self.roots = dict(roots)
        self.skip = skip_by_root(self.roots, skip)    # root -> paths relative to it, left out of its commits
        self.repack_loose = repack_loose
        self.repack_packs = repack_packs
        self._upkeep: asyncio.Task | None = None
        self.max_file_bytes = max_file_bytes
        self.commit_gap_ns = commit_gap_ns
        self.rescan_s = rescan_s
        self._now = now
        self.lines = GradedLines(graded, self.dir / "graded.json", self.dir / "lines.jsonl", max_file_bytes, now)
        self.commits = JsonlFile(self.dir / "commits.jsonl")
        self.heads = {r: {"commit": None, "t": None} for r in self.roots}
        self.last_commit_t: int | None = None
        self.pending: list[str] = []                  # firings that ended since the last commit
        self.started = False
        self._errors: dict[str, str] = {}
        self._commit_lock = asyncio.Lock()
        self._lines_lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._dirty: set[str] = set()
        self._next_rescan = 0.0
        self._large: dict[tuple[str, str], tuple[int, int, str | None]] = {}   # (root, path) -> size, mtime, sha
        self._warned: set[str] = set()
        self._ino = inotify
        self._wd_files: dict[int, set[str]] = {}
        self._dir_wd: dict[str, int] = {}
        self._file_wd: dict[str, int] = {}

    # ---- health and status -------------------------------------------------
    def health(self) -> dict:
        detail = "; ".join(f"{k}: {v}" for k, v in sorted(self._errors.items())) or None
        up = self.started and self.last_commit_t is not None     # the start commit has been taken
        if not up and detail is None:
            detail = "starting"
        return {"ok": up and not self._errors, "detail": detail, "last_commit_t": self.last_commit_t}

    def status(self) -> dict:
        out = {"roots": {n: dict(h) for n, h in self.heads.items()}, "graded": dict(self.lines.summary),
               "pending": list(self.pending)}
        if any(self.skip.values()):
            out["skip"] = {n: list(v) for n, v in self.skip.items() if v}
        return out

    def _fail(self, where: str, e: BaseException) -> None:
        text = str(e) or type(e).__name__
        if self._errors.get(where) != text:
            _log(f"{where}: {text}")
        self._errors[where] = text

    def _ok(self, where: str) -> None:
        self._errors.pop(where, None)

    # ---- start ---------------------------------------------------------------
    async def start(self) -> None:
        """Create or reopen the repositories, read each graded file once, commit ``start``."""
        async with self._commit_lock:
            self.dir.mkdir(parents=True, exist_ok=True)
            loaded = await asyncio.to_thread(self.lines.load)
            if (not loaded and self.base_lines is not None and not self.lines.rows.path.exists()
                    and self.base_lines.exists()):
                n = await asyncio.to_thread(self.lines.adopt, self.base_lines)
                _log(f"graded lines: {n} rows of the base {self.base_lines}")
            for row in await asyncio.to_thread(read_jsonl, self.dir / "commits.jsonl"):   # where the last run left off
                for name, r in (row.get("roots") or {}).items():
                    if name in self.heads and r.get("commit") and r.get("commit") != self.heads[name]["commit"]:
                        self.heads[name] = {"commit": r["commit"], "t": row.get("t")}
                self.last_commit_t = row.get("t", self.last_commit_t)
            for name in self.roots:
                repo = self.dir / f"{name}.git"
                if not (repo / "HEAD").exists():
                    await self._git(None, None, "init", "-q", "--bare", str(repo))
                elif self.skip[name]:                 # a repository from before the skip list: stop tracking them
                    spec = b"".join(_magic(p, exclude=False) for p in self.skip[name])
                    rc, _, err = await self._git(repo, self.roots[name], "rm", "-r", "--cached", "-q",
                                                 "--ignore-unmatch", "--pathspec-from-file=-",
                                                 "--pathspec-file-nul", stdin=spec, check=False)
                    if rc != 0:
                        self._warn(f"{name}: git rm --cached: {err.decode(errors='replace').strip()}")
                (repo / "info").mkdir(exist_ok=True)
                (repo / "info" / "attributes").write_text(_ATTRIBUTES)
        self._ensure_watches()
        await self.read_now()
        self.started = True                           # set up; a failed start commit shows in health
        self._ok("start")
        await self.commit("start", None)

    # ---- graded lines ----------------------------------------------------------
    async def read_now(self, files: Iterable[str] | None = None, *, at_commit: bool = False) -> list[dict]:
        """Read graded files now (all by default), in a worker thread."""
        files = list(self.lines.files if files is None else files)
        if not files:
            return []
        async with self._lines_lock:
            try:
                rows = await asyncio.to_thread(self.lines.read, files, at_commit=at_commit)
            except (OSError, JournalError) as e:
                self._fail("lines", e)
                return []
        self._ok("lines")
        self._ensure_watches(files)
        return rows

    async def rescan(self) -> list[dict]:
        """The 5 s step: read the files whose size, mtime or inode changed."""
        self._ensure_watches()
        files = await asyncio.to_thread(lambda: [f for f in self.lines.files if self.lines.changed(f)])
        return await self.read_now(files) if files else []

    def _ensure_watches(self, reread: Iterable[str] = ()) -> None:
        """Watch each graded file and its directory. A directory that does not exist yet is
        tried again at the next rescan; a file just read is watched again (a file replaced
        by a rename is a new inode)."""
        if self._ino is None:
            return
        for f in self.lines.files:
            d = os.path.dirname(f) or "/"
            if d not in self._dir_wd:
                wd = self._ino.add(d, ino.DIR_MASK)
                if wd is not None:
                    self._dir_wd[d] = wd
                    self._wd_files.setdefault(wd, set()).update(x for x in self.lines.files
                                                                if (os.path.dirname(x) or "/") == d)
            if f not in self._file_wd or f in reread:
                wd = self._ino.add(f, ino.FILE_MASK)
                if wd is not None:
                    self._file_wd[f] = wd
                    self._wd_files.setdefault(wd, set()).add(f)

    def on_events(self) -> None:
        """inotify's descriptor is readable: mark the files the events name, wake the loop."""
        try:
            events = self._ino.read()
        except OSError as e:
            self._fail("inotify", e)
            return
        for wd, mask, name in events:
            if mask & ino.IN_Q_OVERFLOW:
                self._dirty.update(self.lines.files)
                continue
            files = self._wd_files.get(wd, ())
            if mask & ino.IN_IGNORED:                 # the watched inode is gone: re-watch at the next read
                self._wd_files.pop(wd, None)
                for d, w in list(self._dir_wd.items()):
                    if w == wd:
                        del self._dir_wd[d]
                for f, w in list(self._file_wd.items()):
                    if w == wd:
                        del self._file_wd[f]
            for f in files:
                if not name or os.path.basename(f) == name:
                    self._dirty.add(f)
        if self._dirty:
            self._wake.set()

    # ---- commits ---------------------------------------------------------------
    def request_firing_end(self, firing: str) -> None:
        """A firing's root exited: commit now, or 60 s after the last commit."""
        self.pending.append(firing)
        self._wake.set()

    def due(self) -> int | None:
        """Page time at which the pending firing-end commit is taken, or None."""
        if not self.pending:
            return None
        return 0 if self.last_commit_t is None else self.last_commit_t + self.commit_gap_ns

    async def commit(self, reason: str, id: str | None) -> dict:
        """One commit of every root. Returns ``{t, roots: {<root>: {commit, changed}}}``;
        raises JournalError when a root failed (the others are committed all the same)."""
        if not self.started:
            raise JournalError("the journal has not started")
        try:
            async with self._commit_lock:
                return await self._commit(reason, id)
        finally:
            await self._schedule_upkeep()

    async def commit_pending(self) -> dict | None:
        """The firing-end commit, if one is still pending and due once the lock is ours (a
        checkpoint commit meanwhile covers the firings)."""
        try:
            async with self._commit_lock:
                due = self.due()
                if due is None or self._now() < due:
                    return None
                return await self._commit("firing_end", self.pending[-1])
        finally:
            await self._schedule_upkeep()

    # ---- upkeep: packing loose objects, off the commit path ----------------------
    def _objects(self, repo: Path) -> tuple[int, int]:
        """(loose objects, packs) of ``repo``, from its object directory."""
        objects = repo / "objects"
        loose = packs = 0
        try:
            with os.scandir(objects) as it:
                for e in it:
                    if len(e.name) == 2 and e.is_dir(follow_symlinks=False):
                        loose += sum(1 for _ in os.scandir(e.path))
            packs = sum(1 for e in os.scandir(objects / "pack") if e.name.endswith(".pack"))
        except OSError:
            pass
        return loose, packs

    async def _schedule_upkeep(self) -> None:
        """Start a background repack of the repositories that need one, unless one runs."""
        if self._upkeep is not None and not self._upkeep.done():
            return
        todo = []
        for name in self.roots:
            repo = self.dir / f"{name}.git"
            loose, packs = await asyncio.to_thread(self._objects, repo)
            if packs >= self.repack_packs:
                todo.append((name, ("repack", "-a", "-d", "-q")))
            elif loose >= self.repack_loose:
                todo.append((name, ("repack", "-d", "-q")))
        if todo:
            self._upkeep = asyncio.get_running_loop().create_task(self._repack(todo))

    async def _repack(self, todo: list[tuple[str, tuple[str, ...]]]) -> None:
        for name, args in todo:
            t0 = time.monotonic()
            try:
                await self._git(self.dir / f"{name}.git", self.roots[name], *args)
                _log(f"{name}: git {' '.join(args)} in {time.monotonic() - t0:.1f} s")
                self._ok("upkeep")
            except (OSError, JournalError) as e:
                self._fail("upkeep", e)

    async def upkeep_done(self) -> None:
        """Wait for a background repack in progress (tests; the end of a run)."""
        if self._upkeep is not None:
            await asyncio.gather(self._upkeep, return_exceptions=True)

    async def _commit(self, reason: str, id: str | None) -> dict:
        """The commit itself; the caller holds the commit lock."""
        t = self._now()
        t_wall = time.monotonic()
        covered, self.pending = self.pending, []
        await self.read_now(at_commit=True)
        msg = reason if id is None else f"{reason} {id}"
        roots, errors = {}, []
        for name, path in self.roots.items():
            try:
                roots[name] = await self._commit_root(name, path, t, msg)
            except (OSError, JournalError) as e:
                errors.append(f"{name}: {e}")
                roots[name] = {"commit": self.heads[name]["commit"], "changed": False, "error": str(e)}
        row = {"t": t, "reason": reason, "id": id, "roots": roots,
               "dur_ms": round((time.monotonic() - t_wall) * 1000, 1)}
        if reason == "start" and any(self.skip.values()):
            row["skip"] = {n: v for n, v in self.skip.items() if v}
        if covered:
            row["firings"] = covered
        try:
            await asyncio.to_thread(self._record, row)
        except OSError as e:
            errors.append(f"commits.jsonl: {e}")
        self.last_commit_t = t
        if errors:
            self.pending = covered + self.pending         # the firings' commit is retried 60 s later
            err = JournalError("; ".join(errors))
            self._fail("commit", err)
            raise err
        self._ok("commit")
        return {"t": t, "roots": {n: {"commit": r["commit"], "changed": r["changed"]} for n, r in roots.items()}}

    def _record(self, row: dict) -> None:
        self.commits.write([row])
        self.commits.sync()
        self.lines.rows.sync()

    async def _commit_root(self, name: str, path: str, t: int, msg: str) -> dict:
        repo = self.dir / f"{name}.git"
        try:
            (repo / "index.lock").unlink()            # left by a git killed mid-commit; commits are serial
        except FileNotFoundError:
            pass
        files, nbytes, large = await asyncio.to_thread(self._walk, name, path)
        if large:                                     # a tracked file that grew over the limit leaves the tree
            spec = b"".join(b":(literal)" + os.fsencode(x["path"]) + b"\0" for x in large)
            await self._git(repo, path, "rm", "--cached", "-f", "-q", "--ignore-unmatch",
                            "--pathspec-from-file=-", "--pathspec-file-nul", stdin=spec)
        spec = (b".\0" + b"".join(b":(exclude,literal)" + os.fsencode(x["path"]) + b"\0" for x in large)
                + b"".join(_magic(p, exclude=True) for p in self.skip[name]))
        rc, _, err = await self._git(repo, path, "add", "-A", "-f", "--ignore-errors",
                                     "--pathspec-from-file=-", "--pathspec-file-nul", stdin=spec, check=False)
        if rc != 0:                                   # e.g. a nested repository without a commit: skipped
            first = (err.decode(errors="replace").strip().splitlines() or [f"exit {rc}"])[0]
            self._warn(f"{name}: git add: {first}")
        rc, out, _ = await self._git(repo, path, "rev-parse", "-q", "--verify", "HEAD^{commit}", check=False)
        head = out.decode().strip() if rc == 0 else None
        changed = True
        if head is not None:
            rc, _, err = await self._git(repo, path, "diff", "--cached", "--quiet", check=False)
            if rc not in (0, 1):
                raise JournalError(f"git diff: {err.decode(errors='replace').strip()}")
            changed = rc == 1
        if changed:
            await self._git(repo, path, "commit", "-q", "--no-verify", "--allow-empty", "-m", msg, date_ns=t)
            _, out, _ = await self._git(repo, path, "rev-parse", "HEAD")
            head = out.decode().strip()
            self.heads[name] = {"commit": head, "t": t}
        elif self.heads[name]["commit"] != head:      # a repository older than its commits.jsonl
            self.heads[name] = {"commit": head, "t": None}
        return {"commit": head, "changed": changed, "files": files, "bytes": nbytes, "large": large}

    def _walk(self, name: str, root: str) -> tuple[int, int, list[dict]]:
        """(files, bytes, large) of what a commit of ``root`` holds. A ``.git`` is never
        entered; a directory holding one is a nested repository (a gitlink, git's rule).
        A large file's sha256 is recomputed only when its size or mtime changed. The root's skip
        paths are not entered."""
        if not os.path.isdir(root):
            raise JournalError(f"{root}: not a directory")
        files = nbytes = 0
        large = []
        skip = {p for p in self.skip.get(name, ()) if not _is_glob(p)}
        globs = [p for p in self.skip.get(name, ()) if _is_glob(p)]
        stack = [""]
        while stack:
            rel = stack.pop()
            try:
                with os.scandir(os.path.join(root, rel) if rel else root) as it:
                    entries = list(it)
            except OSError:
                continue
            if rel and any(e.name == ".git" for e in entries):
                continue
            for e in entries:
                if e.name == ".git":
                    continue
                p = f"{rel}/{e.name}" if rel else e.name
                if p in skip or any(_glob_match(p, g) for g in globs):     # left out whole, never walked
                    continue
                try:
                    if e.is_dir(follow_symlinks=False):
                        stack.append(p)
                        continue
                    if not (e.is_file(follow_symlinks=False) or e.is_symlink()):
                        continue
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISREG(st.st_mode) and st.st_size > self.max_file_bytes:
                    large.append({"path": p, "bytes": st.st_size, "sha256": self._large_sha(name, p, e.path, st)})
                else:
                    files += 1
                    nbytes += st.st_size
        large.sort(key=lambda x: x["path"])
        return files, nbytes, large

    def _large_sha(self, name: str, rel: str, full: str, st: os.stat_result) -> str | None:
        key = (name, rel)
        c = self._large.get(key)
        if c is not None and c[0] == st.st_size and c[1] == st.st_mtime_ns:
            return c[2]
        h = hashlib.sha256()
        try:
            with open(full, "rb") as f:
                for b in iter(lambda: f.read(_CHUNK), b""):
                    h.update(b)
        except OSError:
            return None
        self._large[key] = (st.st_size, st.st_mtime_ns, h.hexdigest())
        return h.hexdigest()

    async def _git(self, repo: Path | None, work_tree: str | None, *args: str, stdin: bytes | None = None,
                   date_ns: int | None = None, check: bool = True) -> tuple[int, bytes, bytes]:
        """One git call under ``nice`` with the journal's fixed flags and environment."""
        argv = ["nice", "-n", str(NICE), "git"]
        if repo is not None:
            argv += [f"--git-dir={repo}", f"--work-tree={work_tree}"]
        argv += [*_GIT_CONFIG, *args]
        env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "LC_ALL": "C",
               "HOME": os.environ.get("HOME", "/"), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}
        if date_ns is not None:
            env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = f"@{date_ns // NS} +0000"
        proc = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=env)
        try:
            out, err = await proc.communicate(stdin)
        except asyncio.CancelledError:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise
        if check and proc.returncode != 0:
            raise JournalError(f"git {args[0]}: exit {proc.returncode}: {err.decode(errors='replace').strip()}")
        return proc.returncode, out, err

    def _warn(self, text: str) -> None:
        if text not in self._warned:
            self._warned.add(text)
            _log(f"warning: {text}")

    # ---- the loop ----------------------------------------------------------------
    async def tick(self) -> bool:
        """Read what inotify marked, rescan when due, take the pending firing-end commit when
        due. True when it read files inotify had marked."""
        read = bool(self._dirty)
        if read:
            files, self._dirty = list(self._dirty), set()
            await self.read_now(files)
        if time.monotonic() >= self._next_rescan:
            self._next_rescan = time.monotonic() + self.rescan_s
            await self.rescan()
        due = self.due()
        if due is not None and self._now() >= due:
            await self.commit_pending()
        return read

    async def run(self) -> None:
        """``start`` (again after a failure), then ``tick`` until cancelled. Errors are logged
        and shown in ``health()``; nothing here stops the quiescence work."""
        loop = asyncio.get_running_loop()
        if self._ino is not None:
            loop.add_reader(self._ino.fileno(), self.on_events)
        next_start = 0.0
        try:
            while True:
                try:
                    if not self.started:
                        if time.monotonic() >= next_start:
                            next_start = time.monotonic() + self.rescan_s
                            await self.start()
                    elif await self.tick():
                        await asyncio.sleep(READ_GAP_S)       # events meanwhile wait in the dirty set
                except asyncio.CancelledError:
                    raise
                except JournalError as e:             # a commit's errors are in health already
                    if not self.started:
                        self._fail("start", e)
                except Exception as e:                # noqa: BLE001 — shown in /health, retried
                    self._fail("start" if not self.started else "loop", e)
                try:
                    await asyncio.wait_for(self._wake.wait(), TICK_S)
                except asyncio.TimeoutError:
                    pass
                self._wake.clear()
        finally:
            if self._ino is not None:
                loop.remove_reader(self._ino.fileno())
            if self._upkeep is not None and not self._upkeep.done():
                self._upkeep.cancel()

    def close(self) -> None:
        self.lines.close()
        self.commits.close()
        if self._ino is not None:
            self._ino.close()
