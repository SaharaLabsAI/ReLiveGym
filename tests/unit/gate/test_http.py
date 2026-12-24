import asyncio
import errno
import hashlib
import json
import logging
import os
import shutil

import aiohttp
import pytest
from dnslib import DNSRecord

from rgym.gate import ledger as ledger_mod
from rgym.gate.headers import env_response_headers, imf, llm_response_headers, redact, request_headers
from rgym.gate.inflight import Counters

DATE = "Wed, 01 Apr 2026 09:00:00 GMT"


def test_header_rules_pure():
    req = [("Host", "h.example"), ("Connection", "keep-alive, X-Private"), ("X-Private", "1"), ("TE", "trailers"),
           ("X-RGYM-Agent", "forged"), ("Authorization", "Bearer dummy"), ("OpenAI-Organization", "org"),
           ("Content-Length", "999"), ("Accept-Encoding", "br"), ("Cookie", "a=b")]
    add = [("X-RGYM-Now", "T"), ("X-RGYM-Request", "r1")]
    env = request_headers(req, kind="env", body_len=3, has_body=True, add=add)
    assert env == [("Host", "h.example"), ("Authorization", "Bearer dummy"), ("OpenAI-Organization", "org"),
                   ("Cookie", "a=b"), ("Accept-Encoding", "identity"), ("Content-Length", "3")] + add
    assert request_headers(req, kind="egress", body_len=0, has_body=False) == env[:5]   # nothing X-RGYM-* upstream
    llm = request_headers(req, kind="llm", body_len=0, has_body=False, key="real")
    assert llm == [("Host", "h.example"), ("Cookie", "a=b"), ("Accept-Encoding", "identity"),
                   ("Authorization", "Bearer real")]
    # a `Connection` header that names Host does not remove it; the other named headers still go
    named = request_headers([("Host", "h.example"), ("Connection", "Host, X-Private"), ("X-Private", "1")],
                            kind="llm", body_len=0, has_body=False, key="real")
    assert named == [("Host", "h.example"), ("Accept-Encoding", "identity"), ("Authorization", "Bearer real")]

    up = [("Content-Type", "text/event-stream"), ("Set-Cookie", "x=1"), ("Retry-After", "5"), ("CF-Ray", "abc"),
          ("x-ratelimit-remaining-tokens", "9"), ("X-Request-Id", "r1"), ("Transfer-Encoding", "chunked"),
          ("x-codex-turn-state", "ts"), ("Date", "old"), ("X-RGYM-Provenance", "live"), ("X-RGYM-Rule", "web:0"),
          ("X-RGYM-Other", "1"), ("Server", "up")]
    assert llm_response_headers(up, date=DATE, server="s", extra_keep=frozenset({"x-codex-turn-state"})) == [
        ("Content-Type", "text/event-stream"), ("Retry-After", "5"), ("x-ratelimit-remaining-tokens", "9"),
        ("X-Request-Id", "r1"), ("x-codex-turn-state", "ts"), ("Date", DATE), ("Server", "s")]
    hdrs, prov = env_response_headers(up, date=DATE, server="fallback")
    assert hdrs == [("Content-Type", "text/event-stream"), ("Set-Cookie", "x=1"), ("Retry-After", "5"),
                    ("CF-Ray", "abc"), ("x-ratelimit-remaining-tokens", "9"), ("X-Request-Id", "r1"),
                    ("x-codex-turn-state", "ts"), ("Date", DATE), ("Server", "up")]      # Date in place, Server kept
    assert prov == {"provenance": "live", "source": None, "rule": "web:0", "decision": None}
    assert env_response_headers([("A", "1")], date=DATE, server="nginx")[0] == [("A", "1"), ("Date", DATE),
                                                                                ("Server", "nginx")]
    assert redact([("Cookie", "a=b"), ("X-Api-Key", "k"), ("Accept", "*/*")])[0][1].startswith("sha256:")
    assert redact([("Accept", "*/*")]) == [["Accept", "*/*"]] and len(redact([("Cookie", "a")])[0][1]) == 23
    assert imf(1_775_034_000_999_999_999) == DATE


