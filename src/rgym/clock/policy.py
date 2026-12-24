"""Quiescence providers and the clock's HTTP peers.

A provider answers one question for the advance loop: may virtual time jump now?
It never raises and never reports quiescence on missing evidence. The two
production providers are ``detector`` (detector scan, then gate barrier) and
``registered-only`` (shim tests, single-container use).
"""
from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any, Protocol

import aiohttp

BARRIER_TIMEOUT_S = 2.0
SCAN_EXTRA_TIMEOUT_S = 2.0
MAX_ABANDONED_SCANS = 8          # older abandoned scans are cancelled beyond this many


@dataclass
class Verdict:
    quiescent: bool
    reason: str                                   # how the check ended: "quiescent" or why not
    missing: list[int] = field(default_factory=list)      # watched pids that are gone, replaced or zombies
    ran: list[dict] = field(default_factory=list)         # detector `ran` list, for diagnostics
    scan_ms: float = 0.0
    unregistered: list[dict] | None = None


@dataclass
class Barrier:
    """A gate ``POST /barrier`` answer. The model pair is None when there is no gate."""
    inflight: int
    activity: int
    settled: bool
    model_inflight: int | None = None
    model_seq: int | None = None


class PeerError(Exception):
    """A peer was unreachable, timed out, or answered something that is not a 200 JSON object."""

    def __init__(self, peer: str, detail: str) -> None:
        super().__init__(f"{peer}: {detail}")
        self.peer, self.detail = peer, detail


class QuiescenceProvider(Protocol):
    async def check(self, *, exempt: list[tuple[int, int]], watch: list[tuple[int, int]],
                    first: bool, cancel: asyncio.Event) -> Verdict: ...


class ClockView(Protocol):
    """What a provider may ask of, and report to, the clock service."""
    last_protocol_event_ns: int

    def mono(self) -> int: ...
    def wait_counts(self) -> tuple[int, int]: ...              # (waiting, waking)
    def on_barrier(self, b: Barrier) -> None: ...              # reconcile model_inflight, stall bookkeeping
    def peer_error(self, peer: str, detail: str) -> None: ...  # `peer_error` row, rate limited


class BaseProvider:
    """Defaults shared by every provider; test fakes subclass this and override ``check``."""
    name = "fake"
    has_gate = False            # barrier() speaks to a real gate
    has_detector = False        # threads() / ps() speak to a real detector (ack supervision, stall dump)

    def __init__(self) -> None:
        self.host: ClockView | None = None

    def bind(self, host: ClockView) -> None:
        self.host = host

    async def check(self, *, exempt, watch, first, cancel) -> Verdict:      # pragma: no cover - interface
        raise NotImplementedError

    async def barrier(self) -> Barrier:
        return Barrier(0, 0, True)

    async def threads(self, ids: list[list[int]]) -> list[dict]:
        raise PeerError("detector", "no detector with this provider")

    async def ps(self, threads: bool = False) -> dict:
        raise PeerError("detector", "no detector with this provider")

    async def close(self) -> None:
        return None


class RegisteredOnlyProvider(BaseProvider):
    """Quiescent iff at least one connection is waiting, none is waking, and no protocol event
    (accept, WAIT, CANCEL, EOF) has occurred for ``settle_ms`` of wall time. Idle connections are
    ignored. It cannot see running threads.

    On the first check after a generation change it waits out the rest of the settle time (the
    counterpart of the detector's rolling scan) instead of answering ``unsettled`` at once."""
    name = "registered-only"

    def __init__(self, settle_ms: float = 10) -> None:
        super().__init__()
        self.settle_ns = int(settle_ms * 1_000_000)

    def _remaining_ns(self) -> int | None:
        """None: not quiescent whatever the wait; otherwise ns left of the settle time (<= 0: settled)."""
        waiting, waking = self.host.wait_counts()
        if waiting < 1 or waking > 0:
            return None
        return self.host.last_protocol_event_ns + self.settle_ns - self.host.mono()

    async def check(self, *, exempt, watch, first, cancel) -> Verdict:
        t0 = time.perf_counter()
        left = self._remaining_ns()
        if first and left is not None and left > 0:
            try:
                await asyncio.wait_for(cancel.wait(), left / 1e9)
            except asyncio.TimeoutError:
                pass
            left = None if cancel.is_set() else self._remaining_ns()
        ok = left is not None and left <= 0
        return Verdict(ok, "quiescent" if ok else "unsettled", scan_ms=(time.perf_counter() - t0) * 1e3)


