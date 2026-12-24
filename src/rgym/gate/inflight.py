"""In-flight, activity and model in-flight accounting, and the settled barrier.

Everything here runs on the event-loop thread; the counters need no locking.

``SyncedStream`` is the exact accounting of a relayed WebSocket whose environment opted in:
in sim mode, an environment's
101 carrying ``X-RGYM-Stream: sync`` makes each agent frame stay in hand (busy for the barrier) from
the moment the gate receives it until the environment reports it handled (``POST /stream/sync``),
and the opening counts as one such frame. The gate counts the environment's frames it has written
to the agent, so that a sync can wait until they are on the agent's socket. When the environment
makes no progress on a stream for ``stream_sync_timeout_s`` wall seconds (counted from the frame's
receipt, or from the handling of the frame before it, since the environment handles a stream's frames
one at a time), the gate releases every frame of it in hand and logs them once. A write to an agent
that stopped reading is bounded by the same limit (the relay drops that agent, ``slow_consumer``).
"""
from __future__ import annotations

import asyncio
import collections
import logging
from typing import Callable

import aiohttp

log = logging.getLogger("rgym.gate")

BARRIER_MAX_TURNS = 64
NOTIFY_TIMEOUT_S = 1.0
NOTIFY_RETRY_S = 0.1
STREAM_SYNC_TIMEOUT_S = 2.0             # wall seconds: a sync's wait, and an unreported agent frame's time in hand


class Counters:
    """``activity`` is monotone; ``inflight`` is the number of busy agent-facing connections.

    A WebSocket connection is busy only while one of its frames is being handled. The world leg
    (environments' egress) is counted apart, in ``world_inflight``, by the same rule: it is reported in
    ``/stats`` and never enters the barrier, which counts agent-facing work only."""

    def __init__(self) -> None:
        self.activity = 0
        self.handshaking = 0                    # accepted, TLS handshake (or protocol set-up) not finished
        self.conns: set = set()                 # agent-facing protocols; each has an ``rgym_busy()`` method
        self.requests = 0
        self.dns_queries = 0
        self.refused = 0
        self.client_timeouts = 0
        self.world_requests = 0
        self.world_inflight = 0                 # egress exchanges being handled, world-leg frames in hand
        self.ws_open = 0                        # relayed sockets, both legs
        self.alerts = 0
        self.model_inflight = 0
        self.model_seq = 0
        self.on_model_change: Callable[[], None] | None = None

    @property
    def inflight(self) -> int:
        return self.handshaking + sum(1 for c in self.conns if c.rgym_busy())

    def model_enter(self) -> None:
        self.model_inflight += 1
        self._model_changed()

    def model_exit(self) -> None:
        self.model_inflight -= 1
        self._model_changed()

    def _model_changed(self) -> None:
        self.model_seq += 1
        if self.on_model_change is not None:
            self.on_model_change()

    async def barrier(self) -> dict:
        """Yield until ``activity`` is unchanged across two consecutive loop turns (at most 64 turns)."""
        settled = False
        last, same = self.activity, 0
        for _ in range(BARRIER_MAX_TURNS):
            await asyncio.sleep(0)
            if self.activity == last:
                same += 1
                if same >= 2:
                    settled = True
                    break
            else:
                last, same = self.activity, 0
        return {"inflight": self.inflight, "activity": self.activity, "settled": settled,
                "model_inflight": self.model_inflight, "model_seq": self.model_seq}


