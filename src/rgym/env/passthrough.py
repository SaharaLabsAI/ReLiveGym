"""Pass-through via the gate's world egress.

    python -m rgym.env.passthrough        # a plain Environment: every shared environment (envs/*)

HTTP: the request goes to RGYM_EGRESS with its method, raw path and query, the
agent's headers minus hop-by-hop and X-RGYM-* ones, `Host` as sent, and
`X-RGYM-Target: <scheme>://<host>[:<port>]` (from X-RGYM-Scheme, the Host header
and X-RGYM-Port; the port only when it is not the scheme's default) and
`X-RGYM-Request` (the agent leg's id). Bodies stream both ways; a request body
is buffered only when write handling had to read it. The upstream's status,
headers (`Server` and `Date` included; hop-by-hop removed) and bytes come
back unchanged. No total timeout; 300 s idle between chunks. A host that
gives no response head (the connection fails or times out on this client, or
the gate's world leg says so with `X-RGYM-Gate-Error: upstream_error |
upstream_timeout`) is a dead connection to the agent, not a page: the request
is dropped (`runtime.Drop`), as a
client without a proxy would see it. The gate's other world-leg answers
(ownership, the egress guard, a spent budget) are relayed as the gate's bytes.

WebSocket: the agent's socket is terminated here and one world-leg socket
is dialled per agent socket, with `X-RGYM-Target: wss://…`, the agent's
subprotocols, and no compression on either side. Frames are relayed both
ways (text, binary, ping, pong, close with its code). Each agent→upstream
text frame is classified with the `ws` signatures first; a refused frame is
handed to `Environment.ws_refusal` and never relayed.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import TYPE_CHECKING, Iterable

import aiohttp
import yarl
from aiohttp import web
from multidict import CIMultiDict

from . import runtime as _rt                # attributes are read at call time (runtime imports this module)

if TYPE_CHECKING:
    from .runtime import Environment, WsConn

log = logging.getLogger("rgym.env")

HOP_BY_HOP = frozenset({"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "proxy-connection",
                        "te", "trailer", "transfer-encoding", "upgrade"})
_REQ_DROP = frozenset({"content-length", "expect"})
_WS_CLIENT_SET = ("sec-websocket-",)       # aiohttp's ws client sends its own key, version and protocols
_UNSENDABLE_CLOSE = frozenset({1005, 1006, 1015})
_NO_HEAD = frozenset({"upstream_error", "upstream_timeout"})    # the gate's codes for a host that gave no head


def _connection_tokens(pairs: Iterable[tuple[str, str]]) -> set[str]:
    out: set[str] = set()
    for k, v in pairs:
        if k.lower() == "connection":
            out.update(t.strip().lower() for t in v.split(",") if t.strip())
    return out


def upstream_headers(pairs: Iterable[tuple[str, str]], *, target: str, rid: str, ws: bool = False) -> CIMultiDict:
    """The world-leg request headers: the agent's, cleaned, plus X-RGYM-Target and X-RGYM-Request."""
    pairs = list(pairs)
    drop = HOP_BY_HOP | (_connection_tokens(pairs) - {"host"}) | _REQ_DROP
    out: CIMultiDict = CIMultiDict()
    for k, v in pairs:
        lk = k.lower()
        if lk in drop or lk.startswith("x-rgym-") or (ws and lk.startswith(_WS_CLIENT_SET)):
            continue
        out.add(k, v)
    out["X-RGYM-Target"] = target
    out["X-RGYM-Request"] = rid
    return out


def response_headers(pairs: Iterable[tuple[str, str]], *, ws: bool = False) -> list[tuple[str, str]]:
    """The upstream's response headers as relayed to the gate: hop-by-hop and X-RGYM-* removed."""
    pairs = list(pairs)
    drop = HOP_BY_HOP | _connection_tokens(pairs)
    if any(k.lower() == "transfer-encoding" for k, _ in pairs):
        drop = drop | {"content-length"}        # RFC 9112 §6.3: framing was the transfer coding's
    if ws:
        drop = drop | {"content-length"}
    return [(k, v) for k, v in pairs
            if k.lower() not in drop and not k.lower().startswith("x-rgym-")
            and not (ws and k.lower().startswith(_WS_CLIENT_SET))]


