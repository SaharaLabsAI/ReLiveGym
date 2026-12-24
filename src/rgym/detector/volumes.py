"""The agent's volumes as the detector serves them (pause, continue, fork): ``POST /volumes/scan``
and ``POST /volumes/blobs``, and the stat cache.

- **Scan.** ``POST /volumes/scan {"id"}`` → 200 ``application/x-ndjson``, written as the scan goes:
  the header ``{"v": 1, "id", "t", "roots"}`` (``t`` the page's ``v_realtime_ns``), one line per
  entry (``rgym.volsnap.TreeScan``), and the end line. A body without the end line is incomplete.
  The walk and every file read run in one worker thread of this process (no subprocess: the
  detector shares the agent container's process list); the event loop only relays chunks, so
  a ``/scan`` of the quiescence detector is never delayed. One scan at a time: 409 ``busy``.
- **Blobs.** ``POST /volumes/blobs {"hashes": [...]}`` (at most 2,000) → 200
  ``application/octet-stream``: per hash, in order, the 32 digest bytes, the length (8 bytes
  big-endian) and the content, read in pieces as it is written; length 2^64-1 and no content when
  the last complete scan has no source for the hash (or the source cannot be opened). 409
  ``no_scan`` when no scan has completed since the detector started.
- **Stat cache.** ``<RGYM_DETECTOR_DIR>/volumes/index.jsonl``: loaded at start (when absent, the
  restore helper's ``$RGYM_RESTORE_DIR/detector/index.jsonl`` instead), replaced atomically when a
  scan completes. A file whose size, both times and inode match its line is not read again.

The scan's sources and the cache are replaced only when a walk completes, before its end line is
sent, so a ``/volumes/blobs`` that follows a complete body always sees that scan.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
from pathlib import Path
from typing import Callable

from aiohttp import web

from rgym import volsnap

from .scan import _log

CHUNK = 64 * 1024                 # NDJSON bytes per relay to the event loop
QUEUE = 16                        # chunks in flight between the scan thread and the response


class _Stopped(Exception):
    """The response went away: the scan thread stops."""


class Volumes:
    """The scan and blob routes over the roots ``{name: path}`` (the journal's roots).
    ``now`` gives the page's ``v_realtime_ns`` (None when the page cannot be read)."""

    def __init__(self, roots: dict[str, str], det_dir: str, restore_dir: str | None,
                 now: Callable[[], int | None], *, piece: int = volsnap.PIECE,
                 piece_file_min: int = volsnap.PIECE_FILE_MIN):
        self.roots = dict(roots)
        self.index_path = Path(det_dir) / "volumes" / "index.jsonl"
        self.restore_index = Path(restore_dir) / "detector" / "index.jsonl" if restore_dir else None
        self.now = now
        self.piece = piece
        self.piece_file_min = piece_file_min
        self.cache: dict[tuple[str, str], dict] = {}
        self.sources: dict[str, tuple[bytes, int, int]] | None = None    # the last complete scan's
        self.cache_from: str | None = None
        self._busy = threading.Lock()
        self._warned = False

    # ---- start --------------------------------------------------------------------
    def load(self) -> None:
        """The starting stat cache. Our own file when present (an unreadable one is logged and
        dropped: it is only a cache); else the restore helper's, which raises SnapError when it is
        present and unusable, so the detector stops at start."""
        try:
            self.cache = volsnap.load_index(self.index_path)
            self.cache_from = str(self.index_path)
            return
        except (FileNotFoundError, NotADirectoryError):
            pass
        except (OSError, volsnap.SnapError) as e:
            _log(f"volumes: the stat cache is unusable, starting without it ({e})")
            return
        if self.restore_index is None:
            return
        try:
            self.cache = volsnap.load_index(self.restore_index)
        except (FileNotFoundError, NotADirectoryError):
            return
        except OSError as e:
            raise volsnap.SnapError(f"{self.restore_index}: {e}") from None
        self.cache_from = str(self.restore_index)

    # ---- scan ---------------------------------------------------------------------
    async def scan(self, request: web.Request, ckpt_id: str) -> web.StreamResponse:
        t = self.now()
        if t is None:
            return _error(503, "no_page", "the clock's page is not readable")
        if not self._busy.acquire(blocking=False):
            return _error(409, "busy", "a scan is running")
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue(QUEUE)
        stop = threading.Event()

        def put(item) -> None:                        # in the scan thread; waits while the queue is full
            fut = asyncio.run_coroutine_threadsafe(queue.put(item), loop)
            while True:
                try:
                    fut.result(0.5)
                    return
                except concurrent.futures.TimeoutError:
                    if stop.is_set():
                        fut.cancel()
                        raise _Stopped from None

        def work() -> None:
            try:
                head = {"v": volsnap.VERSION, "id": ckpt_id, "t": t, "roots": self.roots}
                buf, size = [volsnap.dumps(head) + "\n"], 0
                ts = volsnap.TreeScan(self.roots, cache=self.cache, piece=self.piece,
                                      piece_file_min=self.piece_file_min)
                for e in ts.entries():
                    line = volsnap.dumps(e) + "\n"
                    buf.append(line)
                    size += len(line)
                    if size >= CHUNK:
                        put("".join(buf).encode("ascii"))
                        buf, size = [], 0
                    if stop.is_set():
                        raise _Stopped
                end = ts.end_line()
                self._adopt(ts)                       # before the end line: blobs then see this scan
                buf.append(volsnap.dumps(end) + "\n")
                put("".join(buf).encode("ascii"))
                put(None)
                _log(f"volumes: scan {ckpt_id}: {end['entries']} entries, {end['hashed_files']} files read, "
                     f"{end['dur_ms']:.0f} ms")
            except _Stopped:
                pass
            except BaseException as e:                # noqa: BLE001 — reported to the handler, logged
                try:
                    put(e)
                except _Stopped:
                    pass
            finally:
                self._busy.release()

        thread = threading.Thread(target=work, name="rgym-volumes-scan", daemon=True)
        resp = web.StreamResponse(headers={"Content-Type": "application/x-ndjson"})
        try:
            await resp.prepare(request)
            thread.start()
        except BaseException:
            self._busy.release()
            raise
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                if isinstance(item, BaseException):
                    _log(f"volumes: scan {ckpt_id} failed: {type(item).__name__}: {item}")
                    if request.transport is not None:
                        request.transport.abort()     # a short body, never a complete one
                    return resp
                await resp.write(item)
            await resp.write_eof()
        finally:
            stop.set()
        return resp

    def _adopt(self, ts: volsnap.TreeScan) -> None:
        """In the scan thread: this scan's sources and cache become the current ones; the cache
        file is replaced (a failure is logged once; the cache in memory stays)."""
        self.sources = ts.sources
        self.cache = {(r["r"], r["p"]): r for r in ts.index}
        try:
            volsnap.write_index(self.index_path, ts.index)
        except OSError as e:
            if not self._warned:
                self._warned = True
                _log(f"volumes: cannot write {self.index_path}: {e}")

    # ---- blobs --------------------------------------------------------------------
    async def blobs(self, request: web.Request, hashes: list[str]) -> web.StreamResponse:
        sources = self.sources
        if sources is None:
            return _error(409, "no_scan", "no complete scan since the detector started")
        resp = web.StreamResponse(headers={"Content-Type": "application/octet-stream"})
        await resp.prepare(request)
        for h in hashes:
            src = sources.get(h)
            reader = None
            if src is not None:
                try:
                    reader = await asyncio.to_thread(volsnap.SourceReader, src)
                except OSError:                       # gone since the scan: no source
                    reader = None
            if reader is None:
                await resp.write(volsnap.frame_header(h, None))
                continue
            try:
                await resp.write(volsnap.frame_header(h, src[2]))
                while chunk := await asyncio.to_thread(reader.read):
                    await resp.write(chunk)
            except OSError as e:                      # a read failed mid-frame: cut the body short
                if isinstance(e, ConnectionError):
                    raise
                _log(f"volumes: blob {h}: {e}")
                if request.transport is not None:
                    request.transport.abort()
                return resp
            finally:
                reader.close()
        await resp.write_eof()
        return resp


def _error(status: int, code: str, detail: str) -> web.Response:
    return web.json_response({"error": code, "detail": detail}, status=status)
