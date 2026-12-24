"""The detector's HTTP surface, aiohttp on port 7002.

Snapshots run inline on the event loop: one takes about a millisecond and
only one scan runs at a time, so a thread hop would cost more than it saves.

The detector also keeps records: the
workspace journal, the process sampler and the gate's connection notices
(``Recorder``). Each is off, with the reason in ``/health``, when its
configuration, the detector's directory or the page is missing; quiescence
detection is the same either way.

Pause, continue, fork adds the agent's
volumes (``volumes.py``: ``POST /volumes/scan``, ``POST /volumes/blobs``, the stat cache) and the
restore directory ``$RGYM_RESTORE_DIR`` (default ``/etc/rgym/restore``): ``detector/lines.jsonl`` is the
journal's graded-lines base and ``detector/index.jsonl`` the starting stat cache. Either file,
present and unusable, stops the detector at start with exit status 2; without them, and without a
call to the new routes, the detector behaves as before.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import re
import statistics
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

from aiohttp import web

from rgym import volsnap
from rgym.clock.page import PageReader
from rgym.clock.protocol import PAGE_PATH

from . import inotify
from .journal import Journal, JournalError, read_base
from .sampler import ConnNotices, Sampler
from .scan import Detector, Scanner, _log, probe_counters
from .volumes import Volumes

DEFAULT_PORT = 7002
DEFAULT_DIR = "/var/lib/rgym/detector"
DEFAULT_RESTORE_DIR = "/etc/rgym/restore"
PAGE_WAIT_S = 30.0
DETECTOR = web.AppKey("detector", Detector)
RECORDER = web.AppKey("recorder", object)
VOLUMES = web.AppKey("volumes", object)

_ROOT_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_REASON = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")


# --------------------------------------------------------------------------
# configuration
# --------------------------------------------------------------------------
@dataclass
class RecorderConfig:
    """The detector's records, from its environment. ``journal_off`` / ``sampler_off`` give
    the reason a part is off before anything is tried (None: configured)."""
    dir: str = DEFAULT_DIR
    roots: dict[str, str] = field(default_factory=dict)
    graded: list[str] = field(default_factory=list)
    skip: list[str] = field(default_factory=list)
    firing_root: str | None = None
    max_file_bytes: int = 10 * 1024 * 1024
    sample_s: float = 1.0
    journal_off: str | None = None
    sampler_off: str | None = None
    restore_dir: str = DEFAULT_RESTORE_DIR

    def base_lines(self) -> Path | None:
        """The fork's graded-lines base, when the restore directory holds one."""
        p = Path(self.restore_dir) / "detector" / "lines.jsonl"
        try:
            os.stat(p)
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError:
            pass                                      # there but unreadable: check_restore says so
        return p


def load_config(env: Mapping[str, str]) -> RecorderConfig:
    """RGYM_DETECTOR_DIR, RGYM_JOURNAL_ROOTS, RGYM_GRADED, RGYM_JOURNAL_SKIP, RGYM_JOURNAL_MAX_FILE_MB,
    RGYM_SAMPLE_S, RGYM_FIRING_ROOT and RGYM_RESTORE_DIR. A bad value turns its part off (with the reason); it never
    stops the detector, whose quiescence work does not depend on it."""
    cfg = RecorderConfig(dir=env.get("RGYM_DETECTOR_DIR") or DEFAULT_DIR,
                         firing_root=env.get("RGYM_FIRING_ROOT") or None,
                         restore_dir=env.get("RGYM_RESTORE_DIR") or DEFAULT_RESTORE_DIR)
    raw = env.get("RGYM_JOURNAL_ROOTS")
    if not raw:
        cfg.journal_off = "RGYM_JOURNAL_ROOTS is unset"
    else:
        try:
            roots = json.loads(raw)
            if (not isinstance(roots, dict) or not roots
                    or not all(isinstance(k, str) and _ROOT_NAME.match(k) for k in roots)
                    or not all(isinstance(v, str) and v.startswith("/") for v in roots.values())):
                raise ValueError("must be a JSON object of name -> absolute path")
            cfg.roots = roots
        except ValueError as e:
            cfg.journal_off = f"RGYM_JOURNAL_ROOTS: {e}"
    try:
        graded = json.loads(env.get("RGYM_GRADED") or "[]")
        if not isinstance(graded, list) or not all(isinstance(g, str) and g.startswith("/") for g in graded):
            raise ValueError("must be a JSON list of absolute paths")
        cfg.graded = graded
    except ValueError as e:
        cfg.journal_off = cfg.journal_off or f"RGYM_GRADED: {e}"
    try:
        skip = json.loads(env.get("RGYM_JOURNAL_SKIP") or "[]")
        if not isinstance(skip, list) or not all(isinstance(s, str) and s.startswith("/") for s in skip):
            raise ValueError("must be a JSON list of absolute paths")
        cfg.skip = skip
    except ValueError as e:
        cfg.journal_off = cfg.journal_off or f"RGYM_JOURNAL_SKIP: {e}"
    try:
        mb = float(env.get("RGYM_JOURNAL_MAX_FILE_MB") or 10)
        if not (math.isfinite(mb) and mb > 0):
            raise ValueError
        cfg.max_file_bytes = int(mb * 1024 * 1024)
    except ValueError:
        cfg.journal_off = cfg.journal_off or "RGYM_JOURNAL_MAX_FILE_MB must be a positive number"
    try:
        cfg.sample_s = float(env.get("RGYM_SAMPLE_S") or 1)
        if not (math.isfinite(cfg.sample_s) and 0 < cfg.sample_s <= 3600):
            raise ValueError
    except ValueError:
        cfg.sampler_off = "RGYM_SAMPLE_S must be a number of seconds in (0, 3600]"
    return cfg


