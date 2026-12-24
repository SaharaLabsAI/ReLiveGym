"""Exact accounting for streams that opt in.

The environment here is a local server whose 101 carries ``X-RGYM-Stream: sync``; the tests play its runtime's
side of ``POST /stream/sync`` by hand."""
import asyncio
import time
from types import SimpleNamespace

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from rgym.env import streams
from rgym.env.runtime import Environment, context
from rgym.gate import proxy


class SyncEnv:
    """An environment that opts in: echoes text frames; the test writes pushes through ``socks``."""

    def __init__(self) -> None:
        self.rids: list[str] = []
        self.socks: dict[str, web.WebSocketResponse] = {}
        self.port = 0
        self._runner: web.AppRunner | None = None

    async def start(self) -> "SyncEnv":
        app = web.Application()
        app.router.add_get("/sync", self._ws)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.port = self._runner.addresses[0][1]
        return self

    async def close(self) -> None:
        for ws in self.socks.values():                 # open handlers would hold the runner's shutdown
            if not ws.closed:
                await asyncio.wait_for(ws.close(), 3)
        if self._runner is not None:
            await self._runner.cleanup()

    async def _ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(compress=False)
        ws.headers["X-RGYM-Stream"] = "sync"
        await ws.prepare(request)
        rid = request.headers["X-RGYM-Request"]
        self.rids.append(rid)
        self.socks[rid] = ws
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.TEXT and msg.data == "flood":
                self.flooded = 0
                try:                                   # 64 MB toward an agent that has stopped reading
                    for _ in range(4000):
                        await asyncio.wait_for(ws.send_str("x" * 16384), 5)
                        self.flooded += 1
                except (asyncio.TimeoutError, ConnectionError, RuntimeError):
                    pass
            elif msg.type == aiohttp.WSMsgType.TEXT and msg.data != "quiet":
                await ws.send_str("echo:" + msg.data)
        return ws


async def _sync(h, body: dict) -> tuple[int, dict]:
    async with aiohttp.ClientSession() as s:
        async with s.post(f"http://127.0.0.1:{h.gate.control_port}/stream/sync", json=body) as r:
            return r.status, await r.json()


async def _inflight(h) -> int:
    return (await h.control("POST", "/barrier"))["inflight"]


async def _open(make_gate, env: SyncEnv, **kw):
    h = await make_gate(envs={"echo": {"target": f"http://127.0.0.1:{env.port}"}}, **kw)
    ws = await h.session.ws_connect(h.url("echo.example", "/sync"))
    await h.settle(lambda: h.rows("ws_open") and env.rids)
    return h, ws, env.rids[-1]


async def test_an_agent_frame_stays_in_hand_until_the_environment_has_handled_it(make_gate):
    env = await SyncEnv().start()
    try:
        h, ws, rid = await _open(make_gate, env)
        assert not [k for k in ws._response.headers if k.lower().startswith("x-rgym-")]    # stripped toward the agent
        assert h.rows("ws_open")[0]["synced"] is True
        assert await _inflight(h) == 1                  # the opening: the environment's on-open code
        assert await _sync(h, {"handled": {rid: 1}}) == (200, {"ok": True, "unconfirmed": []})
        assert await _inflight(h) == 0                  # an idle synced socket never holds the clock

        await ws.send_str("a")
        assert (await ws.receive(timeout=3)).data == "echo:a"
        assert await _inflight(h) == 1                  # the reply is out, but the handler has not said it is done
        status, ans = await _sync(h, {"streams": {rid: 1}, "handled": {rid: 2}})
        assert (status, ans) == (200, {"ok": True, "unconfirmed": []}) and await _inflight(h) == 0
        assert await _sync(h, {"streams": {rid: 1}, "handled": {rid: 2}}) == (200, {"ok": True, "unconfirmed": []})
        assert await _inflight(h) == 0                  # totals: a repeated sync changes nothing
        await ws.close()
        await h.settle(lambda: h.gate.streams == {})
    finally:
        await env.close()


