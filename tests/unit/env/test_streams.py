"""Timers and streams on virtual time (src/rgym/env/streams.py), against a fake clock and a fake gate on loopback."""
import asyncio
import json
import logging
import sys
import time

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from rgym.env import streams
from rgym.env.conformance import assert_no_wall_timers, assert_stream_synced, running
from rgym.env.runtime import Environment

NS = 1_000_000_000
T0 = 1_780_000_000 * NS
SPEC = {"name": "feed", "hosts": ["feed.example"], "default": False, "money": False,
        "modes": {"real": "authored", "sim": "authored"}, "server_header": "nginx",
        "writes": {"classifier": "none", "policy": "refuse"}}


class FakeClock:
    """The clock's /env_deadline and /env_wait; ``reach(t)`` plays a jump that lands on the deadline.
    ``delay_s`` slows every /env_deadline answer; ``hold_due`` makes a registration at or before now reach at
    once (the real clock's rule) and answer with the hold; ``errors`` is the last count reported."""

    def __init__(self, events: list, *, delay_s: float = 0.0, hold_due: bool = False) -> None:
        self.now = T0
        self.events = events
        self.delay_s, self.hold_due = delay_s, hold_due
        self.deadline: int | None = None
        self.reached: int | None = None
        self.held = False
        self.errors = 0
        self._waiters: list[asyncio.Future] = []
        self.server: TestServer | None = None

    @property
    def url(self) -> str:
        return str(self.server.make_url("")).rstrip("/")

    async def start(self) -> "FakeClock":
        app = web.Application()
        app.router.add_post("/env_deadline", self._deadline)
        app.router.add_post("/env_wait", self._wait)
        self.server = TestServer(app)
        await self.server.start_server()
        return self

    async def _deadline(self, req: web.Request) -> web.Response:
        body = await req.json()
        if self.delay_s:
            await asyncio.sleep(self.delay_s)
        self.events.append(("deadline", body["at_ns"], body["release"]))
        self.errors = body.get("errors", self.errors)
        self.deadline, self.reached = body["at_ns"], None
        if body["release"]:
            self.held = False
        if self.hold_due and self.deadline is not None and self.deadline <= self.now:
            self.held = True                             # reached in the same step; this call ended its reached state
        return web.json_response({"now_ns": self.now, "holds": ["env-feed"] if self.held else []})

    async def _wait(self, req: web.Request) -> web.Response:
        body = await req.json()
        if self.reached is None and self.deadline is None:   # the real clock's rule: no deadline, answered at once
            return web.json_response({"reached": False, "at_ns": None, "now_ns": self.now})
        if self.reached is None:
            fut = asyncio.get_running_loop().create_future()
            self._waiters.append(fut)
            try:
                await asyncio.wait_for(fut, body["timeout_s"])
            except asyncio.TimeoutError:
                pass
        if self.reached is not None:
            return web.json_response({"reached": True, "at_ns": self.reached, "now_ns": self.now})
        return web.json_response({"reached": False, "at_ns": self.deadline, "now_ns": self.now})

    def forget(self) -> None:
        """A restarted clock: it knows no deadline, and the long poll in flight fails."""
        self.deadline = self.reached = None
        for fut in self._waiters:
            if not fut.done():
                fut.set_result(None)
        self._waiters = []

    def reach(self, t: int) -> None:
        assert self.deadline == t, (self.deadline, t)
        self.now, self.reached, self.held = t, t, True
        for fut in self._waiters:
            if not fut.done():
                fut.set_result(None)
        self._waiters = []


class FakeGate:
    """The gate's /stream/sync: records each body and confirms at once."""

    def __init__(self, events: list) -> None:
        self.events = events
        self.server: TestServer | None = None

    async def start(self) -> "FakeGate":
        app = web.Application()
        app.router.add_post("/stream/sync", self._sync)
        self.server = TestServer(app)
        await self.server.start_server()
        return self

    async def _sync(self, req: web.Request) -> web.Response:
        self.events.append(("sync", await req.json()))
        return web.json_response({"ok": True, "unconfirmed": []})


async def until(cond, timeout=3.0):
    async with asyncio.timeout(timeout):
        while not cond():
            await asyncio.sleep(0.005)