def _abort(req: web.BaseRequest) -> None:
    t = req.transport
    if t is not None:
        t.abort()


async def forward(env: "Environment", req: web.Request) -> web.StreamResponse:
    """HTTP pass-through of one request."""
    ctx = _rt.context(req)
    assert env.session is not None and env.egress
    headers = upstream_headers(req.headers.items(), target=ctx.target(), rid=ctx.egress_rid)
    if ctx.body is not None:
        data = ctx.body or None
    elif req.body_exists:
        data = req.content
        if req.content_length is not None:
            headers["Content-Length"] = str(req.content_length)
    else:
        data = None
    url = yarl.URL(env.egress + ctx.path, encoded=True)
    try:
        up = await env.session.request(req.method, url, headers=headers, data=data, allow_redirects=False)
    except (asyncio.TimeoutError, aiohttp.ClientError, OSError) as e:
        raise _dead_upstream(type(e).__name__) from None
    try:
        code = _gate_refusal(req, up.headers)
        if code in _NO_HEAD:
            raise _dead_upstream(code)
        resp = web.StreamResponse(status=up.status, reason=up.reason or None)
        for k, v in response_headers(up.headers.items()):
            resp.headers.add(k, v)
        if "Date" in resp.headers:
            resp[_rt.KEEP_DATE] = True
        try:
            await resp.prepare(req)
            async for chunk in up.content.iter_any():
                await asyncio.wait_for(resp.write(chunk), _rt.IDLE_TIMEOUT_S)
            await resp.write_eof()
        except (asyncio.TimeoutError, aiohttp.ClientError, OSError) as e:
            ctx.detail = f"stream {type(e).__name__}"       # upstream idle or broke, or the gate went away
            _abort(req)
        return resp
    finally:
        up.release()


def _gate_refusal(req: web.Request, headers) -> str | None:
    """The gate answered on the world leg itself (`X-RGYM-Gate-Error`: ownership, the egress guard, a spent
    credential budget): the bytes are relayed as the gate's, flagged guessed, never as live. Returns the
    code; one in `_NO_HEAD` is the caller's to drop, and marks nothing here."""
    code = headers.get("X-RGYM-Gate-Error")
    if code and code not in _NO_HEAD:
        ctx = _rt.context(req)
        ctx.reason, ctx.provenance, ctx.source = "gate", "refused", "gate"
        ctx.rule, ctx.guessed, ctx.detail = f"gate:{code}", True, f"egress {code}"
    return code or None


def _dead_upstream(what: str) -> "_rt.Drop":
    """The world gave no response head: the connection failed or timed out on this client (`what` is
    the exception's name), or the gate's world leg reported it (`what` is its code). The request is dropped
    with the live provenance it was dispatched with; the row's `detail` says what the egress reported."""
    return _rt.Drop(f"egress {what}")


async def ws_relay(env: "Environment", req: web.Request) -> web.StreamResponse:
    """WebSocket pass-through of one agent socket."""
    ctx = _rt.context(req)
    assert env.session is not None and env.egress
    protocols = [p.strip() for p in req.headers.get("Sec-WebSocket-Protocol", "").split(",") if p.strip()]
    headers = upstream_headers(req.headers.items(), target=ctx.target(ws=True), rid=ctx.egress_rid, ws=True)
    url = yarl.URL(env.egress + ctx.path, encoded=True)
    try:
        up = await env.session.ws_connect(url, headers=headers, protocols=protocols, compress=0, autoping=False,
                                          max_msg_size=0, timeout=aiohttp.ClientWSTimeout(ws_close=10.0))
    except aiohttp.WSServerHandshakeError as e:          # the host answered the upgrade without 101
        code = _gate_refusal(req, e.headers or {})
        if code in _NO_HEAD:
            raise _dead_upstream(code) from None
        resp = web.Response(status=e.status or 502, body=b"")
        for k, v in response_headers((e.headers or {}).items(), ws=True):
            resp.headers.add(k, v)
        if "Date" in resp.headers:
            resp[_rt.KEEP_DATE] = True
        return resp
    except (asyncio.TimeoutError, aiohttp.ClientError, OSError) as e:
        raise _dead_upstream(type(e).__name__) from None

    agent = web.WebSocketResponse(protocols=(up.protocol,) if up.protocol else (), compress=False,
                                  autoping=False, max_msg_size=0)
    hello = getattr(up, "_response", None)              # the host's 101: its Server, Date, cookies
    if hello is not None:
        for k, v in response_headers(hello.headers.items(), ws=True):
            agent.headers.add(k, v)
        if "Date" in agent.headers:
            agent[_rt.KEEP_DATE] = True
    conn = _rt.WsConn(req=req, ctx=ctx, agent=agent, upstream=up)
    try:
        await agent.prepare(req)
    except BaseException:
        await up.close()
        raise
    ctx.status = 101
    relay = asyncio.ensure_future(_relay(env, conn))
    try:
        await asyncio.shield(relay)
    except asyncio.CancelledError:          # the agent's connection is gone: let the relay pass its close on
        done, _ = await asyncio.wait({relay}, timeout=10.0)
        if not done:
            relay.cancel()
        raise
    return agent