async def test_a_sync_waits_for_written_frames_and_times_out(make_gate):
    env = await SyncEnv().start()
    try:
        h, ws, rid = await _open(make_gate, env, limits={"stream_sync_timeout_s": 0.3})
        waiting = asyncio.create_task(_sync(h, {"streams": {rid: 2}, "handled": {rid: 1}}))
        await asyncio.sleep(0.05)
        assert not waiting.done() and await _inflight(h) == 1      # frames not yet written: nothing released
        for i in range(2):                                          # the environment pushes during the stop
            await env.socks[rid].send_str(f"p{i}")
        assert await asyncio.wait_for(waiting, 2) == (200, {"ok": True, "unconfirmed": []})
        assert [(await ws.receive(timeout=3)).data for _ in range(2)] == ["p0", "p1"]
        assert await _inflight(h) == 0

        t0 = time.monotonic()                          # frames that never come: unconfirmed at the wall limit
        assert await _sync(h, {"streams": {rid: 5}}) == (200, {"ok": False, "unconfirmed": [rid]})
        assert 0.25 <= time.monotonic() - t0 < 1.5
        (row,) = h.rows("stream_unconfirmed")
        assert (row["rid"], row["written"], row["wanted"], row["env"]) == (rid, 2, 5, "echo")
        assert await _sync(h, {"streams": {"never-opened": 3}}) == (200, {"ok": True, "unconfirmed": []})

        await ws.send_str("quiet")                     # an agent frame the environment never reports
        await h.settle(lambda: h.gate.streams[rid].received == 2)
        assert await _inflight(h) == 1
        await h.settle(lambda: h.rows("stream_unhandled"), timeout=2)
        assert await _inflight(h) == 0 and h.rows("stream_unhandled")[0]["frames"] == 1
        stats = await h.control("GET", "/streams")
        assert (stats["expired"], stats["unconfirmed"], stats["streams"][0]["received"]) == (1, 1, 2)
        counts = (await h.control("GET", "/stats"))["streams"]       # what status.json and end.json read
        assert (counts["unhandled"], counts["unconfirmed"], counts["slow_consumers"]) == (1, 1, 0)
    finally:
        await env.close()


async def test_sockets_without_the_opt_in_and_real_mode_are_unchanged(make_gate):
    env = await SyncEnv().start()
    try:
        h = await make_gate()                          # the conftest echo upstream: no X-RGYM-Stream on its 101
        ws = await h.session.ws_connect(h.url("echo.example", "/ws"))
        await h.settle(lambda: h.rows("ws_open"))
        await ws.send_str("x")
        assert (await ws.receive(timeout=3)).data == "echo:x"
        assert await _inflight(h) == 0 and h.gate.streams == {} and "synced" not in h.rows("ws_open")[0]
        await ws.close()

        h2, ws2, rid = await _open(make_gate, env, mode="real")      # the opt-in means nothing in real mode
        assert await _inflight(h2) == 0 and h2.gate.streams == {}
        await ws2.send_str("y")
        assert (await ws2.receive(timeout=3)).data == "echo:y"
        assert await _inflight(h2) == 0
        assert await _sync(h2, {"streams": {rid: 9}, "handled": {rid: 9}}) == (200, {"ok": True, "unconfirmed": []})
        status, _ = await _sync(h2, {"streams": {rid: -1}})
        assert status == 400
        await ws2.close()
    finally:
        await env.close()


class Echoer(Environment):
    """The runtime's stream helper behind the real gate: a greeting on open, one reply per frame."""

    async def authored(self, req):
        if streams.is_upgrade(req):
            return await self.streams.serve(req, on_open=lambda s: s.send_str("hello"),
                                            on_message=lambda s, data: s.send_str("re:" + data))
        return self.response(404, "Not Found")


async def test_the_runtime_stream_helper_and_the_gate_agree(make_gate, tmp_path):
    spec = {"name": "echo", "hosts": ["echo.example"], "default": False, "money": False,
            "modes": {"real": "authored", "sim": "authored"}, "writes": {"classifier": "none", "policy": "refuse"}}
    env = Echoer(spec, mode="sim", state_dir=tmp_path)
    server = TestServer(env.app())
    await server.start_server()
    try:
        h = await make_gate(envs={"echo": {"target": f"http://127.0.0.1:{server.port}"}})
        env.gate_control_url = f"http://127.0.0.1:{h.gate.control_port}"
        ws = await h.session.ws_connect(h.url("echo.example", "/v1/stream"))
        assert (await ws.receive(timeout=3)).data == "hello"
        await h.settle(lambda: len(h.gate.streams) == 1)
        (s,) = h.gate.streams.values()
        for i in range(3):
            await ws.send_str(f"m{i}")
            assert (await ws.receive(timeout=3)).data == f"re:m{i}"
        await h.settle(lambda: s.in_hand == 0)          # every frame reported handled by the runtime itself
        assert (s.received, s.written, s.expired) == (4, 4, 0) and await _inflight(h) == 0
        assert env.streams.unconfirmed == 0 and h.rows("stream_unhandled") == []
        assert streams.STREAM_HEADER not in ws._response.headers
        await ws.close()
        await h.settle(lambda: h.gate.streams == {})
    finally:
        await server.close()