class Feed(Environment):
    """Pushes one item to every subscriber 5 virtual seconds after the latest subscription."""
    timer = None

    async def authored(self, req):
        if streams.is_upgrade(req):
            return await self.streams.serve(req, on_open=self.opened, on_message=self.message)
        return self.response(404, "Not Found")

    async def opened(self, stream):
        await stream.send_json({"type": "hello"})

    async def message(self, stream, data):
        msg = json.loads(data)
        if msg["action"] == "boom":
            raise ValueError("boom")
        if msg["action"] == "cancelled":                 # awaits a future cancelled elsewhere: an ordinary error
            fut = asyncio.get_running_loop().create_future()
            asyncio.get_running_loop().call_soon(fut.cancel)
            await fut
        stream.state["sub"] = True
        await stream.send_json({"type": "subscribed"})
        self.timer = self.timers.replace(self.timer, self.now_ns() + 5 * NS, self.fire)

    async def fire(self, now):
        for s in self.streams.open():
            await s.send_json({"type": "item", "at": now})


async def test_timers_fire_in_order_at_the_instant_and_release_with_the_next():
    events: list = []
    clock = await FakeClock(events).start()
    stopped: list = []
    timers = streams.Timers(name="feed", mode="sim", clock_url=clock.url, now_ns=lambda: clock.now,
                            after_stop=lambda: asyncio.sleep(0, stopped.append(len(fired))))
    fired: list = []
    try:
        t1, t2 = T0 + 10 * NS, T0 + 20 * NS
        timers.call_at(t2, lambda now: fired.append(("c", now)))
        timers.call_at(t1, lambda now: fired.append(("a", now)))

        async def b(now):                                       # a coroutine, run to completion in its turn
            await asyncio.sleep(0)
            fired.append(("b", now))
        timers.call_at(t1, b)
        gone = timers.call_at(t1, lambda now: fired.append(("cancelled", now)))
        gone.cancel()
        await timers.flush()
        await until(lambda: clock.deadline == t1)
        # the first call also clears whatever a previous process of this environment left at the clock
        assert fired == [] and events == [("deadline", t1, True)]
        clock.reach(t1)
        await until(lambda: events[-1] == ("deadline", t2, True))   # released, and the next registered, in one call
        assert fired == [("a", t1), ("b", t1)] and stopped == [2]   # the stop's sync came after its callbacks
        clock.reach(t2)
        await until(lambda: events[-1] == ("deadline", None, True))
        assert fired[-1] == ("c", t2) and timers.stops == 2 and timers.pending() == 0
    finally:
        await timers.close()
        await clock.server.close()


async def test_a_timer_set_in_a_handler_is_registered_before_the_handlers_sync(tmp_path):
    events: list = []
    clock, gate = await FakeClock(events).start(), await FakeGate(events).start()
    env = Feed(SPEC, mode="sim", state_dir=tmp_path)
    env.clock_url, env.gate_control_url = clock.url, str(gate.server.make_url("")).rstrip("/")
    env.now_source = lambda: clock.now
    try:
        async with running(env) as h:
            ws = await h.ws("feed.example", "/v1/stream", rid="r-feed")
            assert ws._response.headers[streams.STREAM_HEADER] == "sync"
            assert ws._response.headers["X-RGYM-Provenance"] == "authored"
            assert json.loads((await ws.receive(timeout=3)).data) == {"type": "hello"}
            await until(lambda: ("sync", {"streams": {"r-feed": 1}, "handled": {"r-feed": 1}}) in events)
            await ws.send_str(json.dumps({"action": "subscribe"}))
            assert json.loads((await ws.receive(timeout=3)).data) == {"type": "subscribed"}
            due = T0 + 5 * NS
            reply_sync = ("sync", {"streams": {"r-feed": 2}, "handled": {"r-feed": 2}})
            await until(lambda: reply_sync in events)
            assert events.index(("deadline", due, False)) < events.index(reply_sync)     # the timer first

            clock.now = T0 + 1 * NS                     # virtual time moves (flow) but not to the item's time
            try:
                early = await ws.receive(timeout=0.1)
            except asyncio.TimeoutError:
                early = None
            assert early is None and clock.deadline == due        # never before its time
            n = len(events)
            clock.reach(due)
            assert json.loads((await ws.receive(timeout=3)).data) == {"type": "item", "at": due}
            await until(lambda: ("deadline", None, True) in events[n:])
            stop = events[n:]
            assert stop.index(("sync", {"streams": {"r-feed": 3}, "handled": {}})) < stop.index(("deadline", None, True))

            await ws.send_str(json.dumps({"action": "boom"}))        # a handler error: 1011, reported, contained
            msg = await ws.receive(timeout=3)
            assert (msg.type, msg.data) == (aiohttp.WSMsgType.CLOSE, 1011)
            await until(lambda: any(e[0] == "sync" and e[1]["handled"] == {"r-feed": 3} for e in events))
            r = await h.request("GET", "feed.example", "/")             # the environment still serves
            assert r.status == 404
    finally:
        await clock.server.close()
        await gate.server.close()


