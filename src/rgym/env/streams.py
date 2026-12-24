"""Timers and streams on virtual time: the environment side of server push.

An environment that sends something at a time of its own choosing (a feed on a WebSocket) uses two helpers,
reached through its `Environment` (src/rgym/env/runtime.py), and knows nothing of the clock:

    env.timers     Timers: callbacks at virtual realtime nanoseconds
    env.streams    StreamHub: the agent's WebSockets, served by the environment itself
    env.now_ns()   virtual realtime now (the clock's page), nanoseconds since the epoch

The shape of a feed:

    from rgym.env import streams

    class Feed(Environment):
        timer = None

        async def authored(self, req):
            if streams.is_upgrade(req):
                return await self.streams.serve(req, on_message=self.on_message, on_close=self.on_close)
            ...

        async def on_message(self, stream, data):         # one agent frame; serial per stream
            stream.state["filter"] = json.loads(data)
            await stream.send_json({"type": "subscribed"})
            self.arm()                                     # a timer set here is registered before the reply's sync

        def arm(self):                                     # one timer: the next item any subscriber should get
            t = self.index.next_time_after(self.now_ns(), ...)
            self.timer = self.timers.replace(self.timer, t, self.fire)

        async def fire(self, now_ns):                      # runs while virtual time stands at now_ns
            try:
                for s in self.streams.open():
                    flt = s.state.get("filter")
                    if flt is None:                        # open, not subscribed yet
                        continue
                    for item in self.index.between(s.state.get("sent", 0), now_ns, flt):
                        await s.send_json(item)
                    s.state["sent"] = now_ns
            finally:
                self.arm()                                 # re-armed even when something above raised

**Timers.** `call_at(t_ns, cb)` returns a handle (`cancel()`); `replace(handle, t_ns, cb)` cancels a handle (or
None) and sets a new timer (None: none); `await sleep_until(t_ns)`. A time is an int in [0, 2**62) nanoseconds,
the clock's range (ValueError otherwise, so a unit slip fails where it is made). A callback gets the virtual
realtime of its stop and may be a coroutine; it runs to completion, in time order (ties: in the order the
timers were set), never before virtual now has reached its time. A timer whose time has passed runs at once. A
callback that raises is counted (`env.timers.errors`), logged (`timer_error`) and reported to the clock, whose
log gets an `env_timer_error` row; the next callback still runs, but a timer the raising one meant to set is
never set, so a feed re-arms in a `finally`. A CancelledError from inside a callback (it awaited something
cancelled elsewhere, a reply future dropped on a stream's close, say) is such an error; only a cancellation of the
task running the callbacks (the environment shutting down) ends them. The loop task itself never dies silently: a
failure is logged (`timer_loop_error`, `env.timers.loop_errors`) and the loop starts again after a short pause.

**Sim, with RGYM_CLOCK** (the clock's control API; the driver sets it): the earliest pending timer is the
environment's one deadline at the clock (`POST /env_deadline`). The clock lands on it exactly and holds
(hold `env-<name>`); a long poll (`POST /env_wait`) learns it. The runtime then runs every callback due by that
instant, confirms with the gate that every frame written since the last confirmation is on the agent's socket
(`POST <RGYM_GATE_CONTROL>/stream/sync`), and releases the hold while registering its next timer, in one call.
A stop still running after STOP_REGISTER_S (1 s, wall; sends to slow consumers, a slow callback) also registers,
from then on, each timer set during it as soon as it is set (no release), so a stop that outlives the clock's hold
lease still has its next instant at the clock; a stop of the usual few milliseconds makes no such call.
At start-up (`Timers.start`, from `Environment.startup`) one call clears whatever deadline and hold a previous
process of this environment left at the clock (a restart), and registers a timer set before the server ran.
Otherwise, with no timer pending, nothing is registered and no call is made.

**Real mode, or no RGYM_CLOCK:** timers fire on asyncio, at their time on the page clock (real mode: the wall
clock; sim without a clock, in tests: rechecked at least every second). No gate call is made, and no clock
call but one that reports a callback that raised (real mode with RGYM_CLOCK). Real-mode work that recurs (a live
source polled every minute) runs on these timers too, never on a sleep loop of its own.

**Streams.** `await env.streams.serve(req, on_message=..., on_open=None, on_close=None, protocols=())` accepts
the agent's socket and returns the response, as a hook's result. The socket has no compression, no aiohttp
heartbeat and no receive timeout; pings are answered. Handlers get the `Stream`, and `on_message` also the
frame's data (str or bytes); they run one at a time per stream, each to completion. `Stream.send_json(obj)`,
`send_str(text)` and `send_bytes(data)` count the frames written and return False, never raising, when the
stream has closed (a feed's loop over its streams goes on); a peer that takes no bytes for SEND_TIMEOUT_S
wall seconds is dropped as a slow consumer (`stream_slow_consumer`). `stream.state` is the environment's own
per-stream dict; `env.streams.open()` lists the open streams. A handler that raises closes the socket with
1011 and is logged; nothing escapes `serve`.
In sim with RGYM_GATE_CONTROL set (the driver always sets it) the 101 carries `X-RGYM-Stream: sync` (the gate
strips it): the gate then keeps each agent frame in hand until this runtime reports it handled. Without the
gate's control API the header is left out, so no frame waits for a report that never comes.
After the opening and after each frame, once the handler has returned, a timer the handler set that is already
due runs, the earliest timer is registered with the clock, and the gate is told how many frames this stream has handled
(the opening counts as one) and how many each stream has written; the next frame is read after the gate's
answer. Frames written by timer callbacks are confirmed by the stop.

**Every step the agent causes settles the same way** (`settle`, in sim): the end of an HTTP request whose hook
set a timer or wrote to a stream (an order handler arming a fill push, say) registers the earliest timer with the
clock and has the gate confirm the frames before the response leaves; a stream's `on_close` is followed by the
same. So no response or close reaches the agent while a timer it caused is unregistered or a frame it caused is
unconfirmed. A timer the step itself set that is already due (a subscription's backlog)
runs in the step, before its sync, so the step waits for that callback as for its own handler code (a
WebSocket's steps are its opening, each frame and its close; the upgrade request's own end runs none). No other
callback ever holds up an agent request: a due timer the step did not set is left to the clock's stop (it is
registered at or before the clock's now, so the clock holds at once and a stop delivers it at that instant), and
while any run of callbacks is in progress or waiting to start, the step runs none at all (that run, or the stop,
picks them up). A timer that is not due costs no lock and, when the clock already has it, no call. From inside a
callback `settle` leaves the timers to the stop in progress (its final call registers them) and only syncs the
streams. A hook that prepares and writes its own `StreamResponse` (a streamed body, such as server-sent events or a
long poll) sends its head before the step settles: nothing built does, and a later helper for those must settle
such a response before its head goes out.

**Rules** (src/rgym/env/conformance.py checks the first two: `assert_no_wall_timers`, `assert_stream_synced`):
- No wall-clock timer while serving in sim: no `asyncio.sleep`, `call_later` or timeout for anything an agent
  can observe, no aiohttp heartbeat. A server ping, a long-poll timeout or a delayed message is a timer here.
- Every WebSocket an environment serves itself goes through `StreamHub.serve`.
- A handler never waits for virtual time to pass (its frame holds the clock): it sets a timer and returns.
- A timer callback never waits for a later instant either: it holds the current one, so nothing later can come
  while it waits. `sleep_until` (or `run_due`) called from inside a callback raises RuntimeError (a timer_error)
  instead of stalling every later timer; a callback sets the next timer and returns. Awaiting anything else that
  only a later timer resolves stalls the same way and is not prevented; a callback still running after
  SLOW_CALLBACK_S wall seconds is logged (`timer_slow`, and again with `held_s` when it ends), next to the
  clock's own `env_hold_timeout`. Agent requests and stream handlers are not held up by it (unless it is a due
  timer the step itself set, above).
- `sleep_until` suits a separate task that writes right after it wakes; the stop waits for writes that follow
  at once, but only a callback's writes are confirmed exactly.

Failures: a gate that cannot confirm within its limit is logged (`push_unconfirmed`) and the
clock is released anyway, the frame staying in the socket; a failed long poll re-registers the earliest timer
(a restarted clock: its `/env_wait` answers at once that it holds no deadline); the clock drops a hold the
environment never releases; a restarted environment clears its old deadline at start-up. No stream state is in
`/rgym/snapshot`: clients reconnect after a restore.
"""
from __future__ import annotations