async def test_an_agent_that_stops_reading_is_dropped_within_the_limit(make_gate):
    """A synced stream whose agent stops reading holds the gate busy for at most
    stream_sync_timeout_s, not for the route's idle timeout; the agent's socket is dropped and logged."""
    env = await SyncEnv().start()
    try:
        h, ws, rid = await _open(make_gate, env, limits={"stream_sync_timeout_s": 0.3})
        await _sync(h, {"handled": {rid: 1}})
        await ws.send_str("flood")                     # and never reads again
        await _sync(h, {"handled": {rid: 2}})
        t0 = time.monotonic()
        await h.settle(lambda: h.rows("stream_slow_consumer"), timeout=5)
        assert time.monotonic() - t0 < 2.5
        await h.settle(lambda: h.gate.streams == {}, timeout=3)
        assert await _inflight(h) == 0
        (row,) = h.rows("stream_slow_consumer")
        assert (row["rid"], row["env"]) == (rid, "echo") and row["written"] > 0
        (close,) = h.rows("ws_close")
        assert (close["by"], close["code"]) == ("gate", 1006)
        assert (await h.control("GET", "/stats"))["streams"]["slow_consumers"] == 1
    finally:
        await env.close()


def test_bytes_an_agent_leaves_unread_stop_counting_after_the_limit(monkeypatch):
    """A synced connection's bytes that wait with none drained for stream_sync_timeout_s are no longer in flight
    (they wait in the socket for the client); any progress, or a connection that is not synced, counts again."""
    now = [100.0]
    monkeypatch.setattr(proxy.time, "monotonic", lambda: now[0])
    buffered = [5000]
    p = SimpleNamespace(rgym_pending=False, rgym_running=False, _messages=(), rgym_frames=0, rgym_stall_s=2.0,
                        rgym_buf_mark=None, _rgym_buffered=lambda: buffered[0])
    busy = lambda: proxy.GateProtocol.rgym_busy(p)
    assert busy()                                       # bytes on the way: in flight
    now[0] += 1.9
    assert busy()
    now[0] += 0.2
    assert not busy()                                   # none drained for 2 s: the agent is not reading
    buffered[0] = 4000                                  # it read some: in flight again, for a fresh 2 s
    assert busy()
    now[0] += 2.1
    assert not busy()
    buffered[0] = 0
    assert not busy() and p.rgym_buf_mark is None
    p.rgym_stall_s, buffered[0] = None, 10                 # not a synced stream: bytes waiting are always in flight
    now[0] += 60
    assert busy()


async def test_a_sync_is_answered_at_once_when_the_agent_closes_during_a_stop(make_gate):
    env = await SyncEnv().start()
    try:
        h, ws, rid = await _open(make_gate, env, limits={"stream_sync_timeout_s": 5})
        waiting = asyncio.create_task(_sync(h, {"streams": {rid: 3}, "handled": {rid: 1}}))
        await asyncio.sleep(0.05)
        t0 = time.monotonic()
        await ws.close()                               # the agent goes away while the frames are owed
        assert await asyncio.wait_for(waiting, 3) == (200, {"ok": True, "unconfirmed": []})
        assert time.monotonic() - t0 < 2 and await _inflight(h) == 0
    finally:
        await env.close()


class Mislabels(Environment):
    """A first-party service whose sim path labels its data `live` (a label only real mode may produce)."""

    async def replay(self, req):
        context(req).provenance = "live" if req.path == "/bug" else "archive"
        return self.response(200, "{}", content_type="application/json")


async def test_a_label_the_runtime_flags_is_in_the_row_and_the_stats_and_never_reaches_the_agent(make_gate, tmp_path):
    spec = {"name": "echo", "hosts": ["echo.example"], "default": False, "money": False,
            "modes": {"real": "authored", "sim": "replay"}, "labels": ["archive", "live", "refused"],
            "writes": {"classifier": "none", "policy": "refuse"}}
    server = TestServer(Mislabels(spec, mode="sim", state_dir=tmp_path).app())
    await server.start_server()
    try:
        h = await make_gate(envs={"echo": {"target": f"http://127.0.0.1:{server.port}"}})
        for path in ("/ok", "/bug"):
            async with h.session.get(h.url("echo.example", path)) as r:
                assert r.status == 200 and not [k for k in r.headers if k.lower().startswith("x-rgym-")]
        await h.settle(lambda: len([r for r in h.rows("http") if r["leg"] == "agent"]) == 2)
        rows = {r["path"]: r for r in h.rows("http") if r["leg"] == "agent"}
        assert (rows["/bug"]["provenance"], rows["/bug"]["provenance_check"]) == ("live", "mode")
        assert "provenance_check" not in rows["/ok"]
        assert (await h.control("GET", "/stats"))["provenance_mismatches"] == 1
    finally:
        await server.close()


