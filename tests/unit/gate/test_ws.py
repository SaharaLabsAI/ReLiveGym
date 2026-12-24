"""WebSocket relay on environment routes and its capture."""
import asyncio
import base64
import io
import json

import aiohttp
import zstandard


def frame_lines(h, conn: str) -> list[dict]:
    out = []
    for p in sorted((h.tmp / "ledger" / "ws" / conn).glob("*.jsonl.zst")):
        with zstandard.ZstdDecompressor().stream_reader(io.BytesIO(p.read_bytes()), read_across_frames=True) as r:
            out += [json.loads(line) for line in r.read().splitlines()]
    return out


async def test_frames_subprotocol_headers_and_no_compression(h):
    ws = await h.session.ws_connect(h.url("echo.example", "/ws?x=1"), protocols=("v1.proto", "v2.proto"),
                                    compress=15, autoping=False,
                                    headers={"Origin": "https://app.example", "X-RGYM-Agent": "forged"})
    assert ws.protocol == "v1.proto" and ws.compress == 0          # the env's choice; no permessage-deflate
    await ws.send_str("hi")
    assert (await ws.receive(timeout=3)).data == "echo:hi"
    await ws.send_bytes(b"abc")
    assert (await ws.receive(timeout=3)).data == b"cba"
    await ws.ping(b"p1")                                            # relayed; the far end answers
    msg = await ws.receive(timeout=3)
    assert (msg.type, msg.data) == (aiohttp.WSMsgType.PONG, b"p1")
    await ws.close(code=4000, message=b"done")
    assert await asyncio.wait_for(h.up.ws_closed, 3) == 4000 and ws.close_code == 4000

    seen = {k.lower(): v for k, v in h.up.seen[-1]["headers"]}
    assert h.up.seen[-1]["path"] == "/ws?x=1" and seen["origin"] == "https://app.example"
    assert (seen["x-rgym-agent"], seen["x-rgym-scheme"], seen["x-rgym-port"]) == ("a0", "https", str(h.gate.https_port))
    assert "sec-websocket-extensions" not in seen and seen["sec-websocket-protocol"] == "v1.proto,v2.proto"
    await h.settle(lambda: h.rows("ws_close"))
    begin, row, opened, closed = h.rows("http_begin")[0], h.rows("http")[0], h.rows("ws_open")[0], h.rows("ws_close")[0]
    assert begin["rid"] == row["rid"] == opened["rid"] == closed["rid"] == seen["x-rgym-request"]
    assert (row["status"], row["outcome"], row["env"], row["provenance"], row["rule"]) == (101, "ok", "echo", "live",
                                                                                        "echo:none")
    out = dict(opened["resp_headers"])
    assert opened["subprotocol"] == "v1.proto" and opened["leg"] == "agent" and opened["path"] == "/ws?x=1"
    assert out["Server"] == "wsupstream" and out["Date"] == "Wed, 01 Apr 2026 09:00:00 GMT"
    assert not [k for k in out if k.lower().startswith("x-rgym-")] and "Sec-WebSocket-Extensions" not in out
    assert (closed["code"], closed["reason"], closed["by"]) == (4000, "done", "client")
    assert (closed["frames_in"], closed["frames_out"], closed["bytes_in"], closed["bytes_out"]) == (3, 3, 7, 12)
    lines = frame_lines(h, opened["conn"])
    assert [(f["dir"], f["op"]) for f in lines] == [("c2s", "text"), ("s2c", "text"), ("c2s", "binary"),
                                                   ("s2c", "binary"), ("c2s", "ping"), ("s2c", "pong"),
                                                   ("c2s", "close")]
    assert lines[0]["data"] == "hi" and base64.b64decode(lines[2]["data"]) == b"abc" and lines[-1]["code"] == 4000
    assert lines[0]["t"] == h.clock.v


async def test_close_from_the_environment_is_propagated(h):
    ws = await h.session.ws_connect(h.url("x.echo.example", "/ws"))
    await ws.send_str("close 4001")
    msg = await ws.receive(timeout=3)
    assert (msg.type, msg.data, msg.extra) == (aiohttp.WSMsgType.CLOSE, 4001, "bye")
    await ws.close()
    await h.settle(lambda: h.rows("ws_close"))
    closed = h.rows("ws_close")[0]
    assert (closed["code"], closed["reason"], closed["by"]) == (4001, "bye", "server")
    await h.settle(lambda: h.gate.c.ws_open == 0 and h.gate.c.inflight == 0)


async def test_an_open_socket_is_busy_only_while_a_frame_is_handled(h):
    ws = await h.session.ws_connect(h.url("echo.example", "/ws"))
    await h.settle(lambda: h.rows("ws_open"))
    idle = await h.control("POST", "/barrier")
    assert idle["settled"] and idle["inflight"] == 0                # an idle relay never holds the clock
    for i in range(3):
        await ws.send_str(f"m{i}")
        assert (await ws.receive(timeout=3)).data == f"echo:m{i}"
    b = await h.control("POST", "/barrier")
    assert b["settled"] and b["inflight"] == 0 and b["activity"] >= idle["activity"] + 6     # a bump per frame
    assert (await h.control("GET", "/stats"))["ws_open"] == 1
    await ws.close()


async def test_a_refused_upgrade_is_relayed_as_the_environments_answer(h):
    hdrs = {"Upgrade": "websocket", "Connection": "Upgrade", "Sec-WebSocket-Version": "13",
            "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ=="}
    async with h.session.get(h.url("echo.example", "/ws-refused"), headers=hdrs) as r:
        assert (r.status, await r.text(), r.headers["Server"]) == (403, "no sockets for you", "edge")
    row = h.rows("http")[0]
    assert (row["status"], row["outcome"]) == (403, "ok") and h.rows("ws_open") == []
    async with h.session.get(h.url("echo.example", "/plain"), headers={"Upgrade": "h2c", "Connection": "Upgrade"}) as r:
        assert (r.status, await r.read()) == (200, b"ok\n")        # not a WebSocket: an ordinary request