async def test_real_mode_timers_fire_on_the_wall_clock_without_clock_calls(caplog):
    caplog.set_level(logging.INFO, logger="rgym.env")
    timers = streams.Timers(name="feed", mode="real", clock_url="http://127.0.0.1:9", now_ns=time.time_ns)
    fired: list = []
    try:
        now = time.time_ns()
        timers.call_at(now + 80_000_000, lambda t: fired.append("late"))
        timers.call_at(now + 30_000_000, lambda t: fired.append("early"))
        timers.call_at(now - 1, lambda t: fired.append("past"))         # already due: at once
        assert await timers.sleep_until(time.time_ns() + 120_000_000) >= now + 120_000_000
        assert fired == ["past", "early", "late"] and timers.stops == 0
        assert not [m for m in caplog.messages if "clock_error" in m]   # no clock call in real mode
    finally:
        await timers.close()


async def test_real_mode_streams_add_no_header_and_make_no_gate_call(tmp_path):
    env = Feed(SPEC, mode="real", state_dir=tmp_path)
    env.gate_control_url = "http://127.0.0.1:9"                         # unreachable: any call would fail loudly
    async with running(env) as h:
        ws = await h.ws("feed.example", "/v1/stream")
        assert streams.STREAM_HEADER not in ws._response.headers
        assert json.loads((await ws.receive(timeout=3)).data) == {"type": "hello"}
        assert env.streams.syncs == 0 and env.streams.unconfirmed == 0
    sim = Feed(SPEC, mode="sim", state_dir=tmp_path)                    # no gate control API: no opt-in either
    async with running(sim) as h:
        ws = await h.ws("feed.example", "/v1/stream")
        assert streams.STREAM_HEADER not in ws._response.headers
        await ws.close()
        await assert_stream_synced(h, "feed.example", "/v1/stream")     # the conformance check brings a gate


class Flood(Environment):
    """Writes big frames to a client that never reads: the helper drops it, and sends never raise."""
    results: list

    async def authored(self, req):
        return await self.streams.serve(req, on_message=self.flood)

    async def flood(self, stream, data):
        self.results = [await stream.send_str("x" * (256 << 10)) for _ in range(400)]


