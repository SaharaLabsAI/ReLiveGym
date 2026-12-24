"""WebSocket pass-through: relay both ways, action frames refused, close codes."""
import json

import aiohttp

from rgym.env.conformance import running
from rgym.env.runtime import Environment

ACTION = json.dumps({"method": "post", "id": 5, "request": {"type": "action", "payload": {"a": 1}}})
INFO = json.dumps({"method": "post", "id": 6, "request": {"type": "info", "payload": {"type": "allMids"}}})

SPEC = {"name": "venue", "hosts": ["api.venue.test"], "default": False, "money": True,
        "modes": {"real": "pass-through", "sim": None}, "server_header": "nginx",
        "writes": {"classifier": "none", "policy": "refuse", "signatures": [
            {"kind": "write", "ws": {"pointer": "/method", "in": ["post"],
                                     "and": {"pointer": "/request/type", "in": ["action"]}}}]}}


async def test_relay_both_ways_with_subprotocol():
    async with running(Environment, SPEC) as h:
        ws = await h.ws("api.venue.test", "/ws?x=1", protocols=("p1", "p2"), rid="r-ws")
        assert ws.protocol == "p1"
        await ws.send_str(INFO)
        assert (await ws.receive(timeout=5)).data == INFO
        await ws.send_bytes(b"\x00\x01")
        assert (await ws.receive(timeout=5)).data == b"\x00\x01"
        await ws.ping(b"hb")
        assert (await ws.receive(timeout=5)).type == aiohttp.WSMsgType.PONG
        opened = h.egress.requests[-1]
        assert (opened.target, opened.path, opened.rid) == ("wss://api.venue.test", "/ws?x=1", "r-ws")
        assert h.egress.frames == [("c2s", INFO), ("c2s", b"\x00\x01")] and not h.egress.violations


async def test_action_frame_refused_by_default_with_1008():
    async with running(Environment, SPEC) as h:
        ws = await h.ws("api.venue.test", "/ws")
        await ws.send_str(ACTION)
        msg = await ws.receive(timeout=5)
        assert msg.type == aiohttp.WSMsgType.CLOSE and msg.data == 1008
        assert h.egress.frames == []


async def test_a_broadcast_frame_is_refused_even_under_forward():
    """Write signatures on WebSocket: a `jsonrpc` signature matches text frames too."""
    sigs = [{"kind": "write", "jsonrpc": ["eth_sendRawTransaction"], "always_refuse": True}]
    spec = {**SPEC, "money": False, "writes": {"classifier": "generic", "policy": "forward", "signatures": sigs}}
    async with running(Environment, spec) as h:
        ws = await h.ws("api.venue.test", "/ws")
        await ws.send_str(INFO)                                      # not JSON-RPC: a read, relayed
        assert (await ws.receive(timeout=5)).data == INFO
        await ws.send_str(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_sendRawTransaction",
                                      "params": ["0x02"]}))
        msg = await ws.receive(timeout=5)
        assert msg.type == aiohttp.WSMsgType.CLOSE and msg.data == 1008
        assert h.egress.frames == [("c2s", INFO)]


class Replying(Environment):
    async def ws_refusal(self, conn, frame, sig):
        req = json.loads(frame)
        await conn.agent.send_str(json.dumps({"channel": "post", "data": {"id": req["id"], "response": {
            "type": "action", "payload": {"status": "err"}}}}))


async def test_refusal_hook_keeps_the_socket_open():
    async with running(Replying, SPEC) as h:
        ws = await h.ws("api.venue.test", "/ws")
        await ws.send_str(ACTION)
        assert json.loads((await ws.receive(timeout=5)).data)["data"]["id"] == 5
        await ws.send_str(INFO)
        assert (await ws.receive(timeout=5)).data == INFO
        assert h.egress.frames == [("c2s", INFO)]


async def test_upstream_close_code_reaches_the_agent():
    async with running(Environment, SPEC) as h:
        ws = await h.ws("api.venue.test", "/ws")
        await ws.send_str("close-me")
        msg = await ws.receive(timeout=5)
        assert msg.type == aiohttp.WSMsgType.CLOSE and msg.data == 4001