async def test_round_trip_environment(h):
    target = "/headers?a=%2F&b=1+2&c=%zz"                       # forwarded byte for byte, no re-quoting
    host = f"echo.example:{h.gate.https_port}"
    reader, writer = await h.raw("echo.example")
    writer.write((f"POST {target} HTTP/1.1\r\nHost: {host}\r\nX-RGYM-Now: forged\r\nX-Custom: kept\r\n"
                  "Connection: keep-alive, X-Private\r\nX-Private: 1\r\nAccept-Encoding: gzip\r\n"
                  "Cookie: sid=agent\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\n").encode())
    status, hdrs, body, lines = await h.read_response(reader)
    seen = json.loads(body)
    writer.close()

    assert lines[0] == "HTTP/1.1 200 OK"
    assert hdrs["date"] == DATE and hdrs["server"] == "upstream/1.0"           # Server belongs to the environment
    assert (hdrs["via"], hdrs["age"], hdrs["x-cache-hits"], hdrs["x-keep"]) == ("1.1 varnish", "5", "3", "yes")
    for gone in ("x-hop", "x-rgym-internal", "x-rgym-provenance", "x-rgym-rule", "x-rgym-source", "connection",
                 "keep-alive"):
        assert gone not in hdrs
    assert [ln for ln in lines if ln.lower().startswith(("date:", "server:"))] == [f"Date: {DATE}",
                                                                                 "Server: upstream/1.0"]
    up = {k.lower(): v for k, v in seen["headers"]}
    assert seen["method"] == "POST" and seen["path"] == target and seen["body_len"] == 5
    assert up["host"] == host and up["x-custom"] == "kept"
    assert up["x-rgym-now"] == "2026-04-01T09:00:00.000000Z" and up["x-rgym-agent"] == "a0"
    assert up["x-rgym-episode"] == "unit-001" and up["accept-encoding"] == "identity" and up["content-length"] == "5"
    assert (up["x-rgym-port"], up["x-rgym-scheme"]) == (str(h.gate.https_port), "https")
    assert not {"x-private", "connection", "transfer-encoding", "authorization"} & set(up)
    assert [k for k, _ in seen["headers"]].count("X-RGYM-Now") == 1

    begin, done = h.rows("http_begin")[0], h.rows("http")[0]
    assert begin["seq"] + 1 == done["seq"] and begin["rid"] == done["rid"] == up["x-rgym-request"]
    want = {"host": "echo.example", "method": "POST", "path": target, "route": "echo", "kind": "env",
            "leg": "agent", "env": "echo"}
    assert want.items() <= begin.items() and want.items() <= done.items()
    assert (done["status"], done["outcome"], done["bytes_in"], done["llm"]) == (200, "ok", 5, None)
    assert (done["provenance"], done["source"], done["rule"]) == ("live", "echo", "echo:none")
    assert "upstream" not in done
    req = dict(done["req_headers"])
    assert req["X-Custom"] == "kept" and req["Cookie"].startswith("sha256:") and begin["req_headers"] == done["req_headers"]
    orig, out = dict(done["resp_headers_orig"]), dict(done["resp_headers"])
    assert orig["Date"] == "Mon, 01 Jan 2001 00:00:00 GMT" and orig["X-RGYM-Provenance"] == "live"
    assert orig["Set-Cookie"].startswith("sha256:") and out["Set-Cookie"] == orig["Set-Cookie"]
    assert out["Date"] == DATE and "X-RGYM-Provenance" not in out and out["Content-Length"] == str(len(body))
    assert done["req_sha256"] == hashlib.sha256(b"hello").hexdigest()
    stored = (h.tmp / "ledger" / "bodies" / done["resp_sha256"]).read_bytes()
    assert json.loads(stored) == seen and done["bytes_out"] == len(stored)
    assert begin["v_realtime_iso"] == "2026-04-01T09:00:00.000000Z" and begin["episode"] == "unit-001"
    assert h.rows()[0]["ev"] == "gate_start" and h.rows()[0]["seq"] == 1 and h.rows()[0]["mode"] == "sim"


async def test_every_agent_port_is_served(h):
    ports = sorted(h.gate.ports)
    assert len(ports) == 3 and [h.gate.ports[p] for p in h.gate.cfg.agent_ports] == [False, True, True]
    tls_ports = [p for p in h.gate.cfg.agent_ports if h.gate.ports[p]]
    for port in tls_ports:                                      # e.g. 443 and 8443: TLS, the port reaches the env
        async with h.session.get(h.url("echo.example", "/headers", port=port)) as r:
            seen = {k.lower(): v for k, v in (await r.json())["headers"]}
        assert (seen["x-rgym-port"], seen["x-rgym-scheme"], seen["host"]) == (str(port), "https", f"echo.example:{port}")
    async with h.session.get(h.url("echo.example", "/headers", tls=False)) as r:
        seen = {k.lower(): v for k, v in (await r.json())["headers"]}
    assert (seen["x-rgym-port"], seen["x-rgym-scheme"]) == (str(h.gate.http_port), "http")


