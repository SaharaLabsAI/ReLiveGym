"""Control API on port 7000 and the detector provider's RPCs."""
import asyncio
import json

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from rgym.clock.control import make_app
from rgym.clock.policy import DetectorProvider

NS = 1_000_000_000
CREEP = (1, 1_000_000)


@pytest.fixture
async def api(kit):
    """``api(svc)`` -> an aiohttp test client on the clock's control app."""
    clients = []

    async def make(svc):
        client = TestClient(TestServer(make_app(svc)))
        await client.start_server()
        clients.append(client)
        return client
    yield make
    for c in clients:
        await c.close()


class FakePeers:
    """A fake detector and a fake gate on 127.0.0.1:0 with scriptable answers."""

    def __init__(self):
        self.scans, self.barriers = [], 0
        self.scan_answer = {"superseded": False, "quiescent": True, "reason": "quiescent", "missing": [],
                            "ran": [], "scan_ms": 8.0, "unregistered_timed_waits": None}
        self.barrier_answer = {"inflight": 0, "activity": 10, "settled": True, "model_inflight": 0, "model_seq": 0}
        self.scan_gate = None            # asyncio.Event: hold /scan open
        self.servers = []

    async def scan(self, request):
        body = await request.json()
        self.scans.append(body)
        if self.scan_gate is not None:
            await self.scan_gate.wait()
        return web.json_response({"scan_id": body["scan_id"], **self.scan_answer})

    async def barrier(self, request):
        self.barriers += 1
        return web.json_response(self.barrier_answer)

    async def start(self):
        def fixed(answer):
            async def handler(request):
                return web.json_response(answer(request) if callable(answer) else answer)
            return handler

        det, gate = web.Application(), web.Application()
        det.add_routes([web.post("/scan", self.scan),
                        web.get("/ps", fixed(lambda r: {"procs": [{"pid": 1}], "threads": r.query.get("threads")})),
                        web.post("/threads", fixed({"threads": []}))])
        gate.add_routes([web.post("/barrier", self.barrier),
                         web.get("/stats", fixed({"requests": 3})),
                         web.post("/flush", fixed({"seq": 9, "fsynced": True}))])
        urls = []
        for app in (det, gate):
            server = TestServer(app)
            await server.start_server()
            self.servers.append(server)
            urls.append(str(server.make_url("")).rstrip("/"))
        return urls

    async def close(self):
        for s in self.servers:
            await s.close()


@pytest.fixture
async def peers():
    p = FakePeers()
    p.detector_url, p.gate_url = await p.start()
    yield p
    await p.close()


async def test_hold_release_state_and_log_over_http(kit, api):
    svc = await kit.start(rate_tools=CREEP)
    c = await api(svc)
    assert (await c.get("/health")).status == 200 and await (await c.get("/health")).json() == {"ok": True}
    st = await (await c.get("/state")).json()
    assert st["holds"] == ["boot"] and st["rate"] == [0, 1] and st["mode"] == "sim" and st["log_seq"] == 1
    assert set(st) >= {"ended", "t_wall_ns", "vmono_ns", "v_realtime_ns", "rate_tools", "rate_model", "model_seq",
                       "near_flow", "stall_flow", "epoch", "nsegments", "short_wait_ms", "end_iso", "generation",
                       "connections", "driver_deadlines", "watches", "quiescence"}
    r = await c.post("/hold", json={"name": "exec-1"})
    held = await r.json()
    assert r.status == 200 and held["holds"] == ["boot", "exec-1"] and held["v_realtime_iso"] == st["start_iso"]
    assert set(held) == {"holds", "vmono_ns", "v_realtime_ns", "v_realtime_iso", "epoch"}
    assert (await (await c.post("/release", json={"name": "boot"})).json())["holds"] == ["exec-1"]
    assert (await c.post("/release", json={"name": "never-set"})).status == 200
    r = await c.post("/hold_on_exit", json={"pid": 77, "starttime": 12345, "name": "exit-1"})
    assert (await r.json())["watches"] == [{"pid": 77, "starttime": 12345, "name": "exit-1"}]
    r = await c.post("/model_inflight", json={"count": 2, "seq": 3})
    assert await r.json() == {"applied": True, "model_inflight": 2, "model_seq": 3}
    r = await c.post("/model_inflight", json={"count": 0, "seq": 3})
    assert await r.json() == {"applied": False, "model_inflight": 2, "model_seq": 3}

    log = await (await c.get("/log")).json()
    file_rows = [json.loads(line) for line in (svc.dir / "clock.jsonl").read_text().splitlines()]
    assert log["rows"] == file_rows and log["next"] == len(file_rows) == svc.state()["log_seq"]
    assert [r["seq"] for r in file_rows] == list(range(1, len(file_rows) + 1))
    assert all(set(r) >= {"seq", "ev", "t_wall_ns", "vmono_ns", "v_realtime_iso", "rate"} for r in file_rows)
    page = await (await c.get("/log", params={"since": "1", "limit": "2"})).json()
    assert [r["seq"] for r in page["rows"]] == [2, 3] and page["next"] == 3
    assert await (await c.get("/log", params={"since": str(log["next"])})).json() == {"rows": [], "next": log["next"]}


