"""The viewer's HTTP API and its page.

GET only, and only for a request whose Host header names this machine itself (`LOCAL_HOSTS`, and the names a
caller adds): a page of another site whose name is pointed at 127.0.0.1 is refused, and so cannot read a run's
prompts, answers and files through the reader's browser. Every response carries `CSP` (record content is
untrusted), `nosniff` and `no-store`; errors are {"error": ...} with 400, 403, 404 or 405. One background task keeps the index: it reads the record in a worker thread
(every `poll_s` while following), merges in the event loop and sends the events to `/api/events`.
Bodies, files, diffs and process tables are read per request. Git runs only as
`git --git-dir=<repo> -c safe.directory=* ...` by commit hash.

Parts on demand: with `parts_url`, the run directory holds only a
packed record's top-level files and its hot part, and `Parts.fetch` asks that server for the part that holds a
missing path (GET <parts_url>?path=<run-relative path>, header X-RGYM-Parts-Token): once per path, one request
shared by concurrent callers, 120 s at most; 204 means the part is now unpacked and the read is retried once,
anything else gives the answer of a missing file. Bodies (raw file, then src/rgym/bodypack's packs.jsonl, then the
pack that holds the body) and the journal's repositories are read through it; the index and the first screens
read only the hot part and ask for nothing. Only a path that a cold part holds is asked for: the parts come from
the run directory's record.json, else the packed layout's (`LAYOUT_PARTS`), and `holds` matches a path against
a part's patterns. With parts on demand a cold read always waits for its request (made once), so a part that is
being unpacked is never read half-written.

Public: `make_app`, `serve`, `CSP`, `Parts`, `holds`, `record_parts`.
"""
from __future__ import annotations

import asyncio
import bisect
import errno
import fnmatch
import json
import logging
import os
import re
import stat
import sys
import tempfile
import time
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

import aiohttp
from aiohttp import web

from rgym import bodypack
from rgym.manifest import JOURNAL_ROOTS
from rgym.viewer.index import (NS, Index, Record, iso, is_failed, jsonl, load, next_firing, ns_of_iso)
from rgym.viewer.source import PathRefused, clean_rel, open_under, read_json, read_under, walk_under

__all__ = ["make_app", "serve", "CSP", "LOCAL_HOSTS", "Parts", "holds", "record_parts"]

log = logging.getLogger("rgym.viewer")

STATIC = Path(__file__).resolve().parent / "static"
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
       "base-uri 'none'; frame-ancestors 'none'")
LOCAL_HOSTS = ("127.0.0.1", "localhost", "[::1]")      # the names of a Host header the viewer answers for
FILL_S = 0.5                # a read's time for filling session summaries before it merges
PING_S = 15.0
LIST_MAX = 20_000           # directory listings stop at this many entries
TEXT_MAX = 1 << 20          # /api/file
BODY_MAX, BODY_FULL = 2 << 20, 8 << 20
DIFF_MAX = 8 << 20
GIT_TIMEOUT_S = 30.0
VIEW_OK = ".view-ok"        # src/rgym/runarchive.py's VIEW_OK: this run directory is a view of an archived run
QUEUE_MAX = 10_000          # events waiting for one /api/events client; a slower client is dropped
PARTS_TIMEOUT_S = 120.0     # one parts request, answer included
PARTS_HEADER = "X-RGYM-Parts-Token"
# The packed record layout's parts (version 1) in resolution order, as (name, holds), for a run directory without
# record.json. "hot" is on disk from the start; the others are asked for.
LAYOUT_PARTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("bodies", ("artifacts/ledger/bodies/**",)), ("journal", ("artifacts/detector/journal/*.git/**",)),
    ("workspace", ("artifacts/workspace/**",)), ("logs", ("artifacts/compose.log",)),
    ("hot", ("exec/**", "artifacts/**")))
HOT = "hot"
_SHA256 = re.compile(r"[0-9a-f]{64}")
_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_STATIC_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_TYPES = {".html": "text/html", ".js": "text/javascript", ".css": "text/css", ".svg": "image/svg+xml",
          ".png": "image/png", ".ico": "image/x-icon", ".json": "application/json"}


class ApiError(Exception):
    def __init__(self, status: int, text: str):
        super().__init__(text)
        self.status, self.text = status, text


def _bad(text: str) -> ApiError:
    return ApiError(400, text)


def _missing(text: str) -> ApiError:
    return ApiError(404, text)


def _error(status: int, text: str) -> web.Response:
    return web.json_response({"error": text}, status=status)


def _host_name(host: str) -> str:
    """The name in a Host header's value, in lower case and without the port: `[::1]` of `[::1]:7070`."""
    host = host.strip().lower()
    if host.startswith("["):
        return host[:host.find("]") + 1]
    return host.rsplit(":", 1)[0]


@web.middleware
async def _guard(request: web.Request, handler):
    name = _host_name(request.headers.get("Host", ""))
    if name not in request.app[VIEWER].hosts:
        return _error(403, f"the viewer answers requests for this machine's own address only, not for {name!r}")
    if request.method != "GET":
        r = _error(405, f"{request.method} is not allowed; the viewer only reads")
        r.headers["Allow"] = "GET"
        return r
    if request.path.startswith("/api/"):
        await request.app[VIEWER].started.wait()       # the session list, read first
    try:
        return await handler(request)
    except ApiError as e:
        return _error(e.status, e.text)
    except PathRefused as e:
        return _error(403, str(e))
    except web.HTTPException as e:
        return _error(e.status, e.reason)


async def _on_prepare(request: web.Request, response: web.StreamResponse) -> None:
    response.headers["Content-Security-Policy"] = CSP
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "no-store"


# ------------------------------------------------------------------ parameters

def _int(request: web.Request, name: str, *, live: int | None = None, lo: int | None = None) -> int | None:
    """An integer parameter; `live` (when following) stands for the container's now."""
    v = request.query.get(name)
    if v is None or v == "":
        return None
    if v == "live":
        if live is None:
            raise _bad(f"{name}=live needs a live episode")
        return live
    if not re.fullmatch(r"-?\d{1,20}", v):
        raise _bad(f"{name} is not an integer or live")
    n = int(v)
    if lo is not None and n < lo:
        raise _bad(f"{name} is below {lo}")
    return n


