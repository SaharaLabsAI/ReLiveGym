"""WebSocket relay: message level, both legs.

The gate terminates both sockets and copies text, binary, ping, pong and close
frames each way. Compression is never negotiated on either leg, so the capture
and the egress guard see plain payloads. Ping and pong are relayed, not answered
here, so the far end's keep-alive is the one the client sees.

On a synced connection (an environment's opt-in in sim) the relay also
tells the ``SyncedStream`` about each agent text or binary frame it receives (in
hand until the environment reports it handled) and each environment text or
binary frame it has written to the agent. Control frames are unchanged. A write
toward the agent on such a connection waits at most the stream's limit
(``stream_sync_timeout_s``), not the route's idle timeout: an agent that has
stopped reading until every buffer is full is dropped (its socket aborted, as
servers drop slow consumers) and ``SyncedStream.slow_consumer`` logs it, so it
never keeps the gate busy, and so the clock frozen, for minutes. A close frame
toward such an agent that it never reads is the same case. Frames the gate had
already written and the kernel still buffered are lost with the socket; in real
mode the same client gets every frame buffered before the environment's own
2 s guard drops it, which applies only once the gate's buffers are full too
(a known difference between the modes).
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
from dataclasses import dataclass
from typing import Any, Callable

import aiohttp
from aiohttp import WSMsgType, web

from .inflight import SyncedStream
from .ledger import FrameLog

log = logging.getLogger("rgym.gate")

REFUSAL_BODY_CAP = 1 << 20          # bytes kept of a non-101 answer to a handshake
CLOSE_WAIT_S = 10.0                 # for the peer's close frame after we sent ours
_DIAL: contextvars.ContextVar[dict | None] = contextvars.ContextVar("rgym_ws_dial", default=None)
_UNSENDABLE = frozenset({1005, 1006, 1015})


async def on_request_end(_session, _ctx, params) -> None:
    """Trace hook on the gate's client sessions: keeps the handshake response of a dial (and the body of
    a refusal, which aiohttp's ``ws_connect`` would discard)."""
    holder = _DIAL.get()
    if holder is None:
        return
    resp = params.response
    holder["resp"] = resp
    if resp.status == 101:
        return
    buf = bytearray()
    try:
        async with asyncio.timeout(CLOSE_WAIT_S):
            while len(buf) < REFUSAL_BODY_CAP:
                chunk = await resp.content.read(REFUSAL_BODY_CAP - len(buf))
                if not chunk:
                    break
                buf += chunk
    except (aiohttp.ClientError, OSError, TimeoutError):
        pass
    holder["body"] = bytes(buf)


class _SlowConsumer(Exception):
    """A write toward the agent on a synced stream blocked for the stream's limit."""


class DialRefused(Exception):
    """The far end answered the handshake with something other than a valid 101."""

    def __init__(self, status: int, reason: str | None, headers: list[tuple[str, str]], body: bytes) -> None:
        super().__init__(status)
        self.status, self.reason, self.headers, self.body = status, reason, headers, body


@dataclass
class Dialled:
    ws: aiohttp.ClientWebSocketResponse
    headers: list[tuple[str, str]]          # of the 101, as received
    protocol: str | None


async def dial(session: aiohttp.ClientSession, url: Any, *, headers: Any, protocols: list[str],
               timeout_s: float) -> Dialled:
    holder: dict = {}
    token = _DIAL.set(holder)
    try:
        async with asyncio.timeout(timeout_s):
            ws = await session.ws_connect(
                url, headers=headers, protocols=protocols, compress=0, autoping=False, autoclose=False,
                max_msg_size=0, heartbeat=None, timeout=aiohttp.ClientWSTimeout(ws_receive=None, ws_close=CLOSE_WAIT_S))
    except aiohttp.WSServerHandshakeError as e:
        resp = holder.get("resp")
        hdrs = list(e.headers.items()) if e.headers is not None else []
        raise DialRefused(e.status, getattr(resp, "reason", None), hdrs, holder.get("body", b"")) from None
    finally:
        _DIAL.reset(token)
    resp = holder.get("resp")
    return Dialled(ws, list(resp.headers.items()) if resp is not None else [], ws.protocol)


def abort_client_ws(ws: aiohttp.ClientWebSocketResponse) -> None:
    """Drop a dialled socket's connection without a close handshake (used on cancellation)."""
    resp = getattr(ws, "_response", None)
    if resp is not None:
        resp.close()


@dataclass
class WsState:
    conn: str
    frames: FrameLog
    code: int | None = None                 # of the first close (1006: a side went away without one)
    reason: str = ""
    by: str | None = None                   # "client" | "server" | "gate"


def _sendable(code: Any) -> int:
    return code if isinstance(code, int) and 1000 <= code < 5000 and code not in _UNSENDABLE else 1000