class SyncedStream:
    """One opted-in relayed WebSocket, named by the ``X-RGYM-Request`` id (``rid``) of its upgrade.

    ``busy`` is the agent connection's frame counter (``GateProtocol.rgym_frame``): every frame in hand
    holds one unit of it. ``on_expire(stream, frames, held_ms)`` is told about frames the gate released
    by itself, ``on_slow(stream)`` about an agent the relay dropped for not reading. Counts are totals
    since the opening, as the environment's are, so a sync is idempotent."""

    def __init__(self, rid: str, conn: str, busy: Callable[[int], None], *, timeout_s: float = STREAM_SYNC_TIMEOUT_S,
                 on_expire: Callable[["SyncedStream", int, float], None] | None = None,
                 on_slow: Callable[["SyncedStream"], None] | None = None, env: str | None = None) -> None:
        self.rid, self.conn, self.env = rid, conn, env
        self.timeout_s = timeout_s
        self.written = 0                        # environment -> agent text and binary frames written to the agent
        self.received = 0                       # agent frames taken in hand, the opening included
        self.expired = 0                        # of those, released by the gate itself
        self.closed = False
        self.slow = False                       # the agent stopped reading and was dropped
        self._busy = busy
        self._on_expire = on_expire
        self._on_slow = on_slow
        self._loop = asyncio.get_running_loop()
        # [seq, wall time received, wall deadline]: only the head has a deadline. The environment handles a
        # stream's frames one at a time, so a frame's limit runs from when the environment can start on it: its
        # receipt when nothing else is in hand, else the moment the frame before it was handled. A burst the
        # environment works through steadily never expires; one that stops progressing for the limit is released
        # whole (every frame behind the stuck one would wait as long)
        self._in_hand: collections.deque[list] = collections.deque()
        self._timer: asyncio.TimerHandle | None = None
        self._waiters: list[tuple[int, asyncio.Future]] = []

    @property
    def in_hand(self) -> int:
        return len(self._in_hand)

    def take(self) -> None:
        """An agent frame (or the opening) is in hand from now until it is reported handled."""
        if self.closed:
            return
        self.received += 1
        now = self._loop.time()
        self._in_hand.append([self.received, now, None if self._in_hand else now + self.timeout_s])
        self._busy(1)
        if self._timer is None:
            self._arm()

    def handled_to(self, n: int) -> int:
        """The environment has handled ``n`` frames in all (the opening counts as 1): release them. The next
        frame's limit starts now."""
        released = 0
        while self._in_hand and self._in_hand[0][0] <= n:
            self._in_hand.popleft()
            self._busy(-1)
            released += 1
        if released:
            if self._in_hand:
                self._in_hand[0][2] = self._loop.time() + self.timeout_s
            self._arm()
        return released

    def wrote(self) -> None:
        """One environment frame is written to the agent's socket."""
        self.written += 1
        if self._waiters:
            keep = []
            for n, fut in self._waiters:
                if n <= self.written:
                    if not fut.done():
                        fut.set_result(True)
                else:
                    keep.append((n, fut))
            self._waiters = keep

    async def wait_written(self, n: int, timeout_s: float) -> bool:
        """True when ``n`` frames are written to the agent (or the stream closed) within ``timeout_s``."""
        if self.closed or self.written >= n:
            return True
        if timeout_s <= 0:
            return False
        fut = self._loop.create_future()
        self._waiters.append((n, fut))
        try:
            return await asyncio.wait_for(fut, timeout_s)
        except asyncio.TimeoutError:
            return self.closed or self.written >= n
        finally:
            self._waiters = [(k, f) for k, f in self._waiters if f is not fut]

    def slow_consumer(self) -> None:
        """A write to the agent blocked for ``timeout_s``: the relay drops the agent's socket (reported once).
        The stream is closed from here on, so a sync naming it answers at once."""
        if self.slow:
            return
        self.slow = True
        if self._on_slow is not None:
            try:
                self._on_slow(self)
            except Exception:
                log.exception("stream %s: slow consumer not logged", self.rid)
        self.close()

    def close(self) -> None:
        """The relay ended: nothing stays in hand, and every waiting sync is answered."""
        if self.closed:
            return
        self.closed = True
        while self._in_hand:
            self._in_hand.popleft()
            self._busy(-1)
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        for _, fut in self._waiters:
            if not fut.done():
                fut.set_result(True)
        self._waiters = []

    def _arm(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._in_hand and not self.closed:
            delay = max(0.0, self._in_hand[0][2] - self._loop.time())
            self._timer = self._loop.call_later(delay, self._expire)

    def _expire(self) -> None:
        """The head frame's limit passed with no progress: every frame in hand is released and logged once."""
        self._timer = None
        now = self._loop.time()
        n, held = 0, 0.0
        if self._in_hand and self._in_hand[0][2] <= now:
            while self._in_hand:
                _, received, _ = self._in_hand.popleft()
                self._busy(-1)
                held = max(held, now - received)
                n += 1
        if n:
            self.expired += n
            if self._on_expire is not None:
                try:
                    self._on_expire(self, n, round(held * 1000, 3))
                except Exception:
                    log.exception("stream %s: expiry not logged", self.rid)
        self._arm()


class ModelNotifier:
    """Single sender task that delivers the latest ``{count, seq}`` to the clock.

    Level-based: a pair that has been superseded is never sent. The request path only calls
    ``kick()`` and never waits for the clock.
    """

    def __init__(self, counters: Counters, clock_url: str) -> None:
        self._c = counters
        self._url = clock_url.rstrip("/") + "/model_inflight"
        self._event = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._session: aiohttp.ClientSession | None = None
        self.delivered_seq = 0

    def start(self) -> None:
        self._session = aiohttp.ClientSession(trust_env=False, cookie_jar=aiohttp.DummyCookieJar(),
                                              timeout=aiohttp.ClientTimeout(total=NOTIFY_TIMEOUT_S))
        self._c.on_model_change = self.kick
        self._task = asyncio.get_running_loop().create_task(self._run())

    def kick(self) -> None:
        self._event.set()

    async def _run(self) -> None:
        assert self._session is not None
        while True:
            await self._event.wait()
            self._event.clear()
            while self.delivered_seq < self._c.model_seq:
                count, seq = self._c.model_inflight, self._c.model_seq      # always the latest pair
                try:
                    async with self._session.post(self._url, json={"count": count, "seq": seq}) as r:
                        await r.read()
                        if r.status != 200:
                            raise aiohttp.ClientError(f"status {r.status}")
                    self.delivered_seq = seq
                except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
                    log.debug("model_inflight not delivered: %r", e)
                    await asyncio.sleep(NOTIFY_RETRY_S)

    async def close(self) -> None:
        self._c.on_model_change = None
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        if self._session is not None:
            await self._session.close()