class Recorder:
    """The journal, the sampler and the notices: started with the app, in the background, so
    the detector answers ``/scan`` from its first second whatever happens here."""

    def __init__(self, cfg: RecorderConfig, *, proc_root: str = "/proc", page_path: str = PAGE_PATH):
        self.cfg = cfg
        self.proc_root = proc_root
        self.page_path = page_path
        self.journal: Journal | None = None
        self.sampler: Sampler | None = None
        self.notices = ConnNotices()
        self.page: PageReader | None = None
        self._off = {"journal": cfg.journal_off, "sampler": cfg.sampler_off}
        self._tasks: list[asyncio.Task] = []

    def _why(self, part: str) -> str:
        return f"off: {self._off[part]}" if self._off[part] else "starting"

    def health(self) -> dict:
        j = self.journal.health() if self.journal is not None else \
            {"ok": False, "detail": self._why("journal"), "last_commit_t": None}
        s = self.sampler.health() if self.sampler is not None else \
            {"ok": False, "detail": self._why("sampler"), "last_t": None, "procs": 0}
        return {"journal": j, "sampler": s, "conn_notices": self.notices.health()}

    def journal_off(self) -> str:
        return self._why("journal")

    async def start(self, app: web.Application | None = None) -> None:
        self._tasks.append(asyncio.create_task(self._main()))

    def _turn_off(self, why: str) -> None:
        self._off = {k: v or why for k, v in self._off.items()}
        _log(f"records off: {why}")

    async def _main(self) -> None:
        try:
            await self._setup()
        except asyncio.CancelledError:
            raise
        except Exception as e:                        # noqa: BLE001 — the records are off, quiescence is not
            self._turn_off(f"{type(e).__name__}: {e}")

    async def _setup(self) -> None:
        cfg = self.cfg
        if self._off["journal"] and self._off["sampler"]:
            return
        d = cfg.dir
        try:
            for sub in ("journal", "process"):
                os.makedirs(os.path.join(d, sub), exist_ok=True)
            if not os.access(d, os.W_OK):
                raise PermissionError("not writable")
        except (OSError, ValueError) as e:
            self._turn_off(f"{d}: missing or not writable ({getattr(e, 'strerror', None) or e})")
            return
        deadline = time.monotonic() + PAGE_WAIT_S
        while self.page is None:
            try:
                self.page = PageReader(self.page_path)
            except (OSError, ValueError) as e:
                if time.monotonic() >= deadline:
                    self._turn_off(f"the page {self.page_path} is unreadable ({e})")
                    return
                await asyncio.sleep(0.5)
        page = self.page

        def now() -> int:
            return page.now()[1]

        if not self._off["sampler"]:
            self.sampler = Sampler(Scanner(self.proc_root), d, now, cfg.firing_root)
            self.notices.sampler = self.sampler
        if not self._off["journal"]:
            self.journal = Journal(d, cfg.roots, cfg.graded, max_file_bytes=cfg.max_file_bytes, now=now,
                                   inotify=inotify.Inotify.open(), skip=cfg.skip, base_lines=cfg.base_lines())
            self._tasks.append(asyncio.create_task(self.journal.run()))
        if self.sampler is not None:
            j = self.journal
            self._tasks.append(asyncio.create_task(
                self.sampler.run(cfg.sample_s, j.request_firing_end if j is not None else None)))
            self._tasks.append(asyncio.create_task(self.notices.run()))
        _log(f"records: journal={'on' if self.journal else self._why('journal')} "
             f"sampler={'on' if self.sampler else self._why('sampler')} firing_root={cfg.firing_root}")

    async def stop(self, app: web.Application | None = None) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        for part in (self.journal, self.sampler):
            if part is not None:
                part.close()
        if self.page is not None:
            self.page.close()


