"""The clock service: wait server, rate controller, advance loop, timers, clock log.

Everything here runs on the event-loop thread. All state changes and page writes are
synchronous; the only ``await`` inside the advance loop is the quiescence check. The wait
socket is served with raw non-blocking sockets and ``loop.add_reader`` (no asyncio streams).

Environment deadlines:
an environment that will push something at virtual time T registers T (``env_deadline``). It is a
jump target labelled ``env``, landed on exactly (no jump overshoot; short-wait coalescing never passes it)
or reached by flow, and reaching it adds the hold ``env-<name>`` in the same step, so virtual time
stands still at T while the environment delivers. The environment's next ``env_deadline`` call
with ``release`` drops that hold and registers its next time in one step. A hold the environment
does not release within RGYM_ENV_HOLD_TIMEOUT_S wall seconds is dropped by the clock
(``env_hold_timeout`` row): time never freezes for good. A call may carry the environment's count
of timer callbacks that raised (``errors``); each increase is an ``env_timer_error`` row, so a
broken feed shows in the clock log. In real mode the same calls work; the hold is logged and has
no effect, and the deadline is reached on the wall clock.

Pause, continue, fork:

- The time state. ``time_state()`` describes the clock for a later one: virtual time, the stated
  window end, and the size and hash of the table that maps real stamps (``PageWriter.table()``).
- A start from a time state. With ``<RGYM_RESTORE_DIR>/clock/state.json`` present (``timestate.load``),
  a sim clock starts at the saved virtual time instead of RGYM_START, held by ``boot`` at rate 0 as
  always, and a real clock starts on the wall clock as always. Both write the saved table and
  append the record of their own first state, so a file stamped before this start keeps its time.
  A real clock that finds a live page of its own keeps that table and leaves the file aside. A
  state that is present and unusable, or a host clock behind the saved table's last record, stops
  the start with ``RestoreError`` before the clock has written a record, the page, the socket or a
  log row (exit status 2). RGYM_END gives the window end as always; ``ended`` and the hold
  ``window_end`` follow from the time and the end.
- The window end can move. ``set_window_end()`` takes a new stated end, works the cap out as at
  start, clears ``ended`` and drops the hold ``window_end``, in one synchronous step.
"""
from __future__ import annotations

import array
import asyncio
import calendar
import contextlib
import errno
import json
import math
import os
import random
import re
import socket
import sys
import traceback
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Mapping

import aiohttp

from . import protocol as proto
from . import timestate
from .page import DAY_NS, NS, Clocks, PageWriter, TableError, initial_values, iso, vt_real_deadline
from .policy import Barrier, BaseProvider, DetectorProvider, Peer, PeerError, RegisteredOnlyProvider, Verdict
from .timestate import RestoreError

MS = 1_000_000
IDLE, WAITING, WAKING = "idle", "waiting", "waking"
HOLD_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
ENV_NAME = re.compile(r"^[a-z][a-z0-9-]{0,19}$")          # the manifest's environment names
ENV_URL = re.compile(r"^https?://[^/\s?#]+/?$")          # a base URL: scheme, host, port, no path
STALL_REASONS = frozenset({"thread_state", "thread_ran", "thread_set_changed", "tcp_in_flight",
                           "gen_changed", "rpc_error"})
BACKOFF_MS = (5, 10, 20, 40, 50)
ACK_FIRST_MS, ACK_EVERY_MS, ACK_SLOW_MS = 50, 250, 2000
NO_PROGRESS_SLOW_NS, NO_PROGRESS_FLOW_NS = 5 * NS, 60 * NS
MODEL_LONG_NS = 360 * NS                 # the gate's default llm_idle_timeout_s plus 60 s
PEER_ERROR_EVERY_NS = 10 * NS
MAX_AHEAD_NS = 1 << 54                   # the shim never registers a deadline more than 2^53 ns ahead
MAX_ABS_NS = 1 << 62                     # sanity bound for instants supplied over the control API
CAPPED_ROWS = ("flow", "ack_slow", "ack_released", "ack_timeout")   # sim: row kinds dropped once the log reached its cap (real mode rotates)
UNVIRT_MIN_HOLD_NS = 2 * BACKOFF_MS[-1] * MS    # unvirtualized-wait flow outlives a sighting by at least two retries
OVERSHOOT_MAX_US = 1_000_000             # RGYM_JUMP_OVERSHOOT_US upper bound (1 s)
COALESCE_MAX_MS = 60_000                 # RGYM_COALESCE_SHORT_MS upper bound (1 min)
ADVANCE_BACKOFF_S = (0.05, 5.0)          # advance loop after an internal error: first pause, cap (doubling)
MAX_WAIT_CONNS = 4096                    # wait-socket connections served at once; more are closed at accept
READ_BUDGET = 256 * proto.MSG_SIZE       # bytes taken from one connection per pass (fairness under a flood)
ACCEPT_BUDGET = 1024
STEP_FLOOR_NS = 100_000                  # realtime-step threshold floor where the tick is tiny (macOS: 1 us)
TIMER_PAD_S = 20e-6                      # timers never fire before their instant
TALLY_KEYS = 4096
ENV_HOLD_PREFIX = "env-"                 # an environment's hold: env-<name> (HOLD_NAME has no colon)
ENV_WAIT_MAX_S = 60.0                    # POST /env_wait: the longest long poll


# ---- the control API's pass-through peers ------------------------------------------------------------------
class ProxyPeer(Peer):
    """A ``Peer`` whose answers are relayed, not decoded: ``fetch`` returns the status, content type
    and bytes under a total timeout; ``stream`` hands over the response for a chunk-by-chunk relay
    under an idle timeout and no total. Only failures before an answer are ``PeerError``."""

    async def fetch(self, method: str, path: str, body: Any = None, *, timeout: float) -> tuple[int, str | None, bytes]:
        kw: dict[str, Any] = {"timeout": aiohttp.ClientTimeout(total=timeout)}
        if body is not None:
            kw["data"] = json.dumps(body, separators=(",", ":")).encode()
            kw["headers"] = {"Content-Type": "application/json"}
        try:
            async with self._get().request(method, self.base_url + path, **kw) as resp:
                return resp.status, resp.headers.get("Content-Type"), await resp.read()
        except asyncio.TimeoutError:
            raise PeerError(self.name, f"{method} {path}: timeout after {timeout:g} s") from None
        except (aiohttp.ClientError, OSError) as e:
            raise PeerError(self.name, f"{method} {path}: {type(e).__name__}: {e}") from None

    @contextlib.asynccontextmanager
    async def stream(self, method: str, path: str, body: Any = None, *,
                     idle_timeout: float) -> AsyncIterator[aiohttp.ClientResponse]:
        """The response once its head arrived; the body is read by the caller. Reads (the head
        included) time out after ``idle_timeout`` of silence. The body is not decoded, and
        ``identity`` is asked for, so the bytes relayed are the bytes the peer wrote. ``body``
        (not None) is sent as JSON, as ``fetch`` sends it."""
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=idle_timeout, sock_read=idle_timeout)
        kw: dict[str, Any] = {"headers": {"Accept-Encoding": "identity"}}
        if body is not None:
            kw["data"] = json.dumps(body, separators=(",", ":")).encode()
            kw["headers"]["Content-Type"] = "application/json"
        try:
            resp = await self._get().request(method, self.base_url + path, timeout=timeout, auto_decompress=False,
                                             **kw)
        except asyncio.TimeoutError:
            raise PeerError(self.name, f"{method} {path}: no answer within {idle_timeout:g} s") from None
        except (aiohttp.ClientError, OSError) as e:
            raise PeerError(self.name, f"{method} {path}: {type(e).__name__}: {e}") from None
        try:
            yield resp
        finally:
            resp.release()                         # a body not read to its end closes the connection


# ---- configuration --------------------------------------------------------------------------
class ConfigError(ValueError):
    """An RGYM_* variable is missing or invalid."""


class NotAfterNow(ValueError):
    """``set_window_end``: the new end plus the slack is not after the current virtual time."""


_RFC3339 = re.compile(r"^(\d{4})-(\d\d)-(\d\d)[Tt ](\d\d):(\d\d):(\d\d)(?:\.(\d+))?(Z|z|[+-]\d\d:\d\d)$")


def parse_rfc3339_ns(text: Any) -> int:
    """Nanoseconds since the epoch of an RFC 3339 time with an offset. A naive time is an error."""
    m = _RFC3339.match(text.strip()) if isinstance(text, str) else None
    if m is None:
        raise ValueError(f"not an RFC 3339 time with an offset: {text!r}")
    y, mo, d, h, mi, s = (int(g) for g in m.groups()[:6])
    if not (1 <= mo <= 12 and 1 <= d <= calendar.monthrange(y, mo)[1] and h < 24 and mi < 60 and s < 60 and y >= 1):
        raise ValueError(f"not a valid time: {text!r}")
    frac = int((m.group(7) or "0")[:9].ljust(9, "0"))
    off = 0
    if m.group(8) not in ("Z", "z"):
        oh, om = int(m.group(8)[1:3]), int(m.group(8)[4:6])
        if oh > 23 or om > 59:
            raise ValueError(f"not a valid offset: {text!r}")
        off = (oh * 3600 + om * 60) * (-1 if m.group(8)[0] == "-" else 1)
    ns = (calendar.timegm((y, mo, d, h, mi, s)) - off) * NS + frac
    if abs(ns) >= MAX_ABS_NS:
        raise ValueError(f"time out of range: {text!r}")
    return ns


def _rate(env: Mapping[str, str], name: str, default: tuple[int, int]) -> tuple[int, int]:
    try:
        num = int(env.get(f"{name}_NUM") or default[0])
        den = int(env.get(f"{name}_DEN") or default[1])
    except ValueError:
        raise ConfigError(f"{name}_NUM/DEN must be integers") from None
    return check_rate((num, den), name)


def check_rate(k: tuple[int, int], name: str = "rate") -> tuple[int, int]:
    """A configured rate: k_num >= 1, both below 2^32, at least 1/10^9; returned reduced by gcd."""
    from math import gcd
    num, den = int(k[0]), int(k[1])
    if not (1 <= num < 2 ** 32 and 1 <= den < 2 ** 32):
        raise ConfigError(f"{name}: need 1 <= num, den < 2^32, got {num}/{den}")
    if num * 10 ** 9 < den:
        raise ConfigError(f"{name}: {num}/{den} is below 1/10^9")
    g = gcd(num, den)
    return num // g, den // g


