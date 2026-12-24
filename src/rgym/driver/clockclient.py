"""Host-side client of the clock's control API.

The driver talks to the clock only, at `http://127.0.0.1:<published port>`;
the clock proxies the detector (`/ps`, `/threads`, `/journal/*`,
`/detector/health`, `/volumes/*`), gate (`/gate/*`) and environment
(`/env/<name>/*`) calls.

The calls of pausing, continuing and forking: `time_state`
and `window_end` are the clock's own; `gate_park` and `gate_meters` reach
the gate; `volumes_scan` and `volumes_blobs` reach the detector and stream.
A clock of an earlier build answers 404 to each: `supports_restore` says
which kind this one is.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import quote, urlencode, urlsplit

__all__ = ["ClockClient", "ClockError"]

DEFAULT_TIMEOUT_S = 10.0
LOG_PAGE = 10000
JOURNAL_COMMIT_TIMEOUT_S = 310.0        # the clock allows the detector 300 s
DOWNLOAD_CHUNK = 1 << 20
VOLUMES_IDLE_S = 630.0                  # the clock relays the detector's scan with a 600 s idle limit
BLOBS_PER_CALL = 2000                   # /volumes/blobs takes at most this many hashes a call


class ClockError(RuntimeError):
    """A clock call failed: no response (`status` None) or a non-2xx answer
    (`code`/`detail` from the `{"error", "detail"}` body when present)."""

    def __init__(self, message: str, *, status: int | None = None, code: str | None = None,
                 detail: str | None = None):
        super().__init__(message)
        self.status, self.code, self.detail = status, code, detail


def _iso(t: str | datetime) -> str:
    if isinstance(t, datetime):
        if t.tzinfo is None:
            raise ValueError("wait_until needs a time with an offset")
        t = t.astimezone(timezone.utc)
        return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond:06d}Z"
    return t


class ClockClient:
    """One kept-alive connection per calling thread: a call on a fresh
    connection through the published port costs about 16 ms on Docker
    Desktop, on a kept-alive one under 1 ms, and the exec's launch sequence
    (Episode._exec) makes its calls while the clock is held."""

    def __init__(self, base_url: str, timeout_s: float = DEFAULT_TIMEOUT_S):
        self.base_url = base_url.rstrip("/")
        self.timeout_s = timeout_s
        u = urlsplit(self.base_url)
        if u.scheme != "http" or not u.hostname:
            raise ValueError(f"clock URL must be http://host:port, got {base_url!r}")
        self._host, self._port, self._prefix = u.hostname, u.port or 80, u.path.rstrip("/")
        self._local = threading.local()

    # -- transport
    def _request(self, method: str, path: str, data: bytes | None, timeout: float) -> tuple[int, bytes]:
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        for attempt in (0, 1):
            conn = getattr(self._local, "conn", None)
            reused = conn is not None
            if conn is None:
                conn = self._local.conn = http.client.HTTPConnection(self._host, self._port, timeout=timeout)
            try:
                if conn.sock is not None:
                    conn.sock.settimeout(timeout)
                else:
                    conn.timeout = timeout
                conn.request(method, self._prefix + path, body=data, headers=headers)
                resp = conn.getresponse()
                payload = resp.read()
                if resp.will_close:
                    conn.close()
                    self._local.conn = None
                return resp.status, payload
            except (http.client.HTTPException, OSError) as e:
                conn.close()
                self._local.conn = None
                # a kept-alive connection the server has closed fails at once: retry on a new one
                stale = reused and attempt == 0 and not isinstance(e, TimeoutError)
                if not stale:
                    raise
        raise AssertionError("unreachable")

    def call(self, method: str, path: str, body: Any = None, *, timeout_s: float | None = None) -> Any:
        data = None if body is None else json.dumps(body).encode("utf-8")
        try:
            status, payload = self._request(method, path, data, timeout_s or self.timeout_s)
        except (http.client.HTTPException, OSError) as e:      # refused, reset, timeout
            raise ClockError(f"{method} {path}: no response from the clock ({type(e).__name__}: {e})") from e
        try:
            obj = json.loads(payload) if payload else None
        except ValueError:
            obj = None
        if not 200 <= status < 300:
            code = obj.get("error") if isinstance(obj, dict) else None
            detail = obj.get("detail") if isinstance(obj, dict) else None
            text = f"{code}: {detail}" if code else payload[:200].decode("utf-8", "replace")
            raise ClockError(f"{method} {path}: HTTP {status} {text}", status=status, code=code, detail=detail)
        return obj

    # -- clock
    def health(self) -> bool:
        try:
            return bool(self.call("GET", "/health", timeout_s=3).get("ok"))
        except (ClockError, AttributeError):
            return False

    def state(self) -> dict:
        return self.call("GET", "/state")

    def hold(self, name: str) -> dict:
        return self.call("POST", "/hold", {"name": name})

    def release(self, name: str) -> dict:
        return self.call("POST", "/release", {"name": name})

    def wait_until(self, realtime_iso: str | datetime, timeout_s: float, hold: str | None = None) -> dict:
        """Long poll until virtual CLOCK_REALTIME reaches `realtime_iso`
        (`reached: true`, with `hold` added in the same step) or `timeout_s`
        of wall time pass (`reached: false`)."""
        body = {"realtime_iso": _iso(realtime_iso), "timeout_s": timeout_s, "hold": hold}
        return self.call("POST", "/wait_until", body, timeout_s=timeout_s + 5)

    def hold_on_exit(self, pid: int, starttime: int, name: str) -> dict:
        return self.call("POST", "/hold_on_exit", {"pid": pid, "starttime": starttime, "name": name})

    def time_state(self) -> dict:
        """The clock's time state (virtual time, holds, the window end, and the size and hash of its table of
        real-to-virtual stamps); the table itself is `download("/time_state/segments", …)`."""
        return self.call("GET", "/time_state")

    def supports_restore(self) -> bool:
        """Whether this stack was built with the restore routes (an episode created by an earlier build has
        its images pinned, and its clock answers 404). A clock that does not answer is a ClockError."""
        try:
            self.time_state()
            return True
        except ClockError as e:
            if e.status == 404:
                return False
            raise

    def window_end(self, end_iso: str | datetime) -> dict:
        """Move the window end: `{end_iso, ended, holds, v_realtime_iso}`; 409 `not_after_now` is a ClockError."""
        return self.call("POST", "/window_end", {"end_iso": _iso(end_iso)})

    def log(self, since: int = 0) -> list[dict]:
        """Clock-log rows with `seq > since` (all pages)."""
        rows: list[dict] = []
        while True:
            r = self.call("GET", "/log?" + urlencode({"since": since, "limit": LOG_PAGE}))
            page = r.get("rows") or []
            rows += page
            nxt = r.get("next", since)
            if len(page) < LOG_PAGE or nxt == since:
                return rows
            since = nxt

    # -- detector, through the clock
    def ps(self, threads: bool = False) -> list[dict]:
        r = self.call("GET", "/ps?threads=1" if threads else "/ps")
        return r.get("procs", []) if isinstance(r, dict) else r

    def threads(self, ids: Sequence[Sequence[int]]) -> list[dict]:
        r = self.call("POST", "/threads", {"ids": [list(x) for x in ids]})
        return r.get("threads", []) if isinstance(r, dict) else r

    # -- gate, through the clock
    def gate_stats(self) -> dict:
        return self.call("GET", "/gate/stats")

    def gate_flush(self) -> dict:
        return self.call("POST", "/gate/flush", {})

    def gate_park(self, on: bool) -> dict:
        """Keep back new model requests in the gate (`on`), or let the waiting ones go: `{on, parked, upstream}`."""
        return self.call("POST", "/gate/park", {"on": bool(on)})

    def gate_meters(self) -> dict:
        """`{seq, meters}`: the gate's spend counters at a flushed ledger position, as a fork's gate starts from."""
        return self.call("GET", "/gate/meters", timeout_s=60)

    # -- the agent's volumes, through the clock (the detector serves them)
    def _post_stream(self, path: str, body: Any, idle_timeout_s: float):
        """POST `body` and return (connection, response) with the response's head read and its body unread; the
        caller reads it and closes the connection. A non-2xx answer is a ClockError."""
        conn = http.client.HTTPConnection(self._host, self._port, timeout=idle_timeout_s)
        try:
            conn.request("POST", self._prefix + path, body=json.dumps(body).encode("utf-8"),
                         headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
        except (http.client.HTTPException, OSError) as e:
            conn.close()
            raise ClockError(f"POST {path}: no response from the clock ({type(e).__name__}: {e})") from e
        if not 200 <= resp.status < 300:
            payload = resp.read()
            conn.close()
            try:
                obj = json.loads(payload) if payload else None
            except ValueError:
                obj = None
            code = obj.get("error") if isinstance(obj, dict) else None
            detail = obj.get("detail") if isinstance(obj, dict) else None
            text = f"{code}: {detail}" if code else payload[:200].decode("utf-8", "replace")
            raise ClockError(f"POST {path}: HTTP {resp.status} {text}", status=resp.status, code=code, detail=detail)
        return conn, resp

    def volumes_scan(self, id: str, dest: str | Path, idle_timeout_s: float = VOLUMES_IDLE_S) -> dict:
        """Scan the agent's volumes and store the manifest at `dest` (`rgym.volsnap.save_manifest`: zstd, written
        beside and renamed into place). Returns the manifest's last line with `manifest_sha256` and
        `manifest_bytes` of the file as written. A body that breaks off or ends without its `end` line is a
        ClockError, and nothing is left at `dest`."""
        from rgym import volsnap
        dest = Path(dest)
        conn, resp = self._post_stream("/volumes/scan", {"id": id}, idle_timeout_s)
        try:
            try:
                _, end = volsnap.save_manifest(iter(lambda: resp.read1(DOWNLOAD_CHUNK), b""), dest)
            except (http.client.HTTPException, OSError) as e:
                raise ClockError(f"POST /volumes/scan: the manifest broke off ({type(e).__name__}: {e})") from e
            except volsnap.SnapError as e:
                raise ClockError(f"POST /volumes/scan: {e}") from e
            h = hashlib.sha256()
            n = 0
            with open(dest, "rb") as f:
                for chunk in iter(lambda: f.read(DOWNLOAD_CHUNK), b""):
                    h.update(chunk)
                    n += len(chunk)
            return {**end, "manifest_sha256": h.hexdigest(), "manifest_bytes": n}
        finally:
            conn.close()

    def volumes_blobs(self, hashes: Sequence[str], idle_timeout_s: float = VOLUMES_IDLE_S):
        """The contents of up to BLOBS_PER_CALL blobs as a stream of frames (`rgym.volsnap.parse_frames` reads
        it). Returns (connection, response): read the response, then close the connection."""
        if len(hashes) > BLOBS_PER_CALL:
            raise ValueError(f"at most {BLOBS_PER_CALL} hashes a call")
        return self._post_stream("/volumes/blobs", {"hashes": list(hashes)}, idle_timeout_s)


    # -- environments and the journal, through the clock
    def env_health(self, name: str) -> dict:
        return self.call("GET", f"/env/{quote(name, safe='')}/health")

    def journal_commit(self, reason: str, id: str) -> dict:
        return self.call("POST", "/journal/commit", {"reason": reason, "id": id},
                         timeout_s=JOURNAL_COMMIT_TIMEOUT_S)

    def journal_status(self) -> dict:
        return self.call("GET", "/journal/status")

    def detector_health(self) -> dict:
        return self.call("GET", "/detector/health")

    def download(self, path: str, dest: str | Path, idle_timeout_s: float = 60.0) -> tuple[str, int]:
        """GET `path` and stream the body into `dest` (written as `dest.part`,
        then renamed). The timeout is per read, not total: a large snapshot
        takes as long as it takes. Returns (sha256 hex, bytes). A non-2xx
        answer is a ClockError, and nothing is left at `dest`."""
        dest = Path(dest)
        part = dest.with_name(dest.name + ".part")
        conn = http.client.HTTPConnection(self._host, self._port, timeout=idle_timeout_s)
        try:
            try:
                conn.request("GET", self._prefix + path)
                resp = conn.getresponse()
                if not 200 <= resp.status < 300:
                    payload = resp.read()
                    try:
                        obj = json.loads(payload) if payload else None
                    except ValueError:
                        obj = None
                    code = obj.get("error") if isinstance(obj, dict) else None
                    detail = obj.get("detail") if isinstance(obj, dict) else None
                    text = f"{code}: {detail}" if code else payload[:200].decode("utf-8", "replace")
                    raise ClockError(f"GET {path}: HTTP {resp.status} {text}", status=resp.status, code=code,
                                     detail=detail)
                h, n = hashlib.sha256(), 0
                with open(part, "wb") as f:
                    while True:
                        chunk = resp.read(DOWNLOAD_CHUNK)
                        if not chunk:
                            break
                        h.update(chunk)
                        f.write(chunk)
                        n += len(chunk)
            except (http.client.HTTPException, OSError) as e:
                raise ClockError(f"GET {path}: download failed ({type(e).__name__}: {e})") from e
            os.replace(part, dest)
            return h.hexdigest(), n
        finally:
            conn.close()
            if part.exists():
                part.unlink()