def _error(status: int, code: str, detail: str) -> web.Response:
    return web.json_response({"error": code, "detail": detail}, status=status)


class _Bad(Exception):
    pass


def _pairs(body: dict, key: str) -> list[tuple[int, int]]:
    value = body.get(key, [])
    if not isinstance(value, list):
        raise _Bad(f"{key} must be a list of [int, int]")
    out = []
    for item in value:
        if (not isinstance(item, (list, tuple)) or len(item) != 2
                or any(isinstance(x, bool) or not isinstance(x, int) for x in item)):
            raise _Bad(f"{key} must be a list of [int, int]")
        out.append((item[0], item[1]))
    return out


def _number(body: dict, key: str, default: float, lo: float, hi: float) -> float:
    value = body.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not lo <= value <= hi:
        raise _Bad(f"{key} must be a number in {lo:g}..{hi:g}")
    return value


async def _body(request: web.Request) -> dict:
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise _Bad(f"body is not JSON: {e}")
    if not isinstance(body, dict):
        raise _Bad("body must be a JSON object")
    return body


@web.middleware
async def _errors(request: web.Request, handler):
    try:
        if (request.path != "/health" and not request.path.startswith("/volumes/")
                and not request.app[DETECTOR].scanner.attach()):
            return _error(503, "no_target", "pid 1's cgroup is not readable yet")
        return await handler(request)
    except _Bad as e:
        return _error(400, "bad_request", str(e))


async def health(request: web.Request) -> web.Response:
    sc = request.app[DETECTOR].scanner
    if not sc.attach():
        return _error(503, "no_target", "pid 1's cgroup is not readable yet")
    body = {"ok": True, "counters": sc.counters, "tcp_check": sc.tcp_check}
    rec = request.app[RECORDER]
    body.update(rec.health() if rec is not None else
                {"journal": {"ok": False, "detail": "off: no recorder", "last_commit_t": None},
                 "sampler": {"ok": False, "detail": "off: no recorder", "last_t": None, "procs": 0},
                 "conn_notices": {"resolved": 0, "unresolved": 0, "dropped": 0}})
    return web.json_response(body)


async def scan(request: web.Request) -> web.Response:
    body = await _body(request)
    scan_id = body.get("scan_id")
    if isinstance(scan_id, bool) or not isinstance(scan_id, int):
        raise _Bad("scan_id must be an integer")
    early_out = body.get("early_out", False)
    if not isinstance(early_out, bool):
        raise _Bad("early_out must be a boolean")
    timed_waits = body.get("timed_waits", False)
    if not isinstance(timed_waits, bool):
        raise _Bad("timed_waits must be a boolean")
    answer = await request.app[DETECTOR].scan(
        scan_id, _pairs(body, "exempt"), _pairs(body, "watch"),
        delta_ms=_number(body, "delta_ms", 5, 1, 1000),
        max_wait_ms=_number(body, "max_wait_ms", 50, 0, 5000),
        early_out=early_out, timed_waits=timed_waits)
    return web.json_response(answer)


async def threads(request: web.Request) -> web.Response:
    body = await _body(request)
    if "ids" not in body:
        raise _Bad("ids is required")
    return web.json_response({"threads": request.app[DETECTOR].scanner.thread_states(_pairs(body, "ids"))})


async def ps(request: web.Request) -> web.Response:
    with_threads = request.query.get("threads", "0") not in ("", "0", "false")
    return web.json_response(request.app[DETECTOR].scanner.ps(threads=with_threads))


# ---- connection notices, journal ----------------------------------------------
def _int(v, lo: int, hi: int) -> bool:
    return not isinstance(v, bool) and isinstance(v, int) and lo <= v <= hi


async def conn(request: web.Request) -> web.Response:
    """The gate's connection notices: 202 at once, resolved in the background."""
    body = await _body(request)
    conns = body.get("conns")
    if not isinstance(conns, list):
        raise _Bad("conns must be a list")
    for c in conns:
        if (not isinstance(c, dict) or not isinstance(c.get("conn"), str) or not _int(c.get("port"), 0, 65535)
                or not _int(c.get("gate_port"), 0, 65535) or not _int(c.get("t"), 0, 2**63 - 1)):
            raise _Bad("each notice is {conn: str, port: int, gate_port: int, t: int}")
    rec = request.app[RECORDER]
    queued = rec.notices.offer(conns) if rec is not None else 0
    return web.json_response({"queued": queued}, status=202)


