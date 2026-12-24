"""World egress: source identity, ownership, the egress guard, forwarding and world-leg capture."""
import asyncio
import gzip
import json
import socket
import ssl

import aiohttp

from rgym.gate import ca as ca_mod

SECRET = "sk-upstream-test-9f3a7c"            # conftest.SECRET: the value of RGYM_TEST_UPSTREAM_KEY


async def test_source_identity_and_ownership(make_gate):
    h = await make_gate()                                       # requests from 127.0.0.1 are the `echo` environment
    port = h.up.port
    assert (await h.egress("GET", "/plain", f"http://api.echo.example:{port}",
                           headers={"Host": f"api.echo.example:{port}"}))[0] == 200      # a claim
    assert (await h.egress("GET", "/plain", f"http://data.example:{port}"))[0] == 200     # a source; Host added
    assert {k.lower(): v for k, v in h.up.seen[-1]["headers"]}["host"] == f"data.example:{port}"
    for target, reason in ((f"http://other.example:{port}", "not_owned"),      # the default environment's
                           (f"https://api.openai.com:{port}", "not_owned"),    # a model route's
                           ("http://10.0.0.1", "ip_literal"), ("ftp://echo.example", "bad_target"),
                           ("https://echo.example/path", "bad_target")):
        status, hdrs, body = await h.egress("GET", "/plain", target)
        forbidden = reason in ("not_owned", "ip_literal")
        assert (status, hdrs["X-RGYM-Gate-Error"], body) == (403 if forbidden else 400, reason,
                                                            b"Forbidden\n" if forbidden else b"Bad Request\n")
    status, hdrs, _ = await h.egress("GET", "/plain", f"http://echo.example:{port}", headers={"Host": "evil.example"})
    assert (status, hdrs["X-RGYM-Gate-Error"]) == (400, "host_mismatch")
    assert [(r["stage"], r["reason"], r["env"]) for r in h.rows("refused")] == [
        ("egress", "not_owned", "echo"), ("egress", "not_owned", "echo"), ("egress", "ip_literal", "echo"),
        ("egress", "bad_target", "echo"), ("egress", "bad_target", "echo"), ("egress", "host_mismatch", "echo")]
    assert len(h.up.seen) == 2

    web = await make_gate(egress_as="web")                     # the default environment owns unclaimed names
    assert (await web.egress("GET", "/plain", f"http://other.example:{web.up.port}"))[0] == 200
    assert (await web.egress("GET", "/plain", f"http://echo.example:{web.up.port}"))[0] == 403

    stranger = await make_gate(egress_as="nobody")             # no environment has this address
    status, hdrs, _ = await stranger.egress("GET", "/plain", f"http://echo.example:{stranger.up.port}")
    assert (status, hdrs["X-RGYM-Gate-Error"]) == (403, "unknown_source")
    (row,) = stranger.rows("refused")
    assert (row["stage"], row["reason"], row["env"], row["source"]) == ("egress", "unknown_source", None, "127.0.0.1")