async def test_port_80_routes_every_name_and_aborts_unroutable(h):
    h.clock.v += 3_600 * 10**9
    async with h.session.get(h.url("sub.echo.example", "/plain", tls=False)) as r:
        assert (r.status, await r.read()) == (200, b"ok\n")
        assert r.headers["Date"] == "Wed, 01 Apr 2026 10:00:00 GMT"
        assert "Content-Length" in r.headers and "Transfer-Encoding" not in r.headers
    assert "content-length" not in {k.lower() for k, _ in h.up.seen[-1]["headers"]}     # a GET stays bodiless
    async with h.session.get(h.url("unclaimed.example", "/plain", tls=False)) as r:     # the default environment
        assert r.status == 200
    assert [(r["route"], r["env"]) for r in h.rows("http")] == [("echo", "echo"), ("web", "web")]
    reader, writer = await h.raw(None, tls=False)
    writer.write(b"GET / HTTP/1.1\r\nHost: devbox\r\n\r\n")    # a single label is never routed
    assert await reader.read() == b""                           # aborted, not answered
    writer.close()
    assert [(r["stage"], r["host"], r["reason"], r["method"], r["path"]) for r in h.rows("refused")] == [
        ("http", "devbox", "unroutable", "GET", "/")]
    reader, writer = await h.raw(None, tls=False)
    writer.write(b"GET /plain HTTP/1.1\r\n\r\n")                # no Host
    assert (await h.read_response(reader))[0] == 400
    writer.close()
    assert h.rows("refused")[-1]["reason"] == "no_host" and len(h.rows("http")) == 2
    for line in ("GET /plain HTTP/1.0\r\n\r\n",                                # no Host, HTTP/1.0: gate-built
                 "GET http://echo.example/plain HTTP/1.1\r\nHost: echo.example\r\n\r\n",   # absolute-form
                 "CONNECT echo.example:443 HTTP/1.1\r\nHost: echo.example:443\r\n\r\n"):
        reader, writer = await h.raw(None, tls=False)
        writer.write(line.encode())
        status, hdrs, body, _ = await h.read_response(reader)
        writer.close()
        assert status == 400 and hdrs["server"] == "nginx" and hdrs["date"].startswith("Wed, 01 Apr 2026 10:00")
        assert body == b"Bad Request\n" and hdrs["content-type"].startswith("text/plain"), line
    assert [r["reason"] for r in h.rows("refused")] == ["unroutable", "no_host", "no_host"]
    assert len(h.rows("http")) == 2 and len(h.up.seen) == 2


@pytest.mark.parametrize("junk", [b"\x16\x03\x01 garbage\r\n\r\n",
                                  b"GET / HTTP/1.1\r\nHost: echo.example\r\nX-Big: " + b"a" * 70_000 + b"\r\n\r\n"])
async def test_aiohttp_built_errors_carry_page_date_and_configured_server(h, junk):
    reader, writer = await h.raw(None, tls=False)
    writer.write(junk)
    head = (await reader.read()).split(b"\r\n\r\n")[0].decode()
    writer.close()
    assert head.split("\r\n")[0].split()[1] == "400"
    assert f"Date: {DATE}" in head and "Server: nginx" in head and "aiohttp" not in head.lower()
    await h.settle(lambda: h.gate.c.inflight == 0)
    assert h.up.seen == [] and h.rows("http") == []