async def relay(client: web.WebSocketResponse, server: aiohttp.ClientWebSocketResponse, st: WsState, *,
                now: Callable[[], int], busy: Callable[[int], None], write_timeout: float,
                abort_client: Callable[[], None], guard: Callable[[str], bool] | None = None,
                sync: SyncedStream | None = None, limit: Callable[[float], Any] = asyncio.timeout) -> None:
    """Copy frames until one side closes. ``client`` accepted the socket (agent or environment); ``server``
    is the dialled side. ``busy(±1)`` brackets the handling of each frame (in-flight accounting).
    ``guard(text)`` is asked about every client-to-server text frame; True closes both sides with 1008.
    ``sync`` (a synced agent-leg connection): client-to-server text and binary frames are taken in hand
    when received, server-to-client ones counted once written to the client, and a server-to-client write
    that blocks for ``sync.timeout_s`` drops the client as a slow consumer. ``limit(seconds)`` is the async
    context that bounds a write (the gate gives its park's: no write limit runs while the agent may be frozen)."""

    async def pump(src, dst, d: str, side: str, other: str) -> str:
        bounded = sync is not None and d == "s2c"

        async def send(coro) -> None:
            try:
                async with limit(sync.timeout_s if bounded else write_timeout):
                    await coro
            except TimeoutError:
                if bounded:
                    raise _SlowConsumer from None
                raise

        while True:
            msg = await src.receive()
            t = msg.type
            if t in (WSMsgType.CLOSED, WSMsgType.CLOSING, WSMsgType.ERROR):
                if st.by is None:
                    st.by, st.code = side, 1006
                return "closing" if t is WSMsgType.CLOSING else "gone"
            busy(1)
            try:
                v = now()
                if sync is not None and d == "c2s" and t in (WSMsgType.TEXT, WSMsgType.BINARY):
                    sync.take()                 # in hand until the environment reports it handled
                if t is WSMsgType.TEXT:
                    st.frames.write(v, d, "text", msg.data)
                    if guard is not None and d == "c2s" and guard(msg.data):
                        st.by, st.code, st.reason = "gate", 1008, ""
                        for ws in (server, client):
                            with contextlib.suppress(Exception):
                                await asyncio.wait_for(ws.close(code=1008), CLOSE_WAIT_S)
                        return "guard"
                    await send(dst.send_str(msg.data))
                    if sync is not None and d == "s2c":
                        sync.wrote()
                elif t is WSMsgType.BINARY:
                    st.frames.write(v, d, "binary", msg.data)
                    await send(dst.send_bytes(msg.data))
                    if sync is not None and d == "s2c":
                        sync.wrote()
                elif t is WSMsgType.PING:
                    st.frames.write(v, d, "ping", msg.data)
                    await send(dst.ping(msg.data))
                elif t is WSMsgType.PONG:
                    st.frames.write(v, d, "pong", msg.data)
                    await send(dst.pong(msg.data))
                elif t is WSMsgType.CLOSE:
                    code, reason = msg.data, msg.extra or ""
                    if st.by is None:
                        st.by, st.code, st.reason = side, code if isinstance(code, int) else 1005, reason
                    st.frames.write(v, d, "close", reason, code=code if isinstance(code, int) else None)
                    out = _sendable(code)
                    try:                        # toward an agent on a synced stream: the stream's limit
                        await asyncio.wait_for(dst.close(code=out, message=reason.encode()[:123]),
                                               sync.timeout_s if bounded else CLOSE_WAIT_S)
                    except TimeoutError:
                        if not bounded:
                            raise
                        assert sync is not None
                        sync.slow_consumer()    # it never read our close frame: a slow consumer, logged and counted
                        abort_client()          # gone without one
                        return "gone"
                    await asyncio.wait_for(src.close(code=out), CLOSE_WAIT_S)     # the usual echo
                    return "closed"
            except _SlowConsumer:               # the agent stopped reading a synced stream: drop it
                if st.by is None:
                    st.by, st.code = "gate", 1006
                assert sync is not None
                sync.slow_consumer()
                abort_client()
                return "slow"
            except (ConnectionError, aiohttp.ClientError, RuntimeError, TimeoutError, OSError):
                if st.by is None:
                    st.by, st.code = other, 1006
                return "gone"
            finally:
                busy(-1)

    a = asyncio.ensure_future(pump(client, server, "c2s", "client", "server"))
    b = asyncio.ensure_future(pump(server, client, "s2c", "server", "client"))
    try:
        await asyncio.wait({a, b}, return_when=asyncio.FIRST_COMPLETED)
        if st.code == 1006:                     # a side went away without a close frame (or the gate dropped one)
            if st.by in ("client", "gate") and not server.closed:
                try:
                    await asyncio.wait_for(server.close(code=1001), CLOSE_WAIT_S)
                except Exception:
                    abort_client_ws(server)
            elif st.by == "server":
                abort_client()                  # the client sees the abnormal closure too
        await asyncio.wait({a, b}, timeout=CLOSE_WAIT_S)
    finally:
        for t in (a, b):
            if not t.done():
                t.cancel()
        for r in await asyncio.gather(a, b, return_exceptions=True):
            if isinstance(r, Exception):
                log.error("websocket relay %s: %r", st.conn, r)
        if not server.closed:
            abort_client_ws(server)