async def test_bad_input_is_400_and_unreachable_peers_are_502(kit, api):
    svc = await kit.start(rate_tools=CREEP, gate_url="http://127.0.0.1:9", detector_url="http://127.0.0.1:9")
    c = await api(svc)
    for path, body, code in [
        ("/hold", {"name": "Bad Name"}, "bad_name"), ("/hold", {}, "bad_name"), ("/release", {"name": "-x"}, "bad_name"),
        ("/wait_until", {"realtime_iso": "2026-04-01T09:10:00", "timeout_s": 5, "hold": None}, "bad_time"),
        ("/wait_until", {"realtime_iso": "2026-04-01T09:10:00Z", "timeout_s": 3601, "hold": None}, "bad_request"),
        ("/wait_until", {"realtime_iso": "2026-04-01T09:10:00Z", "timeout_s": 5, "hold": "UPPER"}, "bad_name"),
        ("/hold_on_exit", {"pid": "7", "starttime": 1, "name": "exit-1"}, "bad_request"),
        ("/model_inflight", {"count": -1, "seq": 1}, "bad_request"), ("/model_inflight", {"count": 1, "seq": 0}, "bad_request"),
    ]:
        r = await c.post(path, json=body)
        assert r.status == 400 and (await r.json())["error"] == code, (path, body)
    r = await c.post("/hold", data=b"not json")
    assert r.status == 400 and set(await r.json()) == {"error", "detail"}
    for method, path in (("GET", "/ps"), ("POST", "/threads"), ("GET", "/gate/stats"), ("POST", "/gate/flush")):
        r = await c.request(method, path, json={} if method == "POST" else None)
        assert r.status == 502 and (await r.json())["error"] == "peer_unreachable"
    assert svc.state()["holds"] == ["boot"] and svc.errors == 0
    svc.ready = False
    assert (await c.get("/health")).status == 503 and (await c.get("/state")).status == 503


async def test_wait_until_long_poll_and_proxies(kit, api, peers):
    svc = await kit.start(rate_tools=CREEP, gate_url=peers.gate_url, detector_url=peers.detector_url)
    c = await api(svc)
    await c.post("/release", json={"name": "boot"})
    poll = asyncio.create_task(c.post("/wait_until", json={"realtime_iso": "2026-04-01T11:00:00+01:00",
                                                           "timeout_s": 5, "hold": "arrived"}))
    while not svc.deadlines:
        await asyncio.sleep(0.001)
    await svc.advance_once()                       # the driver deadline is a jump target
    body = await (await poll).json()
    assert body == {"reached": True, "holds": ["arrived"], "vmono_ns": svc.V(), "v_realtime_iso": "2026-04-01T10:00:00.000000Z"}
    r = await c.post("/wait_until", json={"realtime_iso": "2026-04-01T12:00:00Z", "timeout_s": 0.05, "hold": None})
    assert (await r.json())["reached"] is False    # held: reached only by the wall timeout

    assert await (await c.get("/ps", params={"threads": "1"})).json() == {"procs": [{"pid": 1}], "threads": "1"}
    assert await (await c.post("/threads", json={"ids": [[1, 1]]})).json() == {"threads": []}
    assert await (await c.get("/gate/stats")).json() == {"requests": 3}
    assert await (await c.post("/gate/flush", json={})).json() == {"seq": 9, "fsynced": True}