class Peer:
    """One keep-alive HTTP session to a harness peer. ``call`` returns ``(status, decoded JSON)`` for
    any HTTP answer and raises ``PeerError`` when there is none."""

    def __init__(self, name: str, base_url: str, *, limit: int = 4) -> None:
        self.name, self.base_url, self._limit = name, base_url.rstrip("/"), limit
        self._session: aiohttp.ClientSession | None = None

    def _get(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(limit=self._limit, keepalive_timeout=300),
                trust_env=False)
        return self._session

    async def call(self, method: str, path: str, body: Any = None, *, timeout: float) -> tuple[int, Any]:
        kw: dict[str, Any] = {"timeout": aiohttp.ClientTimeout(total=timeout)}
        if body is not None:
            kw["data"] = json.dumps(body, separators=(",", ":")).encode()
            kw["headers"] = {"Content-Type": "application/json"}
        try:
            async with self._get().request(method, self.base_url + path, **kw) as resp:
                raw = await resp.read()
                status = resp.status
        except asyncio.TimeoutError:
            raise PeerError(self.name, f"{method} {path}: timeout after {timeout:g} s") from None
        except (aiohttp.ClientError, OSError) as e:
            raise PeerError(self.name, f"{method} {path}: {type(e).__name__}: {e}") from None
        try:
            return status, (json.loads(raw) if raw else None)
        except ValueError:
            raise PeerError(self.name, f"{method} {path}: HTTP {status} with a non-JSON body") from None

    async def ok(self, method: str, path: str, body: Any = None, *, timeout: float) -> dict:
        """The decoded object of a 200 answer; anything else is a ``PeerError``."""
        status, data = await self.call(method, path, body, timeout=timeout)
        if status != 200 or not isinstance(data, dict):
            raise PeerError(self.name, f"{method} {path}: HTTP {status}")
        return data

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None


