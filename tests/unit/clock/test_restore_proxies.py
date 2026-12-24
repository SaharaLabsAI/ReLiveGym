"""The control API's proxies of pausing and forking:
``/gate/park`` and ``/gate/meters`` to the gate, ``/volumes/scan`` and ``/volumes/blobs`` to the
detector, the last two relayed chunk by chunk."""
import asyncio
import json

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from rgym.clock import control

CREEP = (1, 1_000_000)
SCAN_A = b'{"v":1,"id":"ck-1","t":1,"roots":{"workspace":"/workspace"}}\n' + b'{"r":"workspace","p":".","k":"d"}\n' * 2000
SCAN_B = b'{"end":true,"entries":2000}\n'
FRAMES = bytes(range(256)) * 300                   # stands for blob frames: bytes that are not text


class Peers:
    """A fake gate and a fake detector on 127.0.0.1:0."""

    def __init__(self):
        self.seen = []                   # (path, content type, body) of every request
        self.release = asyncio.Event()   # the scan's last part is sent once this is set
        self.stall = False               # ... or never
        self.scanned = True              # False: the detector holds no scan
        self.servers = []

    async def _record(self, request):
        self.seen.append((request.path, request.content_type, await request.read()))

    async def park(self, request):
        await self._record(request)
        on = (await request.json())["on"]
        return web.json_response({"on": on, "parked": 2 if on else 0, "upstream": 1})

    async def meters(self, request):
        await self._record(request)
        return web.json_response({"seq": 41, "meters": {"routes": {"openai": {"calls": 3, "usd": 0.125}}}})

    async def scan(self, request):
        await self._record(request)
        resp = web.StreamResponse(headers={"Content-Type": "application/x-ndjson"})
        await resp.prepare(request)
        await resp.write(SCAN_A)
        await self.release.wait()
        if self.stall:
            await asyncio.sleep(3600)
        await resp.write(SCAN_B)
        await resp.write_eof()
        return resp

    async def blobs(self, request):
        await self._record(request)
        if not self.scanned:
            return web.json_response({"error": "no_scan", "detail": "no scan in memory"}, status=409)
        return web.Response(body=FRAMES, content_type="application/octet-stream")

    async def start(self):
        gate, det = web.Application(), web.Application()
        gate.add_routes([web.post("/park", self.park), web.get("/meters", self.meters)])
        det.add_routes([web.post("/volumes/scan", self.scan), web.post("/volumes/blobs", self.blobs)])
        urls = []
        for app in (gate, det):
            server = TestServer(app)
            await server.start_server()
            self.servers.append(server)
            urls.append(str(server.make_url("")).rstrip("/"))
        self.gate_url, self.detector_url = urls

    async def close(self):
        self.release.set()
        for s in self.servers:
            await s.close()


@pytest.fixture
async def proxied(kit, api):
    """``(svc, client, peers)``: a clock between the driver and the fake gate and detector."""
    peers = Peers()
    await peers.start()
    svc = await kit.start(rate_tools=CREEP, gate_url=peers.gate_url, detector_url=peers.detector_url)
    yield svc, await api(svc), peers
    await peers.close()


async def test_park_and_meters_reach_the_gate(proxied):
    svc, c, peers = proxied
    r = await c.post("/gate/park", json={"on": True})
    assert r.status == 200 and await r.json() == {"on": True, "parked": 2, "upstream": 1}
    assert peers.seen[-1] == ("/park", "application/json", b'{"on":true}')
    assert await (await c.post("/gate/park", json={"on": False})).json() == {"on": False, "parked": 0, "upstream": 1}
    r = await c.get("/gate/meters")
    assert r.status == 200 and await r.json() == {"seq": 41, "meters": {"routes": {"openai": {"calls": 3, "usd": 0.125}}}}
    assert peers.seen[-1][0] == "/meters" and len(peers.seen) == 3
    assert (await c.post("/gate/park", data=b"not json")).status == 400 and len(peers.seen) == 3


async def test_a_scan_is_relayed_while_the_detector_writes_it(proxied):
    svc, c, peers = proxied
    r = await c.post("/volumes/scan", json={"id": "ck-1"})
    assert r.status == 200 and r.content_type == "application/x-ndjson"
    first = await asyncio.wait_for(r.content.readexactly(len(SCAN_A)), 3)      # before the scan has finished
    peers.release.set()
    assert first + await asyncio.wait_for(r.content.read(), 3) == SCAN_A + SCAN_B
    assert peers.seen == [("/volumes/scan", "application/json", b'{"id":"ck-1"}')] and svc.errors == 0


async def test_blobs_come_back_as_bytes_and_the_detector_s_refusal_passes_through(proxied):
    svc, c, peers = proxied
    hashes = ["ab" * 32, "cd" * 32]
    r = await c.post("/volumes/blobs", json={"hashes": hashes})
    assert r.status == 200 and r.content_type == "application/octet-stream" and await r.read() == FRAMES
    assert peers.seen[-1][0] == "/volumes/blobs" and json.loads(peers.seen[-1][2]) == {"hashes": hashes}
    peers.scanned = False                          # the detector restarted: the driver scans again
    r = await c.post("/volumes/blobs", json={"hashes": hashes})
    assert r.status == 409 and await r.json() == {"error": "no_scan", "detail": "no scan in memory"}
    r = await c.post("/volumes/blobs", data=b"[1]")                            # not a JSON object: never sent on
    assert r.status == 400 and len(peers.seen) == 2
    r = await c.post("/volumes/blobs", json={"hashes": ["0" * 64] * 16500})    # over 1 MiB: refused by the clock
    assert r.status == 413 and len(peers.seen) == 2 and svc.errors == 0


async def test_a_cut_relay_is_never_a_complete_body_and_a_missing_peer_is_502(proxied, kit, api, monkeypatch):
    svc, c, peers = proxied
    monkeypatch.setattr(control, "VOLUMES_IDLE_S", 0.2)
    peers.stall = True
    peers.release.set()
    r = await c.post("/volumes/scan", json={"id": "ck-2"})
    assert r.status == 200
    with pytest.raises(aiohttp.ClientPayloadError):
        await asyncio.wait_for(r.read(), 3)
    assert svc.errors == 0

    lone = await kit.start(rate_tools=CREEP, gate_url="http://127.0.0.1:9", detector_url="http://127.0.0.1:9")
    client = await api(lone)
    for method, path in (("POST", "/gate/park"), ("GET", "/gate/meters"), ("POST", "/volumes/scan"),
                         ("POST", "/volumes/blobs")):
        r = await client.request(method, path, json={} if method == "POST" else None)
        assert r.status == 502 and (await r.json())["error"] == "peer_unreachable", path
    assert lone.errors == 0