async def test_detector_provider_scan_then_barrier(kit, peers):
    svc = await kit.start(fake=False, quiescence="detector", rate_tools=CREEP, scan_delta_ms=5,
                          gate_url=peers.gate_url, detector_url=peers.detector_url)
    provider = svc.provider
    assert isinstance(provider, DetectorProvider) and svc.state()["quiescence"]["provider"] == "detector"
    check = lambda first=True, cancel=None: provider.check(exempt=[(7, 8)], watch=[(4242, 99)], first=first,
                                                           cancel=cancel or asyncio.Event())
    v = await check()
    assert (v.quiescent, v.reason) == (False, "gate_activity")               # the first barrier only takes the baseline
    v = await check(first=False)
    assert (v.quiescent, v.reason, v.scan_ms) == (True, "quiescent", 8.0) and peers.barriers == 2
    first, second = peers.scans
    assert first["exempt"] == [[7, 8]] and first["watch"] == [[4242, 99]] and first["delta_ms"] == 5
    assert (first["early_out"], second["early_out"]) == (False, True) and second["scan_id"] > first["scan_id"]
    assert first["timed_waits"] is True and second["timed_waits"] is True       # the list with every quiet pair

    peers.barrier_answer = dict(peers.barrier_answer, activity=11)           # a request came and went since the last barrier
    v = await check(first=False)
    assert (v.quiescent, v.reason) == (False, "gate_activity")
    v = await check(first=False)
    assert (v.quiescent, v.reason) == (True, "quiescent")                    # ... and that barrier was the new baseline
    peers.barrier_answer = dict(peers.barrier_answer, settled=False)
    v = await check(first=False)
    assert (v.quiescent, v.reason) == (False, "gate_unsettled")

    peers.barrier_answer = {"inflight": 1, "activity": 10, "settled": True, "model_inflight": 1, "model_seq": 4}
    assert (await check()).reason == "gate_inflight"
    assert (svc.model_inflight, svc.model_seq) == (1, 4)                     # reconciled by the seq rule
    assert svc.last_gate == {"inflight": 1, "activity": 10}
    peers.scan_answer = dict(peers.scan_answer, quiescent=False, reason="watch_missing", missing=[4242],
                             ran=[{"pid": 5, "tid": 5, "comm": "yes", "state": "R", "exempt": False}])
    before = peers.barriers
    v = await check()
    assert (v.reason, v.missing, v.ran[0]["comm"]) == ("watch_missing", [4242], "yes") and peers.barriers == before

    peers.scan_gate = asyncio.Event()              # a generation change abandons the verdict, not the HTTP call
    cancel = asyncio.Event()
    task = asyncio.create_task(check(cancel=cancel))
    n = len(peers.scans)
    while len(peers.scans) == n:
        await asyncio.sleep(0.001)
    cancel.set()
    assert (await task).reason == "gen_changed"
    peers.scan_gate.set()

    await peers.close()                            # peers gone: never quiescent, never raises
    v = await check()
    assert (v.quiescent, v.reason) == (False, "rpc_error")
    assert [r["peer"] for r in kit.rows(svc, "peer_error")] == ["detector"]
    await check()
    assert len(kit.rows(svc, "peer_error")) == 1   # at most one row per 10 s