import asyncio
import heapq
import inspect
import json
import logging
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterable

import aiohttp
from aiohttp import WSMsgType, web

from rgym.clock.service import MAX_ABS_NS     # the instants the clock accepts: 0 <= t < 2**62 ns
from . import runtime as _rt                # attributes are read at call time (runtime imports this module)

__all__ = ["PAGE_PATH", "STREAM_HEADER", "Stream", "StreamHub", "TimerHandle", "Timers", "is_upgrade", "settle"]

log = logging.getLogger("rgym.env")

PAGE_PATH = "/run/vtime/now"                # the clock's page, mounted read-only in every environment
STREAM_HEADER = "X-RGYM-Stream"               # on the 101 in sim: "sync"
WAIT_POLL_S = 30.0                          # one /env_wait long poll (the clock allows 60)
CALL_TIMEOUT_S = 10.0                       # a clock or gate call, the long poll's own wait excluded
START_TIMEOUT_S = 2.0                       # the start-up call that clears a previous process's deadline
RETRY_S = (0.05, 1.0)                       # a failed clock call: first pause, cap (framework retries)
CLOCK_ATTEMPTS = 3                          # /env_deadline attempts before the loop's own retry takes over
SYNC_ROUNDS = 3                             # syncs after a stop while writes keep arriving
SEND_TIMEOUT_S = 2.0                        # a frame the agent's side takes no bytes of for this long (wall): dropped
FALLBACK_CHECK_S = 1.0                      # sim without a clock: a pending timer is rechecked this often
SLOW_CALLBACK_S = 5.0                       # a callback still running after this long (wall) is logged: the
                                            # clock's default env hold lease (RGYM_ENV_HOLD_TIMEOUT_S); a log only
STOP_REGISTER_S = 1.0                       # a stop still running after this long (wall) registers the timers set
                                            # during it at once: a failure guard, under the clock's 5 s hold lease
_DUE_YIELDS = 3                             # loop turns given to woken sleepers before a stop's sync

Callback = Callable[[int], Any]             # (now_ns) -> None or an awaitable