def _journal(request: web.Request) -> Journal | web.Response:
    rec = request.app[RECORDER]
    j = rec.journal if rec is not None else None
    if j is None or not j.started:
        detail = rec.journal_off() if rec is not None and j is None else "starting" if j else "off: no recorder"
        return _error(503, "journal_off", detail)
    return j


async def journal_commit(request: web.Request) -> web.Response:
    """A commit now, outside the 60 s rule (a checkpoint)."""
    body = await _body(request)
    reason, id_ = body.get("reason"), body.get("id")
    if not isinstance(reason, str) or not _REASON.match(reason):
        raise _Bad("reason must match [a-z][a-z0-9_]{0,31}")
    if id_ is not None and (not isinstance(id_, str) or not _ID.match(id_)):
        raise _Bad("id must be null or match [A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
    j = _journal(request)
    if isinstance(j, web.Response):
        return j
    try:
        out = await asyncio.shield(j.commit(reason, id_))      # a dropped request never cuts a commit short
    except JournalError as e:
        return _error(500, "commit_failed", str(e))
    return web.json_response(out)


async def journal_status(request: web.Request) -> web.Response:
    j = _journal(request)
    if isinstance(j, web.Response):
        return j
    return web.json_response(j.status())


# ---- pause, continue, fork ---------------------------------------------------------
def _volumes(request: web.Request) -> Volumes | web.Response:
    v = request.app[VOLUMES]
    if v is None:
        return _error(503, "volumes_off", "no roots (RGYM_JOURNAL_ROOTS)")
    return v


async def volumes_scan(request: web.Request) -> web.StreamResponse:
    """The manifest of the agent's volumes, streamed as NDJSON."""
    body = await _body(request)
    id_ = body.get("id")
    if not isinstance(id_, str) or not _ID.match(id_):
        raise _Bad("id must match [A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
    v = _volumes(request)
    if isinstance(v, web.Response):
        return v
    return await v.scan(request, id_)


async def volumes_blobs(request: web.Request) -> web.StreamResponse:
    """The contents of blobs of the last complete scan, streamed as frames."""
    body = await _body(request)
    hashes = body.get("hashes")
    if (not isinstance(hashes, list) or len(hashes) > volsnap.MAX_HASHES
            or not all(volsnap.is_hash(h) for h in hashes)):
        raise _Bad(f"hashes must be a list of at most {volsnap.MAX_HASHES} lowercase sha256 hex digests")
    v = _volumes(request)
    if isinstance(v, web.Response):
        return v
    return await v.blobs(request, hashes)


def page_now(recorder: Recorder | None, page_path: str):
    """The page's ``v_realtime_ns`` for the volume routes: the recorder's reader when it has
    one, else a reader of its own opened on first use; None while the page is unreadable."""
    own: list[PageReader] = []

    def now() -> int | None:
        page = recorder.page if recorder is not None and recorder.page is not None else (own[0] if own else None)
        if page is None:
            try:
                own.append(PageReader(page_path))
            except (OSError, ValueError):
                return None
            page = own[0]
        return page.now()[1]
    return now


def make_volumes(cfg: RecorderConfig, recorder: Recorder | None, page_path: str) -> Volumes | None:
    """The volume routes over the journal's roots, their stat cache loaded; None without roots.
    Raises SnapError when the restore directory's stat cache is present and unusable."""
    if not cfg.roots:
        return None
    v = Volumes(cfg.roots, cfg.dir, cfg.restore_dir, page_now(recorder, page_path))
    v.load()
    return v


def check_restore(cfg: RecorderConfig) -> None:
    """The detector's files of the restore directory, read once at start: JournalError when the
    graded-lines base is present and unusable (starting on a wrong state is worse)."""
    base = cfg.base_lines()
    if base is not None:
        read_base(base)


def make_app(detector: Detector, recorder: Recorder | None = None,
             volumes: Volumes | None = None) -> web.Application:
    app = web.Application(middlewares=[_errors])
    app[DETECTOR] = detector
    app[RECORDER] = recorder
    app[VOLUMES] = volumes
    app.router.add_get("/health", health)
    app.router.add_post("/scan", scan)
    app.router.add_post("/threads", threads)
    app.router.add_get("/ps", ps)
    app.router.add_post("/conn", conn)
    app.router.add_post("/journal/commit", journal_commit)
    app.router.add_get("/journal/status", journal_status)
    app.router.add_post("/volumes/scan", volumes_scan)
    app.router.add_post("/volumes/blobs", volumes_blobs)
    if recorder is not None:
        app.on_startup.append(recorder.start)
        app.on_cleanup.append(recorder.stop)

    async def _close(app):
        app[DETECTOR].scanner.close()
    app.on_cleanup.append(_close)
    return app


def _raise_nofile() -> None:
    """Two cached fds per thread: lift the soft limit to the hard one."""
    try:
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        if soft != hard:
            resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))
    except (ImportError, ValueError, OSError):
        pass