async def test_detector_provider_carries_unregistered_timed_waits_to_the_clock(kit, peers):
    """End to end over HTTP: the scan asks for the list, the clock holds on a non-empty one,
    and an answer without the field is an empty list."""
    svc = await kit.start(fake=False, quiescence="detector", rate_tools=CREEP, scan_delta_ms=5, scan_max_wait_ms=0,
                          gate_url=peers.gate_url, detector_url=peers.detector_url)
    await svc.provider.check(exempt=[], watch=[], first=True, cancel=asyncio.Event())      # the activity baseline
    svc.release("boot")
    a = kit.shim(svc, 100, 100)
    v0 = svc.V()
    a.wait(1, v0 + 600 * NS)
    peers.scan_answer = dict(peers.scan_answer, unregistered_timed_waits=[
        {"pid": 100, "tid": 100, "comm": "sleep", "syscall": "ppoll"},                    # the registered waiter itself
        {"pid": 300, "tid": 300, "comm": "python3", "syscall": "rt_sigtimedwait"}])
    await svc.advance_once()
    assert peers.scans[-1]["timed_waits"] is True and peers.scans[-1]["exempt"] == []
    assert svc.jumps == 0 and svc.last_reason == "unvirtualized_wait" and svc.page.k == (1, 1)
    assert [(r["comm"], r["syscall"]) for r in kit.rows(svc, "unvirtualized")] == [("python3", "rt_sigtimedwait")]
    del peers.scan_answer["unregistered_timed_waits"]                                     # a detector without the field
    for _ in range(100):                           # on Linux the first check can end in the tick of the rate change
        svc.retry_at = 0
        await svc.advance_once()
        if svc.jumps:
            break
        assert svc.last_reason == "same_tick"
        await asyncio.sleep(0.001)
    assert svc.jumps == 1 and svc.V() >= v0 + 600 * NS and svc.errors == 0

    off = await kit.start(fake=False, quiescence="detector", rate_tools=CREEP, unvirtualized="ignore",
                          gate_url=peers.gate_url, detector_url=peers.detector_url)
    await off.provider.check(exempt=[], watch=[], first=True, cancel=asyncio.Event())
    assert peers.scans[-1]["timed_waits"] is False                                        # the old request, the old pass


async def test_unregistered_timed_waits_are_logged_once_and_registered_waiters_dropped(kit):
    unreg = [{"pid": 100, "tid": 100, "comm": "sleep", "syscall": "ppoll"},          # a registered waiter
             {"pid": 300, "tid": 300, "comm": "go", "syscall": "futex"},
             {"pid": 300, "tid": 301, "comm": "go", "syscall": "futex"},
             {"pid": 200, "tid": 200, "comm": "bash", "syscall": "posix_timer"}]     # pid holds a timer connection
    provider = kit.FakeProvider(kit.Verdict(False, "thread_state", unregistered=unreg))
    svc = await kit.start(provider=provider, rate_tools=CREEP)
    svc.release("boot")
    a, helper = kit.shim(svc, 100, 100), kit.shim(svc, 200, 201)
    a.wait(1, svc.V() + 60 * NS)
    helper.wait(1, svc.V() + 90 * NS, kind=9)
    await svc.advance_once()
    rows = kit.rows(svc, "unvirtualized")
    assert [(r["comm"], r["syscall"], r["tid"]) for r in rows] == [("go", "futex", 300)]
    svc.retry_at = 0
    await svc.advance_once()
    assert len(kit.rows(svc, "unvirtualized")) == 1 and svc.jumps == 0


async def test_a_waiter_whose_wait_ends_during_the_scan_is_not_reported_as_unvirtualized(kit):
    """The detector saw the registered waiter in its `ppoll`; its CANCEL arrives before the verdict."""
    unreg = [{"pid": 100, "tid": 100, "comm": "tokio-rt-worker", "syscall": "ppoll"},
             {"pid": 300, "tid": 300, "comm": "go", "syscall": "futex"}]
    provider = kit.FakeProvider(kit.Verdict(False, "thread_state", unregistered=unreg))
    provider.gate = asyncio.Event()
    svc = await kit.start(provider=provider, rate_tools=CREEP)
    svc.release("boot")
    a, b = kit.shim(svc, 100, 100), kit.shim(svc, 100, 101)
    a.wait(1, svc.V() + 60 * NS)
    b.wait(1, svc.V() + 90 * NS)
    task = asyncio.create_task(svc.advance_once())
    await provider.entered.wait()
    a.cancel(1)                                    # the wait ends while the scan is under way
    provider.gate.set()
    await task
    assert svc.last_reason == "gen_changed" and kit.rows(svc, "unvirtualized") == []      # the stale list is dropped
    provider.entered.clear()
    a.wait(2, svc.V() + 60 * NS)                   # registered again and quiet through the next scan
    task = asyncio.create_task(svc.advance_once())
    await provider.entered.wait()
    provider.gate.set()
    await task
    assert [(r["comm"], r["syscall"]) for r in kit.rows(svc, "unvirtualized")] == [("go", "futex")]