def _root(request: web.Request) -> str:
    root = request.query.get("root")
    if root not in JOURNAL_ROOTS:
        raise _bad(f"root is one of {', '.join(JOURNAL_ROOTS)}")
    return root


def _commit(v: str | None, name: str) -> str:
    if v is None or not _COMMIT.fullmatch(v):
        raise _bad(f"{name} is not a commit id")
    return v


def _path(request: web.Request, required: bool = True) -> PurePosixPath | None:
    v = request.query.get("path")
    if v is None:
        if required:
            raise _bad("path is missing")
        return None
    return clean_rel(v)


def _json(obj: Any) -> web.Response:
    return web.json_response(obj, dumps=lambda o: json.dumps(o, default=str))


# ------------------------------------------------------------------ git

_git_home: tempfile.TemporaryDirectory | None = None


def _git_env() -> dict[str, str]:
    global _git_home
    if _git_home is None:
        _git_home = tempfile.TemporaryDirectory(prefix="rgym-viewer-git-")
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": _git_home.name,
            "XDG_CONFIG_HOME": _git_home.name, "GIT_OPTIONAL_LOCKS": "0", "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_LITERAL_PATHSPECS": "1", "LC_ALL": "C"}


async def _git(repo: Path, *args: str, limit: int, stdin: bytes | None = None) -> tuple[bytes, bool]:
    """(stdout, truncated) of one git command on `repo`; ApiError 404 when git fails."""
    proc = await asyncio.create_subprocess_exec(
        "git", f"--git-dir={repo}", "-c", "safe.directory=*", *args,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, env=_git_env())

    async def out() -> bytes:
        if stdin is not None:
            proc.stdin.write(stdin)
            await proc.stdin.drain()
            proc.stdin.close()
        buf = bytearray()
        while len(buf) <= limit:
            chunk = await proc.stdout.read(min(1 << 16, limit + 1 - len(buf)))
            if not chunk:
                break
            buf += chunk
        return bytes(buf)

    try:
        data, err = await asyncio.wait_for(asyncio.gather(out(), proc.stderr.read(4096)), GIT_TIMEOUT_S)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise ApiError(404, "git timed out") from None
    truncated = len(data) > limit
    if truncated:
        proc.kill()
    rc = await proc.wait()
    if rc != 0 and not truncated:
        raise _missing("git: " + (err.decode("utf-8", "replace").strip().splitlines() or ["failed"])[-1][:300])
    return data[:limit], truncated


def _tree(data: bytes) -> list[dict]:
    """`git ls-tree -r -l -z` entries."""
    out = []
    for rec in data.split(b"\0"):
        if not rec:
            continue
        head, _, path = rec.partition(b"\t")
        mode, typ, sha, size = head.decode().split()
        out.append({"path": path.decode("utf-8", "replace"), "type": typ, "mode": mode, "sha": sha,
                    "size": int(size) if size.isdigit() else None})
    return out


def _text(data: bytes, size: int, limit: int) -> dict:
    binary = b"\0" in data[:8192]
    return {"size": size, "text": None if binary else data[:limit].decode("utf-8", "replace"),
            "truncated": size > limit, "binary": binary, "symlink": None}


# ------------------------------------------------------------------ live files

def _live_list(base: Path, rel: PurePosixPath) -> tuple[list[dict], bool]:
    """The live tree under base/rel: no symlink followed, `.git` skipped (as the journal does)."""
    parent, name = walk_under(base, rel)
    try:
        top = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    finally:
        os.close(parent)
    out: list[dict] = []
    stack = [(top, "")]
    try:
        while stack:
            fd, prefix = stack.pop()
            try:
                with os.scandir(fd) as it:
                    entries = sorted(it, key=lambda e: e.name)
                for e in entries:
                    if len(out) >= LIST_MAX:
                        return out, True
                    p = prefix + e.name
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        if e.name != ".git":
                            try:
                                stack.append((os.open(e.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                                                      dir_fd=fd), p + "/"))
                            except OSError:
                                pass
                        continue
                    link = os.readlink(e.name, dir_fd=fd) if stat.S_ISLNK(st.st_mode) else None
                    if link is None and not stat.S_ISREG(st.st_mode):
                        continue
                    out.append({"path": p, "size": st.st_size, "mode": f"{st.st_mode:o}", "sha": None,
                                "large": False, "symlink": link})
            finally:
                os.close(fd)
        return out, False
    finally:
        for fd, _ in stack:
            os.close(fd)


def _live_file(base: Path, rel: PurePosixPath) -> dict:
    parent, name = walk_under(base, rel)
    try:
        st = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if stat.S_ISLNK(st.st_mode):
            return {"size": st.st_size, "text": None, "truncated": False, "binary": False,
                    "symlink": os.readlink(name, dir_fd=parent)}
        if not stat.S_ISREG(st.st_mode):
            raise _bad("not a regular file")
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    finally:
        os.close(parent)
    try:
        size = os.fstat(fd).st_size
        data = os.pread(fd, TEXT_MAX + 1, 0)
    finally:
        os.close(fd)
    return _text(data, size, TEXT_MAX)


def _os_error(e: OSError) -> ApiError:
    if e.errno == errno.ELOOP:
        return ApiError(403, "a symlink on the path is not followed")
    return _missing("no such file")


# ------------------------------------------------------------------ processes

_PROC_FIELDS = ("pid", "ppid", "uid", "comm", "cmdline", "starttime")