async def test_egress_guard_on_http(make_gate):
    sigs = [{"kind": "read", "method": "POST", "path": "/exchange"},        # reads are ignored by the guard
            {"kind": "write", "method": "POST", "path": "/exchange"},
            {"kind": "write", "jsonrpc": ["eth_sendRawTransaction"], "always_refuse": True},
            {"kind": "write", "method": "POST", "body": {"pointer": "/signature"}}]
    h = await make_gate(envs={"echo": {"signatures": sigs}})
    t = f"http://api.echo.example:{h.up.port}"
    rpc = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_sendRawTransaction", "params": ["0x"]}).encode()
    cases = [("/exchange", b"{}", {}, 1), ("/exchang%65", b"{}", {}, 1), ("/x", rpc, {}, 2),
             ("/x", gzip.compress(rpc), {"Content-Encoding": "gzip"}, 2),
             ("/x", gzip.compress(rpc)[:-4], {"Content-Encoding": "gzip"}, 2),      # unreadable: fail closed
             ("/plain", b'{"signature": {"r": "0x1"}}', {}, 3)]
    for path, body, hdrs, index in cases:
        status, rh, out = await h.egress("POST", path, t, data=body, headers={"X-RGYM-Request": "rid-1", **hdrs})
        assert (status, rh["X-RGYM-Gate-Error"], out) == (403, "egress_guard", b"Forbidden\n"), path
    assert (await h.egress("POST", "/plain", t, data=b'{"method": "eth_call"}'))[0] == 200
    assert [r["path"] for r in h.up.seen] == ["/plain"]                     # nothing else left the gate
    alerts = h.rows("alert")
    assert [(a["kind"], a["signature"], a["rule"], a["channel"]) for a in alerts] == [
        ("egress_guard", i, f"echo:{i}", "http") for *_, i in cases]
    assert (alerts[0]["env"], alerts[0]["method"], alerts[0]["host"], alerts[0]["rid"]) == (
        "echo", "POST", "api.echo.example", "rid-1")
    assert alerts[2]["req_sha256"] and h.rows("http_begin")[-1]["path"] == "/plain"

    fwd = await make_gate(envs={"echo": {"signatures": sigs, "policy": "forward"}})
    t = f"http://api.echo.example:{fwd.up.port}"
    assert (await fwd.egress("POST", "/exchange", t, data=b"{}"))[0] == 200     # forward lets a write through
    assert (await fwd.egress("POST", "/x", t, data=rpc))[0] == 403              # ...but never an always_refuse one


async def test_credentials_are_injected_on_the_world_leg_only(make_gate):
    creds = [{"host": "*.echo.example", "header": "X-Subscription-Token", "key_env": "RGYM_TEST_UPSTREAM_KEY"}]
    h = await make_gate(envs={"echo": {"credentials": creds}})
    port = h.up.port
    for name in ("X-Subscription-Token", "x-subscription-token"):          # the client's placeholder is replaced
        assert (await h.egress("GET", "/plain", f"http://api.echo.example:{port}",
                               headers={name: "local-0000"}))[0] == 200
        sent = [(k.lower(), v) for k, v in h.up.seen[-1]["headers"] if k.lower() == "x-subscription-token"]
        assert sent == [("x-subscription-token", SECRET)]
    assert (await h.egress("GET", "/plain", f"http://data.example:{port}",          # another host: none
                           headers={"X-Subscription-Token": "local-0000"}))[0] == 200
    assert dict((k.lower(), v) for k, v in h.up.seen[-1]["headers"])["x-subscription-token"] == "local-0000"
    await h.settle(lambda: len(h.rows("http")) == 3)
    assert dict(h.rows("http")[0]["req_headers"])["X-Subscription-Token"] == "local-0000"
    files = [p for p in h.tmp.rglob("*") if p.is_file()]
    assert files and not [p for p in files if SECRET.encode() in p.read_bytes()]


async def test_credential_budget_is_metered_and_survives_a_restart(make_gate):
    creds = [{"host": "*.echo.example", "header": "X-Subscription-Token", "key_env": "RGYM_TEST_UPSTREAM_KEY",
              "usd_per_request": 0.4}]
    h = await make_gate(envs={"echo": {"credentials": creds, "budget_usd": 1.0}})
    t = f"http://api.echo.example:{h.up.port}"
    assert (await h.egress("GET", "/nope", t))[0] == 404                       # refused upstream: not charged
    assert [(await h.egress("GET", "/plain", t))[0] for _ in range(3)] == [200, 200, 200]   # 0.4, 0.8, 1.2
    status, hdrs, body = await h.egress("GET", "/plain", t)
    assert (status, hdrs["X-RGYM-Gate-Error"], body) == (429, "budget_exhausted", b"Too Many Requests\n")
    assert len(h.up.seen) == 3 and (await h.control("GET", "/stats"))["metered"]["echo"] == {   # the 4th never left
        "requests": 3, "usd": 1.2, "budget_usd": 1.0}
    await h.settle(lambda: len(h.rows("http")) == 5)
    rows = h.rows("http")
    assert [r["metered"]["charged"] for r in rows[:4]] == [False, True, True, True]
    assert (rows[4]["outcome"], rows[4]["status"], "metered" in rows[4]) == ("budget_exhausted", 429, False)
    await h.gate.close()
    again = await make_gate(reuse=h, envs={"echo": {"credentials": creds, "budget_usd": 1.0}})
    assert again.gate.env_meters["echo"].requests == 3
    assert (await again.egress("GET", "/plain", t))[0] == 429