class DetectorProvider(BaseProvider):
    """Production provider: a detector scan, then the gate barrier (which must come after the scan)."""
    name = "detector"
    has_gate = True
    has_detector = True

    def __init__(self, detector: Peer, gate: Peer, *, scan_delta_ms: int, scan_max_wait_ms: int,
                 timed_waits: bool = True) -> None:
        super().__init__()
        self.detector, self.gate = detector, gate
        self.scan_delta_ms, self.scan_max_wait_ms = int(scan_delta_ms), int(scan_max_wait_ms)
        # Unregistered timed waits stop jumps: ask for `unregistered_timed_waits` with every answer
        # to a quiet pair. A detector that does not know the flag ignores it and sends the list at
        # most once a second, or not at all; a missing list is an empty one.
        self.timed_waits = bool(timed_waits)
        self.baseline_activity: int | None = None
        # Scan ids only have to grow; starting from the wall clock keeps them growing across a
        # clock restart against a detector that remembers the newest id it saw.
        self._scan_id = time.time_ns() // 1_000_000
        self._scans: list[asyncio.Future] = []

    # -- RPCs --------------------------------------------------------------------------------
    async def _scan(self, body: dict) -> dict:
        return await self.detector.ok("POST", "/scan", body,
                                      timeout=self.scan_max_wait_ms / 1000 + SCAN_EXTRA_TIMEOUT_S)

    async def barrier(self) -> Barrier:
        """One gate barrier; the model pair is reconciled by the clock. ``baseline_activity`` is
        only touched by ``check``."""
        d = await self.gate.ok("POST", "/barrier", {}, timeout=BARRIER_TIMEOUT_S)
        try:
            b = Barrier(int(d["inflight"]), int(d["activity"]), bool(d["settled"]),
                        int(d["model_inflight"]), int(d["model_seq"]))
        except (KeyError, TypeError, ValueError) as e:
            raise PeerError("gate", f"POST /barrier: malformed answer ({type(e).__name__}: {e})") from None
        if self.host is not None:
            self.host.on_barrier(b)
        return b

    async def threads(self, ids: list[list[int]]) -> list[dict]:
        d = await self.detector.ok("POST", "/threads", {"ids": ids}, timeout=BARRIER_TIMEOUT_S)
        return [t for t in d.get("threads") or [] if isinstance(t, dict)]

    async def ps(self, threads: bool = False) -> dict:
        return await self.detector.ok("GET", "/ps?threads=1" if threads else "/ps", timeout=5.0)

    # -- the check ---------------------------------------------------------------------------
    def _forget(self, fut: asyncio.Future) -> None:
        if fut in self._scans:
            self._scans.remove(fut)
        if not fut.cancelled():
            fut.exception()                        # an abandoned scan's failure is not an error

    async def check(self, *, exempt, watch, first, cancel) -> Verdict:
        try:
            return await self._check(exempt, watch, first, cancel)
        except asyncio.CancelledError:
            raise
        except PeerError as e:
            if self.host is not None:
                self.host.peer_error(e.peer, e.detail)
            return Verdict(False, "rpc_error")
        except Exception as e:                     # the provider never raises
            if self.host is not None:
                self.host.peer_error("detector", f"{type(e).__name__}: {e}")
            return Verdict(False, "rpc_error")

    async def _check(self, exempt, watch, first: bool, cancel: asyncio.Event) -> Verdict:
        self._scan_id += 1
        body = {"scan_id": self._scan_id, "exempt": [list(e) for e in exempt], "watch": [list(w) for w in watch],
                "delta_ms": self.scan_delta_ms, "max_wait_ms": self.scan_max_wait_ms, "early_out": not first,
                "timed_waits": self.timed_waits}
        while len(self._scans) >= MAX_ABANDONED_SCANS:
            self._scans.pop(0).cancel()
        scan = asyncio.ensure_future(self._scan(body))
        self._scans.append(scan)
        scan.add_done_callback(self._forget)
        waiter = asyncio.ensure_future(cancel.wait())
        try:
            await asyncio.wait({scan, waiter}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            waiter.cancel()
        if not scan.done():
            # generation changed: leave the HTTP call running; the next scan's higher id supersedes it
            return Verdict(False, "gen_changed")
        s = scan.result()                          # PeerError -> rpc_error in check()
        missing = [int(p) for p in s.get("missing") or []]
        ran = [r for r in s.get("ran") or [] if isinstance(r, dict)]
        scan_ms = float(s.get("scan_ms") or 0.0)
        unreg = s.get("unregistered_timed_waits")
        unreg = [u for u in unreg if isinstance(u, dict)] if isinstance(unreg, list) else None
        if s.get("superseded"):
            return Verdict(False, "superseded", missing, scan_ms=scan_ms, unregistered=unreg)
        if not s.get("quiescent"):
            return Verdict(False, str(s.get("reason") or "thread_state"), missing, ran, scan_ms, unreg)
        b = await self.barrier()
        prev, self.baseline_activity = self.baseline_activity, b.activity
        reason = None
        if not b.settled:
            reason = "gate_unsettled"
        elif b.inflight > 0:
            reason = "gate_inflight"
        elif prev is None or b.activity != prev:
            reason = "gate_activity"
        return Verdict(reason is None, reason or "quiescent", missing, [], scan_ms, unreg)

    async def close(self) -> None:
        for fut in list(self._scans):
            fut.cancel()
        self._scans.clear()