def is_upgrade(req: web.BaseRequest) -> bool:
    """A WebSocket upgrade request."""
    return req.headers.get("Upgrade", "").strip().lower() == "websocket"


def _row(name: str, event: str, **fields: Any) -> None:
    log.info("%s", json.dumps({"env": name, "event": event, **fields}, separators=(",", ":"), default=str))


def _cancelling() -> bool:
    """The running task itself is being cancelled (a CancelledError then propagates). A CancelledError raised
    while it is not (code awaited a future or task cancelled elsewhere) is an ordinary failure of that code."""
    try:
        task = asyncio.current_task()
    except RuntimeError:
        return False
    return task is not None and task.cancelling() > 0


def _session() -> aiohttp.ClientSession:
    return aiohttp.ClientSession(trust_env=False, cookie_jar=aiohttp.DummyCookieJar(),
                                 connector=aiohttp.TCPConnector(limit=8, use_dns_cache=False))


# ------------------------------------------------------------------ timers

class TimerHandle:
    """One timer. Ordered by (time, order of setting)."""
    __slots__ = ("t_ns", "seq", "callback", "cancelled", "done", "_timers")

    def __init__(self, t_ns: int, seq: int, callback: Callback, timers: "Timers") -> None:
        self.t_ns, self.seq, self.callback, self._timers = t_ns, seq, callback, timers
        self.cancelled = self.done = False

    def __lt__(self, other: "TimerHandle") -> bool:
        return (self.t_ns, self.seq) < (other.t_ns, other.seq)

    @property
    def pending(self) -> bool:
        return not (self.cancelled or self.done)

    def cancel(self) -> None:
        if self.pending:
            self.cancelled = True
            self._timers._changed()

    def __repr__(self) -> str:
        state = "done" if self.done else "cancelled" if self.cancelled else "pending"
        return f"<TimerHandle t_ns={self.t_ns} {state}>"