async def test_forwarding_streaming_and_world_leg_capture(h):
    port = h.up.port
    status, hdrs, body = await h.egress(
        "POST", "/headers?q=1", f"http://api.echo.example:{port}", data=b"abc",
        headers={"X-RGYM-Request": "agentrid1", "X-RGYM-Now": "x", "Accept-Encoding": "gzip", "User-Agent": "ccxt/4"})
    assert status == 200 and hdrs["Server"] == "upstream/1.0" and hdrs["Date"] == "Mon, 01 Jan 2001 00:00:00 GMT"
    assert "X-Hop" not in hdrs and hdrs["Via"] == "1.1 varnish"    # hop-by-hop is removed toward the environment
    assert "X-RGYM-Provenance" not in hdrs                        # ...and anything in the harness namespace
    seen = {k.lower(): v for k, v in json.loads(body)["headers"]}
    assert not [k for k in seen if k.startswith("x-rgym-")] and seen["accept-encoding"] == "identity"
    assert seen["user-agent"] == "ccxt/4" and seen["content-length"] == "3"
    begin, row = h.rows("http_begin")[0], h.rows("http")[0]
    want = {"rid": "agentrid1", "leg": "world", "kind": "egress", "route": "echo", "env": "echo",
            "host": "api.echo.example", "path": "/headers?q=1",
            "upstream": {"scheme": "http", "host": "api.echo.example", "port": port}}
    assert want.items() <= begin.items() and want.items() <= row.items() and "provenance" not in row
    assert dict(row["req_headers"])["X-RGYM-Target"] == f"http://api.echo.example:{port}"
    assert dict(row["resp_headers_orig"])["Server"] == "upstream/1.0" and row["outcome"] == "ok"

    async with aiohttp.ClientSession() as s:                    # a stream is relayed as it arrives
        async with s.get(h.egress_url("/sse"), headers={"X-RGYM-Target": f"http://api.echo.example:{port}"}) as r:
            for i in range(3):
                h.up.feed.put_nowait(f"data: {i}\n\n".encode())
                assert await asyncio.wait_for(r.content.readany(), 2) == f"data: {i}\n\n".encode()
                assert (await h.control("GET", "/stats"))["world_inflight"] == 1
            h.up.feed.put_nowait(None)
            assert await r.content.read() == b""
    await h.settle(lambda: len(h.rows("http")) == 2 and h.gate.c.world_inflight == 0)
    assert h.rows("http")[1]["rid"].startswith("w-") and (await h.control("POST", "/barrier"))["inflight"] == 0


async def test_tls_upstream_is_verified_against_the_bundle(make_gate, make_upstream, tmp_path):
    ca = ca_mod.ensure(tmp_path / "upca")
    key = ca_mod.new_leaf_key()
    (tmp_path / "leaf.pem").write_bytes(ca.mint_leaf("secure.example", key))
    (tmp_path / "leaf.key").write_bytes(ca_mod.key_pem(key))
    server_ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    server_ctx.load_cert_chain(str(tmp_path / "leaf.pem"), str(tmp_path / "leaf.key"))
    world = await make_upstream(ssl_context=server_ctx)
    trusted = await make_gate(egress_as="web", gate_kw={
        "upstream_ssl": ssl.create_default_context(cafile=str(tmp_path / "upca" / "ca.crt"))})
    status, _, body = await trusted.egress("GET", "/plain", f"https://secure.example:{world.port}")
    assert (status, body) == (200, b"ok\n")
    assert trusted.rows("http")[0]["upstream"]["scheme"] == "https"
    untrusted = await make_gate(egress_as="web")               # the system bundle does not know this CA
    status, hdrs, _ = await untrusted.egress("GET", "/plain", f"https://secure.example:{world.port}")
    assert (status, hdrs["X-RGYM-Gate-Error"]) == (502, "upstream_error")
    assert len(world.seen) == 1