def procs_at(proc_dir: Path, t: int) -> list[dict]:
    """The last `snap` at or before t, then the start, exec and exit rows after it, up to t."""
    try:
        names = sorted(n for n in os.listdir(proc_dir) if re.fullmatch(r"procs-\d{10}\.jsonl", n))
    except OSError:
        return []
    key = time.strftime("%Y%m%d%H", time.gmtime(t // NS))
    later: list[list[dict]] = []
    table: dict[int, dict] = {}
    for n in reversed([n for n in names if n[6:16] <= key]):
        rows = [r for r in jsonl(proc_dir / n) if isinstance(r.get("t"), int) and r["t"] <= t]
        snap = max((i for i, r in enumerate(rows) if r.get("ev") == "snap"), default=None)
        if snap is not None:
            table = {p["pid"]: dict(p) for p in rows[snap].get("procs") or [] if "pid" in p}
            later.insert(0, rows[snap + 1:])
            break
        later.insert(0, rows)
    for rows in later:
        for r in rows:
            ev, pid = r.get("ev"), r.get("pid")
            if ev == "start":
                table[pid] = dict(r)
            elif ev == "exec" and pid in table:
                table[pid].update({k: r[k] for k in ("comm", "cmdline") if k in r})
            elif ev == "exit" and pid in table and r.get("starttime") in (None, table[pid].get("starttime")):
                del table[pid]
    return [{k: p.get(k) for k in _PROC_FIELDS} for _, p in sorted(table.items())]


# ------------------------------------------------------------------ parts on demand

def holds(pattern: str, rel: str) -> bool:
    """`rel` (a run-relative POSIX path) matches a part's `pattern`: "**" is any number of segments (none too),
    "*" matches inside one segment."""
    def match(p: list[str], r: list[str]) -> bool:
        if not p:
            return not r
        if p[0] == "**":
            return any(match(p[1:], r[i:]) for i in range(len(r) + 1))
        return bool(r) and fnmatch.fnmatchcase(r[0], p[0]) and match(p[1:], r[1:])
    return match(pattern.split("/"), rel.split("/"))


def record_parts(run: Path) -> tuple[list[tuple[str, list[str]]], set[str] | None]:
    """(the parts as (name, holds) in resolution order, the paths that its kind "files" parts list) from
    `<run>/record.json`; without a readable one, the layout's parts and None (the files are not known)."""
    rec = read_json(Path(run) / "record.json")
    if not isinstance(rec, dict) or not isinstance(rec.get("parts"), list):
        return [(name, list(h)) for name, h in LAYOUT_PARTS], None
    parts: list[tuple[str, list[str]]] = []
    files: set[str] = set()
    for p in rec["parts"]:
        if not (isinstance(p, dict) and isinstance(p.get("name"), str) and isinstance(p.get("holds"), list)):
            continue
        parts.append((p["name"], [h for h in p["holds"] if isinstance(h, str)]))
        if p.get("kind") == "files" and isinstance(p.get("files_list"), list):
            files.update(f["path"] for f in p["files_list"] if isinstance(f, dict) and isinstance(f.get("path"), str))
    return parts, files


class Parts:
    """The parts protocol's client: asks `url` for the part that holds a run-relative path."""

    def __init__(self, url: str, token: str):
        self.url, self.token = url, token
        self.asked: dict[str, asyncio.Task] = {}     # path -> its one request (True: answered 204)
        self.session: aiohttp.ClientSession | None = None

    def fetchable(self, rel: str) -> bool:
        """True while a parts request for `rel` has not been answered (not asked yet, or in flight)."""
        t = self.asked.get(rel)
        return t is None or not t.done()

    async def fetch(self, rel: str) -> bool:
        """Ask once for the part that holds `rel`; True when the server answered 204 (read again once)."""
        try:
            rel = clean_rel(rel).as_posix()
        except PathRefused:
            return False
        t = self.asked.get(rel)
        if t is None:
            t = self.asked[rel] = asyncio.get_running_loop().create_task(self._ask(rel))
        return await asyncio.shield(t)              # a caller that goes away leaves the request to the others

    async def _ask(self, rel: str) -> bool:
        try:
            if self.session is None:
                self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=PARTS_TIMEOUT_S))
            async with self.session.get(self.url, params={"path": rel}, headers={PARTS_HEADER: self.token},
                                        allow_redirects=False) as r:
                if r.status in (204, 404):
                    return r.status == 204
                problem = f"answered {r.status}"
        except Exception as e:      # noqa: BLE001 -- no answer, a refused connection, a bad URL: all read as missing
            problem = f"failed ({type(e).__name__}: {e})"
        log.warning("viewer: the parts request for %s %s; it reads as missing", rel, problem)
        return False

    async def close(self) -> None:
        for t in self.asked.values():
            t.cancel()
        await asyncio.gather(*self.asked.values(), return_exceptions=True)
        if self.session is not None:
            await self.session.close()


# ------------------------------------------------------------------ the viewer