@dataclass
class ClockConfig:
    mode: str                                   # "real" | "sim"
    vtime_dir: Path = Path("/run/vtime")
    clock_log: Path = Path("/var/lib/rgym/clock/clock.jsonl")
    start_ns: int | None = None                 # virtual CLOCK_REALTIME at start (sim)
    end_ns: int | None = None                   # the stated window end, virtual CLOCK_REALTIME
    end_slack_s: float = 5.0                    # the cap is end + slack: a cron slot at the end minute (Debian
                                                # cron forks at :01) gets its firing before the end procedure
    rate_tools: tuple[int, int] = (1, 1)
    rate_model: tuple[int, int] = (1, 1_000_000)
    short_wait_ms: float = 100
    flow_hold_ms: float = 250
    stall_s: float = 30
    quiescence: str = "detector"                # "detector" | "registered-only"
    gate_url: str = "http://gate:7001"
    detector_url: str = "http://detector:7002"
    scan_delta_ms: int | None = None            # None: max(5, 2 x tick)
    scan_max_wait_ms: int = 50
    watch_ms: float = 50
    settle_ms: float = 10
    ack_timeout_s: float = 10
    log_max_mb: float = 256                     # clock-log size after which CAPPED_ROWS are dropped; 0 = no cap
    unvirtualized: str = "hold"                 # "hold": an unregistered timed wait stops jumps | "ignore": log only
    jump_overshoot_us: tuple[float, float] = (0, 0)   # (lo, hi): a jump lands uniformly this far past its target
    jump_overshoot_seed: int | None = None      # generator seed; None: drawn at start and written to the `start` row
    coalesce_short_ms: float = 0                # a jump to a short wait lands this far past it, waking every wait
                                                # due by then (0: off, every jump exact)
    envs: Mapping[str, str] = field(default_factory=dict)   # RGYM_ENVS: environment name -> base URL
    env_hold_timeout_s: float = 5.0             # an environment's hold is dropped after this many wall seconds
    restore_dir: Path | None = None             # RGYM_RESTORE_DIR: a time state is looked for in <dir>/clock/
                                                # (None: nowhere; from_env: /etc/rgym/restore when the variable is unset)

    def __post_init__(self) -> None:
        if self.mode not in ("real", "sim"):
            raise ConfigError(f"RGYM_MODE must be 'real' or 'sim', got {self.mode!r}")
        if self.mode == "sim" and self.start_ns is None:
            raise ConfigError("RGYM_START is required in sim")
        if self.mode == "real":
            self.start_ns, self.rate_tools, self.rate_model = None, (1, 1), (1, 1)
        else:
            self.rate_tools = check_rate(self.rate_tools, "rate_tools")
            self.rate_model = check_rate(self.rate_model, "rate_model")
        if self.quiescence not in ("detector", "registered-only"):
            raise ConfigError(f"RGYM_QUIESCENCE must be 'detector' or 'registered-only', got {self.quiescence!r}")
        for name in ("short_wait_ms", "flow_hold_ms", "stall_s", "scan_max_wait_ms", "settle_ms", "log_max_mb",
                     "end_slack_s", "coalesce_short_ms"):
            if getattr(self, name) < 0:
                raise ConfigError(f"{name} must not be negative")
        for name in ("watch_ms", "ack_timeout_s", "env_hold_timeout_s"):
            if getattr(self, name) <= 0:
                raise ConfigError(f"{name} must be positive")
        if self.coalesce_short_ms > COALESCE_MAX_MS:
            raise ConfigError(f"RGYM_COALESCE_SHORT_MS must be within 0..{COALESCE_MAX_MS}")
        if not 0 <= self.scan_max_wait_ms <= 5000:
            raise ConfigError("RGYM_SCAN_MAX_WAIT_MS must be within 0..5000")
        if self.unvirtualized not in ("hold", "ignore"):
            raise ConfigError(f"RGYM_UNVIRTUALIZED must be 'hold' or 'ignore', got {self.unvirtualized!r}")
        try:
            lo, hi = self.jump_overshoot_us
            ok = 0 <= lo <= hi <= OVERSHOOT_MAX_US
        except (TypeError, ValueError):
            ok = False
        if not ok:
            raise ConfigError(f"RGYM_JUMP_OVERSHOOT_US must be 'lo,hi' with 0 <= lo <= hi <= {OVERSHOOT_MAX_US}")
        self.jump_overshoot_us = (lo, hi)
        if self.jump_overshoot_seed is not None and (isinstance(self.jump_overshoot_seed, bool)
                                                     or not isinstance(self.jump_overshoot_seed, int)
                                                     or self.jump_overshoot_seed < 0):
            raise ConfigError("RGYM_JUMP_OVERSHOOT_SEED must be a non-negative integer")
        if not isinstance(self.envs, Mapping) or not all(
                isinstance(k, str) and ENV_NAME.match(k) and isinstance(v, str) and ENV_URL.match(v)
                for k, v in self.envs.items()):
            raise ConfigError("RGYM_ENVS must be a JSON object of environment name -> http://host:port, "
                              f"names matching {ENV_NAME.pattern}")
        self.envs = {k: v.rstrip("/") for k, v in self.envs.items()}
        self.vtime_dir, self.clock_log = Path(self.vtime_dir), Path(self.clock_log)
        self.restore_dir = None if self.restore_dir is None else Path(self.restore_dir)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "ClockConfig":
        env = os.environ if env is None else env

        def num(name: str, default: float, cast: Callable = float):
            raw = env.get(name)
            if raw is None or raw == "":
                return default
            try:
                value = cast(raw)
            except ValueError:
                raise ConfigError(f"{name}: not a number: {raw!r}") from None
            if value != value or value in (float("inf"), float("-inf")):
                raise ConfigError(f"{name}: not a finite number: {raw!r}")
            return int(value) if value == int(value) else value      # 100, not 100.0, in rows and /state

        def when(name: str) -> int | None:
            raw = env.get(name)
            if raw is None or raw == "":
                return None
            try:
                return parse_rfc3339_ns(raw)
            except ValueError as e:
                raise ConfigError(f"{name}: {e}") from None

        def overshoot() -> tuple[float, float]:
            raw = env.get("RGYM_JUMP_OVERSHOOT_US")
            if raw is None or raw.strip() == "":
                return (0, 0)
            parts = raw.split(",")
            try:
                lo, hi = (float(x) for x in parts)
                if not (math.isfinite(lo) and math.isfinite(hi)):
                    raise ValueError
            except ValueError:
                raise ConfigError(f"RGYM_JUMP_OVERSHOOT_US: not 'lo,hi' in microseconds: {raw!r}") from None
            return (int(lo) if lo.is_integer() else lo, int(hi) if hi.is_integer() else hi)

        def envs() -> Any:
            raw = env.get("RGYM_ENVS")
            if raw is None or raw.strip() == "":
                return {}
            try:
                return json.loads(raw)
            except ValueError:
                raise ConfigError(f"RGYM_ENVS: not JSON: {raw!r}") from None

        mode = env.get("RGYM_MODE") or ""
        if mode not in ("real", "sim"):
            raise ConfigError(f"RGYM_MODE is required ('real' or 'sim'), got {mode!r}")
        sim = mode == "sim"
        delta = num("RGYM_SCAN_DELTA_MS", None, int)
        seed = num("RGYM_JUMP_OVERSHOOT_SEED", None, int)
        return cls(
            mode=mode,
            vtime_dir=Path(env.get("RGYM_VTIME_DIR") or "/run/vtime"),
            clock_log=Path(env.get("RGYM_CLOCK_LOG") or "/var/lib/rgym/clock/clock.jsonl"),
            start_ns=when("RGYM_START") if sim else None,
            end_ns=when("RGYM_END"),
            end_slack_s=num("RGYM_END_SLACK_S", 5.0),
            rate_tools=_rate(env, "RGYM_RATE_TOOLS", (1, 1)) if sim else (1, 1),
            rate_model=_rate(env, "RGYM_RATE_MODEL", (1, 1_000_000)) if sim else (1, 1),
            short_wait_ms=num("RGYM_SHORT_WAIT_MS", 100),
            flow_hold_ms=num("RGYM_FLOW_HOLD_MS", 250),
            stall_s=num("RGYM_STALL_S", 30),
            quiescence=env.get("RGYM_QUIESCENCE") or "detector",
            gate_url=env.get("RGYM_GATE_URL") or "http://gate:7001",
            detector_url=env.get("RGYM_DETECTOR_URL") or "http://detector:7002",
            scan_delta_ms=delta,
            scan_max_wait_ms=num("RGYM_SCAN_MAX_WAIT_MS", 50, int),
            watch_ms=num("RGYM_WATCH_MS", 50),
            settle_ms=num("RGYM_SETTLE_MS", 10),
            ack_timeout_s=num("RGYM_ACK_TIMEOUT_S", 10),
            log_max_mb=num("RGYM_CLOCK_LOG_MAX_MB", 256),
            unvirtualized=env.get("RGYM_UNVIRTUALIZED") or "hold",
            jump_overshoot_us=overshoot(),
            jump_overshoot_seed=seed,
            coalesce_short_ms=num("RGYM_COALESCE_SHORT_MS", 0),
            envs=envs(),
            env_hold_timeout_s=num("RGYM_ENV_HOLD_TIMEOUT_S", 5.0),
            restore_dir=Path(env.get("RGYM_RESTORE_DIR") or "/etc/rgym/restore"),
        )


def scan_delta_ms(configured: int | None, tick_ns: int) -> int:
    """``max(5, 2 x tick_ms)`` by default; a configured value below two ticks is raised to two ticks."""
    two_ticks = -(-2 * tick_ns // MS)
    value = max(5, two_ticks) if configured is None else max(1, int(configured), two_ticks)
    return min(value, 1000)                        # the detector accepts 1..1000


# ---- clock log -------------------------------------------------------------------------------
class ClockLog:
    """One JSON row per event; each row is one ``os.write`` on an O_APPEND descriptor with no
    user-space buffering. ``seq`` runs from 1 without gaps; ``GET /log`` reads the same bytes back.

    Restart-safe: an existing log is appended to, never truncated, and ``seq``
    continues from its last row. ``rotate()`` renames the file to ``<name>.<n>`` (n = 1, 2, ...
    in rotation order) and starts a new one; ``seq`` continues there too. ``read_raw`` serves
    the rows this process wrote into the current file."""

    TAIL_BYTES = 1 << 20                           # how far back the last row of an earlier clock is looked for

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.errors = 0
        self.seq = self._last_seq_on_disk()
        self._open()

    def _open(self) -> None:
        self._fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC, 0o644)
        self._rfd = os.open(self.path, os.O_RDONLY | os.O_CLOEXEC)
        self._size = os.fstat(self._fd).st_size
        self._torn = self._size > 0 and os.pread(self._rfd, 1, self._size - 1) != b"\n"
        self._base = self.seq                      # rows up to here are not indexed (earlier clock, or rotated)
        self._starts = array.array("Q")
        self._ends = array.array("Q")

    def rotated(self) -> list[Path]:
        """The rotated files, oldest first."""
        out = []
        for p in self.path.parent.glob(self.path.name + ".*"):
            n = p.name[len(self.path.name) + 1:]
            if n.isdigit():
                out.append((int(n), p))
        return [p for _, p in sorted(out)]

    def _last_seq_on_disk(self) -> int:
        for p in [self.path, *reversed(self.rotated())]:
            try:
                with open(p, "rb") as f:
                    f.seek(0, os.SEEK_END)
                    end = f.tell()
                    f.seek(max(0, end - self.TAIL_BYTES))
                    tail = f.read()
            except OSError:
                continue
            for line in reversed(tail.split(b"\n")):
                try:
                    seq = json.loads(line).get("seq")
                except (ValueError, AttributeError):
                    continue
                if isinstance(seq, int) and seq > 0:
                    return seq
        return 0

    def rotate(self) -> Path:
        """Rename the current file to the next ``<name>.<n>`` and continue in a new one."""
        rotated = self.rotated()
        n = int(rotated[-1].name.rsplit(".", 1)[1]) + 1 if rotated else 1
        dest = self.path.with_name(f"{self.path.name}.{n}")
        os.rename(self.path, dest)
        self.close()
        self._open()
        return dest

    @property
    def size(self) -> int:
        """Bytes in the current file (rows of an earlier clock included)."""
        return self._size

    def write(self, row: dict) -> int:
        """Append one row; returns its seq, or 0 when the write failed (the row is then dropped
        and the next row reuses the seq)."""
        seq = self.seq + 1
        data = (json.dumps({"seq": seq, **row}, separators=(",", ":"), default=str) + "\n").encode()
        if self._torn:
            data = b"\n" + data                    # finish the torn line of an earlier failed write
        try:
            n = os.write(self._fd, data)
        except OSError:
            self.errors += 1
            return 0
        if n != len(data):
            self._size += n
            self._torn = True
            self.errors += 1
            return 0
        start = self._size + (1 if self._torn else 0)
        self._torn = False
        self._size += n
        self._starts.append(start)
        self._ends.append(self._size)
        self.seq = seq
        return seq

    def read_raw(self, since: int = 0, limit: int = 10000) -> tuple[list[bytes], int]:
        """Rows with ``seq > since`` as encoded JSON objects, and the seq of the last one (or ``since``).
        Rows this process did not write into the current file are not served: ``since`` below
        the first of them reads from there."""
        since = max(self._base, since)
        last = min(self.seq, since + max(0, limit))
        if last <= since:
            return [], since
        a, b = since - self._base, last - self._base
        lo, hi = self._starts[a], self._ends[b - 1]
        blob = os.pread(self._rfd, hi - lo, lo)
        rows = [blob[self._starts[i] - lo:self._ends[i] - lo - 1] for i in range(a, b)]
        return rows, last

    def read(self, since: int = 0, limit: int = 10000) -> list[dict]:
        return [json.loads(r) for r in self.read_raw(since, limit)[0]]

    def close(self) -> None:
        for fd in (self._fd, self._rfd):
            try:
                os.close(fd)
            except OSError:
                pass
        self._fd = self._rfd = -1