class RacingEnv(SyncEnv):
    """Syncs its opening from inside the upgrade handler, right after its 101, before the gate can have read it."""
    gate_port = 0

    async def _ws(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(compress=False)
        ws.headers["X-RGYM-Stream"] = "sync"
        await ws.prepare(request)
        rid = request.headers["X-RGYM-Request"]
        self.rids.append(rid)
        self.socks[rid] = ws
        async with aiohttp.ClientSession() as s:
            async with s.post(f"http://127.0.0.1:{self.gate_port}/stream/sync", json={"handled": {rid: 1}}) as r:
                self.answer = await r.json()
        async for _ in ws:
            pass
        return ws


async def test_a_sync_that_races_the_101_waits_for_the_dial_and_is_applied(make_gate):
    """The environment can sync right after its 101, before the gate has read it."""
    env = await RacingEnv().start()
    try:
        h = await make_gate(envs={"echo": {"target": f"http://127.0.0.1:{env.port}"}})
        env.gate_port = h.gate.control_port
        ws = await h.session.ws_connect(h.url("echo.example", "/sync"))
        await h.settle(lambda: hasattr(env, "answer"), timeout=3)
        assert env.answer == {"ok": True, "unconfirmed": []} and await _inflight(h) == 0
        assert h.rows("stream_unhandled") == []
        await ws.close()
    finally:
        await env.close()


async def test_a_close_frame_the_agent_never_reads_counts_as_a_slow_consumer():
    """The relay's bounded close toward an agent on a synced stream: when it times out the agent is dropped and the
    stream reports a slow consumer, as for any other write."""
    from rgym.gate import ws as ws_mod

    class Server:                                        # the environment's side: it closes
        closed = False

        async def receive(self):
            if self.closed:
                return aiohttp.WSMessage(aiohttp.WSMsgType.CLOSED, None, None)
            self.closed = True
            return aiohttp.WSMessage(aiohttp.WSMsgType.CLOSE, 1000, "")

        async def close(self, code=1000, message=b""):
            self.closed = True

    class Agent:                                         # never reads: its close never completes
        closed = False
        gone = asyncio.Event()                           # set by the abort: its reads end

        async def receive(self):
            await self.gone.wait()
            return aiohttp.WSMessage(aiohttp.WSMsgType.CLOSED, None, None)

        async def close(self, code=1000, message=b""):
            await asyncio.Event().wait()

    class Frames:
        def write(self, *a, **kw):
            pass

    sync = SimpleNamespace(timeout_s=0.1, slow=[], take=lambda: None, wrote=lambda: None)
    sync.slow_consumer = lambda: sync.slow.append(True)
    aborted: list = []
    st = ws_mod.WsState(conn="c1", frames=Frames())
    agent = Agent()

    def abort() -> None:
        aborted.append(True)
        agent.gone.set()
    await asyncio.wait_for(ws_mod.relay(agent, Server(), st, now=lambda: 0, busy=lambda n: None, write_timeout=5,
                                        abort_client=abort, sync=sync), 5)
    assert sync.slow == [True] and aborted


async def test_a_frames_limit_runs_from_when_the_environment_can_start_on_it():
    """Frames are handled one at a time: a burst the environment works through never expires, however long it
    takes in all; a stream that stops progressing is released whole after one limit, and logged once."""
    from rgym.gate.inflight import SyncedStream
    busy, expired = [0], []
    s = SyncedStream("r-1", "c1", lambda n: busy.__setitem__(0, busy[0] + n), timeout_s=0.2,
                     on_expire=lambda st, n, held_ms: expired.append((n, held_ms)))
    for _ in range(4):
        s.take()
    for k in range(1, 4):                                # one frame handled every 0.15 s: 0.45 s in all
        await asyncio.sleep(0.15)
        s.handled_to(k)
    assert expired == [] and s.in_hand == 1 and busy == [1]
    await asyncio.sleep(0.3)                             # then no progress: the last frame goes
    assert [n for n, _ in expired] == [1] and busy == [0]

    for _ in range(3):
        s.take()
    await asyncio.sleep(0.3)                             # stuck from the first: all three at once
    assert [n for n, _ in expired] == [1, 3] and s.in_hand == 0 and busy == [0] and s.expired == 4
    s.close()