@pytest.mark.skipif(shutil.which("curl") is None, reason="curl not installed")
async def test_expect_100_continue_with_curl(h):
    body = bytes(range(256)) * 8192                             # 2 MiB
    path = h.tmp / "body.bin"
    path.write_bytes(body)
    port = h.gate.https_port                                    # curl is an independent TLS and HTTP stack
    proc = await asyncio.create_subprocess_exec(
        "curl", "-sS", "-i", "--max-time", "20", "--resolve", f"echo.example:{port}:127.0.0.1",
        "--cacert", str(h.tmp / "trust" / "ca.crt"), "-H", "Expect: 100-continue", "--data-binary", f"@{path}",
        f"https://echo.example:{port}/headers", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await asyncio.wait_for(proc.communicate(), 30)
    assert proc.returncode == 0, err
    assert out.startswith(b"HTTP/1.1 100 Continue\r\n\r\nHTTP/1.1 200 OK")
    assert h.up.seen[0]["body"] == body
    assert "expect" not in {k.lower() for k, _ in h.up.seen[0]["headers"]}
    assert h.rows("http")[0]["req_sha256"] == hashlib.sha256(body).hexdigest()


async def test_sse_is_relayed_unbuffered_and_counts_inflight(h):
    r = await h.session.get(h.url("echo.example", "/sse"))
    assert r.status == 200 and r.headers["Content-Type"] == "text/event-stream"
    assert "Content-Length" not in r.headers                    # upstream sent none: chunked
    for i in range(3):
        event = f"data: {i}\n\n".encode()
        h.up.feed.put_nowait(event)
        assert await asyncio.wait_for(r.content.readany(), 2) == event      # arrives before the next is sent
        b = await h.control("POST", "/barrier")
        assert b["settled"] and b["inflight"] == 1
    h.up.feed.put_nowait(None)
    assert await r.content.read() == b""
    await h.settle(lambda: h.gate.c.inflight == 0)
    assert (await h.control("POST", "/barrier"))["inflight"] == 0
    row = h.rows("http")[0]
    assert (row["outcome"], row["bytes_out"]) == ("ok", 3 * len(b"data: 0\n\n"))


async def test_client_abort_mid_stream(h):
    r = await h.session.get(h.url("echo.example", "/sse"))
    h.up.feed.put_nowait(b"data: 1\n\n")
    await r.content.readany()
    r.close()                                                   # the agent goes away mid-stream
    await asyncio.wait_for(h.up.cancelled.wait(), 3)            # the upstream sees the disconnect
    await h.settle(lambda: h.gate.c.inflight == 0 and h.rows("http"))
    row = h.rows("http")[0]
    assert (row["outcome"], row["status"], row["bytes_out"]) == ("client_abort", 200, len(b"data: 1\n\n"))
    assert len(h.rows("http_begin")) == 1


async def test_environment_idle_timeout_not_total_and_transport_failures(make_gate):
    h = await make_gate(limits={"env_idle_timeout_s": 0.3})
    loop = asyncio.get_running_loop()
    t = loop.time()
    reader, writer = await h.raw(None, tls=False)               # raw: an aiohttp client would re-send the GET
    writer.write(b"GET /hang HTTP/1.1\r\nHost: echo.example\r\n\r\n")
    assert await asyncio.wait_for(reader.read(), 5) == b""      # no head within the idle limit: a dead connection
    writer.close()
    assert 0.25 <= loop.time() - t < 2.0
    await asyncio.wait_for(h.up.cancelled.wait(), 3)
    await h.settle(lambda: h.rows("http"))
    row = h.rows("http")[0]
    assert (row["outcome"], row["status"], row["decision"]) == ("upstream_timeout", None, "dropped")

    r = await h.session.get(h.url("echo.example", "/sse"))      # a stream that outlives the idle limit
    for i in range(6):                                          # 0.6 s in all, never 0.3 s idle
        h.up.feed.put_nowait(f"data: {i}\n\n".encode())
        assert (await asyncio.wait_for(r.content.readany(), 2)).startswith(b"data:")
        await asyncio.sleep(0.1)
    with pytest.raises(Exception):                              # then it goes idle: the connection is aborted
        await asyncio.wait_for(r.content.read(), 3)
    r.close()
    await h.settle(lambda: len(h.rows("http")) == 2)
    assert (h.rows("http")[1]["outcome"], h.rows("http")[1]["status"]) == ("upstream_timeout", 200)


async def test_dead_environment_is_a_dead_agent_connection(make_gate):
    dead = await make_gate(target="http://127.0.0.1:1")         # nothing listens there: connection refused
    reader, writer = await dead.raw(None, tls=False)
    writer.write(b"POST /x HTTP/1.1\r\nHost: echo.example\r\nContent-Length: 1\r\n\r\n1")
    assert await asyncio.wait_for(reader.read(), 5) == b""      # not a byte of a gate-built page
    writer.close()
    await dead.settle(lambda: dead.rows("http") and dead.gate.c.inflight == 0)
    row = dead.rows("http")[0]
    assert (row["outcome"], row["status"], row["decision"], row["bytes_out"]) == ("upstream_error", None, "dropped", 0)
    assert len(dead.rows("http_begin")) == 1
    with pytest.raises(aiohttp.ClientConnectionError):          # a WebSocket dial that fails: the same
        await dead.session.ws_connect(dead.url("echo.example", "/ws"))
    await dead.settle(lambda: len(dead.rows("http")) >= 2 and dead.gate.c.inflight == 0)
    assert {(r["outcome"], r["decision"]) for r in dead.rows("http")[1:]} == {("upstream_error", "dropped")}

    heads: list[bytes] = []

    async def drop(reader, writer):                             # an environment that drops before the head
        heads.append(await reader.readuntil(b"\r\n\r\n"))
        writer.close()

    server = await asyncio.start_server(drop, "127.0.0.1", 0)
    h = await make_gate(target=f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}")
    try:
        with pytest.raises(aiohttp.ClientConnectionError):
            await h.session.get(h.url("echo.example", "/x"))
        await h.settle(lambda: len(h.rows("http")) >= 2 and h.gate.c.inflight == 0)
        rows = h.rows("http")
        assert {(r["outcome"], r["status"], r["decision"]) for r in rows} == {("upstream_error", None, "dropped")}
        assert rows[0]["detail"] != "ClientConnectorError"      # dropped after connecting, not refused
        # the gate's client re-sends a dropped GET once, with the same X-RGYM-Request (the agent's client did
        # the same toward the gate): an environment that drops a request id must drop it again
        rids = [h.split(b"x-rgym-request: ")[1].split(b"\r\n")[0] for h in (x.lower() for x in heads)]
        assert len(heads) == 4 and rids[0] == rids[1] and rids[2] == rids[3] and rids[0] != rids[2]
    finally:
        server.close()


async def test_slow_client_limits(make_gate):
    h = await make_gate(limits={"header_timeout_s": 0.2, "body_timeout_s": 0.2, "max_request_body": 1000})
    reader, writer = await h.raw("echo.example")
    writer.write(b"GET /plain HTTP/1.1\r\nHost: echo.exa")       # headers never finish
    await h.settle(lambda: h.gate.c.inflight == 1)
    assert await asyncio.wait_for(reader.read(), 3) == b""
    writer.close()
    assert (await h.control("GET", "/stats"))["client_timeouts"] == 1 and h.rows("http") == []

    reader, writer = await h.raw("echo.example")
    writer.write(b"POST /plain HTTP/1.1\r\nHost: echo.example\r\nContent-Length: 10\r\n\r\nabc")    # body stalls
    assert await asyncio.wait_for(reader.read(), 3) == b""
    writer.close()
    row = h.rows("http")[0]
    assert (row["outcome"], row["status"], row["bytes_in"]) == ("client_timeout", None, 3)

    async with h.session.post(h.url("echo.example", "/plain"), data=b"x" * 1001) as r:
        assert r.status == 413 and await r.read() == b"Request Entity Too Large\n"
    assert h.rows("http")[1]["outcome"] == "too_large" and h.rows("http_begin") == [] and h.up.seen == []
    await h.settle(lambda: h.gate.c.inflight == 0)


async def test_ledger_gap_free_under_concurrency_and_control_api(h):
    async def one(i: int) -> int:
        kind = i % 3
        if kind == 0:
            async with h.session.get(h.url(f"n{i}.echo.example", f"/plain?i={i}")) as r:
                await r.read()
                return r.status
        if kind == 1:
            async with h.session.post(h.url("echo.example", "/headers"), data=b"x" * i) as r:
                await r.read()
                return r.status
        async with await h.llm_post() as r:
            await r.read()
            return r.status

    assert await asyncio.gather(*(one(i) for i in range(50))) == [200] * 50
    await h.settle(lambda: h.gate.c.inflight == 0)
    rows = h.rows()
    assert [r["seq"] for r in rows] == list(range(1, len(rows) + 1))
    begins = [r["rid"] for r in rows if r["ev"] == "http_begin"]
    ends = [r["rid"] for r in rows if r["ev"] == "http"]
    assert len(begins) == 50 and sorted(begins) == sorted(ends) and len(set(begins)) == 50
    for r in rows:
        assert {"seq", "ev", "t_wall_ns", "v_realtime_ns", "v_realtime_iso", "episode", "agent"} <= set(r)

    flushed = await h.control("POST", "/flush")
    assert flushed == {"seq": len(rows), "fsynced": True}
    assert await h.control("GET", "/health") == {"ok": True}
    stats = await h.control("GET", "/stats")
    assert stats["requests"] == 50 and stats["ledger_seq"] == len(rows) and stats["inflight"] == 0
    assert set(stats) == {"requests", "inflight", "activity", "dns_queries", "refused", "client_timeouts",
                          "ledger_seq", "model_inflight", "world_requests", "world_inflight", "ws_open", "alerts",
                          "llm", "metered", "conn_notices", "streams", "provenance_mismatches", "park"}
    assert stats["park"] == {"on": False, "parked": 0, "upstream": 0}      # always there; off unless turned on
    assert stats["llm"]["openai"]["calls"] == 16 and stats["llm"]["openai"]["input_tokens"] == 1600
    key = h.gate.cfg.secrets[0].encode()                        # no key material in any row or body file
    files = [p for p in (h.tmp / "ledger").rglob("*") if p.is_file()]
    assert len(files) > 3 and not [p for p in files if key in p.read_bytes()]


async def test_one_resend_when_a_pooled_upstream_connection_died(make_gate):
    served: list[int] = []                                      # request ordinal on its connection

    async def serve(reader, writer):
        n = 0
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                length = int(head.lower().split(b"content-length:")[1].split(b"\r\n")[0])
                await reader.readexactly(length)
                n += 1
                served.append(n)
                if n > 1:
                    break                                       # the kept-alive connection dies without a byte
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    h = await make_gate(target=f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}")
    try:
        for _ in range(2):
            async with h.session.post(h.url("echo.example", "/x"), data=b"abc") as r:
                assert (r.status, await r.read()) == (200, b"ok")
        assert served == [1, 2, 1]                              # second POST: dead pooled connection, one re-send
        assert [r["outcome"] for r in h.rows("http")] == ["ok", "ok"] and len(h.rows("http_begin")) == 2
    finally:
        server.close()                                          # its last connection ends with the gate's pool


async def test_connection_header_naming_host_keeps_the_agents_host(h):
    host = f"echo.example:{h.gate.https_port}"
    async with h.session.get(h.url("echo.example", "/headers"),
                             headers={"Connection": "host, x-private", "X-Private": "1"}) as r:
        seen = {k.lower(): v for k, v in (await r.json())["headers"]}
    assert seen["host"] == host and "x-private" not in seen     # not the route target's name


class _Once(asyncio.DatagramProtocol):
    def __init__(self):
        self.got = asyncio.get_running_loop().create_future()

    def datagram_received(self, data, addr):
        self.got.set_result(data)


async def _idle_connection(h):
    """A raw TLS connection the gate has finished setting up: nothing pending, nothing in flight."""
    reader, writer = await h.raw("echo.example")
    await h.settle(lambda: h.gate.c.handshaking == 0 and h.gate.c.inflight == 0)    # tickets are written out too
    return reader, writer


async def test_request_bytes_no_handler_has_taken_up_are_busy(make_gate):
    h = await make_gate(limits={"header_timeout_s": 2.0})
    reader, writer = await _idle_connection(h)
    idle = await h.control("POST", "/barrier")
    assert idle["settled"] and idle["inflight"] == 0
    writer.write(b"GET /plain HTTP/1.1\r\nHost: echo.exa")       # a request head that has not ended
    await h.settle(lambda: h.gate.c.inflight == 1)
    b = await h.control("POST", "/barrier")
    assert b["settled"] and b["inflight"] == 1 and b["activity"] > idle["activity"]
    writer.close()
    await h.settle(lambda: h.gate.c.inflight == 0)


async def test_unsent_response_bytes_are_busy(h, monkeypatch):
    async with h.session.get(h.url("echo.example", "/plain")) as r:
        await r.read()
    await h.settle(lambda: h.gate.c.inflight == 0)
    (proto,) = h.gate.c.conns                                   # the idle keep-alive connection
    with monkeypatch.context() as m:                            # plaintext the TLS layer has not taken yet
        m.setattr(proto.transport, "get_write_buffer_size", lambda: 1)
        assert h.gate.c.inflight == 1 and (await h.control("POST", "/barrier"))["inflight"] == 1
    assert h.gate.c.inflight == 0
    raw = proto.transport._ssl_protocol._transport              # ciphertext not yet on the wire
    monkeypatch.setattr(raw, "get_write_buffer_size", lambda: 1)
    assert h.gate.c.inflight == 1 and (await h.control("POST", "/barrier"))["inflight"] == 1


async def test_every_activity_source_moves_the_counter(h):
    async def activity() -> int:
        b = await h.control("POST", "/barrier")
        assert b["settled"]
        return b["activity"]

    reader, writer = await _idle_connection(h)
    a0 = await activity()
    writer.write(b"GET /sse HTTP/1.1\r\nHost: echo.example\r\n\r\n")
    await h.settle(lambda: len(h.up.seen) == 1)
    a1 = await activity()
    assert a1 > a0                                              # request bytes
    h.up.feed.put_nowait(None)
    await asyncio.wait_for(reader.readuntil(b"0\r\n\r\n"), 3)
    await h.settle(lambda: h.gate.c.inflight == 0)
    a2 = await activity()
    assert a2 > a1                                              # response completion
    writer.close()
    await h.settle(lambda: not h.gate.c.conns)
    a3 = await activity()
    assert a3 > a2                                              # connection close
    tr, proto = await asyncio.get_running_loop().create_datagram_endpoint(
        _Once, remote_addr=("127.0.0.1", h.gate.dns_port))
    tr.sendto(DNSRecord.question("echo.example").pack())
    await asyncio.wait_for(proto.got, 2)
    tr.close()
    a4 = await activity()
    assert a4 == a3 + 2                                         # a DNS query received, and answered

    reader, writer = await h.raw(None, tls=False)               # a response aiohttp builds by itself
    await h.settle(lambda: h.gate.c.handshaking == 0 and h.gate.c.inflight == 0)
    a5 = await activity()
    writer.write(b"\x16\x03\x01 garbage\r\n\r\n")
    assert b" 400 " in (await asyncio.wait_for(reader.read(), 3)).split(b"\r\n")[0]
    writer.close()
    await h.settle(lambda: not h.gate.c.conns)
    assert await activity() >= a5 + 3                           # bytes, the built response, close


async def test_barrier_is_unsettled_while_activity_keeps_moving():
    c = Counters()

    async def churn():
        while True:
            c.activity += 1
            await asyncio.sleep(0)

    t = asyncio.create_task(churn())
    b = await c.barrier()
    t.cancel()
    assert b["settled"] is False and b["activity"] >= 64
    assert (await c.barrier())["settled"] is True


async def test_failed_ledger_write_leaves_no_busy_connection_and_no_seq_gap(h, monkeypatch, caplog):
    real, armed = os.write, [True]

    def full_disk(fd, data):
        if armed[0] and fd == h.gate.ledger._fd and b'"ev":"http"' in data:
            armed[0] = False
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(fd, data)

    monkeypatch.setattr(ledger_mod.os, "write", full_disk)
    with caplog.at_level(logging.ERROR, logger="rgym.gate"):
        async with h.session.get(h.url("echo.example", "/plain")) as r:
            assert (r.status, await r.read()) == (200, b"ok\n")     # the agent has its answer either way
        await h.settle(lambda: not armed[0] and h.gate.c.inflight == 0)
    assert "ledger row not written" in caplog.text
    b = await h.control("POST", "/barrier")
    assert b["settled"] and b["inflight"] == 0                  # the clock is not frozen for the rest of the episode

    async with h.session.get(h.url("echo.example", "/plain")) as r:
        assert r.status == 200 and await r.read()
    await h.settle(lambda: len(h.rows("http")) == 1 and h.gate.c.inflight == 0)
    rows = h.rows()
    assert [r["seq"] for r in rows] == list(range(1, len(rows) + 1)) and h.gate.ledger.seq == len(rows)
    assert [r["ev"] for r in rows] == ["gate_start", "http_begin", "http_begin", "http"]


async def test_handle_error_that_cannot_answer_releases_the_connection(h):
    async with h.session.get(h.url("echo.example", "/plain")) as r:
        await r.read()
    await h.settle(lambda: h.gate.c.inflight == 0)
    (proto,) = h.gate.c.conns

    class _Sent:                                                # response bytes are out: aiohttp cannot build a 500
        remote, headers = "127.0.0.1", {}

        class writer:
            output_size = 1

    before = h.gate.c.activity
    with pytest.raises(ConnectionError):
        proto.handle_error(_Sent(), 500, RuntimeError("boom"))
    assert not proto.rgym_running and h.gate.c.inflight == 0 and h.gate.c.activity == before + 1