# ---- wait-socket connection --------------------------------------------------------------------
class Conn:
    __slots__ = ("sock", "fd", "buf", "state", "id", "T", "kind", "pid", "tid", "since", "ack_next", "ack_slow")

    def __init__(self, sock: socket.socket) -> None:
        self.sock, self.fd, self.buf = sock, sock.fileno(), bytearray()
        self.state = IDLE
        self.id = self.T = self.kind = self.pid = self.tid = 0
        self.since = self.ack_next = 0             # waking: CLOCK_MONOTONIC of the WAKE, next supervision instant
        self.ack_slow = False

    def waiter(self) -> dict:
        return {"pid": self.pid, "tid": self.tid, "kind": proto.kind_name(self.kind),
                "short": proto.kind_short(self.kind), "id": self.id, "deadline_vmono_ns": self.T}

    def public(self) -> dict:
        if self.state == IDLE:
            return {"pid": self.pid, "tid": self.tid, "state": IDLE, "kind": None, "short": False,
                    "id": None, "deadline_vmono_ns": None}
        return {"pid": self.pid, "tid": self.tid, "state": self.state, "kind": proto.kind_name(self.kind),
                "short": proto.kind_short(self.kind), "id": self.id, "deadline_vmono_ns": self.T}


class _Deadline:
    """A driver deadline (``POST /wait_until``): a jump target for the duration of the call or, kept,
    until it is reached or dropped (``POST /drop_deadline``), so that the driver's target survives the
    gap between two of its long polls.

    An environment deadline (``POST /env_deadline``, label ``env``) is the same object with ``env`` set
    and the hold ``env-<name>``: it stays until it is reached or replaced."""
    __slots__ = ("T", "hold", "future", "keep", "label", "env")

    def __init__(self, T: int, hold: str | None, future: asyncio.Future, keep: bool = False,
                 label: str = "driver", env: str | None = None) -> None:
        self.T, self.hold, self.future, self.keep = T, hold, future, keep
        self.label, self.env = label, env

    @property
    def cause(self) -> str:
        """The `cause` of the hold row written when the deadline is reached."""
        return "env_deadline" if self.env is not None else "wait_until"


class _EnvState:
    """One environment's side of the push protocol: its single deadline,
    the virtual realtime instant it was last reached at (kept until its next ``env_deadline`` call),
    the long polls waiting for that, and when its hold was added (for the hold timeout)."""
    __slots__ = ("name", "deadline", "reached_ns", "waiters", "hold_since", "timer_errors")

    def __init__(self, name: str) -> None:
        self.name = name
        self.deadline: _Deadline | None = None
        self.reached_ns: int | None = None          # virtual realtime of the instant it was reached
        self.waiters: set[asyncio.Future] = set()
        self.hold_since: int | None = None          # CLOCK_MONOTONIC when env-<name> was added
        self.timer_errors = 0                       # the environment's own count, as last reported

    @property
    def hold(self) -> str:
        return ENV_HOLD_PREFIX + self.name