def _bench(scanner: Scanner, n: int) -> int:
    """Time `n` snapshots (after one that opens the fds), each followed by a
    diagnostic pass as in a scan that asked for timed waits, and print JSON.
    ``diagnostic_ms`` is the first pass (everything read), ``diag_*`` the
    passes after it (only what changed is read), ``pair_*`` snapshot + pass."""
    if not scanner.attach():
        print(json.dumps({"error": "no_target"}))
        return 1
    t = time.perf_counter_ns()
    first = scanner.snapshot()
    cold_ms = (time.perf_counter_ns() - t) / 1e6
    t = time.perf_counter_ns()
    diag = scanner.diagnostic(first)
    diag_ms = (time.perf_counter_ns() - t) / 1e6
    times, diags, pairs = [], [], []
    for _ in range(n):
        t0 = time.perf_counter_ns()
        snap = scanner.snapshot()
        t1 = time.perf_counter_ns()
        diag = scanner.diagnostic(snap)
        t2 = time.perf_counter_ns()
        times.append((t1 - t0) / 1e6)
        diags.append((t2 - t1) / 1e6)
        pairs.append((t2 - t0) / 1e6)
        time.sleep(0.002)
    for series in (times, diags, pairs):
        series.sort()
    t = time.perf_counter_ns()
    scanner.tcp_in_flight()
    tcp_ms = (time.perf_counter_ns() - t) / 1e6
    p95 = int(0.95 * (n - 1))
    print(json.dumps({
        "threads": len(snap.threads), "procs": len({i[0] for i in snap.threads}), "counters": scanner.counters,
        "snapshots": n, "cold_ms": round(cold_ms, 3), "min_ms": round(times[0], 3),
        "median_ms": round(statistics.median(times), 3), "p95_ms": round(times[p95], 3),
        "max_ms": round(times[-1], 3), "diagnostic_ms": round(diag_ms, 3), "diagnostic_entries": len(diag),
        "diag_min_ms": round(diags[0], 3), "diag_median_ms": round(statistics.median(diags), 3),
        "diag_p95_ms": round(diags[p95], 3), "diag_max_ms": round(diags[-1], 3),
        "pair_median_ms": round(statistics.median(pairs), 3), "pair_p95_ms": round(pairs[p95], 3),
        "tcp_check_ms": round(tcp_ms, 3), "states": snap.states(), "first_torn": first.torn}))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m rgym.detector", description="quiescence detector")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--proc", default="/proc", help="proc root (tests)")
    ap.add_argument("--page", default=PAGE_PATH, help="the clock's page (tests)")
    ap.add_argument("--counters", choices=("auto", "schedstat", "status"), default="auto",
                    help="auto = self-probe at start-up")
    ap.add_argument("--bench", type=int, metavar="N", default=0,
                    help="time N snapshots of the target set, print JSON and exit")
    args = ap.parse_args(argv)

    try:
        budget = int(os.environ.get("RGYM_SLICE_BUDGET_US", "200"))
        if budget <= 0:
            raise ValueError
    except ValueError:
        print("detector: RGYM_SLICE_BUDGET_US must be a positive integer", file=sys.stderr)
        return 2

    _raise_nofile()
    counters = probe_counters(args.proc) if args.counters == "auto" else args.counters
    if counters == "status":
        _log("counters=status")
    scanner = Scanner(args.proc, counters=counters)
    if args.bench:
        return _bench(scanner, args.bench)
    scanner.attach()
    _log(f"listening on {args.host}:{args.port} counters={counters} arch={scanner.arch} "
         f"slice_budget_us={budget} target={'ready' if scanner.attached else 'waiting'}")
    cfg = load_config(os.environ)
    recorder = Recorder(cfg, proc_root=args.proc, page_path=args.page)
    try:
        check_restore(cfg)
        volumes = make_volumes(cfg, recorder, args.page)
    except (JournalError, volsnap.SnapError, OSError) as e:
        print(f"detector: the restore directory {cfg.restore_dir}: {e}", file=sys.stderr)
        return 2
    web.run_app(make_app(Detector(scanner, slice_budget_us=budget), recorder, volumes), host=args.host,
                port=args.port, access_log=None, print=None)
    return 0