class Viewer:
    def __init__(self, run: Path, volumes: Path | None, follow: bool | None, poll_s: float,
                 parts: Parts | None = None, hosts: Iterable[str] = LOCAL_HOSTS):
        self.hosts = frozenset(h.lower() for h in hosts)    # the Host names a request may carry (_guard)
        self.parts = parts
        self.part_map, self.part_files = record_parts(run) if parts is not None else ([], None)
        self._packs: dict[str, dict] | None = None      # packs.jsonl, read once after its part came (finished)
        self.record = Record(run, volumes, follow, fetchable=self.fetchable if parts is not None else None)
        self.poll_s = poll_s
        self.clients: set[asyncio.Queue] = set()
        self.task: asyncio.Task | None = None
        self.started = asyncio.Event()

    @property
    def index(self) -> Index:
        return self.record.index

    @property
    def run(self) -> Path:
        return self.record.run

    # ---------------------------------------------------------------- the background task
    async def keep(self) -> None:
        rec = self.record
        try:
            self.publish(rec.index.merge(await asyncio.to_thread(rec.index.read, 0.0, False)))
        except Exception:           # noqa: BLE001
            log.exception("viewer: the session list")
        finally:
            self.started.set()
        while True:
            try:
                if rec.switch_due():
                    new = rec.artifacts_index()
                    await asyncio.to_thread(load, new, FILL_S)
                    self.publish(rec.switch(new))
                    return
                idx = rec.index
                b = await asyncio.to_thread(idx.read, FILL_S)
                self.publish(idx.merge(b) + (rec.status_event() if rec.follow else []))
                if idx.loaded:                  # every session's summary is filled
                    if not rec.follow:
                        return
                    await asyncio.sleep(self.poll_s)
            except asyncio.CancelledError:
                raise
            except Exception:       # noqa: BLE001 -- keep following; the next poll retries
                log.exception("viewer poll")
                await asyncio.sleep(self.poll_s)

    def publish(self, events: list[tuple[str, Any]]) -> None:
        if not self.clients or not events:
            return
        out = [(typ, self.event_data(typ, key)) for typ, key in events]
        for q in list(self.clients):
            for item in out:
                try:
                    q.put_nowait(item)
                except asyncio.QueueFull:
                    self.clients.discard(q)
                    break

    def event_data(self, typ: str, key: Any) -> Any:
        idx = self.index
        if typ == "request":
            return idx.public(key)
        if typ == "session":
            return idx.session_row(key, self.record.agent)
        if typ == "running":
            return {"id": key, "items": idx.running.get(key, [])}
        if typ == "firing":
            return self._firing(idx.firings[key])
        if typ == "snapshot":
            return self._snapshot(idx.snapshots[key])
        if typ == "status":
            return {"status_age_s": self._status_age(read_json(self.run / "status.json"))}
        return key                      # items, checkpoint, ended

    # ---------------------------------------------------------------- small builders
    def now(self) -> dict | None:
        if not self.record.follow:
            return None
        w = time.time_ns()
        c = self.index.clock.at(w)
        return {"container_ns": c, "container_iso": iso(c), "wall_ns": w,
                "drift_ms": round((c - w) / 1e6, 3) if c is not None else None}

    def now_ns(self) -> int | None:
        n = self.now()
        return n["container_ns"] if n else None

    def _status_age(self, status: Any) -> float | None:
        if not isinstance(status, dict):
            return None
        t = ns_of_iso(status.get("updated_wall_iso"))
        if t is None:
            try:
                t = os.stat(self.run / "status.json").st_mtime_ns
            except OSError:
                return None
        return round((time.time_ns() - t) / NS, 1)

    def _firing(self, f: dict) -> dict:
        j = self.index.joins()
        return {"id": f["id"], "start_ns": f["start_ns"], "start_iso": iso(f["start_ns"]), "end_ns": f["end_ns"],
                "end_iso": iso(f["end_ns"]), "trigger": f["trigger"], "wake": f["wake"],
                "session": j.firing_session.get(f["id"])}

    def _snapshot(self, r: dict) -> dict:
        idx = self.index
        roots = {}
        for name, v in (r.get("roots") or {}).items():
            roots[name] = {"commit": v.get("commit"), "changed": v.get("changed"), "large": v.get("large") or [],
                           "present": idx.repo_present(name)}
        return {"t": r.get("t"), "t_iso": iso(r.get("t")), "reason": r.get("reason"), "id": r.get("id"),
                "roots": roots}

    def streams(self) -> dict:
        L = self.index.layout
        out = {name: L.present(name) or self._cold(L.path(name)) for name in L.streams}
        for root in JOURNAL_ROOTS:
            out[f"journal:{root}"] = self.index.repo_present(root)
        return out

    def spend(self, status: Any) -> dict:
        idx, gate = self.index, self.record.gate
        routes = {}
        for r in gate.get("routes") or []:
            if isinstance(r, dict) and r.get("kind") == "llm":
                routes[r.get("id")] = {"usd": idx.route_usd.get(r.get("id"), (0, 0.0))[1],
                                       "budget_usd": r.get("budget_usd"),
                                       "budget_usd_per_day": r.get("budget_usd_per_day")}
        envs = {}
        for e in gate.get("environments") or []:
            if isinstance(e, dict) and (e.get("budget_usd") is not None or e.get("name") in idx.env_spend):
                usd, n = idx.env_spend.get(e.get("name"), (0.0, 0))
                envs[e.get("name")] = {"usd": round(usd, 6), "requests": n, "budget_usd": e.get("budget_usd")}
        return {"routes": routes, "envs": envs,
                "status_spend": status.get("spend") if isinstance(status, dict) else None}

    def _session_of(self, request: web.Request) -> str:
        sid = request.match_info["id"]
        if not self.index.has_session(sid):
            raise _missing(f"no session {sid!r:.100}")
        return sid

    def in_cold_part(self, rel: str) -> bool:
        """Parts on demand: the first part whose holds match the run-relative `rel` is one that is asked for."""
        name = next((n for n, hs in self.part_map if any(holds(h, rel) for h in hs)), None)
        return name is not None and name != HOT

    def fetchable(self, rel: str) -> bool:
        """Parts on demand: a cold part holds `rel` and its request has not been answered (no request made)."""
        return self.parts is not None and self.in_cold_part(rel) and self.parts.fetchable(rel)

    def _cold(self, path: Path) -> bool:
        return self.fetchable(self.index.layout.run_rel(path))

    async def _fetch(self, path: Path) -> bool:
        """Parts on demand: ask (once) for the cold part that holds `path`; True when the read is worth one more
        try. False at once without parts on demand or for a path that no cold part holds."""
        if self.parts is None:
            return False
        rel = self.index.layout.run_rel(path)
        return self.in_cold_part(rel) and await self.parts.fetch(rel)

    async def _repo(self, root: str) -> Path:
        idx = self.index
        await self._fetch(idx.repo(root) / "HEAD")      # awaited even when HEAD is on disk: it may be mid-unpack
        if not idx.repo_present(root):
            raise _missing(f"the {root} journal is not recorded in this episode")
        return idx.repo(root)

    async def _body(self, sha: str, limit: int) -> tuple[bytes, int]:
        """(at most `limit` bytes, size) of a stored body: its raw file, else its pack (src/rgym/bodypack.py); with
        parts on demand, packs.jsonl is asked for first, then the pack it names. When packs.jsonl does not name
        the body, its raw file is asked for only when the record could hold it: record.json's bodies part lists
        it, or (no record.json) a ledger row names it. OSError (FileNotFoundError when it is not in the record)."""
        L = self.index.layout
        bodies = L.path("ledger") / "bodies"

        def raw() -> tuple[bytes, int]:
            return read_under(L.base("ledger"), L.rel("ledger", "bodies", sha), limit)

        def packed() -> tuple[bytes, int]:
            return bodypack.read_packed(bodies, sha, limit)

        try:
            return await asyncio.to_thread(raw)
        except FileNotFoundError:     # an ended run's bodies are packed at collect (src/rgym/bodypack.py)
            if self.parts is None:
                return await asyncio.to_thread(packed)
        # awaited even when packs.jsonl is on disk (it may be mid-unpack); asked once, so cheap after the first
        if not await self._fetch(bodies / bodypack.INDEX):
            return await asyncio.to_thread(packed)      # no bodies part, or no answer: the disk is all there is
        if self._packs is None:
            self._packs = await asyncio.to_thread(bodypack.load_index, bodies)
        row = self._packs.get(sha)
        if row is not None:
            pack = row.get("pack")
            if isinstance(pack, str) and pack.startswith("pack-") and "/" not in pack:
                await self._fetch(bodies / pack)
            return await asyncio.to_thread(packed)
        rel = L.run_rel(bodies / sha)
        named = (rel in self.part_files if self.part_files is not None
                 else any(sha in (c.get("req_sha256"), c.get("resp_sha256")) for c in self.index.by_seq.values()))
        if named and await self._fetch(bodies / sha):
            return await asyncio.to_thread(raw)
        raise FileNotFoundError(f"body {sha} is not in the record")

    # ---------------------------------------------------------------- handlers
    async def h_index(self, request: web.Request) -> web.StreamResponse:
        page = STATIC / "index.html"
        if not page.is_file():
            return web.Response(text="The viewer's page (src/rgym/viewer/static/index.html) is not built; the API is "
                                     "under /api/.\n", content_type="text/plain")
        return web.Response(body=page.read_bytes(), content_type="text/html", charset="utf-8")

    async def h_static(self, request: web.Request) -> web.StreamResponse:
        name = request.match_info["name"]
        p = STATIC / name
        if not _STATIC_NAME.fullmatch(name) or ".." in name or p.is_symlink() or not p.is_file():
            raise _missing("no such file")
        ctype = _TYPES.get(p.suffix, "application/octet-stream")
        return web.Response(body=p.read_bytes(), content_type=ctype,
                            charset="utf-8" if ctype.startswith("text/") else None)

    async def h_episode(self, request: web.Request) -> web.Response:
        rec, idx = self.record, self.index
        ep = read_json(self.run / "episode.json") or {}
        status, end = read_json(self.run / "status.json"), read_json(self.run / "end.json")
        host = read_json(self.run / "host.json")
        view = read_json(self.run / VIEW_OK)
        archived = {k: view.get(k) for k in ("run", "archive_made")} if isinstance(view, dict) else None
        host = host[-1] if isinstance(host, list) and host else host if isinstance(host, dict) else None
        now = self.now()
        last = idx.last_t
        said = rec.declared
        clock_end = ((status or {}).get("clock_end_iso") if isinstance(status, dict) else None) \
            or (ep.get("overrides") or {}).get("clock_end") or iso(idx.clock.end_ns)
        parent, pause = ep.get("parent"), read_json(self.run / "pause.json")
        return _json({
            # pause, continue, fork: a fork's parent, the pause in force, the count of pauses over
            "fork": {k: parent.get(k) for k in ("episode", "checkpoint", "t_iso")} if isinstance(parent, dict) else None,
            "pause": {"t_iso": pause.get("t_iso"), "at_end": pause.get("at_end") is True}
            if isinstance(pause, dict) else None,
            "pauses": len(jsonl(self.run / "pauses.jsonl")),
            "episode": ep.get("episode") or self.run.name, "project": ep.get("project"),
            "agent": rec.agent, "mode": ep.get("mode") or said.mode, "profile": rec.profile,
            "model": idx.model[1] or said.model, "effort": idx.model[2] or said.effort,
            "host": {k: host.get(k) for k in ("label", "hostname", "os")} if host else None,
            "created_wall_iso": ep.get("created_wall_iso"), "clock_end_iso": clock_end,
            "layout": idx.layout.kind, "archived": archived, "follow": rec.follow, "ended": isinstance(end, dict),
            "status": status, "status_age_s": self._status_age(status), "end": end,
            "streams": self.streams(), "now": now,
            "spend": self.spend(status), "spend_by_wake": idx.spend_by_wake(),
            "next_firing": await asyncio.to_thread(next_firing, idx.layout, now["container_ns"] if now else last),
            "last_record_ns": last, "last_record_iso": iso(last),
            "last_record_age_s": round((time.time_ns() - idx.last_wall) / NS, 1) if idx.last_wall else None})

    async def h_sessions(self, request: web.Request) -> web.Response:
        idx = self.index
        return _json({"sessions": [idx.session_row(sid, self.record.agent) for sid in idx.session_ids()]})

    async def h_items(self, request: web.Request) -> web.Response:
        sid = self._session_of(request)
        after = _int(request, "after")
        idx = self.index
        if sid in idx.sessions:
            items, nxt = await asyncio.to_thread(idx.items, sid, after)
        else:
            items, nxt = idx.items(sid, after)
        running = idx.running.get(sid, []) if self.record.follow else []
        return _json({"items": items, "next": nxt, "running": running})

    async def h_raw(self, request: web.Request) -> web.Response:
        sid = self._session_of(request)
        start = _int(request, "from", lo=0) or 0
        limit = _int(request, "limit", lo=1) or 500
        if limit > 500:
            raise _bad("limit is at most 500")
        idx = self.index
        if sid in idx.sessions:
            records = await asyncio.to_thread(idx.reader.raw, idx.sessions[sid].ref, start, limit)
        else:
            seqs = (idx.joins().stats.get(sid) or {}).get("llm", [])[start:start + limit]
            records = [json.dumps(r) for r in await asyncio.to_thread(lambda: [self._row(s) for s in seqs])]
        return _json({"records": records, "next": start + len(records) if len(records) == limit else None})

    async def h_timeline(self, request: web.Request) -> web.Response:
        idx = self.index
        live = self.now_ns()
        frm, to = _int(request, "from", live=live), _int(request, "to", live=live)

        def inside(a: int | None, b: int | None = None) -> bool:
            b = a if b is None else b
            return (frm is None or b is None or b >= frm) and (to is None or a is None or a <= to)

        j = idx.joins()
        firings = [self._firing(idx.firings[fid]) for _, fid in idx.firing_starts
                   if inside(idx.firings[fid]["start_ns"], idx.firings[fid]["end_ns"] or live)]
        sessions = []
        for sid in reversed(idx.session_ids()):
            row = idx.session_row(sid, self.record.agent)
            if inside(row["start_ns"], row["end_ns"] or live):
                sessions.append({k: row[k] for k in ("id", "start_ns", "start_iso", "end_ns", "end_iso")})
        calls, problems = [], []
        for c in idx.requests:
            if not inside(c["t"]):
                continue
            f, sid = j.req.get(c["seq"], (None, None))
            if c["kind"] == "llm":
                calls.append({"t": c["t"], "t_iso": iso(c["t"]), "session": sid,
                              "usd": (c["llm"] or {}).get("usd"), "status": c["status"]})
            outcome = "" if c.get("outcome") in (None, "ok") else f" {c['outcome']}"
            detail = f"{c['status']}{outcome} {c['host']} {c['method']} {c['path']}"
            if c["decision"] == "refuse":
                problems.append({"t": c["t"], "kind": "refused", "seq": c["seq"], "detail": detail})
            elif is_failed(c):
                problems.append({"t": c["t"], "kind": "failed", "seq": c["seq"], "detail": detail})
            if c["leg"] == "agent" and f is None:
                problems.append({"t": c["t"], "kind": "unjoined", "seq": c["seq"], "detail": detail})
        if idx.reader is not None:
            for fid in j.pseudo:
                t = idx.firings[fid]["start_ns"]
                if inside(t):
                    problems.append({"t": t, "kind": "no_session_log", "seq": None, "detail": fid})
        for p in problems:
            p["t_iso"] = iso(p["t"])
        problems.sort(key=lambda p: (p["t"] or 0, p["seq"] or 0))
        checkpoints = []
        for r in jsonl(self.run / "checkpoints.jsonl"):
            t = ns_of_iso(r.get("t_iso"))
            if inside(t):
                checkpoints.append({"id": r.get("id"), "t_ns": t, "t_iso": iso(t), "kind": r.get("kind"),
                                    "ok": r.get("ok")})
        infra = [{"wall_iso": r.get("wall_iso"), "t": r.get("t"), "t_iso": iso(r.get("t")), "ev": r.get("ev")}
                 for r in jsonl(self.run / "infra.jsonl") if r.get("t") is None or inside(r.get("t"))]
        start = idx.clock.start_ns if idx.clock.start_ns is not None else \
            min((f["start_ns"] for f in idx.firings.values() if f["start_ns"] is not None), default=None)
        end = idx.clock.end_ns if idx.clock.end_ns is not None else idx.last_t
        return _json({"start_ns": start, "start_iso": iso(start), "end_ns": end, "end_iso": iso(end),
                      "firings": firings, "sessions": sessions, "model_calls": calls, "problems": problems,
                      "checkpoints": checkpoints, "infra": infra})

    async def h_requests(self, request: web.Request) -> web.Response:
        idx = self.index
        q = request.query
        live = self.now_ns()
        frm, to = _int(request, "from", live=live), _int(request, "to", live=live)
        before = _int(request, "before")
        limit = _int(request, "limit", lo=1) or 200
        if limit > 1000:
            raise _bad("limit is at most 1000")
        leg = q.get("leg")
        if leg not in (None, "agent", "world"):
            raise _bad("leg is agent or world")
        want = {k: q[k] for k in ("kind", "env", "decision") if k in q}
        session, firing = q.get("session"), q.get("firing")
        rows = idx.requests
        end = len(rows) if before is None else bisect.bisect_left(idx.seqs, before)
        inflight = sorted((c for c in idx.inflight.values() if before is None or c["seq"] < before),
                          key=lambda c: c["seq"], reverse=True)
        out: list[dict] = []
        i, k = end - 1, 0
        while len(out) <= limit and (i >= 0 or k < len(inflight)):
            if k < len(inflight) and (i < 0 or inflight[k]["seq"] > rows[i]["seq"]):
                c, k = inflight[k], k + 1
            else:
                c, i = rows[i], i - 1
            if (leg and c["leg"] != leg) or any(c.get(f) != v for f, v in want.items()):
                continue
            if (frm is not None and (c["t"] or 0) < frm) or (to is not None and (c["t"] or 0) > to):
                continue
            if session or firing:
                f, sid = idx.assign(c)
                if (session and sid != session) or (firing and f != firing):
                    continue
            out.append(c)
        more = len(out) > limit
        out = out[:limit]
        return _json({"rows": [idx.public(c) for c in out], "next_before": out[-1]["seq"] if more else None})

    def _row(self, seq: int) -> dict | None:
        """One ledger row as written, by seq (a worker thread)."""
        idx = self.index
        c = idx.by_seq.get(seq) or next((x for x in list(idx.inflight.values()) if x["seq"] == seq), None)
        base, rel = idx.layout.base("ledger"), idx.layout.rel("ledger")
        tail = idx.ledger_files
        if c is not None:
            name = tail.file_of(seq, c["_file"])
            for n in dict.fromkeys((name, c["_file"])):
                row = _line_at(base, rel / n, c["_off"])
                if row is not None and row.get("seq") == seq:
                    return row
        names = [e["file"] for e in tail.entries if isinstance(e.get("first_seq"), int)
                 and e["first_seq"] <= seq <= (e.get("last_seq") or -1)] + ["ledger.jsonl"]
        prefix = f'{{"seq":{seq},'.encode()
        for n in names:
            try:
                with os.fdopen(open_under(base, rel / n), "rb") as f:
                    for line in f:
                        if line.startswith(prefix):
                            return json.loads(line)
            except (OSError, ValueError):
                continue
        return None

    async def h_request(self, request: web.Request) -> web.Response:
        v = request.match_info["seq"]
        if not re.fullmatch(r"\d{1,20}", v):
            raise _bad("seq is not an integer")
        row = await asyncio.to_thread(self._row, int(v))
        if row is None:
            raise _missing(f"no ledger row {v}")
        return _json({"row": row})

    async def h_body(self, request: web.Request) -> web.Response:
        sha = request.match_info["sha"]
        if not _SHA256.fullmatch(sha):
            raise _bad("not a sha256")
        limit = BODY_FULL if request.query.get("full") == "1" else BODY_MAX
        try:
            data, size = await self._body(sha, limit)
        except OSError:
            raise _missing("no such body (not stored, or not in the record)") from None
        r = web.Response(body=data, content_type="text/plain", charset="utf-8")
        if size > limit:
            r.headers["X-RGYM-Truncated"] = "1"
        return r

    async def h_snapshots(self, request: web.Request) -> web.Response:
        return _json({"snapshots": [self._snapshot(r) for r in self.index.snapshots]})

    def _large(self, root: str, commit: str) -> list[dict]:
        for r in reversed(self.index.snapshots):
            v = (r.get("roots") or {}).get(root) or {}
            if v.get("commit") == commit:
                return v.get("large") or []
        return []

    def _at(self, request: web.Request, root: str) -> str:
        at = request.query.get("at")
        if at == "live":
            if not self.record.follow:
                raise _bad("at=live needs a live episode")
            return at
        if at is None:
            for r in reversed(self.index.snapshots):
                c = ((r.get("roots") or {}).get(root) or {}).get("commit")
                if c:
                    return c
            raise _missing(f"no snapshot of {root}")
        return _commit(at, "at")

    async def h_files(self, request: web.Request) -> web.Response:
        root = _root(request)
        at = self._at(request, root)
        if at == "live":
            where = self.index.layout.live_root(root)
            if where is None:
                raise _missing(f"{root} is not live")
            try:
                entries, truncated = await asyncio.to_thread(_live_list, *where)
            except OSError as e:
                raise _os_error(e) from None
            return _json({"root": root, "at": at, "entries": entries, "truncated": truncated})
        repo = await self._repo(root)
        data, cut = await _git(repo, "ls-tree", "-r", "-l", "-z", at, limit=64 << 20)
        tree = _tree(data[:data.rfind(b"\0") + 1] if cut else data)
        truncated = cut or len(tree) > LIST_MAX
        tree = tree[:LIST_MAX]
        links = [e for e in tree if e["mode"] == "120000"]
        targets: dict[str, str] = {}
        if links:
            out, _ = await _git(repo, "cat-file", "--batch", limit=64 << 20,
                                stdin="".join(e["sha"] + "\n" for e in links).encode())
            pos = 0
            for e in links:
                nl = out.index(b"\n", pos)
                head = out[pos:nl].split()
                n = int(head[2]) if len(head) == 3 and head[2].isdigit() else 0
                targets[e["sha"]] = out[nl + 1:nl + 1 + n].decode("utf-8", "replace")
                pos = nl + 1 + n + 1
        entries = [{"path": e["path"], "size": e["size"], "mode": e["mode"], "sha": e["sha"], "large": False,
                    "symlink": targets.get(e["sha"]) if e["mode"] == "120000" else None}
                   for e in tree if e["type"] == "blob"]
        for lg in self._large(root, at):
            entries.append({"path": lg.get("path"), "size": lg.get("bytes"), "mode": None, "sha": None,
                            "large": True, "symlink": None})
        return _json({"root": root, "at": at, "entries": entries, "truncated": truncated})

    async def h_file(self, request: web.Request) -> web.Response:
        root = _root(request)
        path = _path(request)
        at = self._at(request, root)
        if at == "live":
            where = self.index.layout.live_root(root)
            if where is None:
                raise _missing(f"{root} is not live")
            try:
                out = await asyncio.to_thread(_live_file, where[0], where[1] / path)
            except OSError as e:
                raise _os_error(e) from None
            return _json({"path": str(path), **out})
        repo = await self._repo(root)
        data, _ = await _git(repo, "ls-tree", "-l", "-z", at, "--", str(path), limit=1 << 16)
        tree = _tree(data)
        if not tree:
            if any(lg.get("path") == str(path) for lg in self._large(root, at)):
                raise _missing("a large file is listed with its sha256 only; its content is not in the journal")
            raise _missing("no such file at that snapshot")
        e = tree[0]
        if e["type"] != "blob":
            raise _bad("not a file")
        if e["mode"] == "120000":
            target, _ = await _git(repo, "cat-file", "blob", e["sha"], limit=1 << 16)
            return _json({"path": str(path), "size": e["size"], "text": None, "truncated": False, "binary": False,
                          "symlink": target.decode("utf-8", "replace")})
        blob, _ = await _git(repo, "cat-file", "blob", e["sha"], limit=TEXT_MAX + 1)
        return _json({"path": str(path), **_text(blob, e["size"] or len(blob), TEXT_MAX)})

    async def h_diff(self, request: web.Request) -> web.Response:
        root = _root(request)
        a = _commit(request.query.get("from"), "from")
        b = _commit(request.query.get("to"), "to")
        path = _path(request, required=False)
        repo = await self._repo(root)
        args = ["diff", "--no-color", "--no-ext-diff", "--no-textconv", a, b]
        if path is not None:
            args += ["--", str(path)]
        data, cut = await _git(repo, *args, limit=DIFF_MAX)
        r = web.Response(body=data, content_type="text/plain", charset="utf-8")
        if cut:
            r.headers["X-RGYM-Truncated"] = "1"
        return r

    async def h_lines(self, request: web.Request) -> web.Response:
        file = request.query.get("file")
        if not file or len(file) > 4096:
            raise _bad("file is missing")
        p = self.index.layout.path("detector") / "journal" / "lines.jsonl"
        rows = [r for r in await asyncio.to_thread(jsonl, p) if r.get("file") == file]
        return _json({"file": file, "rows": rows})

    async def h_procs(self, request: web.Request) -> web.Response:
        idx = self.index
        live = self.now_ns()
        t = _int(request, "at", live=live)
        if t is None:
            t = live if live is not None else idx.last_t
        if t is None:
            raise _missing("no process record")
        procs = await asyncio.to_thread(procs_at, idx.layout.path("detector") / "process", t)
        open_ = [f["id"] for f in idx.firings.values()
                 if f["start_ns"] is not None and f["start_ns"] <= t and (f["end_ns"] is None or f["end_ns"] >= t)]
        return _json({"t": t, "t_iso": iso(t), "procs": procs, "firings_open": open_})

    async def h_clock(self, request: web.Request) -> web.Response:
        live = self.now_ns()
        frm, to = _int(request, "from", live=live), _int(request, "to", live=live)
        return _json({"mode": self.index.clock.mode, "points": self.index.clock.points(frm, to)})

    async def h_record(self, request: web.Request) -> web.Response:
        idx = self.index
        j = idx.joins()
        ep = read_json(self.run / "episode.json") or {}
        status, end = read_json(self.run / "status.json"), read_json(self.run / "end.json")
        detector = (end or {}).get("detector") if isinstance(end, dict) else None
        if detector is None and isinstance(status, dict):
            detector = status.get("detector")
        execs = []
        for p in sorted((self.run / "exec").glob("*.json")):
            row = read_json(p)
            if isinstance(row, dict):
                execs.append(row)
        try:
            errors = (self.run / "artifacts" / "collect_errors.txt").read_text(encoding="utf-8", errors="replace")
        except OSError:
            errors = None
        return _json({
            "problems": (status or {}).get("problems") or [] if isinstance(status, dict) else [],
            "detector": detector, "conn_notices": (detector or {}).get("conn_notices"),
            "checkpoints": jsonl(self.run / "checkpoints.jsonl"), "infra": jsonl(self.run / "infra.jsonl"),
            "execs": sorted(execs, key=lambda r: r.get("n") or 0),
            "collect_errors": errors, "unjoined_requests": len(j.unjoined),
            "firings_without_session_log": list(j.pseudo) if idx.reader is not None else [],
            "streams": self.streams()})

    async def h_events(self, request: web.Request) -> web.StreamResponse:
        if not self.record.follow:
            raise _missing("events are sent only while following a live episode")
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await resp.prepare(request)
        q: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_MAX)
        self.clients.add(q)
        try:
            while True:
                try:
                    typ, data = await asyncio.wait_for(q.get(), PING_S)
                except TimeoutError:
                    typ, data = "ping", {}
                await resp.write(f"event: {typ}\ndata: {json.dumps(data, default=str)}\n\n".encode())
                if typ == "ended":
                    break
        except ConnectionResetError:
            pass
        finally:
            self.clients.discard(q)
        return resp