async def _relay(env: "Environment", conn: "WsConn") -> None:
    """Both pumps until one side closes, then the other side's close (with the code) and both ends shut."""
    up, agent = conn.upstream, conn.agent
    a2u = asyncio.ensure_future(_pump(env, conn, agent, up, "c2s"))
    u2a = asyncio.ensure_future(_pump(env, conn, up, agent, "s2c"))
    try:
        done, pending = await asyncio.wait({a2u, u2a}, return_when=asyncio.FIRST_COMPLETED)
        if pending:                         # the other pump sees the close we just passed on
            await asyncio.wait(pending, timeout=10.0)
        for t in (a2u, u2a):
            if not t.done():
                t.cancel()
            elif t.exception() is not None:
                conn.ctx.detail = f"ws {type(t.exception()).__name__}"
    finally:
        if not up.closed:
            await up.close()
        if not agent.closed:
            await agent.close()


def _close_code(code: object) -> int:
    if isinstance(code, int) and 1000 <= code <= 4999 and code not in _UNSENDABLE_CLOSE:
        return code
    return aiohttp.WSCloseCode.OK


async def _pump(env: "Environment", conn: "WsConn", src, dst, direction: str) -> None:
    ctx = conn.ctx
    while True:
        msg = await src.receive()
        t = msg.type
        if t == aiohttp.WSMsgType.TEXT:
            if direction == "c2s":
                cls, rule, sig = env.classify_frame(ctx.host, msg.data, ctx.path)
                if env.decide(cls, sig) == "refuse":
                    ctx.frames["refused"] += 1
                    log.info("%s", _frame_row(env, ctx, rule))
                    await env.ws_refusal(conn, msg.data, sig)
                    continue
            await dst.send_str(msg.data)
        elif t == aiohttp.WSMsgType.BINARY:
            await dst.send_bytes(msg.data)
        elif t == aiohttp.WSMsgType.PING:
            await dst.ping(msg.data)
        elif t == aiohttp.WSMsgType.PONG:
            await dst.pong(msg.data)
        elif t == aiohttp.WSMsgType.CLOSE:
            if not dst.closed:
                await dst.close(code=_close_code(msg.data), message=(msg.extra or "").encode())
            return
        else:                                   # CLOSING, CLOSED, ERROR: this side is gone
            if not dst.closed:
                await dst.close(code=aiohttp.WSCloseCode.OK if t != aiohttp.WSMsgType.ERROR
                                else aiohttp.WSCloseCode.INTERNAL_ERROR)
            return
        ctx.frames[direction] += 1


def _frame_row(env: "Environment", ctx: "_rt.RequestContext", rule: str) -> str:
    return json.dumps({"t": ctx.now, "env": env.name, "rid": ctx.rid, "event": "ws_frame_refused",
                       "host": ctx.host, "path": ctx.path, "rule": rule}, separators=(",", ":"))


def main() -> None:
    _rt.run(_rt.Environment)


if __name__ == "__main__":
    main()