class ClockService:
    """The whole clock except its HTTP surface (``control.py``)."""

    def __init__(self, cfg: ClockConfig, provider: BaseProvider | None = None, *, clocks: Clocks | None = None,
                 call_at: Callable[[int, Callable[[], None]], Any] | None = None, peers: dict[str, Peer] | None = None) -> None:
        self.cfg = cfg
        self.clocks = clocks or Clocks()
        self.mono = self.clocks.mono
        self.real = cfg.mode == "real"
        self._call_at_hook = call_at               # tests: (CLOCK_MONOTONIC ns, callback) -> handle with .cancel()
        self.peers = peers if peers is not None else {
            "gate": Peer("gate", cfg.gate_url, limit=4),
            "detector": Peer("detector", cfg.detector_url, limit=2),   # an abandoned scan may still be running
        }
        # The control API's pass-through routes have sessions of their own: a 300 s journal commit or a
        # snapshot stream never holds a connection that the advance loop's scans and barriers wait for.
        self.detector_api = ProxyPeer("detector", cfg.detector_url, limit=4)
        self.envs: dict[str, ProxyPeer] = {name: ProxyPeer(name, url, limit=4) for name, url in cfg.envs.items()}
        self.scan_delta_ms = scan_delta_ms(cfg.scan_delta_ms, self.clocks.tick_ns)
        if provider is None:
            if cfg.quiescence == "detector":
                provider = DetectorProvider(self.peers["detector"], self.peers["gate"],
                                            scan_delta_ms=self.scan_delta_ms, scan_max_wait_ms=cfg.scan_max_wait_ms,
                                            timed_waits=cfg.unvirtualized == "hold")
            else:
                provider = RegisteredOnlyProvider(cfg.settle_ms)
        self.provider = provider
        provider.bind(self)

        self.rate_tools, self.rate_model = cfg.rate_tools, cfg.rate_model
        self.short_wait_ns = int(cfg.short_wait_ms * MS)
        self.near_ns = 0 if self.real else self.short_wait_ns     # near-deadline flow: sim only (rate is 1/1 anyway)
        self.flow_hold_ns = int(cfg.flow_hold_ms * MS)
        self.stall_ns = int(cfg.stall_s * NS)
        self.watch_ns = max(MS, int(cfg.watch_ms * MS))
        self.ack_timeout_ns = int(cfg.ack_timeout_s * NS)

        # controller inputs
        self.holds: set[str] = {"boot"}
        self.model_inflight = 0
        self.model_seq = 0
        self.model_since: int | None = None
        self.near_flow = False
        self.near_until = 0
        self.unvirt_hold = cfg.unvirtualized == "hold" and not self.real   # unregistered timed waits stop jumps
        self.unvirt_flow = False                   # ... and the page runs at 1/1 while one is seen
        self.unvirt_until = 0
        self.unvirt_hold_ns = max(self.flow_hold_ns, UNVIRT_MIN_HOLD_NS)
        self.stall_flow = False
        self.stall_t0: int | None = None
        self.rate_cause = "real" if self.real else "hold"
        self.ended = False
        self.end_ns = cfg.end_ns                   # the stated window end, virtual realtime: RGYM_END, then set_window_end
        self.window_end: int | None = None         # virtual MONOTONIC; set at start, never None afterwards
        self.restored: dict | None = None          # {v_realtime_iso, segments} of the time state it started from
        self.start_realtime_ns = 0
        lo, hi = cfg.jump_overshoot_us             # where a jump lands past its target, in ns
        self._overshoot_ns = (round(lo * 1000), round(hi * 1000))
        self.overshoot_seed: int | None = None
        self._overshoot_rng: random.Random | None = None
        if self._overshoot_ns[1] > 0 and not self.real:
            self.overshoot_seed = cfg.jump_overshoot_seed if cfg.jump_overshoot_seed is not None \
                else int.from_bytes(os.urandom(8), "little") >> 1
            self._overshoot_rng = random.Random(self.overshoot_seed)
        # short waits coalesced into one jump every coalesce_ns of virtual time (sim only)
        self.coalesce_ns = 0 if self.real else int(cfg.coalesce_short_ms * MS)

        # wait server
        self.conns: dict[int, Conn] = {}
        self.generation = 0
        self.last_protocol_event_ns = 0
        self.deadlines: list[_Deadline] = []
        self.env_states: dict[str, _EnvState] = {}     # environment deadlines
        self.env_hold_timeout_ns = int(cfg.env_hold_timeout_s * NS)
        self.env_hold_timeouts = 0                 # env-<name> holds the clock dropped itself (hold timeout)
        self.env_timer_errors = 0                  # timer callbacks the environments reported as raised
        self.watches: dict[tuple[int, int], str] = {}
        self.max_conns = MAX_WAIT_CONNS            # `python -m rgym.clock` lowers it when descriptors are scarce

        # advance loop
        self.wake = asyncio.Event()
        self.retry_at = 0
        self._backoff_i = 0
        self._check_cancel: asyncio.Event | None = None
        self._last_checked_gen = -1
        self._last_check_wall = 0
        self._check_ms = 0.0

        # diagnostics
        self.checks = self.jumps = 0
        self.last_quiescent: bool | None = None
        self.last_reason: str | None = None
        self.last_gate: dict | None = None
        self._checks_since_jump = 0
        self._last_jump_wall = 0
        self._by_reason: Counter = Counter()
        self._ran: Counter = Counter()
        self._gen_events: Counter = Counter()
        self._scan_ms: list[float] = []
        self._n_checks_row = 0
        self._np_ref: int | None = None
        self._np_model_last = 0
        self._peer_error_at: dict[str, int] = {}
        self._unvirtualized: set[tuple[str, str]] = set()
        self._segments_full_logged = False
        self._log_max_bytes = int(cfg.log_max_mb * (1 << 20))
        self.log_truncated = False
        self.log_dropped = 0                       # CAPPED_ROWS rows not written because the log reached its cap
        self.log_rotations = 0                     # real mode: files rotated away at the cap
        self.flow_wakes = 0                        # waits woken by flow (real mode writes no `flow` rows)
        self.segment_pending = False
        self._step_ref = 0
        self._step_seen_append = 0
        self.errors = 0                            # internal exceptions survived (stderr has the traces)

        self.page: PageWriter | None = None
        self.log: ClockLog | None = None
        self.ready = False
        self._listener: socket.socket | None = None
        self._listener_paused = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._timers: dict[str, tuple[int, Any]] = {}
        self._tasks: set[asyncio.Task] = set()
        self._advance_task: asyncio.Task | None = None
        self._stall_task: asyncio.Task | None = None
        self._reconcile_task: asyncio.Task | None = None
        self._ack_probing = False
        self._stopped = False

    # ==== lifecycle ================================================================================
    def start(self, *, run_advance: bool = True) -> None:
        """Create page, segments, socket and log, from the time state in the restore directory when
        there is one (``RestoreError`` when it is there and cannot be used, before a record, the
        page, the socket or the log is written); must be called inside the running event loop."""
        cfg = self.cfg
        self._loop = asyncio.get_running_loop()
        # A sim clock starts at the state's virtual time instead of RGYM_START; both modes start on its table.
        state = None if cfg.restore_dir is None else timestate.load(cfg.restore_dir, cfg.mode)
        start_ns = cfg.start_ns if state is None or self.real else state.v_realtime_ns
        vals = initial_values(cfg.mode, start_ns=start_ns, short_wait_ns=self.short_wait_ns, clocks=self.clocks)
        try:
            self.page = PageWriter(cfg.vtime_dir, clocks=self.clocks, adopt_table=self.real,
                                   table=None if state is None else state.table, **vals)
        except TableError as e:                    # the host's clock is behind the saved table
            raise RestoreError(f"{cfg.restore_dir if state is None else state.path}: {e}") from None
        if self.page.restored_segments:            # not when a real clock kept the table of its live page
            self.restored = {"v_realtime_iso": iso(state.v_realtime_ns), "segments": state.nsegments}
        self.start_realtime_ns = self.page.now()[1]
        self.window_end = self._window_cap(self.end_ns)
        self._last_jump_wall = self._last_check_wall = self.last_protocol_event_ns = self.mono()
        self._step_seen_append = self.page.last_append_mono_ns
        self._step_ref = self.page.last_append_rt_minus_mono_ns

        path = cfg.vtime_dir / "sock"
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        ls = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        ls.bind(str(path))
        os.chmod(path, 0o666)
        ls.listen(1024)
        ls.setblocking(False)
        self._listener = ls
        self._loop.add_reader(ls.fileno(), self._on_listener)

        self.log = ClockLog(cfg.clock_log)
        self._log("start", mode=cfg.mode, start_iso=iso(self.start_realtime_ns),
                  end_iso=None if cfg.end_ns is None else iso(cfg.end_ns), end_slack_s=cfg.end_slack_s,
                  rate_tools=list(self.rate_tools), rate_model=list(self.rate_model),
                  short_wait_ms=cfg.short_wait_ms, flow_hold_ms=cfg.flow_hold_ms, stall_s=cfg.stall_s,
                  provider=self.provider.name, scan_delta_ms=self.scan_delta_ms, tick_ns=self.clocks.tick_ns,
                  holds=sorted(self.holds), log_max_mb=cfg.log_max_mb, unvirtualized=cfg.unvirtualized,
                  jump_overshoot_us=list(cfg.jump_overshoot_us), jump_overshoot_seed=self.overshoot_seed,
                  coalesce_short_ms=cfg.coalesce_short_ms, page_adopted=self.page.adopted, page_repaired=self.page.repaired,
                  segments_adopted=self.page.adopted_segments, env_hold_timeout_s=cfg.env_hold_timeout_s,
                  restored=self.restored)
        self.ready = True
        self.service()
        if run_advance:
            self._advance_task = self._loop.create_task(self._advance())
        self.wake.set()

    async def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self.ready = False
        for _, handle in self._timers.values():
            handle.cancel()
        self._timers.clear()
        tasks = [t for t in (self._advance_task, *self._tasks) if t is not None and not t.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for d in self.deadlines:
            if not d.future.done():
                d.future.set_result(False)
        self.deadlines.clear()
        for st in self.env_states.values():
            st.deadline = None
            for fut in st.waiters:
                if not fut.done():
                    fut.set_result(None)
        if self._listener is not None:
            if not self._listener_paused:
                self._loop.remove_reader(self._listener.fileno())
            self._listener.close()
            self._listener = None
        for c in list(self.conns.values()):
            self._loop.remove_reader(c.fd)
            c.sock.close()
        self.conns.clear()
        await self.provider.close()
        for peer in (*self.peers.values(), self.detector_api, *self.envs.values()):
            await peer.close()
        if self.log is not None:
            self.log.close()
        if self.page is not None:
            self.page.close()

    def _spawn(self, coro) -> asyncio.Task:
        task = self._loop.create_task(coro)
        self._tasks.add(task)

        def done(t: asyncio.Task) -> None:
            self._tasks.discard(t)
            if not t.cancelled() and t.exception() is not None:
                self._internal_error("task", t.exception())
        task.add_done_callback(done)
        return task

    def _internal_error(self, where: str, exc: BaseException | None = None) -> None:
        self.errors += 1
        print(f"rgym.clock: internal error in {where}:", file=sys.stderr)
        if exc is not None:
            traceback.print_exception(type(exc), exc, exc.__traceback__, file=sys.stderr)
        else:
            traceback.print_exc(file=sys.stderr)
        sys.stderr.flush()

    # ==== small helpers ==============================================================================
    def V(self) -> int:
        return self.page.v_mono(self.mono())

    def _window_cap(self, end_ns: int | None) -> int:
        """The cap on every jump for a stated end (virtual MONOTONIC): the end plus the slack, so
        that whatever is scheduled at the end instant (a cron slot, which Debian cron forks at :01)
        has started before the end procedure stops cron. Without a stated end the cap is the
        largest instant the i64 fields of the page and the segment records can carry with room to
        spare (virtual realtime 2^62 ns, the year 2116): a client looping on long sleeps ends the
        episode there instead of making the page write overflow. A stated end never lies beyond it."""
        limit = MAX_ABS_NS - self.page.rt_offset_ns
        if end_ns is None:
            return limit
        return min(end_ns + int(self.cfg.end_slack_s * NS) - self.page.rt_offset_ns, limit)

    def wait_counts(self) -> tuple[int, int]:
        waiting = waking = 0
        for c in self.conns.values():
            if c.state == WAITING:
                waiting += 1
            elif c.state == WAKING:
                waking += 1
        return waiting, waking

    def _any_waking(self) -> bool:
        return any(c.state == WAKING for c in self.conns.values())

    def _bump(self) -> None:
        """Every generation change resets the check backoff and voids a check in progress."""
        self.generation += 1
        self._backoff_i = 0
        self.retry_at = 0
        if self._check_cancel is not None:
            self._check_cancel.set()

    def _kick(self) -> None:
        self.wake.set()

    def _serve_and_wake(self) -> None:
        self.service()
        self.wake.set()

    def _log(self, ev: str, *, rate: tuple[int, int] | None = None, **fields: Any) -> int:
        if self.real:
            if 0 < self._log_max_bytes <= self.log.size:
                self._rotate_log()
        elif ev in CAPPED_ROWS and self._log_capped():
            return 0
        v, v_rt = self.page.now()
        row = {"ev": ev, "t_wall_ns": self.clocks.realtime(), "vmono_ns": v, "v_realtime_iso": iso(v_rt),
               "rate": list(rate if rate is not None else self.page.k)}
        row.update(fields)
        return self.log.write(row)

    def _rotate_log(self) -> None:
        """Real mode (weeks long): a log that reached RGYM_CLOCK_LOG_MAX_MB is rotated, nothing is
        dropped. The new file starts with a `log_rotated` row naming the old one."""
        try:
            dest = self.log.rotate()
        except OSError:
            self._log_max_bytes = 0                # stay in the file we have
            self._internal_error("log rotation")
            return
        self.log_rotations += 1
        self._log("log_rotated", previous=dest.name, max_mb=self.cfg.log_max_mb)

    def _log_capped(self) -> bool:
        """Sim: True once the log has reached RGYM_CLOCK_LOG_MAX_MB. From then on the CAPPED_ROWS kinds are
        dropped: `flow` (one per wake the server delivers) and the three ack rows (one or two per
        wake a client does not acknowledge), the kinds a wait-socket client can produce at a rate
        of its own choosing. The first drop writes one `log_truncated` row. Every other kind is
        still written, and `seq` stays gap-free because a dropped row never gets one. Of those,
        `jump` rows cost a quiescence check each (IR6 keeps them), `rate` rows caused by flow
        starting and ending are at most two per RGYM_FLOW_HOLD_MS, `unvirtualized` rows one per
        (comm, syscall), the rest are timer-bound. Only the row is skipped: the state changes
        behind an ack row happen all the same."""
        if self._log_max_bytes <= 0 or self.log.size < self._log_max_bytes:
            return False
        if not self.log_truncated:
            self.log_truncated = True
            self._log("log_truncated", max_mb=self.cfg.log_max_mb, dropped=list(CAPPED_ROWS))
        self.log_dropped += 1
        return True

    def _tally(self, counter: Counter, key: tuple) -> None:
        if key in counter or len(counter) < TALLY_KEYS:
            counter[key] += 1

    def _gen_event(self, op: str, c: Conn | None) -> None:
        key = (op, 0, 0, None) if c is None else (op, c.pid, c.tid, proto.kind_name(c.kind) if c.kind else None)
        self._tally(self._gen_events, key)

    def peer_error(self, peer: str, detail: str) -> None:
        """`peer_error` row, at most once per 10 s per peer."""
        now = self.mono()
        last = self._peer_error_at.get(peer)
        if last is None or now - last >= PEER_ERROR_EVERY_NS:
            self._peer_error_at[peer] = now
            self._log("peer_error", peer=peer, detail=str(detail)[:500])

    # ==== timers =====================================================================================
    def _arm(self, name: str, at_ns: int, cb: Callable[[], None]) -> None:
        cur = self._timers.get(name)
        if cur is not None:
            if cur[0] == at_ns:
                return
            cur[1].cancel()
        if self._call_at_hook is not None:
            handle = self._call_at_hook(at_ns, lambda: self._fire(name, cb))
        else:
            # never loop.call_at with CLOCK_MONOTONIC values: asyncio's clock has another epoch on macOS
            delay = max(0, at_ns - self.mono()) / 1e9 + TIMER_PAD_S
            handle = self._loop.call_later(delay, self._fire, name, cb)
        self._timers[name] = (at_ns, handle)

    def _disarm(self, name: str) -> None:
        cur = self._timers.pop(name, None)
        if cur is not None:
            cur[1].cancel()

    def _fire(self, name: str, cb: Callable[[], None]) -> None:
        self._timers.pop(name, None)
        if self._stopped:
            return
        try:
            cb()
        except Exception:
            self._internal_error(f"timer {name}")

    def flow_timer_target(self, now: int | None = None) -> tuple[int, int] | None:
        """``(X, t(X))`` of the flow timer: the earliest virtual instant after V that needs a
        ``service()`` (a wake, a driver deadline, the window end, or the start of near-deadline
        flow), with its real instant at the page rate. None when the rate is 0 or nothing is pending."""
        page = self.page.page()
        if page.k_num == 0:
            return None
        now = self.mono() if now is None else now
        v = self.page.v_mono(now)
        short = self.near_ns
        best: int | None = None
        for c in self.conns.values():
            if c.state != WAITING:
                continue
            x = c.T - short if short > 0 and c.T - short > v else c.T
            if x > v and (best is None or x < best):
                best = x
        for d in self.deadlines:
            if d.T > v and (best is None or d.T < best):
                best = d.T
        if self.window_end is not None and not self.ended and self.window_end > v \
                and (best is None or self.window_end < best):
            best = self.window_end
        if best is None:
            return None
        return best, vt_real_deadline(page.v_base_ns, page.real_anchor_ns, page.k_num, page.k_den, best, now)

    def _reschedule(self) -> None:
        now = self.mono()
        flow = self.flow_timer_target(now)
        if flow is not None:
            self._arm("flow", flow[1], self._serve_and_wake)
        else:
            self._disarm("flow")

        if now < self.near_until:
            self._arm("flow_hold", self.near_until, self._serve_and_wake)
        else:
            self._disarm("flow_hold")

        if now < self.unvirt_until:
            self._arm("unvirt_hold", self.unvirt_until, self._serve_and_wake)
        else:
            self._disarm("unvirt_hold")

        if self.stall_t0 is not None and not self.stall_flow and self._stall_task is None:
            self._arm("stall", self.stall_t0 + self.stall_ns, self._on_stall_timer)
        else:
            self._disarm("stall")

        ack_at = None
        for c in self.conns.values():
            if c.state == WAKING and (ack_at is None or c.ack_next < ack_at):
                ack_at = c.ack_next
        if ack_at is not None:
            self._arm("ack", ack_at, self._on_ack_timer)
        else:
            self._disarm("ack")

        if self.segment_pending:
            self._arm("segment", self.page.segment_timer_ns, self._on_segment_timer)
        else:
            self._disarm("segment")

        if self.retry_at > now:
            self._arm("retry", self.retry_at, self._kick)
        else:
            self._disarm("retry")

        if not self.real and (self.watches or any(c.state != IDLE for c in self.conns.values())):
            if "tick" not in self._timers:          # sim: the advance loop looks again every RGYM_WATCH_MS
                self._arm("tick", now + self.watch_ns, self._kick)
        else:
            self._disarm("tick")

        self._reschedule_no_progress(now)

        if self.model_inflight > 0 and self.provider.has_gate:
            if "reconcile" not in self._timers:
                self._arm("reconcile", now + NS, self._on_reconcile_timer)
        else:
            self._disarm("reconcile")

        if "step" not in self._timers:
            self._arm("step", now + NS, self._on_step_timer)

    # ==== rate controller ============================================================================
    def controller(self, *, stall: bool | None = None) -> tuple[tuple[int, int], str]:
        if self.real:
            return (1, 1), "real"
        if self.holds:
            return (0, 1), "hold"
        # A model call in flight outranks every flow, so thinking takes
        # no virtual time under every CLI. Bun (OpenCode, Claude Code) always holds a timed wait due
        # within short_wait, and near-deadline flow ran its model calls at 1/1. A deadline that falls
        # due during the call fires after it; near_flow, unvirt_flow and stall_flow keep being
        # tracked and apply again once the gate reports the call finished.
        if self.model_inflight > 0:
            return self.rate_model, "model"
        if self.near_flow:
            return (1, 1), "near"
        if self.unvirt_flow:
            return (1, 1), "unvirtualized"
        if self.stall_flow if stall is None else stall:
            return (1, 1), "stall"
        return self.rate_tools, "tools"

    def apply_rate(self) -> None:
        rate, cause = self.controller()
        self.rate_cause = cause
        old = self.page.k
        if rate == old:                            # a change of cause alone writes nothing
            return
        due = self.page.segment_due(k=rate)       # always True for a change to or from rate 0
        self.page.rewrite(k=rate, target_vmono_ns=None, append_segment=due)
        self._after_page_write(due)
        self._log("rate", **{"from": list(old), "to": list(rate), "cause": cause})

    def _after_page_write(self, appended: bool) -> None:
        """Thinning bookkeeping after a jump or rate change."""
        if appended:
            self.segment_pending = False
            self._note_segments_full()
        else:
            self.segment_pending = True            # the segment timer appends at last_append + 1 s

    def _note_segments_full(self) -> None:
        if self.page.segments_full and not self._segments_full_logged:
            self._segments_full_logged = True
            self._log("segments_full")

    # ==== service() ==================================================================================
    def service(self) -> int:
        """Make the clock state consistent with the current instant. Returns the V it served."""
        now = self.mono()
        v = self.page.v_mono(now)
        due = [c for c in self.conns.values() if c.state == WAITING and c.T <= v]
        if due:
            self.flow_wakes += len(due)
            if not self.real:                      # real mode: every wait ends by flow, counted in /state only
                pending = sum(1 for c in self.conns.values() if c.state == WAITING) - len(due)
                self._log("flow", woken=[c.waiter() for c in due], pending=pending)   # the row comes before the WAKEs
            for c in due:
                self._send_wake(c, v, now)
        if self.deadlines:
            reached = [d for d in self.deadlines if d.T <= v]
            for d in reached:
                if d.hold:
                    self._add_hold(d.hold, d.cause)
                self._resolve(d)
        if self.window_end is not None and v >= self.window_end and not self.ended:
            self.ended = True
            self._add_hold("window_end", "window_end")
            self._log("end", rate=self.controller()[0])
        short = self.near_ns
        near_now = short > 0 and any(c.state == WAITING and c.T - v <= short for c in self.conns.values())
        if near_now or (due and short > 0):        # a waiter woken by flow was near until this instant
            self.near_until = now + self.flow_hold_ns
        self.near_flow = near_now or now < self.near_until
        self.unvirt_flow = now < self.unvirt_until
        if self.stall_t0 is not None and self._stall_moot():
            self.stall_t0 = None
        self.apply_rate()
        self._reschedule()
        return v

    def _send_wake(self, c: Conn, v: int, now: int) -> None:
        try:
            n = c.sock.send(proto.pack_wake(c.id, v))
        except (BlockingIOError, InterruptedError):
            n = 0
        except OSError:
            n = -1
        if n != proto.MSG_SIZE:                    # short write on WAKE: close and drop
            self._drop(c)
            return
        c.state = WAKING
        c.since = now
        c.ack_slow = False
        c.ack_next = now + (min(ACK_FIRST_MS * MS + 1, self.ack_timeout_ns) if self._supervised() else self.ack_timeout_ns)
        self._gen_event("wake", c)
        self._bump()

    def _resolve(self, d: _Deadline, reached: bool = True) -> None:
        if d in self.deadlines:
            self.deadlines.remove(d)
            self._bump()
        if not d.future.done():
            d.future.set_result(reached)
        if d.env is not None and reached:
            self._env_reached(d)

    # ==== holds, deadlines, watches, model in-flight =================================================
    def _add_hold(self, name: str, cause: str, pid: int | None = None, rows: list | None = None) -> bool:
        if name in self.holds:
            return False
        self.holds.add(name)
        self.stall_flow = False                    # a hold ends stall flow; the configured rate returns on release
        self.stall_t0 = None
        self._bump()
        row = dict(name=name, cause=cause, pid=pid, holds=sorted(self.holds))
        if rows is not None:
            rows.append(("hold", row))             # a jump logs it after its own row
        else:
            self._log("hold", rate=self.controller()[0], **row)
        return True

    def hold(self, name: str) -> dict:
        # A hold added through the API supersedes an exit watch registered for the same name:
        # the caller has seen the exit itself (step 8 of Episode._exec in rgym.driver.episode). No check runs
        # under a hold, so a watch left behind would fire after the release and add the hold
        # again, freezing time under the next command.
        stale = [key for key, watched in self.watches.items() if watched == name]
        for key in stale:
            del self.watches[key]
        if stale:
            self._bump()
        self._add_hold(name, "api")
        self._serve_and_wake()
        return self.hold_answer()

    def release(self, name: str) -> dict:
        if name in self.holds:
            self.holds.discard(name)
            if name.startswith(ENV_HOLD_PREFIX):
                self._env_lease_end(name[len(ENV_HOLD_PREFIX):])
            self._bump()
            self.service()
            self._log("release", name=name, holds=sorted(self.holds))
        self.wake.set()
        return self.hold_answer()

    def hold_answer(self) -> dict:
        v, v_rt = self.page.now()
        return {"holds": sorted(self.holds), "vmono_ns": v, "v_realtime_ns": v_rt, "v_realtime_iso": iso(v_rt),
                "epoch": self.page.epoch}

    def add_deadline(self, realtime_ns: int, hold: str | None, keep: bool = False) -> _Deadline:
        d = _Deadline(realtime_ns - self.page.rt_offset_ns, hold, self._loop.create_future(), keep)
        self.deadlines.append(d)
        self._bump()
        self._serve_and_wake()                     # resolves at once when V is already there
        return d

    def remove_deadline(self, d: _Deadline) -> None:
        if d in self.deadlines:
            self.deadlines.remove(d)
            self._bump()
            self._serve_and_wake()

    def kept_deadline(self, realtime_ns: int, hold: str | None) -> _Deadline | None:
        """The kept deadline registered for this instant and hold, if any."""
        T = realtime_ns - self.page.rt_offset_ns
        return next((d for d in self.deadlines if d.keep and d.T == T and d.hold == hold), None)

    async def wait_until(self, realtime_ns: int, timeout_s: float, hold: str | None, keep: bool = False) -> dict:
        """A deadline for the duration of the call. With ``keep`` it outlives the call's wall timeout:
        the next call for the same instant and hold joins it, and only being reached or
        ``drop_deadline`` removes it. The driver is between long polls for a while after every
        timeout (its bookkeeping: tens of cron minutes at creep), and a jump in that gap must not
        pass its checkpoint."""
        d = (self.kept_deadline(realtime_ns, hold) if keep else None) or self.add_deadline(realtime_ns, hold, keep)
        try:
            reached = await asyncio.wait_for(asyncio.shield(d.future), timeout_s)
        except asyncio.TimeoutError:
            reached = d.future.result() if d.future.done() else False
        finally:
            if not keep:
                self.remove_deadline(d)
        v, v_rt = self.page.now()
        return {"reached": bool(reached), "holds": sorted(self.holds), "vmono_ns": v, "v_realtime_iso": iso(v_rt)}

    def drop_deadline(self, realtime_ns: int, hold: str | None) -> dict:
        """Remove the kept deadline for this instant and hold; a call joined to it answers
        ``reached: false``. A no-op (``dropped: false``) when none is registered."""
        d = self.kept_deadline(realtime_ns, hold)
        if d is not None:
            self.remove_deadline(d)
            if not d.future.done():
                d.future.set_result(False)
        return {"dropped": d is not None, **self.hold_answer()}

    # ---- environment deadlines ---------------------------------------------------------------------
    def _env_state(self, env: str) -> _EnvState:
        st = self.env_states.get(env)
        if st is None:
            st = self.env_states[env] = _EnvState(env)
        return st

    def env_deadline(self, env: str, at_ns: int | None, release: bool, errors: int | None = None) -> dict:
        """``POST /env_deadline``: replace the environment's one deadline with ``at_ns`` (virtual
        realtime; None clears it) and, with ``release``, drop its hold ``env-<name>``, in one
        synchronous step. Any call ends the reached state of the previous deadline. A deadline at or
        before now is reached at once (its hold is added again). ``errors`` is the environment's count
        of timer callbacks that raised; an increase is logged (``env_timer_error``)."""
        st = self.env_states.get(env)
        if st is None:
            if at_ns is None and not errors:       # nothing to clear (a start-up call): no state is made
                return {"now_ns": self.page.now()[1], "holds": sorted(self.holds)}
            st = self._env_state(env)
        if errors is not None:
            self._env_errors(st, errors)
        old = st.deadline
        st.deadline, st.reached_ns = None, None
        if old is not None and old in self.deadlines:
            self.deadlines.remove(old)
        if old is not None and not old.future.done():
            old.future.set_result(False)
        if at_ns is not None:
            st.deadline = _Deadline(at_ns - self.page.rt_offset_ns, st.hold, self._loop.create_future(),
                                    label="env", env=env)
            self.deadlines.append(st.deadline)
        if release and st.hold in self.holds:
            # a next instant already due takes the hold again in this same step (service below): the rate
            # the release row states is the one that applies, the held one, not one the page never had
            due = st.deadline is not None and st.deadline.T <= self.page.v_mono(self.mono())
            rate = self.controller()[0] if due else None
            self.holds.discard(st.hold)
            held_ms = None if st.hold_since is None else round((self.mono() - st.hold_since) / 1e6, 3)
            self._env_lease_end(env)
            self._log("release", rate=rate or self.controller()[0], name=st.hold, holds=sorted(self.holds),
                      cause="env_deadline", held_ms=held_ms)
        self._bump()
        self.service()                             # reaches a deadline that is already due
        self.wake.set()
        return {"now_ns": self.page.now()[1], "holds": sorted(self.holds)}

    def _env_errors(self, st: _EnvState, errors: int) -> None:
        """The environment's cumulative count of raised timer callbacks; a smaller count is a restarted
        process counting from zero again."""
        new = errors - st.timer_errors if errors >= st.timer_errors else errors
        st.timer_errors = errors
        if new > 0:
            self.env_timer_errors += new
            self._log("env_timer_error", env=st.name, errors=errors, new=new)

    def _env_lease_end(self, env: str) -> None:
        """The hold ``env-<name>`` is gone (released, leased out, or dropped through the API): its lease
        ends, so the next hold gets a full one of its own."""
        st = self.env_states.get(env)
        if st is not None:
            st.hold_since = None
        self._disarm("env_hold:" + env)

    def _env_reached(self, d: _Deadline) -> None:
        """A reached environment deadline (its hold was added in the same step): keep the instant for
        ``/env_wait``, answer the waiting polls, and start the hold's lease."""
        st = self.env_states.get(d.env)
        if st is None or st.deadline is not d:
            return
        st.deadline = None
        st.reached_ns = d.T + self.page.rt_offset_ns
        for fut in st.waiters:
            if not fut.done():
                fut.set_result(st.reached_ns)
        name = st.name
        if st.hold in self.holds and (st.hold_since is None or "env_hold:" + name not in self._timers):
            st.hold_since = self.mono()
            self._arm("env_hold:" + name, st.hold_since + self.env_hold_timeout_ns,
                      lambda: self._on_env_hold_timeout(name))

    def _on_env_hold_timeout(self, env: str) -> None:
        """The environment did not release its hold within RGYM_ENV_HOLD_TIMEOUT_S; the clock drops it."""
        st = self.env_states.get(env)
        if st is None:
            return
        if st.hold_since is None or st.hold not in self.holds:
            st.hold_since = None                   # dropped by another path: nothing is held any more
            return
        held_ms = round((self.mono() - st.hold_since) / 1e6, 3)
        st.hold_since = None
        self.holds.discard(st.hold)
        self.env_hold_timeouts += 1
        self._bump()
        self._log("env_hold_timeout", rate=self.controller()[0], env=env, held_ms=held_ms, holds=sorted(self.holds))
        self._serve_and_wake()

    async def env_wait(self, env: str, timeout_s: float) -> dict:
        """``POST /env_wait``: a long poll that answers when the environment's deadline is reached (at
        once when it was reached since the environment's last ``env_deadline`` call), else at the
        timeout. ``at_ns`` is the reached instant, or the pending deadline (None when there is none).
        With no deadline and no reached instant it answers at once (``reached: false, at_ns: null``): a
        runtime that believes it registered one (a restarted clock) registers it again at once."""
        st = self.env_states.get(env)
        now_ns = self.page.now()[1]
        if st is None or (st.deadline is None and st.reached_ns is None):
            return {"reached": False, "at_ns": None, "now_ns": now_ns, "holds": sorted(self.holds)}
        at = st.reached_ns
        if at is None:
            fut = self._loop.create_future()
            st.waiters.add(fut)
            try:
                at = await asyncio.wait_for(asyncio.shield(fut), timeout_s)
            except asyncio.TimeoutError:
                at = fut.result() if fut.done() else None
            finally:
                st.waiters.discard(fut)
        now_ns = self.page.now()[1]
        if at is not None:
            return {"reached": True, "at_ns": at, "now_ns": now_ns, "holds": sorted(self.holds)}
        pending = None if st.deadline is None else st.deadline.T + self.page.rt_offset_ns
        return {"reached": False, "at_ns": pending, "now_ns": now_ns, "holds": sorted(self.holds)}

    def hold_on_exit(self, pid: int, starttime: int, name: str) -> dict:
        self.watches[(pid, starttime)] = name
        self._bump()
        self._serve_and_wake()
        return {"watches": self.watch_list()}

    def watch_list(self) -> list[dict]:
        return [{"pid": p, "starttime": s, "name": n} for (p, s), n in self.watches.items()]

    def set_model_inflight(self, count: int, seq: int) -> bool:
        """Level-based with a monotone seq: applied only when ``seq`` exceeds the last applied one."""
        if seq <= self.model_seq:
            return False
        self.model_seq = seq
        if count != self.model_inflight:
            if count > 0 and self.model_inflight == 0:
                self.model_since = self.mono()
                self._np_model_last = 0
            elif count == 0:
                self.model_since = None
            self.model_inflight = count
            self._bump()
            self._serve_and_wake()
        return True

    def on_barrier(self, b: Barrier) -> None:
        self.last_gate = {"inflight": b.inflight, "activity": b.activity}
        if b.inflight > 0:
            self.stall_t0 = None
        if b.model_seq is not None and b.model_inflight is not None:
            self.set_model_inflight(b.model_inflight, b.model_seq)

    # ==== the window end and the time state ==========================================================
    def set_window_end(self, end_ns: int) -> dict:
        """``POST /window_end``: the stated window end becomes ``end_ns`` (virtual realtime), in one
        synchronous step. The cap on jumps is worked out as at start (``_window_cap``), ``ended`` is
        cleared and the hold ``window_end`` dropped, so a clock that stood at its end runs on once
        nothing else holds it; a clock that had not ended only gets the new cap. The step is a
        generation change: a quiescence check under way was made against the old cap and is void.
        ``NotAfterNow`` (and nothing changes) when the new cap is not after the current virtual
        time: the clock would end again in this very step."""
        cap = self._window_cap(end_ns)
        v = self.page.v_mono(self.mono())
        if cap <= v:
            raise NotAfterNow(f"the end {iso(end_ns)} plus the slack of {self.cfg.end_slack_s:g} s is not after "
                              f"the current virtual time {iso(v + self.page.rt_offset_ns)}")
        old, self.end_ns, self.window_end = self.end_ns, end_ns, cap
        self.ended = False
        held = "window_end" in self.holds
        self.holds.discard("window_end")
        self._bump()
        self.service()                             # the rate without the hold, the flow timer for the new end
        self._log("window_end", from_iso=None if old is None else iso(old), to_iso=iso(end_ns), released=held,
                  holds=sorted(self.holds))
        self.wake.set()
        return {"end_iso": iso(end_ns), "ended": self.ended, "holds": sorted(self.holds),
                "v_realtime_iso": iso(self.page.now()[1])}

    def time_state(self) -> dict:
        """``GET /time_state``: what a later clock starts from (``timestate.describe``). The table
        and the virtual time are read in one synchronous step, so the answer is consistent. The
        body of ``GET /time_state/segments`` is that table for as long as no jump, rate change or
        realtime step follows (the deferred append of a page record does not change it); under a
        hold in sim only a step of the host's clock can."""
        table = self.page.table()
        return timestate.describe(mode=self.cfg.mode, v_realtime_ns=self.page.now()[1],
                                  t_wall_ns=self.clocks.realtime(), holds=sorted(self.holds), ended=self.ended,
                                  end_ns=self.end_ns, table=table)

    # ==== wait server ================================================================================
    def _on_listener(self) -> None:
        try:
            self._accept_all()
            self._serve_and_wake()
        except Exception:
            self._internal_error("accept")

    def _on_conn(self, c: Conn) -> None:
        try:
            self._read_conn(c)
            self._serve_and_wake()
        except Exception:
            self._internal_error("reader")
            self._drop(c)

    def drain_all(self) -> None:
        """accept() until EAGAIN, then recv() every connection until EAGAIN, applying each complete
        message. A flooding client is cut off after a budget; what it sent bumped the generation."""
        self._accept_all()
        for c in list(self.conns.values()):
            if c.fd in self.conns:
                self._read_conn(c)

    def _accept_all(self) -> None:
        ls = self._listener
        if ls is None or self._listener_paused:
            return
        for _ in range(ACCEPT_BUDGET):
            try:
                sock, _ = ls.accept()
            except (BlockingIOError, InterruptedError):
                return
            except OSError as e:
                if e.errno in (errno.ECONNABORTED, errno.EPROTO):
                    continue
                self._pause_listener()             # EMFILE and friends: back off instead of spinning
                return
            if len(self.conns) >= self.max_conns:
                sock.close()
                continue
            sock.setblocking(False)
            c = Conn(sock)
            self.conns[c.fd] = c
            self._loop.add_reader(c.fd, self._on_conn, c)
            self.last_protocol_event_ns = self.mono()
            self._gen_event("accept", None)
            self._bump()

    def _pause_listener(self) -> None:
        self._listener_paused = True
        self._loop.remove_reader(self._listener.fileno())

        def resume() -> None:
            if self._listener is not None and self._listener_paused:
                self._listener_paused = False
                self._loop.add_reader(self._listener.fileno(), self._on_listener)
        self._loop.call_later(0.1, resume)

    def _read_conn(self, c: Conn) -> None:
        budget = READ_BUDGET
        while budget > 0:
            try:
                data = c.sock.recv(4096)
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                self._drop(c)
                return
            if not data:                           # EOF
                self._drop(c)
                return
            budget -= len(data)
            c.buf += data
            while len(c.buf) >= proto.MSG_SIZE:
                msg = proto.unpack(bytes(c.buf[:proto.MSG_SIZE]))
                del c.buf[:proto.MSG_SIZE]
                if not self._apply(c, msg):
                    return

    def _apply(self, c: Conn, msg: proto.Message) -> bool:
        now = self.mono()
        if msg.id == 0 or msg.op not in (proto.OP_WAIT, proto.OP_CANCEL) or \
                (msg.op == proto.OP_WAIT and msg.deadline_vmono_ns - self.page.v_mono(now) > MAX_AHEAD_NS):
            self._drop(c)                          # malformed: close and drop
            return False
        self.last_protocol_event_ns = now
        if msg.op == proto.OP_WAIT or c.id == msg.id:
            self._leaving(c, now)
        if msg.op == proto.OP_WAIT:                # replaces any previous registration
            c.state, c.id, c.T, c.kind, c.pid, c.tid = WAITING, msg.id, msg.deadline_vmono_ns, msg.kind, msg.pid, msg.tid
            self._gen_event("wait", c)
        else:
            if c.state != IDLE and c.id == msg.id:
                c.state = IDLE                     # also the acknowledgement of a WAKE
            self._gen_event("cancel", c)
        self._bump()
        return True

    def _leaving(self, c: Conn, now: int) -> None:
        """A registration is about to end (CANCEL, replacement, EOF): if it was near its deadline,
        this is the last moment a waiter was that close, so near-deadline flow holds on from here."""
        if c.state == WAITING and self.near_ns > 0 and c.T - self.page.v_mono(now) <= self.near_ns:
            self.near_until = now + self.flow_hold_ns

    def _drop(self, c: Conn) -> None:
        if self.conns.pop(c.fd, None) is None:
            return
        try:
            self._loop.remove_reader(c.fd)
        except Exception:
            pass
        try:
            c.sock.close()
        except OSError:
            pass
        now = self.mono()
        self._leaving(c, now)
        c.state = IDLE
        self.last_protocol_event_ns = now
        self._gen_event("eof", c)
        self._bump()

    # ==== advance loop ===============================================================================
    async def _advance(self) -> None:
        pause = ADVANCE_BACKOFF_S[0]
        while True:
            await self.wake.wait()
            self.wake.clear()
            try:
                await self.advance_once()
                pause = ADVANCE_BACKOFF_S[0]
            except asyncio.CancelledError:
                raise
            except Exception:
                self._internal_error("advance loop")
                await asyncio.sleep(pause)         # a fault that repeats must not print 20 traces a second
                pause = min(pause * 2, ADVANCE_BACKOFF_S[1])
                self.wake.set()

    def next_target(self) -> tuple[int | None, str | None]:
        best: tuple[int, str] | None = None
        for c in self.conns.values():
            if c.state == WAITING and (best is None or (c.T, "waiter") < best):
                best = (c.T, "waiter")
        for d in self.deadlines:                   # label "driver" or "env": both land exactly (_landing)
            if best is None or (d.T, d.label) < best:
                best = (d.T, d.label)
        if best is None:
            return None, None                      # the window end is a cap, never a target
        if self.window_end is not None and best[0] > self.window_end:
            return self.window_end, "window_end"
        return best

    def _exempt(self) -> list[tuple[int, int]]:
        return [(c.pid, c.tid) for c in self.conns.values()
                if c.state == WAITING and proto.kind_class(c.kind) in proto.SLICE_KINDS]

    async def advance_once(self) -> None:
        """One iteration of the advance loop after ``wake`` fired."""
        self.drain_all()
        self.service()
        if self.real or self.holds or self.ended:
            return                                 # no jumps
        if self._any_waking():
            return                                 # ack supervision owns the way out
        if self.model_inflight > 0:
            return                                 # the gate will report the end
        target, label = self.next_target()
        now = self.mono()
        watch_due = bool(self.watches) and now - self._last_check_wall >= self.watch_ns
        if target is None and not watch_due:
            if self.watches:
                self._arm("watch", self._last_check_wall + self.watch_ns, self._kick)
            return                                 # idle
        if target is not None and target <= self.page.v_mono(now):
            self.wake.set()                        # service() handles it
            return
        if now < self.retry_at:
            return                                 # the retry timer sets wake

        gen = self.generation
        cancel = self._check_cancel = asyncio.Event()
        try:
            verdict = await self.provider.check(exempt=self._exempt(), watch=list(self.watches),
                                                first=(gen != self._last_checked_gen), cancel=cancel)
        except asyncio.CancelledError:
            raise
        except Exception as e:                     # a provider must not raise; treat it as missing evidence
            self._internal_error("provider.check", e)
            verdict = Verdict(False, "rpc_error")
        finally:
            self._check_cancel = None
        done = self.mono()
        self._last_check_wall = done
        self._last_checked_gen = gen
        self._check_ms = (done - now) / 1e6
        self.checks += 1
        self._checks_since_jump += 1
        self._n_checks_row += 1
        if len(self._scan_ms) < 4096:
            self._scan_ms.append(verdict.scan_ms or self._check_ms)

        # ---- synchronous section: no await from here to the end of the iteration ----
        self.drain_all()
        # No protocol event since the check began: the registrations now are the ones the scan saw.
        settled = self.generation == gen
        for pid in verdict.missing:
            for key in [k for k in self.watches if k[0] == pid]:
                self._add_hold(self.watches.pop(key), "exit", pid=pid)
                self._bump()
        quiescent, reason = verdict.quiescent, verdict.reason
        if self._note_scan(verdict, settled) and self.unvirt_hold:
            # A thread sits in a kernel wait with a finite timeout that the clock knows nothing
            # about. A jump would carry virtual time past it, so there is none while it
            # lasts, and the page runs at 1/1 so that the kernel wait and the virtual clock stay
            # in step under every preset (same hysteresis as near-deadline flow).
            self.unvirt_until = self.mono() + self.unvirt_hold_ns
            if quiescent:
                quiescent, reason = False, "unvirtualized_wait"
        v = self.service()
        if self.generation != gen:
            self._count("gen_changed")
            self.wake.set()
            return
        if self.holds:
            self._count("held")
            return
        if self.model_inflight > 0:
            self._count("gate_inflight")
            return
        if self._any_waking():
            self._count("waking")
            return
        if target is None or self.next_target() != (target, label) or target <= v:
            self._count(reason)
            self.wake.set()
            return
        if not quiescent:
            self._count(reason)
            self._arm_retry(reason)
            return
        if self.page.tick_taken():
            # A rate change was written earlier in this coarse-clock tick and its segment record
            # starts mid-tick. The record of a jump must start at the tick's coarse instant,
            # so that every file stamped after the jump maps after it: let the tick pass.
            self._count("same_tick")
            self._arm_retry("same_tick")
            return
        self._count("quiescent")
        self.jump(target, label, v)

    def _count(self, reason: str) -> None:
        """Record how a check ended and start the stall clock when it applies."""
        self.last_reason = reason
        self.last_quiescent = reason == "quiescent"
        self._tally(self._by_reason, (reason,))
        if reason in STALL_REASONS and self.stall_t0 is None and not self.stall_flow and not self._stall_moot():
            self.stall_t0 = self.mono()
            self._reschedule()

    def _arm_retry(self, reason: str) -> None:
        now = self.mono()
        if reason == "gate_activity":              # the barrier just took its baseline: retry at once
            self.retry_at = now
            self.wake.set()
            return
        self.retry_at = now + BACKOFF_MS[self._backoff_i] * MS
        self._backoff_i = min(self._backoff_i + 1, len(BACKOFF_MS) - 1)
        self._arm("retry", self.retry_at, self._kick)

    def _short_target(self, target: int) -> bool:
        """Every waiting registration due at ``target`` is a short wait (VT_KIND_SHORT: due within
        short_wait when it registered)."""
        due = [c for c in self.conns.values() if c.state == WAITING and c.T == target]
        return bool(due) and all(proto.kind_short(c.kind) for c in due)

    def _landing(self, target: int, label: str) -> int:
        """Where a jump to ``target`` lands.

        Short-wait coalescing, RGYM_COALESCE_SHORT_MS = Q > 0: when every wait due at ``target`` is
        short, the jump lands Q past it and wakes every wait due by then, short or not; a wait that
        is not short is never passed (the landing stops at the earliest one after ``target``). A runtime whose threads
        arm sub-100 ms timers while they idle (Bun: Claude Code, OpenCode) then costs one quiescence
        check per Q of virtual time instead of one per timer; those timers fire up to Q late, as on
        a loaded machine. Every wait that was not near when it registered (an agent's `sleep 600`,
        cron's minute, a CLI's own timeouts) stays exact.

        Jump overshoot, RGYM_JUMP_OVERSHOOT_US = lo,hi (when coalescing does not apply): a jump to a
        waiter's deadline lands a uniformly drawn lo..hi microseconds past it, as a kernel timer
        fires a little late; the draw comes from a generator seeded once per clock process (one episode) and the seed
        is in the `start` row.

        A jump to a driver deadline, an environment deadline or the window end is exact, and the
        landing never passes the next of these (``self.deadlines`` holds both kinds of deadline)."""
        if label != "waiter":
            return target
        if self.coalesce_ns > 0 and self._short_target(target):
            landing = target + self.coalesce_ns
            for c in self.conns.values():
                if c.state == WAITING and not proto.kind_short(c.kind) and target < c.T < landing:
                    landing = c.T
        elif self._overshoot_rng is not None:
            landing = target + self._overshoot_rng.randint(*self._overshoot_ns)
        else:
            return target
        for d in self.deadlines:
            if target < d.T < landing:
                landing = d.T
        if self.window_end is not None and landing > self.window_end:
            landing = self.window_end
        return landing

    def jump(self, target: int, label: str, from_v: int | None = None) -> None:
        """The only code that jumps. The caller has just checked ``target > V``."""
        now = self.mono()
        if from_v is None:
            from_v = self.page.v_mono(now)
        self.stall_flow = False
        self.stall_t0 = None
        self._backoff_i = 0
        self.retry_at = 0
        landing = self._landing(target, label)     # == target unless RGYM_JUMP_OVERSHOOT_US is set
        rows: list[tuple[str, dict]] = []
        reached = [d for d in self.deadlines if d.T <= landing]
        for d in reached:
            if d.hold:
                self._add_hold(d.hold, d.cause, rows=rows)
        if self.window_end is not None and landing >= self.window_end and not self.ended:
            self.ended = True
            self._add_hold("window_end", "window_end", rows=rows)
            rows.append(("end", {}))
        short = self.short_wait_ns                 # near-deadline flow for v = landing
        near_now = short > 0 and any(c.state == WAITING and landing < c.T <= landing + short for c in self.conns.values())
        if near_now:
            self.near_until = now + self.flow_hold_ns
        self.near_flow = near_now or now < self.near_until
        self.unvirt_flow = now < self.unvirt_until
        rate, cause = self.controller()            # post-jump state: one page write per jump
        old = self.page.k
        due = self.page.segment_due(landing, k=rate)
        _, new_base = self.page.rewrite(k=rate, target_vmono_ns=landing, append_segment=due)
        self._after_page_write(due)
        self.rate_cause = cause
        woken = [c for c in self.conns.values() if c.state == WAITING and c.T <= new_base]
        pending = sum(1 for c in self.conns.values() if c.state == WAITING) - len(woken)
        self._bump()
        self.jumps += 1
        self._log("jump", from_vmono_ns=min(from_v, new_base), to_vmono_ns=new_base,
                  to_realtime_iso=iso(new_base + self.page.rt_offset_ns), target=label,
                  woken=[c.waiter() for c in woken], pending=pending, check_ms=round(self._check_ms, 3),
                  checks_since_last_jump=self._checks_since_jump,
                  wall_ms_since_last_jump=round((now - self._last_jump_wall) / 1e6, 3),
                  overshoot_ns=landing - target)
        for ev, row in rows:
            self._log(ev, **row)
        if rate != old:
            self._log("rate", **{"from": list(old), "to": list(rate), "cause": cause})
        self._checks_since_jump = 0
        self._last_jump_wall = now
        self._np_ref = None
        self._reset_tallies()
        wake_now = self.mono()
        for c in woken:
            self._send_wake(c, new_base, wake_now)
        for d in reached:
            self._resolve(d)
        self._serve_and_wake()

    # ==== ack supervision ============================================================================
    def _supervised(self) -> bool:
        return not self.real and self.provider.has_detector

    def _on_ack_timer(self) -> None:
        now = self.mono()
        probe: list[Conn] = []
        for c in list(self.conns.values()):
            if c.state != WAKING:
                continue
            age = now - c.since
            if age >= self.ack_timeout_ns:
                self._log("ack_timeout", waiter=c.waiter(), age_ms=round(age / 1e6, 3), state=None)
                c.state = IDLE
                self._bump()
            elif self._supervised() and now >= c.ack_next:
                probe.append(c)
                c.ack_next = min(now + ACK_EVERY_MS * MS, c.since + self.ack_timeout_ns)
        if probe and not self._ack_probing:
            self._ack_probing = True
            self._spawn(self._ack_probe(probe))
        self._serve_and_wake()

    async def _ack_probe(self, conns: list[Conn]) -> None:
        marks = [(c, c.id, c.since) for c in conns]
        try:
            threads = await self.provider.threads([[c.pid, c.tid] for c in conns])
        except PeerError as e:
            self.peer_error(e.peer, e.detail)
            return
        finally:
            self._ack_probing = False
        states = {(t.get("pid"), t.get("tid")): t.get("state") for t in threads}
        now = self.mono()
        for c, wait_id, since in marks:
            if self.conns.get(c.fd) is not c or c.state != WAKING or c.id != wait_id or c.since != since:
                continue                           # acknowledged or replaced meanwhile
            state = states.get((c.pid, c.tid), "missing")
            age_ms = round((now - since) / 1e6, 3)
            if state in ("missing", "Z", "X"):
                self._drop(c)
            elif state in ("T", "t"):              # stopped: it cannot acknowledge
                self._log("ack_released", waiter=c.waiter(), age_ms=age_ms, state=state)
                c.state = IDLE
                self._bump()
            elif now - since >= ACK_SLOW_MS * MS and not c.ack_slow:
                c.ack_slow = True
                self._log("ack_slow", waiter=c.waiter(), age_ms=age_ms, state=state)
        self._serve_and_wake()

    # ==== stall flow =================================================================================
    def _stall_moot(self) -> bool:
        """True when the stall clock must not run: no jumps to wait for, or time flows anyway."""
        if self.real or self.holds or self.ended or self.model_inflight > 0:
            return True
        rate, _ = self.controller(stall=False)
        if rate[0] >= rate[1]:
            return True
        return self.next_target()[0] is None

    def _on_stall_timer(self) -> None:
        if self.stall_t0 is None or self.stall_flow or self._stall_task is not None:
            return
        if self.mono() - self.stall_t0 < self.stall_ns:
            self._reschedule()
            return
        if self.provider.has_gate:
            # never 1/1 because of a stall while a world request is in flight at the gate
            self._stall_task = self._spawn(self._stall_barrier())
        else:
            self._start_stall_flow()

    async def _stall_barrier(self) -> None:
        t0, jumps = self.stall_t0, self.jumps      # the stall this barrier is asked for
        b = None
        try:
            try:
                b = await self.provider.barrier()
                ok = b.settled and b.inflight == 0
            except PeerError as e:
                self.peer_error(e.peer, e.detail)
                ok = False
        finally:
            self._stall_task = None
        # on_barrier() clears stall_t0 itself when inflight > 0. Any other change means a jump, a
        # hold, a model request or mootness ended this stall while the barrier was out: its answer
        # then says nothing about the present, and must neither start stall flow nor re-arm.
        own_clear = self.stall_t0 is None and b is not None and b.inflight > 0
        if self.jumps != jumps or (self.stall_t0 != t0 and not own_clear):
            self._serve_and_wake()                 # arms the stall timer for a stall_t0 set meanwhile
            return
        if self.stall_flow or self._stall_moot():
            self.stall_t0 = None
            self._serve_and_wake()
        elif not ok:
            self.stall_t0 = self.mono()            # re-armed, no rate change
            self._reschedule()
        else:
            self._start_stall_flow()

    def _start_stall_flow(self) -> None:
        fields = self._no_progress_fields(self.mono())
        self.stall_flow = True
        self.stall_t0 = None
        self._serve_and_wake()                     # the rate becomes 1/1 through the controller
        if self.provider.has_detector:
            self._spawn(self._stall_row(fields))
        else:
            self._log("stall_flow", ps=None, **fields)

    async def _stall_row(self, fields: dict) -> None:
        ps = None
        try:
            ps = await self.provider.ps(threads=True)
        except PeerError as e:
            self.peer_error(e.peer, e.detail)
        self._log("stall_flow", ps=ps, **fields)

    # ==== diagnostics: no_progress, unvirtualized ====================================================
    def _note_scan(self, verdict: Verdict, settled: bool = True) -> list[dict]:
        """Tally the scan's diagnostics. Each new (comm, syscall) among the unregistered timed
        waits that are left after the filtering below gets its `unvirtualized` row. Returns those
        of them that are a wait in progress (a missing or dropped list is empty): threads in a
        timed kernel wait and armed timerfds. A `posix_timer` entry is not one: `/proc/<pid>/timers`
        lists a timer whether it is armed or not and whatever its clock (the shim itself keeps a
        disarmed kernel timer behind every virtual one, and its helper connects only when one is
        armed), so it stays a log row."""
        for r in verdict.ran or ():
            self._tally(self._ran, (r.get("pid"), r.get("tid"), r.get("comm"), r.get("state"), bool(r.get("exempt"))))
        if not verdict.unregistered:
            return []
        # The detector lists every thread it saw in a timed kernel wait, registered waiters included
        # (a registered block-kind waiter sits in a real `ppoll` with its own timeout); they are told
        # apart here by their registration. When a WAIT, CANCEL, WAKE or EOF crossed the scan, the
        # registrations of this instant are not those of the scan's instant, and a waiter whose wait
        # has just ended would be reported as unvirtualized. Such a list is dropped: the next
        # check brings a fresh one (and a check that a protocol event crossed never jumps).
        if not settled:
            return []
        registered = {(c.pid, c.tid) for c in self.conns.values() if c.state != IDLE}
        timer_pids = {c.pid for c in self.conns.values() if proto.kind_class(c.kind) == proto.KIND_TIMER}
        left = []
        for u in verdict.unregistered:
            pid, tid, comm, syscall = u.get("pid"), u.get("tid"), str(u.get("comm")), str(u.get("syscall"))
            if (pid, tid) in registered or (syscall == "posix_timer" and pid in timer_pids):
                continue
            if syscall != "posix_timer":
                left.append(u)
            if (comm, syscall) not in self._unvirtualized and len(self._unvirtualized) < TALLY_KEYS:
                self._unvirtualized.add((comm, syscall))
                self._log("unvirtualized", pid=pid, tid=tid, comm=comm, syscall=syscall)
        return left

    def _reset_tallies(self) -> None:
        self._by_reason.clear()
        self._ran.clear()
        self._gen_events.clear()
        self._scan_ms.clear()
        self._n_checks_row = 0

    def _no_progress_fields(self, now: int, by_reason: dict | None = None) -> dict:
        target, label = self.next_target()
        owner = None
        if label == "waiter":
            owner = next((c.waiter() for c in self.conns.values() if c.state == WAITING and c.T == target), None)
        scans = sorted(self._scan_ms)
        return {
            "target_vmono_ns": target, "target_owner": owner,
            "since_last_jump_s": round((now - self._last_jump_wall) / 1e9, 3),
            "n_checks": self._n_checks_row,
            "by_reason": by_reason if by_reason is not None else {k[0]: n for k, n in self._by_reason.items()},
            "ran_top": [{"pid": k[0], "tid": k[1], "comm": k[2], "state": k[3], "exempt": k[4], "count": n}
                        for k, n in self._ran.most_common(10)],
            "gen_events": [{"op": k[0], "pid": k[1], "tid": k[2], "kind": k[3], "count": n}
                           for k, n in self._gen_events.most_common(10)],
            "waking": [{"pid": c.pid, "tid": c.tid, "kind": proto.kind_name(c.kind),
                        "age_ms": round((now - c.since) / 1e6, 3)} for c in self.conns.values() if c.state == WAKING],
            "holds": sorted(self.holds),
            "gate": self.last_gate,
            "scan_ms": {"p50": round(scans[len(scans) // 2], 3) if scans else None,
                        "max": round(scans[-1], 3) if scans else None},
        }

    def _np_stuck(self) -> bool:
        """A target exists, nothing holds the clock, no model call: jumps are expected (sim only)."""
        return (not self.real and not self.holds and not self.ended and self.model_inflight == 0
                and self.next_target()[0] is not None)

    def _np_interval(self) -> int:
        k_num, k_den = self.page.k
        return NO_PROGRESS_SLOW_NS if k_num < k_den else NO_PROGRESS_FLOW_NS

    def _reschedule_no_progress(self, now: int) -> None:
        if self._np_stuck():
            if self._np_ref is None:
                self._np_ref = now
            self._arm("no_progress", self._np_ref + self._np_interval(), self._on_no_progress_timer)
            return
        self._np_ref = None
        if self.model_inflight > 0 and self.model_since is not None:
            at = max(self.model_since + MODEL_LONG_NS, self._np_model_last + NO_PROGRESS_FLOW_NS)
            self._arm("no_progress", at, self._on_no_progress_timer)
        else:
            self._disarm("no_progress")

    def _on_no_progress_timer(self) -> None:
        now = self.mono()
        if self._np_stuck():
            if self._np_ref is not None and now - self._np_ref >= self._np_interval():
                self._log("no_progress", **self._no_progress_fields(now))
                self._np_ref = now
                self._reset_tallies()
        elif self.model_inflight > 0 and self.model_since is not None:
            if now - self.model_since >= MODEL_LONG_NS and now - self._np_model_last >= NO_PROGRESS_FLOW_NS:
                self._log("no_progress", **self._no_progress_fields(now, {"model_inflight": 1}))
                self._np_model_last = now
        self._serve_and_wake()

    # ==== remaining timers ===========================================================================
    def _on_segment_timer(self) -> None:
        if self.segment_pending:
            self.page.append_segment()             # seals the page record of the last (thinned) page write
            self.segment_pending = False
            self._note_segments_full()
        self._serve_and_wake()

    def _on_reconcile_timer(self) -> None:
        if self.model_inflight > 0 and self.provider.has_gate and self._reconcile_task is None:
            self._reconcile_task = self._spawn(self._reconcile())
        self._serve_and_wake()

    async def _reconcile(self) -> None:
        """The only path that recovers from a lost /model_inflight message: no check runs during a model call."""
        try:
            await self.provider.barrier()          # the pair is applied in on_barrier by the seq rule
        except PeerError as e:
            self.peer_error(e.peer, e.detail)
        finally:
            self._reconcile_task = None

    def _rt_minus_mono(self) -> int:
        best = None
        for _ in range(3):                         # the closest pair of three guards against a descheduled sample
            m1 = self.mono()
            rt = self.clocks.realtime()
            m2 = self.mono()
            if best is None or m2 - m1 < best[0]:
                best = (m2 - m1, rt - (m1 + m2) // 2)
        return best[1]

    def _on_step_timer(self) -> None:
        page = self.page
        if page.last_append_mono_ns != self._step_seen_append:     # reference: the last segment append ...
            self._step_seen_append = page.last_append_mono_ns
            self._step_ref = page.last_append_rt_minus_mono_ns
        off = self._rt_minus_mono()
        delta = off - self._step_ref                               # ... or the last rt_step row
        if abs(delta) > max(2 * self.clocks.tick_ns, STEP_FLOOR_NS):
            if delta > 0:                          # forward step: file stamps must stay on the virtual timeline
                if page.reanchor():                # a new page record from fresh samples, sealed at once
                    self.segment_pending = False
                    self._step_seen_append = page.last_append_mono_ns
                self._note_segments_full()
            self._step_ref = off
            self._log("rt_step", delta_ns=delta)
        self._serve_and_wake()

    # ==== state ======================================================================================
    def state(self) -> dict:
        v, v_rt = self.page.now()
        return {
            "mode": self.cfg.mode, "holds": sorted(self.holds), "ended": self.ended,
            "t_wall_ns": self.clocks.realtime(), "vmono_ns": v, "v_realtime_ns": v_rt, "v_realtime_iso": iso(v_rt),
            "rate": list(self.page.k), "rate_cause": self.rate_cause,
            "rate_tools": list(self.rate_tools), "rate_model": list(self.rate_model),
            "model_inflight": self.model_inflight, "model_seq": self.model_seq,
            "near_flow": self.near_flow, "unvirtualized_flow": self.unvirt_flow, "stall_flow": self.stall_flow,
            "epoch": self.page.epoch, "nsegments": self.page.nsegments, "short_wait_ms": self.cfg.short_wait_ms,
            "start_iso": iso(self.start_realtime_ns), "restored": self.restored is not None,
            "end_iso": None if self.end_ns is None else iso(self.end_ns), "end_slack_s": self.cfg.end_slack_s,
            "unvirtualized": self.cfg.unvirtualized, "jump_overshoot_us": list(self.cfg.jump_overshoot_us),
            "coalesce_short_ms": self.cfg.coalesce_short_ms,
            "generation": self.generation, "log_seq": self.log.seq, "flow_wakes": self.flow_wakes,
            "log_rotations": self.log_rotations,
            "page": {"adopted": self.page.adopted, "repaired": self.page.repaired,
                     "segments_adopted": self.page.adopted_segments},
            "connections": [c.public() for c in self.conns.values()],
            "driver_deadlines": [{"deadline_vmono_ns": d.T, "hold": d.hold} for d in self.deadlines if d.env is None],
            "env_deadlines": [{"env": st.name, "deadline_vmono_ns": None if st.deadline is None else st.deadline.T,
                               "reached_ns": st.reached_ns, "held": st.hold in self.holds,
                               "timer_errors": st.timer_errors}
                              for st in self.env_states.values()],
            "env_hold_timeouts": self.env_hold_timeouts, "env_hold_timeout_s": self.cfg.env_hold_timeout_s,
            "env_timer_errors": self.env_timer_errors,
            "watches": self.watch_list(),
            "quiescence": {"provider": self.provider.name, "last_quiescent": self.last_quiescent,
                           "last_reason": self.last_reason, "checks": self.checks, "jumps": self.jumps},
        }


__all__ = ["ClockConfig", "ClockLog", "ClockService", "ConfigError", "Conn", "HOLD_NAME", "DAY_NS", "NotAfterNow",
           "ProxyPeer", "RestoreError", "parse_rfc3339_ns", "scan_delta_ms"]
