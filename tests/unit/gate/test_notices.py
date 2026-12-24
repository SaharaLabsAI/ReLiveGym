"""Connection notices and the ``client`` field of the agent-leg rows."""
import asyncio
import re
import socket
import ssl

import pytest
from aiohttp import web

from rgym.gate.notices import ConnNotifier

CONN_RE = re.compile(r"^c-[0-9a-f]{12}$")


class Detector:
    """A fake detector: ``POST /conn`` records each batch and answers ``status``."""

    def __init__(self):
        self.batches: list[list[dict]] = []
        self.status = 202
        self.url = ""
        self._runner: web.AppRunner | None = None

    async def conn(self, request):
        self.batches.append((await request.json())["conns"])
        return web.json_response({}, status=self.status)

    @property
    def notices(self) -> list[dict]:
        return [n for b in self.batches for n in b]

    async def start(self):
        app = web.Application()
        app.router.add_post("/conn", self.conn)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        await web.TCPSite(self._runner, "127.0.0.1", 0).start()
        self.url = f"http://127.0.0.1:{self._runner.addresses[0][1]}"

    async def close(self):
        await self._runner.cleanup()


@pytest.fixture
async def detector():
    d = Detector()
    await d.start()
    yield d
    await d.close()


async def _settle(cond, timeout=3.0):
    async with asyncio.timeout(timeout):
        while not cond():
            await asyncio.sleep(0.005)


async def test_notices_are_batched_and_failed_batches_dropped(detector):
    n = ConnNotifier(detector.url)
    n.start()
    try:
        for i in range(150):
            n.notify(f"c-{i:012x}", 40000 + i, 443, 7)
        await _settle(lambda: len(detector.notices) == 150)
        assert [len(b) for b in detector.batches] == [100, 50]          # a full batch at once, the rest after the wait
        assert detector.notices[0] == {"conn": "c-000000000000", "port": 40000, "gate_port": 443, "t": 7}
        detector.status = 503                                           # e.g. the detector's no_target
        for i in range(3):
            n.notify(f"c-{i:012x}", 1, 443, 8)
        await _settle(lambda: n.dropped == 3)
        assert n.stats() == {"sent": 150, "dropped": 3}
    finally:
        await n.close()
    off = ConnNotifier(None)                                            # no detector_url: notices are off
    off.start()
    off.notify("c-000000000000", 1, 443, 1)
    assert not off.enabled and off.stats() == {"sent": 0, "dropped": 0}
    await off.close()


async def test_a_notice_per_accepted_agent_connection(make_gate, detector):
    h = await make_gate(detector_url=detector.url)
    local = []
    for _ in range(3):                                                  # plain, never a request
        _, w = await asyncio.open_connection("127.0.0.1", h.gate.http_port)
        local.append((w, w.get_extra_info("sockname")[1], h.gate.http_port))
    _, w = await h.raw("echo.example")                                  # TLS
    local.append((w, w.get_extra_info("sockname")[1], h.gate.https_port))
    assert (await h.egress("GET", "/plain", f"http://data.example:{h.up.port}"))[0] == 200     # world leg: none
    await _settle(lambda: len(detector.notices) == 4)
    await asyncio.sleep(0.15)                                           # nothing else follows
    got = sorted((n["port"], n["gate_port"]) for n in detector.notices)
    assert got == sorted((port, gate_port) for _, port, gate_port in local)
    assert all(CONN_RE.match(n["conn"]) and n["t"] == h.clock.v for n in detector.notices)
    assert len({n["conn"] for n in detector.notices}) == 4
    assert (await h.control("GET", "/stats"))["conn_notices"] == {"sent": 4, "dropped": 0}
    for w, _, _ in local:
        w.close()


async def test_rows_carry_client(make_gate, detector):
    h = await make_gate(detector_url=detector.url)
    r, w = await asyncio.open_connection("127.0.0.1", h.gate.http_port)
    plain_port = w.get_extra_info("sockname")[1]
    for _ in range(2):                                                  # two requests, one connection
        w.write(b"GET /plain HTTP/1.1\r\nHost: echo.example\r\n\r\n")
        assert (await h.read_response(r))[0] == 200
    r, w2 = await h.raw("echo.example")
    tls_port = w2.get_extra_info("sockname")[1]
    w2.write(b"GET /plain HTTP/1.1\r\nHost: api.openai.com\r\n\r\n")    # Host is not the SNI: refused, HTTP stage
    assert (await h.read_response(r))[0] == 421
    sock = socket.create_connection(("127.0.0.1", h.gate.https_port))
    sni_port = sock.getsockname()[1]
    with pytest.raises(ssl.SSLError):                                   # refused, TLS stage
        await asyncio.open_connection(sock=sock, ssl=h.ssl, server_hostname="devbox")
    ws = await h.session.ws_connect(h.url("x.echo.example", "/ws"))
    await ws.close()
    assert (await h.egress("GET", "/plain", f"http://data.example:{h.up.port}"))[0] == 200
    await h.settle(lambda: h.rows("ws_close") and len(detector.notices) == 4)

    by_port = {n["port"]: n["conn"] for n in detector.notices}
    client = lambda port: {"conn": by_port[port], "port": port}
    agent = [x for x in h.rows("http_begin") + h.rows("http") if x["leg"] == "agent"]
    plain = [x for x in agent if x["path"] == "/plain"]
    assert len(plain) == 4 and all(x["client"] == client(plain_port) for x in plain)
    refused = {x["stage"]: x for x in h.rows("refused")}
    assert refused["http"]["client"] == client(tls_port) and refused["tls"]["client"] == client(sni_port)
    ws_rows = [x for x in agent if x["path"] == "/ws"] + h.rows("ws_open") + h.rows("ws_close")
    assert len(ws_rows) == 4 and len({x["client"]["conn"] for x in ws_rows}) == 1
    assert ws_rows[0]["client"]["conn"] in by_port.values()
    world = [x for x in h.rows("http_begin") + h.rows("http") if x["leg"] == "world"]
    assert len(world) == 2 and not [x for x in world if "client" in x]
    w.close()
    w2.close()


async def test_rows_carry_client_with_notices_off_or_failing(make_gate):
    h = await make_gate()                                               # no detector_url
    async with h.session.get(h.url("echo.example", "/plain")) as resp:
        assert resp.status == 200
    row = h.rows("http")[0]
    assert CONN_RE.match(row["client"]["conn"]) and isinstance(row["client"]["port"], int)
    assert (await h.control("GET", "/stats"))["conn_notices"] == {"sent": 0, "dropped": 0}

    down = await make_gate(detector_url="http://127.0.0.1:9")          # nothing listens: accept never waits
    async with down.session.get(down.url("echo.example", "/plain")) as resp:
        assert resp.status == 200
    await down.settle(lambda: down.gate.conn_notices.dropped == 1)
    assert (await down.control("GET", "/stats"))["conn_notices"] == {"sent": 0, "dropped": 1}