def _line_at(base: Path, rel: PurePosixPath, off: int) -> dict | None:
    try:
        fd = open_under(base, rel)
    except OSError:
        return None
    try:
        buf = b""
        while b"\n" not in buf:
            b = os.pread(fd, 1 << 16, off + len(buf))
            if not b:
                break
            buf += b
        return json.loads(buf.split(b"\n", 1)[0])
    except ValueError:
        return None
    finally:
        os.close(fd)


# ------------------------------------------------------------------ the app

VIEWER = web.AppKey("viewer", Viewer)


def make_app(run: Path, *, volumes: Path | None = None, follow: bool | None = None,
             poll_s: float = 1.0, parts_url: str | None = None, parts_token: str = "",
             hosts: Iterable[str] = ()) -> web.Application:
    """The viewer of one run directory. `follow=None`: follow iff `volumes` is given and
    `<run>/end.json` does not exist. `parts_url`: a packed record whose cold parts are asked for on demand
    (finished mode only: never with `volumes` or `follow=True`). `hosts` are names a request's Host header may
    carry beside LOCAL_HOSTS, for a viewer that is reached under another name (behind a proxy)."""
    parts = None
    if parts_url is not None:
        if volumes is not None or follow:
            raise ValueError("parts on demand serve a finished record: not with volumes or follow")
        parts, follow = Parts(parts_url, parts_token), False
    app = web.Application(middlewares=[_guard])
    v = Viewer(Path(run), Path(volumes) if volumes is not None else None, follow, poll_s, parts,
               hosts=(*LOCAL_HOSTS, *hosts))
    app[VIEWER] = v
    app.on_response_prepare.append(_on_prepare)

    async def start(app: web.Application) -> None:
        v.task = asyncio.create_task(v.keep())

    async def stop(app: web.Application) -> None:
        if v.task is not None:
            v.task.cancel()
            try:
                await v.task
            except asyncio.CancelledError:
                pass
        v.record.index.close()
        if v.parts is not None:
            await v.parts.close()

    app.on_startup.append(start)
    app.on_cleanup.append(stop)
    r = app.router
    for path, h in (("/", v.h_index), ("/static/{name}", v.h_static), ("/api/episode", v.h_episode),
                    ("/api/sessions", v.h_sessions), ("/api/sessions/{id}/items", v.h_items),
                    ("/api/sessions/{id}/raw", v.h_raw), ("/api/timeline", v.h_timeline),
                    ("/api/requests", v.h_requests), ("/api/requests/{seq}", v.h_request),
                    ("/api/body/{sha}", v.h_body), ("/api/snapshots", v.h_snapshots), ("/api/files", v.h_files),
                    ("/api/file", v.h_file), ("/api/diff", v.h_diff), ("/api/lines", v.h_lines),
                    ("/api/procs", v.h_procs), ("/api/clock", v.h_clock), ("/api/record", v.h_record),
                    ("/api/events", v.h_events)):
        r.add_get(path, h, allow_head=False)
    return app


def serve(run: Path, *, volumes: Path | None = None, bind: str = "127.0.0.1", port: int = 7070,
          follow: bool | None = None, poll_s: float = 1.0, parts_url: str | None = None,
          parts_token: str = "", hosts: Iterable[str] = ()) -> None:
    """Serve until Ctrl-C (blocking). `hosts` is make_app's."""
    app = make_app(run, volumes=volumes, follow=follow, poll_s=poll_s, parts_url=parts_url, parts_token=parts_token,
                   hosts=hosts)
    v = app[VIEWER]
    mode = ", following" if v.record.follow else ", parts on demand" if v.parts is not None else ""
    print(f"rgym: viewer: {Path(run)} ({v.index.layout.kind}{mode}) on http://{bind}:{port}/", file=sys.stderr,
          flush=True)
    web.run_app(app, host=bind, port=port, print=None, access_log=None, handle_signals=True)
