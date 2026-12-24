"""The control API's proxies to the environments and the detector's journal."""
import asyncio

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from rgym.clock import control
from rgym.clock.control import make_app
from rgym.clock.service import ClockConfig, ConfigError

CREEP = (1, 1_000_000)
TAR_A, TAR_B = b"A" * 70_000, b"B" * 30_000


class Peers:
    """A fake environment and a fake detector on 127.0.0.1:0."""

    def __init__(self):
        self.seen = []                   # (path, headers, body) of every request
        self.release = asyncio.Event()   # the snapshot's second half is sent once this is set
        self.stall = False               # the snapshot never sends its second half
        self.health_status = 200
        self.servers = []

    async def _record(self, request):
        self.seen.append((request.path, dict(request.headers), await request.read()))

    async def snapshot(self, request):
        await self._record(request)
        resp = web.StreamResponse(headers={"Content-Type": "application/x-tar"})
        await resp.prepare(request)
        await resp.write(TAR_A)
        await self.release.wait()
        if self.stall:
            await asyncio.sleep(3600)
        await resp.write(TAR_B)
        await resp.write_eof()
        return resp

    async def env_health(self, request):
        await self._record(request)
        return web.json_response({"ok": self.health_status == 200, "env": "echo"}, status=self.health_status)

    async def commit(self, request):
        await self._record(request)
        return web.json_response({"t": 7, "roots": {"workspace": {"commit": "abc", "changed": True}}})

    async def no_target(self, request):
        await self._record(request)
        return web.json_response({"error": "no_target", "detail": "main is not running"}, status=503)

    async def start(self):
        env, det = web.Application(), web.Application()
        env.add_routes([web.get("/rgym/snapshot", self.snapshot), web.get("/rgym/health", self.env_health)])
        det.add_routes([web.post("/journal/commit", self.commit), web.get("/journal/status", self.no_target),
                        web.get("/health", self.env_health)])
        urls = []
        for app in (env, det):
            server = TestServer(app)
            await server.start_server()
            self.servers.append(server)
            urls.append(str(server.make_url("")).rstrip("/"))
        self.env_url, self.detector_url = urls

    async def close(self):
        self.release.set()
        for s in self.servers:
            await s.close()


@pytest.fixture
async def proxied(kit):
    """``(svc, client, peers)``: a clock whose RGYM_ENVS names the fake environment ``echo``."""
    peers = Peers()
    await peers.start()
    svc = await kit.start(rate_tools=CREEP, detector_url=peers.detector_url,
                          envs={"echo": peers.env_url, "gone": "http://127.0.0.1:9"})
    client = TestClient(TestServer(make_app(svc)))
    await client.start_server()
    yield svc, client, peers
    await client.close()
    await peers.close()


async def test_snapshot_is_streamed_as_received(proxied):
    svc, c, peers = proxied
    r = await c.get("/env/echo/snapshot")
    assert r.status == 200 and r.content_type == "application/x-tar"
    first = await asyncio.wait_for(r.content.readexactly(len(TAR_A)), 3)   # before the environment has finished
    peers.release.set()
    assert first + await asyncio.wait_for(r.content.read(), 3) == TAR_A + TAR_B
    path, headers, _ = peers.seen[0]
    assert path == "/rgym/snapshot" and not any(k.lower() == "x-rgym-request" for k in headers)
    assert svc.errors == 0


async def test_snapshot_cut_after_the_head_is_never_a_complete_body(proxied, monkeypatch):
    svc, c, peers = proxied
    monkeypatch.setattr(control, "SNAPSHOT_IDLE_S", 0.2)
    peers.stall = True
    peers.release.set()
    r = await c.get("/env/echo/snapshot")
    assert r.status == 200
    with pytest.raises(aiohttp.ClientPayloadError):
        await asyncio.wait_for(r.read(), 3)
    assert svc.errors == 0


async def test_environment_health_unknown_and_unreachable(proxied):
    svc, c, peers = proxied
    for path in ("/env/nope/health", "/env/nope/snapshot"):
        r = await c.get(path)
        assert r.status == 404 and (await r.json())["error"] == "unknown_env"
    r = await c.get("/env/echo/health")
    assert r.status == 200 and await r.json() == {"ok": True, "env": "echo"}
    peers.health_status = 503                          # the upstream status passes through
    r = await c.get("/env/echo/health")
    assert r.status == 503 and (await r.json())["ok"] is False
    assert not any(k.lower() == "x-rgym-request" for k in peers.seen[-1][1])
    for path in ("/env/gone/health", "/env/gone/snapshot"):
        r = await c.get(path)
        assert r.status == 502 and (await r.json())["error"] == "peer_unreachable"


async def test_journal_and_detector_routes_pass_through(proxied, kit):
    svc, c, peers = proxied
    r = await c.post("/journal/commit", json={"reason": "checkpoint", "id": "ck-20260401T1000Z"})
    assert r.status == 200 and (await r.json())["roots"]["workspace"]["commit"] == "abc"
    assert peers.seen[-1][0] == "/journal/commit" and peers.seen[-1][2] == b'{"reason":"checkpoint","id":"ck-20260401T1000Z"}'
    r = await c.get("/journal/status")
    assert r.status == 503 and (await r.json())["error"] == "no_target"
    assert (await c.get("/detector/health")).status == 200 and peers.seen[-1][0] == "/health"
    assert (await c.post("/journal/commit", data=b"not json")).status == 400

    lone = await kit.start(rate_tools=CREEP, detector_url="http://127.0.0.1:9")
    client = TestClient(TestServer(make_app(lone)))
    await client.start_server()
    try:
        for method, path in (("POST", "/journal/commit"), ("GET", "/journal/status"), ("GET", "/detector/health")):
            r = await client.request(method, path, json={"reason": "checkpoint", "id": "x"} if method == "POST" else None)
            assert r.status == 502 and (await r.json())["error"] == "peer_unreachable"
    finally:
        await client.close()


def test_rgym_envs_config():
    base = {"RGYM_MODE": "real"}
    assert ClockConfig.from_env(base).envs == {}
    cfg = ClockConfig.from_env({**base, "RGYM_ENVS": '{"exchange": "http://exchange:8080/", "web": "http://web:8080"}'})
    assert cfg.envs == {"exchange": "http://exchange:8080", "web": "http://web:8080"}
    for bad in ("not json", "[1]", '{"Bad Name": "http://x:8080"}', '{"web": "web:8080"}', '{"web": 8080}',
                '{"web": "http://web:8080/path"}'):
        with pytest.raises(ConfigError):
            ClockConfig.from_env({**base, "RGYM_ENVS": bad})