async def test_a_client_that_never_reads_is_dropped_and_sends_do_not_raise(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(streams, "SEND_TIMEOUT_S", 0.3)
    caplog.set_level(logging.INFO, logger="rgym.env")
    env = Flood(SPEC, mode="real", state_dir=tmp_path)
    async with running(env) as h:
        ws = await h.ws("feed.example", "/v1/stream")
        await ws.send_str("go")                          # and never reads again
        await until(lambda: hasattr(env, "results"), timeout=10)
        assert env.results[0] is True and env.results[-1] is False
        assert any("stream_slow_consumer" in m for m in caplog.messages)
        assert env.streams.open() == []


async def test_a_callback_that_waits_for_a_later_instant_raises_and_the_timers_go_on():
    events: list = []
    clock = await FakeClock(events).start()
    timers = streams.Timers(name="feed", mode="sim", clock_url=clock.url, now_ns=lambda: clock.now)
    fired: list = []
    t1, t2, t3 = T0 + 10 * NS, T0 + 20 * NS, T0 + 30 * NS

    async def send_wait_send(now):                       # "send, wait for the next instant, send": not allowed
        fired.append(("start", now))
        await timers.sleep_until(t2)
        fired.append(("after", now))
    timers.call_at(t1, send_wait_send)
    timers.call_at(t3, lambda now: fired.append(("t3", now)))
    try:
        await timers.flush()
        await until(lambda: clock.deadline == t1)
        clock.reach(t1)
        await until(lambda: events[-1] == ("deadline", t3, True))  # released at once, the error reported with it
        assert fired == [("start", t1)] and timers.errors == 1 and clock.errors == 1
        clock.reach(t3)
        await until(lambda: ("t3", t3) in fired)
    finally:
        await timers.close()
        await clock.server.close()


class Exchange(Environment):
    """An order over HTTP arms a fill pushed on the account's socket; a socket's close tells the others."""

    async def authored(self, req):
        if streams.is_upgrade(req):
            return await self.streams.serve(req, on_message=lambda s, d: None, on_close=self.left)
        if req.path == "/order":
            self.timers.call_at(self.now_ns() + 5 * NS, self.fill)
            for s in self.streams.open():
                await s.send_json({"type": "accepted"})
            return self.response(200, "ok")
        return self.response(404, "Not Found")

    async def fill(self, now):
        for s in self.streams.open():
            await s.send_json({"type": "fill", "at": now})

    async def left(self, stream):
        for s in self.streams.open():
            await s.send_json({"type": "left"})


async def test_what_an_http_hook_or_on_close_sets_and_writes_is_settled_before_it_returns(tmp_path):
    events: list = []
    clock, gate = await FakeClock(events, delay_s=0.2).start(), await FakeGate(events).start()
    env = Exchange(SPEC, mode="sim", state_dir=tmp_path)
    env.clock_url, env.gate_control_url = clock.url, str(gate.server.make_url("")).rstrip("/")
    env.now_source = lambda: clock.now
    try:
        async with running(env) as h:
            assert events == [("deadline", None, True)]          # start-up: clears what a previous process left
            a = await h.ws("feed.example", "/v1/account", rid="r-a")
            b = await h.ws("feed.example", "/v1/account", rid="r-b")
            await until(lambda: len(env.streams.open()) == 2)
            r = await h.request("POST", "feed.example", "/order")
            at_response = list(events)
            assert r.status == 200
            assert ("deadline", T0 + 5 * NS, False) in at_response             # registered before the answer
            assert ("sync", {"streams": {"r-a": 1, "r-b": 1}, "handled": {}}) in at_response    # confirmed
            n = len(events)
            await b.close()
            assert json.loads((await a.receive(timeout=3)).data)["type"] == "accepted"
            assert json.loads((await a.receive(timeout=3)).data)["type"] == "left"
            await until(lambda: ("sync", {"streams": {"r-a": 2}, "handled": {}}) in events[n:])
    finally:
        await clock.server.close()
        await gate.server.close()


class FixedFeed(Environment):
    """The module docstring's feed, as written there: one subscribed socket, one open but not subscribed."""
    timer = None

    async def authored(self, req):
        if streams.is_upgrade(req):
            return await self.streams.serve(req, on_message=self.on_message)
        if req.path == "/broken":
            self.timers.call_at(self.now_ns() + NS, lambda now: 1 / 0)
            return self.response(200, "ok")
        return self.response(404, "Not Found")

    async def on_message(self, stream, data):
        stream.state["filter"] = json.loads(data)
        await stream.send_json({"type": "subscribed"})
        self.arm()

    def arm(self):
        self.timer = self.timers.replace(self.timer, self.now_ns() + NS, self.fire)

    async def fire(self, now_ns):
        try:
            for s in self.streams.open():
                flt = s.state.get("filter")
                if flt is None:
                    continue
                await s.send_json({"type": "item", "at": now_ns})
                s.state["sent"] = now_ns
        finally:
            self.arm()


async def test_the_documented_feed_survives_an_unsubscribed_socket_and_errors_reach_the_clock(tmp_path):
    events: list = []
    clock = await FakeClock(events).start()
    env = FixedFeed(SPEC, mode="sim", state_dir=tmp_path)
    env.clock_url = clock.url
    env.now_source = lambda: clock.now
    try:
        async with running(env) as h:
            a = await h.ws("feed.example", "/s", rid="r-a")
            await a.send_str("{}")
            assert json.loads((await a.receive(timeout=3)).data)["type"] == "subscribed"
            await h.ws("feed.example", "/s", rid="r-b")             # opened, never subscribed
            await until(lambda: len(env.streams.open()) == 2 and clock.deadline == T0 + NS)
            clock.reach(T0 + NS)
            assert json.loads((await a.receive(timeout=3)).data) == {"type": "item", "at": T0 + NS}
            await until(lambda: events[-1] == ("deadline", T0 + 2 * NS, True))
            assert env.timers.pending() == 1 and env.timers.errors == 0       # re-armed: the feed lives on
            assert (await h.request("GET", "feed.example", "/broken")).status == 200
            clock.reach(T0 + 2 * NS)
            assert json.loads((await a.receive(timeout=3)).data)["at"] == T0 + 2 * NS
            await until(lambda: clock.errors == 1)                  # the raising callback, counted at the clock
            assert env.timers.errors == 1 and env.timers.pending() == 1
    finally:
        await clock.server.close()


class Early(Environment):
    """Sets a timer in its constructor, before any event loop runs."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.fired = []
        self.now_source = lambda: T0
        self.timers.call_at(T0 + 7 * NS, lambda now: self.fired.append(now))


async def test_start_up_clears_what_a_previous_process_left_and_registers_an_early_timer(tmp_path):
    events: list = []
    clock = await FakeClock(events).start()
    clock.held = True                                     # the previous process was stopped while holding
    # built where no event loop runs, as `run()` builds it: the timer cannot be registered yet
    env = await asyncio.to_thread(lambda: Early.from_environ({
        "RGYM_ENV_SPEC": json.dumps(SPEC), "RGYM_MODE": "sim", "RGYM_STATE_DIR": str(tmp_path), "RGYM_CLOCK": clock.url}))
    assert env.timers.pending() == 1 and events == []
    try:
        async with running(env) as h:
            assert events == [("deadline", T0 + 7 * NS, True)] and not clock.held   # one call does both
            clock.reach(T0 + 7 * NS)
            await until(lambda: env.fired == [T0 + 7 * NS])
            assert (await h.request("GET", "feed.example", "/")).status == 501
    finally:
        await clock.server.close()


async def test_a_registration_that_finds_the_clock_holding_delivers_that_instant_at_once():
    """The clock reached the deadline and holds, and a handler's registration ended that reached
    state before the long poll saw it; the runtime delivers the instant itself instead of leaving the hold to its
    lease."""
    events: list = []
    clock = await FakeClock(events, hold_due=True).start()
    fired: list = []
    timers = streams.Timers(name="feed", mode="sim", clock_url=clock.url, now_ns=lambda: clock.now)
    try:
        timers.call_at(T0, lambda now: fired.append(now))    # due now: the clock reaches it on registration
        await timers.flush()
        await until(lambda: fired == [T0] and events[-1] == ("deadline", None, True))
        assert not clock.held and timers.stops == 1
    finally:
        await timers.close()
        await clock.server.close()


async def test_a_restarted_clock_gets_the_deadline_again_at_once():
    events: list = []
    clock = await FakeClock(events).start()
    timers = streams.Timers(name="feed", mode="sim", clock_url=clock.url, now_ns=lambda: clock.now)
    fired: list = []
    try:
        timers.call_at(T0 + 60 * NS, lambda now: fired.append(now))
        await timers.flush()
        await until(lambda: clock.deadline == T0 + 60 * NS)
        await asyncio.sleep(0.05)                          # the long poll is out
        clock.forget()
        await until(lambda: clock.deadline == T0 + 60 * NS, timeout=2)    # registered again, without waiting 30 s
        assert events.count(("deadline", T0 + 60 * NS, False)) == 1
        clock.reach(T0 + 60 * NS)
        await until(lambda: fired == [T0 + 60 * NS])
    finally:
        await timers.close()
        await clock.server.close()


class Busy(Environment):
    """A stop whose callback runs long (sends to slow consumers) or stalls; a later timer stays pending."""

    async def authored(self, req):
        if req.path == "/arm":
            self.gate = asyncio.get_running_loop().create_future()
            self.timers.call_at(self.now_ns() + NS, self.long)
            self.timers.call_at(self.now_ns() + 100 * NS, lambda now: None)
            return self.response(200, "armed")
        return self.response(200, "plain")                  # touches no timer and no stream

    async def long(self, now):
        await self.gate                                      # released by the test: a long or stalled callback


async def test_an_agent_request_never_waits_behind_a_running_callback(tmp_path):
    events: list = []
    clock = await FakeClock(events).start()
    env = Busy(SPEC, mode="sim", state_dir=tmp_path)
    env.clock_url, env.now_source = clock.url, lambda: clock.now
    try:
        async with running(env) as h:
            assert (await h.request("GET", "feed.example", "/arm")).status == 200
            await until(lambda: clock.deadline == T0 + NS)
            clock.reach(T0 + NS)
            await until(lambda: env.timers.running)          # the stop's callback is running, and stalls
            t0 = time.perf_counter()
            r = await asyncio.wait_for(h.request("GET", "feed.example", "/plain"), 2)
            assert r.status == 200 and time.perf_counter() - t0 < 0.5
            env.gate.set_result(None)
            await until(lambda: events[-1] == ("deadline", T0 + 100 * NS, True))
    finally:
        await clock.server.close()


async def test_settle_or_run_due_from_a_callback_does_not_wedge_the_timers():
    events: list = []
    clock = await FakeClock(events).start()
    timers = streams.Timers(name="feed", mode="sim", clock_url=clock.url, now_ns=lambda: clock.now)
    fired: list = []

    async def cb(now):
        fired.append(("start", now))
        await streams.settle(timers, None)                   # leaves the timers to the stop in progress
        try:
            await timers.run_due(now)
        except RuntimeError:
            fired.append(("refused", now))
        fired.append(("end", now))
    timers.call_at(T0 + NS, cb)
    timers.call_at(T0 + 5 * NS, lambda now: fired.append(("later", now)))
    try:
        await timers.flush()
        await until(lambda: clock.deadline == T0 + NS)
        clock.reach(T0 + NS)
        await until(lambda: events[-1] == ("deadline", T0 + 5 * NS, True))
        assert fired == [("start", T0 + NS), ("refused", T0 + NS), ("end", T0 + NS)]
        clock.reach(T0 + 5 * NS)
        await until(lambda: ("later", T0 + 5 * NS) in fired)
    finally:
        await timers.close()
        await clock.server.close()


async def test_a_feed_that_rearms_costs_one_deadline_call_per_instant(tmp_path):
    """The stop releases the hold while it registers the next timer, in one call."""
    events: list = []
    clock, gate = await FakeClock(events).start(), await FakeGate(events).start()
    env = FixedFeed(SPEC, mode="sim", state_dir=tmp_path)
    env.clock_url, env.gate_control_url = clock.url, str(gate.server.make_url("")).rstrip("/")
    env.now_source = lambda: clock.now
    try:
        async with running(env) as h:
            a = await h.ws("feed.example", "/s", rid="r-a")
            await a.send_str("{}")
            assert json.loads((await a.receive(timeout=3)).data)["type"] == "subscribed"
            await until(lambda: clock.deadline == T0 + NS)
            for k in range(1, 4):
                n = len(events)
                clock.reach(T0 + k * NS)
                assert json.loads((await a.receive(timeout=3)).data)["at"] == T0 + k * NS
                await until(lambda: ("deadline", T0 + (k + 1) * NS, True) in events[n:])
                await asyncio.sleep(0.05)
                assert [e for e in events[n:] if e[0] == "deadline"] == [("deadline", T0 + (k + 1) * NS, True)]
    finally:
        await clock.server.close()
        await gate.server.close()


class LoseReleases(FakeClock):
    """Loses the first three releases it gets while holding (500): every attempt of one stop's release."""
    failed = 0

    async def _deadline(self, req):
        if self.held and self.failed < streams.CLOCK_ATTEMPTS:
            body = await req.json()
            if body["release"]:
                self.failed += 1
                self.events.append(("lost", body["at_ns"]))
                return web.json_response({"error": "x"}, status=500)
        return await super()._deadline(req)


async def test_a_release_the_clock_did_not_take_is_carried_by_the_next_call():
    events: list = []
    clock = await LoseReleases(events).start()
    timers = streams.Timers(name="feed", mode="sim", clock_url=clock.url, now_ns=lambda: clock.now)
    fired: list = []
    try:
        timers.call_at(T0 + NS, fired.append)
        timers.call_at(T0 + 9 * NS, fired.append)
        await timers.flush()
        await until(lambda: clock.deadline == T0 + NS)
        clock.reach(T0 + NS)
        await until(lambda: fired == [T0 + NS] and not clock.held)
        assert events.count(("lost", T0 + 9 * NS)) == streams.CLOCK_ATTEMPTS     # the stop gave up on it
        assert events[-1] == ("deadline", T0 + 9 * NS, True) and timers.pending() == 1   # carried by the loop's call
        clock.reach(T0 + 9 * NS)
        await until(lambda: fired == [T0 + NS, T0 + 9 * NS])
    finally:
        await timers.close()
        await clock.server.close()


async def test_a_timer_outside_the_clocks_range_fails_where_it_is_set_and_a_slow_callback_is_logged(
        monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="rgym.env")
    timers = streams.Timers(name="feed", mode="real", now_ns=time.time_ns)
    try:
        for bad in (-1, 1 << 62, time.time_ns() * 1000):
            try:
                timers.call_at(bad, lambda now: None)
            except ValueError:
                continue
            raise AssertionError(f"{bad} accepted")
        assert timers.pending() == 0
        monkeypatch.setattr(streams, "SLOW_CALLBACK_S", 0.05)

        async def slow(now):
            await asyncio.sleep(0.15)
        timers.call_at(time.time_ns(), slow)
        await until(lambda: sum("timer_slow" in m for m in caplog.messages) == 2)
        assert timers.slow == 1 and any('"done":true' in m for m in caplog.messages)
    finally:
        await timers.close()


async def test_a_cancelled_await_in_a_callback_or_handler_is_an_error_and_nothing_stops(tmp_path, caplog):
    """A CancelledError from inside a callback (it awaited a future cancelled elsewhere) is counted like any error;
    the timer loop lives on, and a loop failure is logged and the loop restarted."""
    caplog.set_level(logging.INFO, logger="rgym.env")
    events: list = []
    clock = await FakeClock(events).start()
    timers = streams.Timers(name="feed", mode="sim", clock_url=clock.url, now_ns=lambda: clock.now)
    fired: list = []
    t1, t2 = T0 + 10 * NS, T0 + 20 * NS

    async def cb1(now):
        fired.append(now)
        fut = asyncio.get_running_loop().create_future()
        asyncio.get_running_loop().call_soon(fut.cancel)
        await fut
    timers.call_at(t1, cb1)
    timers.call_at(t2, fired.append)
    try:
        await timers.flush()
        await until(lambda: clock.deadline == t1)
        clock.reach(t1)
        await until(lambda: events[-1] == ("deadline", t2, True))
        assert timers.errors == 1 and clock.errors == 1 and not timers._task.done()
        clock.reach(t2)
        await until(lambda: fired == [t1, t2] and not clock.held)
    finally:
        await timers.close()
        await clock.server.close()

    env = Feed(SPEC, mode="real", state_dir=tmp_path)                   # the same in a stream handler
    async with running(env) as h:
        ws = await h.ws("feed.example", "/v1/stream")
        assert json.loads((await ws.receive(timeout=3)).data) == {"type": "hello"}
        await ws.send_str(json.dumps({"action": "cancelled"}))
        msg = await ws.receive(timeout=3)
        assert (msg.type, msg.data) == (aiohttp.WSMsgType.CLOSE, 1011)
        assert any("stream_handler_error" in m and "CancelledError" in m for m in caplog.messages)
        assert (await h.request("GET", "feed.example", "/")).status == 404

    failures = [ValueError("page")]                                     # the loop itself fails once

    def page_now():
        if failures:
            raise failures.pop()
        return time.time_ns()
    local = streams.Timers(name="feed", mode="real", now_ns=page_now)
    try:
        assert await local.sleep_until(time.time_ns()) > 0
        assert local.loop_errors == 1 and any("timer_loop_error" in m for m in caplog.messages)
    finally:
        await local.close()


async def test_settle_runs_only_the_steps_own_due_timers_and_never_queues_behind_a_run():
    now = [100 * NS]
    timers = streams.Timers(name="p", mode="sim", now_ns=lambda: now[0])
    timers._ensure_task = lambda: None                   # no loop task: callbacks run only where the test asks
    gate, order = asyncio.Event(), []

    async def x(_now):                                   # run by an earlier step: waits for `gate`
        order.append("x")
        await gate.wait()

    async def stalls(_now):                              # run by the stop: never ends
        order.append("stalls")
        await asyncio.Future()
    timers.call_at(50 * NS, x)
    timers.call_at(60 * NS, stalls)
    a = asyncio.create_task(timers.run_due(55 * NS))
    await asyncio.sleep(0)
    stop = asyncio.create_task(timers.run_due(100 * NS))  # waits for the run lock, so a run is in progress
    await asyncio.sleep(0)

    async def step():                                    # woken with x: finds `stalls` due, a run waiting
        await gate.wait()
        await streams.settle(timers, None, since=0)
    c = asyncio.create_task(step())
    await asyncio.sleep(0)
    gate.set()
    await asyncio.wait_for(c, 1)                         # it did not queue behind the stalling callback
    assert order == ["x", "stalls"]

    later = streams.Timers(name="p", mode="sim", now_ns=lambda: now[0])
    later._ensure_task = lambda: None
    later.call_at(99 * NS, stalls)                       # due, not this step's: left to the stop
    mark = later.seq
    own: list = []
    later.call_at(100 * NS, own.append)                  # the step's backlog: runs in the step
    await asyncio.wait_for(streams.settle(later, None, since=mark), 1)
    assert own == [100 * NS] and later.pending() == 1 and order == ["x", "stalls"]
    for t in (a, stop):
        t.cancel()
    await asyncio.gather(a, stop, return_exceptions=True)
    await timers.close()
    await later.close()


async def test_a_stop_that_runs_long_registers_the_timers_set_during_it(monkeypatch):
    monkeypatch.setattr(streams, "STOP_REGISTER_S", 0.2)
    events: list = []
    clock = await FakeClock(events).start()
    timers = streams.Timers(name="feed", mode="sim", clock_url=clock.url, now_ns=lambda: clock.now)
    t1, t2 = T0 + 10 * NS, T0 + 20 * NS
    done = asyncio.Event()

    async def slow(now):                                 # re-arms, then its sends take long (slow consumers)
        timers.call_at(t2, lambda _n: None)
        await done.wait()
    timers.call_at(t1, slow)
    try:
        await timers.flush()
        await until(lambda: clock.deadline == t1)
        clock.reach(t1)
        await until(lambda: ("deadline", t2, False) in events, timeout=1)   # registered while the stop runs
        assert clock.held                                                   # without releasing the stop's hold
        done.set()
        await until(lambda: events[-1] == ("deadline", t2, True))
        assert not clock.held
    finally:
        await timers.close()
        await clock.server.close()


class Upgrades(Feed):
    """The feed; ``ended`` is set once an upgrade request's own entry has returned (its last settle included)."""
    ended: asyncio.Event

    async def _entry(self, req):
        try:
            return await super()._entry(req)
        finally:
            if streams.is_upgrade(req):
                self.ended.set()


async def test_a_sockets_end_leaves_a_timer_set_during_its_life_to_the_stop(tmp_path):
    """A due timer set while a socket is open, by none of its steps (a stop's re-arm, another request's hook), is
    not run by the upgrade request's end: the clock's stop delivers it."""
    events: list = []
    clock, gate = await FakeClock(events).start(), await FakeGate(events).start()
    env = Upgrades(SPEC, mode="sim", state_dir=tmp_path)
    env.ended = asyncio.Event()
    env.clock_url, env.gate_control_url = clock.url, str(gate.server.make_url("")).rstrip("/")
    env.now_source = lambda: clock.now
    ran: dict = {}

    async def other(now):
        f, names = sys._getframe(), []
        while f is not None:
            names.append(f.f_code.co_name)
            f = f.f_back
        ran.update(at=now, in_entry="_entry" in names, in_stop="_stop" in names)
    try:
        async with running(env) as h:
            ws = await h.ws("feed.example", "/v1/stream", rid="r1")
            assert json.loads((await ws.receive(timeout=3)).data) == {"type": "hello"}
            env.timers.call_at(clock.now, other)                 # due now, set by none of the socket's steps
            await until(lambda: clock.deadline == T0)
            await ws.close()
            await asyncio.wait_for(env.ended.wait(), 3)
            assert ran == {}                                      # the upgrade's end left it to the stop
            clock.reach(T0)
            await until(lambda: bool(ran) and not clock.held)
            assert ran == {"at": T0, "in_entry": False, "in_stop": True} and env.timers.errors == 0
    finally:
        await clock.server.close()
        await gate.server.close()


class Paced(Feed):
    """The feed, plus a hook that waits on the wall clock (what the rule forbids, unless reviewed and allowed)."""

    async def authored(self, req):
        if req.path == "/paced":
            await self.paced()
            return self.response(200, "ok")
        if req.path == "/timer":
            self.timers.call_at(self.now_ns() + NS, lambda now: None)
            return self.response(200, "ok")
        return await super().authored(req)

    async def paced(self):
        await asyncio.sleep(0.01)


async def test_the_conformance_kit_finds_a_wall_clock_timer_while_serving(tmp_path):
    env = Paced(SPEC, mode="sim", state_dir=tmp_path)
    env.now_source = lambda: T0
    async with running(env) as h:
        async with assert_no_wall_timers(h):             # timers, a stream, its handlers, and the test's own waits
            assert (await h.request("GET", "feed.example", "/timer")).status == 200
            ws = await h.ws("feed.example", "/v1/stream")
            assert json.loads((await ws.receive(timeout=3)).data) == {"type": "hello"}
            await ws.send_str(json.dumps({"action": "subscribe"}))
            assert json.loads((await ws.receive(timeout=3)).data) == {"type": "subscribed"}
            await asyncio.sleep(0.01)
        try:
            async with assert_no_wall_timers(h):
                assert (await h.request("GET", "feed.example", "/paced")).status == 200
        except AssertionError as e:
            assert "in paced" in str(e), e
        else:
            raise AssertionError("the hook's wall-clock sleep was not found")
        async with assert_no_wall_timers(h, allow=(":paced",)):
            assert (await h.request("GET", "feed.example", "/paced")).status == 200