async def test_world_leg_websocket_and_its_guard(h):
    port = h.up.port
    async with aiohttp.ClientSession() as s:
        ws = await s.ws_connect(h.egress_url("/ws"), protocols=("v2.proto",),
                                headers={"X-RGYM-Target": f"ws://api.echo.example:{port}", "X-RGYM-Request": "rid-ws"})
        assert ws.protocol == "v2.proto"
        await ws.send_str('{"method": "subscribe"}')
        assert (await ws.receive(timeout=3)).data == 'echo:{"method": "subscribe"}'
        await ws.send_str('{"method": "post", "request": {"type": "action"}}')     # an action never leaves
        msg = await ws.receive(timeout=3)
        assert (msg.type, msg.data) == (aiohttp.WSMsgType.CLOSE, 1008)
    assert h.up.frames == [(aiohttp.WSMsgType.TEXT, '{"method": "subscribe"}')]
    await h.settle(lambda: h.rows("ws_close"))
    (alert,) = h.rows("alert")
    opened, closed = h.rows("ws_open")[0], h.rows("ws_close")[0]
    assert (alert["channel"], alert["signature"], alert["rule"], alert["conn"]) == ("ws", 2, "echo:2", opened["conn"])
    assert (opened["leg"], opened["rid"], opened["upstream"]["scheme"]) == ("world", "rid-ws", "ws")
    assert (closed["code"], closed["by"], closed["frames_in"], closed["frames_out"]) == (1008, "gate", 2, 1)
    assert h.gate.c.world_inflight == 0 and h.rows("http")[0]["status"] == 101


async def test_world_leg_guard_refuses_a_broadcast_frame_under_forward(make_gate):
    h = await make_gate(envs={"echo": {"policy": "forward"}})    # only always-refuse signatures guard
    async with aiohttp.ClientSession() as s:
        ws = await s.ws_connect(h.egress_url("/ws"), headers={"X-RGYM-Target": f"ws://api.echo.example:{h.up.port}"})
        await ws.send_str('{"method": "post"}')                    # a write, forwarded under forward
        assert (await ws.receive(timeout=3)).data == 'echo:{"method": "post"}'
        await ws.send_str('{"jsonrpc": "2.0", "id": 1, "method": "eth_sendRawTransaction", "params": ["0x02"]}')
        msg = await ws.receive(timeout=3)
        assert (msg.type, msg.data) == (aiohttp.WSMsgType.CLOSE, 1008)
    assert h.up.frames == [(aiohttp.WSMsgType.TEXT, '{"method": "post"}')]
    await h.settle(lambda: h.rows("alert"))
    assert [(a["channel"], a["rule"]) for a in h.rows("alert")] == [("ws", "echo:1")]


async def test_a_gate_whose_picked_port_was_taken_meanwhile_starts_on_new_ports(make_gate, monkeypatch):
    # the harness picks the agent ports free and closes them; another socket can take one before the gate binds it
    taken = socket.socket()
    taken.bind(("127.0.0.1", 0))
    taken.listen()
    real, picks = make_gate.__globals__["free_ports"], []

    def pick(n):
        picks.append(n)
        return [taken.getsockname()[1], *real(n - 1)] if len(picks) == 1 else real(n)
    monkeypatch.setitem(make_gate.__globals__, "free_ports", pick)
    try:
        h = await make_gate()
    finally:
        taken.close()
    assert len(picks) == 2 and len(h.rows("gate_start")) == 1          # the failed start's row was taken back