class Timers:
    """An environment's timers on virtual realtime nanoseconds (module docstring).

    ``now_ns`` replaces the page (tests); ``after_stop`` is awaited after a stop's callbacks and before the
    release (the stream hub's sync)."""

    def __init__(self, *, name: str, mode: str, clock_url: str | None = None,
                 now_ns: Callable[[], int] | None = None, page_path: str | Path = PAGE_PATH,
                 after_stop: Callable[[], Awaitable[Any]] | None = None) -> None:
        self.name, self.mode = name, mode
        self.clock_url = clock_url.rstrip("/") if clock_url else None
        self.after_stop = after_stop
        self._now = now_ns
        self._page_path = Path(page_path)
        self._reader: Any = None
        self._no_page = False
        self._heap: list[TimerHandle] = []
        self._seq = 0
        self._registered: int | None = None        # the instant the clock holds as our deadline
        self._release_owed = False                 # a release that failed: the next /env_deadline carries it
        self._clock_lock = asyncio.Lock()          # /env_deadline calls, one at a time, in order
        self._run_lock = asyncio.Lock()            # callbacks, one at a time, in time order
        self._stop_lock = asyncio.Lock()           # one stop at a time: a release never overtakes a sync
        self._stopping = False
        self._stop_overdue = False                 # the stop has run STOP_REGISTER_S: timers set now register at once
        self._runs = 0                             # run_due calls entered (running or waiting for the run lock)
        # sim: a deadline and hold a previous process of this environment may have left at the clock (a
        # restart); the first /env_deadline that reaches the clock carries release, then this is False
        self._stale = self.synced
        self._cb_task: asyncio.Task | None = None  # the task running a callback (sleep_until refuses it)
        self._kick = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._flush_task: asyncio.Task | None = None
        self._stop_task: asyncio.Task | None = None
        self._http: aiohttp.ClientSession | None = None
        self.closed = False
        self.stops = 0                             # instants delivered under a clock hold
        self.fired = 0                             # callbacks run
        self.errors = 0                            # callbacks that raised (reported to the clock)
        self.slow = 0                              # callbacks that ran past SLOW_CALLBACK_S (logged `timer_slow`)
        self.loop_errors = 0                       # failures of the loop task itself (logged `timer_loop_error`)
        self._errors_sent = 0                      # the count the clock has
        self._report_task: asyncio.Task | None = None

    @property
    def synced(self) -> bool:
        """Sim with a clock: timers are the clock's deadlines (else asyncio on the page clock)."""
        return self.mode == "sim" and self.clock_url is not None

    # ---- the public interface

    def now_ns(self) -> int:
        """Virtual realtime now: the clock's page (in real mode without one, the wall clock)."""
        if self._now is not None:
            return int(self._now())
        if self._reader is None and not self._no_page:
            from rgym.clock.page import PageError, PageReader
            try:
                self._reader = PageReader(self._page_path)
            except (OSError, PageError) as e:
                if self.mode != "real":
                    raise RuntimeError(f"{self.name}: the clock's page {self._page_path} is unreadable: {e}") from None
                self._no_page = True
        if self._reader is None:
            return time.time_ns()                  # real mode only: the page and the wall agree there
        return self._reader.now()[1]

    def call_at(self, t_ns: int, callback: Callback) -> TimerHandle:
        """Run ``callback(now_ns)`` once virtual now has reached ``t_ns``."""
        if isinstance(t_ns, bool) or not isinstance(t_ns, int):
            raise TypeError(f"t_ns must be an integer (nanoseconds), not {t_ns!r}")
        if not 0 <= t_ns < MAX_ABS_NS:            # the clock refuses it (400), which would wedge every later timer
            raise ValueError(f"t_ns must be nanoseconds since the epoch in [0, 2**62), not {t_ns}")
        if self.closed:
            raise RuntimeError(f"{self.name}: timers are closed")
        self._seq += 1
        h = TimerHandle(t_ns, self._seq, callback, self)
        heapq.heappush(self._heap, h)
        self._changed()
        return h

    def replace(self, handle: TimerHandle | None, t_ns: int | None, callback: Callback) -> TimerHandle | None:
        """Cancel ``handle`` (if any) and set a timer at ``t_ns`` (None: no new timer)."""
        if handle is not None:
            handle.cancel()
        return None if t_ns is None else self.call_at(t_ns, callback)

    async def sleep_until(self, t_ns: int) -> int:
        """Wait until virtual now has reached ``t_ns``; returns the instant it woke at. Never from inside a
        timer callback (RuntimeError): the callback holds its instant, so no later one can come."""
        if self.in_callback():
            raise RuntimeError(f"{self.name}: a timer callback cannot wait for a later instant; it holds the "
                               "current one. Set a timer for the later work and return")
        fut = asyncio.get_running_loop().create_future()
        h = self.call_at(t_ns, lambda now: None if fut.done() else fut.set_result(now))
        try:
            return await fut
        finally:
            h.cancel()

    def pending(self) -> int:
        return sum(1 for h in self._heap if h.pending)

    def earliest(self) -> int | None:
        """The time of the earliest pending timer."""
        heap = self._heap
        while heap and not heap[0].pending:
            heapq.heappop(heap)
        return heap[0].t_ns if heap else None

    def in_callback(self) -> bool:
        """True in the task that is running a timer callback (sleep_until and run_due refuse it)."""
        try:
            return self._cb_task is not None and asyncio.current_task() is self._cb_task
        except RuntimeError:                       # no running loop
            return False

    @property
    def running(self) -> bool:
        """Callbacks are being run, or a run is waiting to start (a stop's, or a step's own due timers)."""
        return self._runs > 0

    @property
    def seq(self) -> int:
        """The count of timers set so far: a step's mark (``settle(..., since=timers.seq)``)."""
        return self._seq

    def due(self, after: int | None = None) -> bool:
        """A pending timer has reached virtual now (with ``after``: one set after that mark)."""
        if after is None:
            t = self.earliest()
            return t is not None and t <= self.now_ns()
        now = self.now_ns()
        return any(h.pending and h.seq > after and h.t_ns <= now for h in self._heap)

    def _next_due(self, now_ns: int, after: int | None) -> TimerHandle | None:
        if after is None:
            t = self.earliest()
            return None if t is None or t > now_ns else heapq.heappop(self._heap)
        best = None                                # left in the heap, marked done: earliest() drops it later
        for h in self._heap:
            if h.pending and h.seq > after and h.t_ns <= now_ns and (best is None or h < best):
                best = h
        return best

    async def run_due(self, now_ns: int, *, after: int | None = None) -> int:
        """Run every pending callback due at or before ``now_ns`` (those it sets included), in order; with
        ``after``, only those set after that mark (``seq``), every other one being left to the clock's stop.
        Never from inside a callback (RuntimeError): the run in progress already picks up what is due."""
        if self.in_callback():
            raise RuntimeError(f"{self.name}: run_due called from inside a timer callback; the callbacks due are "
                               "already being run")
        n = 0
        self._runs += 1                            # before the lock: a run waiting for it counts as running
        try:
            async with self._run_lock:
                while True:
                    h = self._next_due(now_ns, after)
                    if h is None:
                        return n
                    h.done = True
                    n += 1
                    self.fired += 1
                    self._cb_task = asyncio.current_task()
                    wall0 = time.monotonic()       # a failure log only, never a timing of anything served
                    watch = asyncio.get_running_loop().call_later(SLOW_CALLBACK_S, self._slow, h.t_ns)
                    try:
                        r = h.callback(now_ns)
                        if inspect.isawaitable(r):
                            await r
                    except asyncio.CancelledError as e:
                        if _cancelling():          # this task is cancelled (shut-down): the run ends
                            raise
                        self._failed(h, e)         # the callback awaited something cancelled elsewhere
                    except Exception as e:         # a callback's bug: counted, logged, the next one still runs
                        self._failed(h, e)
                    finally:
                        self._cb_task = None
                        watch.cancel()
                        held = time.monotonic() - wall0
                        if held >= SLOW_CALLBACK_S:
                            _row(self.name, "timer_slow", t_ns=h.t_ns, held_s=round(held, 3), done=True)
        finally:
            self._runs -= 1

    def _failed(self, h: TimerHandle, e: BaseException) -> None:
        """A callback raised (called in its except block): counted, logged, reported with the next clock call."""
        self.errors += 1
        log.exception("%s: timer callback failed", self.name)
        _row(self.name, "timer_error", t_ns=h.t_ns, error=f"{type(e).__name__}: {e}"[:300], errors=self.errors)

    def _slow(self, t_ns: int) -> None:
        """A callback has run SLOW_CALLBACK_S (wall) and is still running: its stop holds the clock until the
        clock's lease drops it (`env_hold_timeout`); this row says which timer did it."""
        self.slow += 1
        _row(self.name, "timer_slow", t_ns=t_ns, held_s=SLOW_CALLBACK_S, done=False, slow=self.slow)

    async def start(self) -> None:
        """At the environment's start-up, in its event loop (``Environment.startup``). Sim with a clock: one
        call clears whatever deadline and hold a previous process of this environment left at the clock (a
        restart) and registers the earliest timer, set before the server ran; a clock that does not answer
        within START_TIMEOUT_S leaves that to the next registration. Then the loop task runs."""
        if self.closed:
            return
        if self.synced and self._stale:
            async with self._clock_lock:
                if self._stale:
                    target = self.earliest()
                    if await self._deadline(target, release=True, attempts=1, timeout_s=START_TIMEOUT_S) is not None:
                        self._registered, self._stale = target, False
        self._ensure_task()
        self._kick.set()

    async def flush(self) -> None:
        """Sim with a clock: make the clock's deadline the earliest pending timer (or none). The stream helper
        awaits this after every handler, before the handler's sync (``settle``)."""
        if not self.synced or self.closed:
            return
        self._ensure_task()
        ans: dict | None = None
        async with self._clock_lock:
            for _ in range(8):                     # timers set while a call was out: register the newest earliest
                target = self.earliest()
                # during a stop the hold is the stop's, released by its final call only: never from here
                release = (self._release_owed or self._stale) and not self._stopping
                if target == self._registered and not release and self.errors == self._errors_sent:
                    break
                ans = await self._deadline(target, release=release)
                if ans is None:
                    return
                self._registered = target
                if release:
                    self._release_owed = self._stale = False
                self._kick.set()
        if ans is None:
            return
        holds = ans.get("holds") or ()
        if self.hold_name in holds and not self._stopping and isinstance(ans.get("now_ns"), int):
            # the clock reached our deadline and holds for us, and this call ended its reached state before
            # the long poll saw it: deliver that instant now rather than leave the hold to its lease
            if self._stop_task is None or self._stop_task.done():
                self._stop_task = asyncio.get_running_loop().create_task(self._stop({"now_ns": ans["now_ns"]}))

    @property
    def hold_name(self) -> str:
        return "env-" + self.name

    async def close(self) -> None:
        """Stop the loops; a deadline still registered is cleared and the hold released (best effort)."""
        if self.closed:
            return
        self.closed = True
        tasks = [t for t in (self._task, self._flush_task, self._stop_task, self._report_task)
                 if t is not None and not t.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self.synced and (self._registered is not None or self._release_owed):
            await self._deadline(None, release=True, attempts=1)
        if self._http is not None:
            await self._http.close()
        if self._reader is not None:
            self._reader.close()

    # ---- internals

    def _changed(self) -> None:
        """The set of pending timers changed: wake the loop, and (sim) register the new earliest soon."""
        if self.closed:
            return
        loop = self._ensure_task()
        if loop is None:                           # set before the server runs: registered by start()
            return
        self._kick.set()
        # during a stop the stop's own final call registers the earliest timer while it releases (one call per
        # instant); a step's settle() still flushes explicitly, and the stop re-checks at its end.
        # A stop that has run STOP_REGISTER_S is overdue: its timers register at once, as outside a stop, so the
        # clock has the next instant even if its lease drops the hold before the stop ends
        if self.synced and (not self._stopping or self._stop_overdue) and \
                (self._flush_task is None or self._flush_task.done()) and self.earliest() != self._registered:
            self._flush_task = loop.create_task(self.flush())

    def _ensure_task(self) -> asyncio.AbstractEventLoop | None:
        """The loop task (sim with a clock: the long poll; else the local timer loop) runs; None outside a loop."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        if not self.closed and (self._task is None or self._task.done()):
            self._task = loop.create_task(self._loop())
        return loop

    async def _loop(self) -> None:
        """The loop task: the long poll (sim with a clock) or the local timer loop. It never dies silently: a
        failure is logged (`timer_loop_error`) and the loop starts again after a pause (a failure guard)."""
        pause = RETRY_S[0]
        while not self.closed:
            try:
                await (self._sim_loop() if self.synced else self._local_loop())
                return                             # closed
            except asyncio.CancelledError as e:
                if _cancelling():                  # close() cancels the task
                    raise
                error: BaseException = e
                log.exception("%s: the timer loop failed", self.name)
            except Exception as e:
                error = e
                log.exception("%s: the timer loop failed", self.name)
            self.loop_errors += 1
            _row(self.name, "timer_loop_error", error=f"{type(error).__name__}: {error}"[:300],
                 loop_errors=self.loop_errors)
            await asyncio.sleep(pause)
            pause = min(pause * 2, RETRY_S[1])

    def _report_errors(self) -> None:
        """Real mode (or sim without a deadline call due): tell the clock of callbacks that raised, so they
        show in its log. One call per increase, in the background; nothing without a clock."""
        if self.clock_url is None or self.closed or self.errors == self._errors_sent:
            return
        if self._report_task is not None and not self._report_task.done():
            return

        async def report() -> None:
            async with self._clock_lock:
                if self.errors != self._errors_sent:
                    await self._call("/env_deadline", {"env": self.name, "at_ns": None, "release": False,
                                                       "errors": self.errors}, CALL_TIMEOUT_S)
                    self._errors_sent = self.errors     # best effort: a lost report is not retried
        try:
            self._report_task = asyncio.get_running_loop().create_task(report())
        except RuntimeError:
            pass

    async def _call(self, path: str, body: dict, timeout_s: float) -> dict | None:
        if self._http is None:
            self._http = _session()
        try:
            async with self._http.post(self.clock_url + path, json=body,
                                       timeout=aiohttp.ClientTimeout(total=timeout_s)) as r:
                data = await r.json(content_type=None)
                if r.status != 200 or not isinstance(data, dict):
                    raise aiohttp.ClientError(f"status {r.status}: {data!r}"[:300])
                return data
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as e:
            _row(self.name, "clock_error", path=path, error=f"{type(e).__name__}: {e}"[:300])
            return None

    async def _deadline(self, at_ns: int | None, *, release: bool, attempts: int = CLOCK_ATTEMPTS,
                        timeout_s: float = CALL_TIMEOUT_S) -> dict | None:
        """``POST /env_deadline`` (with the count of callbacks that raised); the clock's answer, or None when
        it could not be reached."""
        pause = RETRY_S[0]
        for i in range(attempts):
            errors = self.errors
            ans = await self._call("/env_deadline", {"env": self.name, "at_ns": at_ns, "release": release,
                                                     "errors": errors}, timeout_s)
            if ans is not None:
                self._errors_sent = max(self._errors_sent, errors)
                return ans
            if i + 1 < attempts:
                await asyncio.sleep(pause)
                pause = min(pause * 2, RETRY_S[1])
        return None

    async def _sim_loop(self) -> None:
        """Sim with a clock: long-poll the clock while a deadline is registered; deliver each instant."""
        pause = RETRY_S[0]
        while not self.closed:
            if self._registered is None or self._release_owed:
                await self.flush()                 # nothing registered yet, the clock lost it, or a release is owed
                if self._registered is None or self._release_owed:
                    if self.earliest() is None and not self._release_owed:
                        self._kick.clear()
                        if self.earliest() is None:
                            await self._kick.wait()
                    else:                          # the clock did not answer: try again shortly
                        await asyncio.sleep(pause)
                        pause = min(pause * 2, RETRY_S[1])
                    continue
            ans = await self._call("/env_wait", {"env": self.name, "timeout_s": WAIT_POLL_S},
                                   WAIT_POLL_S + CALL_TIMEOUT_S)
            if ans is None:                        # a restarted clock knows nothing of us: register again
                self._registered = None
                await asyncio.sleep(pause)
                pause = min(pause * 2, RETRY_S[1])
                continue
            pause = RETRY_S[0]
            if ans.get("reached"):
                await self._stop(ans)
            elif ans.get("at_ns") != self._registered:
                self._registered = None

    async def _stop(self, ans: dict) -> None:
        """One instant under the clock's hold: callbacks, the gate's confirmation, then release + next."""
        now = ans.get("now_ns") if isinstance(ans.get("now_ns"), int) else ans.get("at_ns")
        async with self._stop_lock:
            self._stopping, self._stop_overdue = True, False
            self.stops += 1
            overdue = asyncio.get_running_loop().call_later(STOP_REGISTER_S, self._overdue)
            try:
                if isinstance(now, int):
                    await self.run_due(now)
                for _ in range(_DUE_YIELDS):       # sleepers woken above take their next step
                    await asyncio.sleep(0)
                if self.after_stop is not None:
                    try:
                        await self.after_stop()
                    except Exception:
                        log.exception("%s: the stop's sync failed", self.name)
            finally:
                overdue.cancel()
                async with self._clock_lock:
                    target = self.earliest()
                    ok = await self._deadline(target, release=True) is not None
                    self._registered = target if ok else None
                    self._release_owed = not ok
                    if ok:
                        self._stale = False
                self._stopping = self._stop_overdue = False
                if ok:
                    self._changed()                # a timer set while the release was out is registered now
                else:
                    self._kick.set()               # the loop carries the release with its next registration

    def _overdue(self) -> None:
        """The stop has run STOP_REGISTER_S wall seconds (a failure guard, never a timing of anything served):
        from now on a timer set during it is registered at once, without a release, and so is one set already."""
        if self._stopping and not self.closed:
            self._stop_overdue = True
            self._changed()

    async def _local_loop(self) -> None:
        """Real mode, or sim without a clock: asyncio on the page clock."""
        while not self.closed:
            t = self.earliest()
            if t is None:
                self._kick.clear()
                await self._kick.wait()
                continue
            try:
                now = self.now_ns()
            except RuntimeError as e:              # sim without a page: nothing can be timed
                _row(self.name, "timer_error", error=str(e)[:300])
                self._kick.clear()
                await self._kick.wait()
                continue
            if t <= now:
                await self.run_due(now)
                self._report_errors()
                continue
            self._kick.clear()
            try:
                await asyncio.wait_for(self._kick.wait(), self._delay_s(t, now))
            except asyncio.TimeoutError:
                pass

    def _delay_s(self, t_ns: int, now_ns: int) -> float:
        d = (t_ns - now_ns) / 1e9
        if self.mode == "real":
            return d
        if self._reader is not None:               # sim without a clock: through the page's rate, rechecked
            page = self._reader.snapshot()
            d = d * page.k_den / page.k_num if page.k_num else FALLBACK_CHECK_S
        return min(d, FALLBACK_CHECK_S)


# ------------------------------------------------------------------ streams

class Stream:
    """One agent WebSocket served by the environment. ``state`` is the environment's own per-stream data."""

    def __init__(self, hub: "StreamHub", req: web.Request, ctx: Any, ws: web.WebSocketResponse) -> None:
        self.hub, self.req, self.ctx, self.ws = hub, req, ctx, ws
        self.rid: str = ctx.rid or f"local-{id(self):x}"
        self.written = 0                           # text and binary frames written to the agent
        self.confirmed = 0                         # of those, reported to the gate
        self.handled = 0                           # the opening and the agent frames handled
        self.state: dict[str, Any] = {}
        self._dropped = False                      # aborted as a slow consumer

    @property
    def closed(self) -> bool:
        return self.ws.closed or self._dropped

    async def send_str(self, data: str) -> bool:
        """Write one text frame; False (and nothing raised) when the stream is closed or was just dropped."""
        return await self._send(self.ws.send_str, data)

    async def send_bytes(self, data: bytes) -> bool:
        return await self._send(self.ws.send_bytes, data)

    async def send_json(self, obj: Any, *, dumps: Callable[[Any], str] | None = None) -> bool:
        text = dumps(obj) if dumps is not None else json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
        return await self.send_str(text)

    async def close(self, code: int = 1000, message: bytes = b"") -> None:
        if not self.ws.closed:
            await self.ws.close(code=code, message=message)

    async def _send(self, write: Callable[[Any], Awaitable[None]], data: Any) -> bool:
        if self.ws.closed or self._dropped:
            return False
        try:
            # a failure guard, never a timing: a peer that takes no bytes for this long is dropped, as servers
            # drop slow consumers, so one stuck client cannot stall a feed's other streams
            await asyncio.wait_for(write(data), SEND_TIMEOUT_S)
        except asyncio.TimeoutError:
            self._dropped = True
            _row(self.hub.name, "stream_slow_consumer", rid=self.rid, written=self.written)
            transport = self.req.transport
            if transport is not None:
                transport.abort()
            return False
        except (ConnectionError, RuntimeError, aiohttp.ClientError):
            return False                           # the peer left while we wrote
        self.written += 1
        self.ctx.frames["s2c"] += 1
        return True

    def __repr__(self) -> str:
        return f"<Stream {self.rid} written={self.written} handled={self.handled}>"


Handler = Callable[..., Any]


class StreamHub:
    """The environment's served WebSockets (module docstring). ``timers`` returns the environment's Timers if
    it has any (it is never created here)."""

    def __init__(self, *, name: str, mode: str, gate_url: str | None = None,
                 timers: Callable[[], Timers | None] = lambda: None) -> None:
        self.name, self.mode = name, mode
        self.gate_url = gate_url.rstrip("/") if gate_url else None
        self._timers = timers
        self._streams: dict[int, Stream] = {}
        self._http: aiohttp.ClientSession | None = None
        self.syncs = 0
        self.unconfirmed = 0

    @property
    def synced(self) -> bool:
        """Sim with the gate's control API: frames are reported to the gate."""
        return self.mode == "sim" and self.gate_url is not None

    def open(self) -> list[Stream]:
        """The open streams, in the order they opened."""
        return [s for s in self._streams.values() if not s.closed]

    async def serve(self, req: web.Request, *, on_message: Handler | None, on_open: Handler | None = None,
                    on_close: Handler | None = None, protocols: Iterable[str] = ()) -> web.WebSocketResponse:
        """Accept the agent's socket and serve it until it closes; returns the response (a hook's result)."""
        ctx = _rt.context(req)
        ws = web.WebSocketResponse(protocols=tuple(protocols), compress=False, heartbeat=None, autoping=True,
                                   autoclose=True, receive_timeout=None, max_msg_size=0)
        if self.synced:                            # sim with the gate's control API: it will hear of every frame
            ws.headers[STREAM_HEADER] = "sync"
        await ws.prepare(req)
        ctx.status = 101
        s = Stream(self, req, ctx, ws)
        self._streams[id(s)] = s
        try:
            ok = await self._step(s, on_open)
            while ok:
                msg = await ws.receive()
                if msg.type in (WSMsgType.TEXT, WSMsgType.BINARY):
                    ctx.frames["c2s"] += 1
                    ok = await self._step(s, on_message, msg.data)
                else:                              # close, closing, closed, error (pings are answered by aiohttp)
                    break
        except asyncio.CancelledError as e:
            if _cancelling():                      # the gate went away
                raise
            log.exception("%s: stream %s failed", self.name, s.rid)
            ctx.detail = ctx.detail or f"stream {type(e).__name__}"
            await _close(ws, 1011)
        except Exception as e:                     # nothing escapes the helper
            log.exception("%s: stream %s failed", self.name, s.rid)
            ctx.detail = ctx.detail or f"stream {type(e).__name__}"
            await _close(ws, 1011)
        finally:
            self._streams.pop(id(s), None)
            mark = self._mark()
            if on_close is not None:
                try:
                    r = on_close(s)
                    if inspect.isawaitable(r):
                        await r
                except asyncio.CancelledError:
                    if _cancelling():
                        raise
                    log.exception("%s: on_close of stream %s failed", self.name, s.rid)
                except Exception:
                    log.exception("%s: on_close of stream %s failed", self.name, s.rid)
            if self.mode == "sim":                 # what on_close set or wrote is settled before the close returns
                try:
                    await settle(self._timers(), self, since=mark)
                except Exception:
                    log.exception("%s: settling after the close of stream %s failed", self.name, s.rid)
            await _close(ws, 1000)
        return ws

    def _mark(self) -> int:
        """The environment's timer count before a step (0 when it has no timers yet: all are then the step's)."""
        timers = self._timers()
        return timers.seq if timers is not None else 0

    async def _step(self, s: Stream, fn: Handler | None, *args: Any) -> bool:
        """One handler (on_open or on_message) to completion, then the report; False ends the stream."""
        error: BaseException | None = None
        mark = self._mark()
        if fn is not None:
            try:
                r = fn(s, *args)
                if inspect.isawaitable(r):
                    await r
            except asyncio.CancelledError as e:
                if _cancelling():                  # the gate went away
                    raise
                error = e                          # the handler awaited something cancelled elsewhere
            except Exception as e:
                error = e
            if error is not None:
                log.error("%s: stream handler failed (%s)", self.name, s.rid, exc_info=error)
                _row(self.name, "stream_handler_error", rid=s.rid, error=f"{type(error).__name__}: {error}"[:300])
                s.ctx.detail = s.ctx.detail or f"handler {type(error).__name__}"
        s.handled += 1
        await self._after(s, mark)
        if error is not None:
            await _close(s.ws, 1011)
            return False
        return not s.closed

    async def _after(self, s: Stream, mark: int) -> None:
        """Sim: a due timer the handler set runs now, the earliest timer is registered, then the gate hears of it."""
        if self.mode != "sim":
            return
        try:
            await settle(self._timers(), self, {s.rid: s.handled}, since=mark)
        except Exception:
            log.exception("%s: report after a handler failed (%s)", self.name, s.rid)

    async def sync(self, handled: dict[str, int] | None = None) -> bool:
        """Report to the gate the frames each stream has written (and ``handled``), and wait for its answer.
        Repeats while writes arrive during the call (up to SYNC_ROUNDS). True when everything was confirmed."""
        if not self.synced:
            return True
        ok = True
        for _ in range(SYNC_ROUNDS):
            batch = {s.rid: s.written for s in self._streams.values() if s.written > s.confirmed}
            if not batch and not handled:
                break
            res = await self._post({"streams": batch, "handled": handled or {}})
            handled = None
            self.syncs += 1
            for s in self._streams.values():
                if s.rid in batch:
                    s.confirmed = max(s.confirmed, batch[s.rid])
            if res is None or not res.get("ok", False):
                ok = False
                bad = list(batch) if res is None else [r for r in res.get("unconfirmed") or () if isinstance(r, str)]
                self.unconfirmed += 1
                _row(self.name, "push_unconfirmed", rids=bad, frames={r: batch.get(r) for r in bad},
                     error=None if res is not None else "gate unreachable")
        return ok

    async def _post(self, body: dict) -> dict | None:
        if self._http is None:
            self._http = _session()
        try:
            async with self._http.post(self.gate_url + "/stream/sync", json=body,
                                       timeout=aiohttp.ClientTimeout(total=CALL_TIMEOUT_S)) as r:
                data = await r.json(content_type=None)
                if r.status != 200 or not isinstance(data, dict):
                    raise aiohttp.ClientError(f"status {r.status}")
                return data
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as e:
            _row(self.name, "gate_error", path="/stream/sync", error=f"{type(e).__name__}: {e}"[:300])
            return None

    async def close(self) -> None:
        for s in list(self._streams.values()):
            await _close(s.ws, 1001)
        if self._http is not None:
            await self._http.close()


async def settle(timers: Timers | None, hub: StreamHub | None, handled: dict[str, int] | None = None, *,
                 since: int | None = None) -> None:
    """Sim: the end of one step the agent caused (a frame's handler, an HTTP request, a stream's close).
    The earliest pending timer is registered with the clock before the agent can see the step's answer,
    and the gate confirms the frames written since its last confirmation, releasing the agent frames
    ``handled``. Makes no call when nothing changed; nothing at all in real mode.

    ``since`` is the step's mark (``timers.seq`` before its handler ran). A timer set after it that is already
    due (the step's backlog) runs here, before the sync, in the step's own task. No other
    callback runs here, so a step never waits behind one: a due timer the step did not set is left to the clock's
    stop (registered at or before the clock's now, it makes the clock hold at once, and a stop delivers it at that
    instant), and while any run is in progress or waiting to start, nothing runs here (that run re-reads the
    earliest timer after each callback). Without ``since``, no timer runs here. Called from inside a callback, it
    leaves the timers to the stop in progress, whose final call registers them while it releases, and only syncs
    the streams."""
    if timers is not None and timers.mode == "sim" and not timers.closed and not timers.in_callback():
        if since is not None and not timers.running and timers.due(after=since):
            await timers.run_due(timers.now_ns(), after=since)
        await timers.flush()
    if hub is not None and hub.mode == "sim":
        await hub.sync(handled)


async def _close(ws: web.WebSocketResponse, code: int) -> None:
    if ws.closed:
        return
    try:
        await ws.close(code=code)
    except Exception:
        pass
