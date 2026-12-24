"""Fixtures for the gate tests: a fake page, local upstreams and a gate on 127.0.0.1.

Everything binds loopback; no Docker, no network. The agent ports are picked free
before the gate starts (gate.yaml v2 names its plain port by number), and another socket
can take one in between: such a start is tried again on new ports (started).
"""
from __future__ import annotations

import asyncio
import errno
import json
import os
import socket
import ssl
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web
from aiohttp.abc import AbstractResolver

from rgym.gate.proxy import Gate
from rgym.gate.routes import load_config

START_NS = 1_775_034_000 * 1_000_000_000          # 2026-04-01T09:00:00Z
SECRET = "sk-upstream-test-9f3a7c"
DUMMY = "sk-local-0000000000000000"
USAGE = {"input_tokens": 100, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 10,
         "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 110}
CHAT_USAGE = {"prompt_tokens": 50, "completion_tokens": 5, "total_tokens": 55,
              "prompt_tokens_details": {"cached_tokens": 10}, "completion_tokens_details": {"reasoning_tokens": 2}}
MSG_USAGE = {"input_tokens": 30, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 7}


def sse(obj: dict) -> bytes:
    return f"event: {obj['type']}\ndata: {json.dumps(obj)}\n\n".encode()


def sse_body(n: int = 1, terminal: str = "response.completed", usage: dict | None = USAGE) -> bytes:
    return (sse({"type": "response.created", "response": {"id": f"resp_{n}"}})
            + sse({"type": "response.output_item.done", "item": {"type": "message"}})
            + sse({"type": terminal, "response": {"id": f"resp_{n}", "usage": usage}}))


TRIES = 5                                         # starts of one gate on new ports when a picked port was taken


def free_ports(n: int) -> list[int]:
    socks = []
    try:
        for _ in range(n):
            s = socket.socket()
            s.bind(("127.0.0.1", 0))
            socks.append(s)
        return [s.getsockname()[1] for s in socks]
    finally:
        for s in socks:
            s.close()


class FakeClock:
    """The page as the gate sees it: ``now() -> (vmono_ns, v_realtime_ns)``."""

    def __init__(self) -> None:
        self.v = START_NS

    def now(self) -> tuple[int, int]:
        return 1_000_000_000, self.v


class Loopback(AbstractResolver):
    async def resolve(self, host, port=0, family=socket.AF_INET):
        return [{"hostname": host, "host": "127.0.0.1", "port": port, "family": socket.AF_INET, "proto": 0,
                 "flags": socket.AI_NUMERICHOST}]

    async def close(self) -> None:
        pass


class Upstream:
    """One local server playing the environments, the world's hosts, the model endpoint and the clock."""

    def __init__(self) -> None:
        self.seen: list[dict] = []                # every request: method, path, headers, body
        self.frames: list[tuple] = []             # /ws: (type, data) received
        self.feed: asyncio.Queue = asyncio.Queue()    # /sse and scripted model streams: bytes, or None to end
        self.cancelled = asyncio.Event()          # a streaming handler saw its client disconnect
        self.hang = asyncio.Event()
        self.ws_closed: asyncio.Future | None = None
        self.llm_mode = "canned"                  # canned | feed | error | hang (no response head until `hang` is set)
        self.llm_headers: dict[str, str] = {}
        self.model_posts: list[dict] = []
        self.clock_fail = 0                       # answer this many /model_inflight posts with 500 first
        self.port = 0
        self._runner: web.AppRunner | None = None

    async def start(self, ssl_context: ssl.SSLContext | None = None) -> None:
        app = web.Application(client_max_size=1 << 26)
        app.router.add_route("*", "/headers", self._headers)
        app.router.add_route("*", "/sse", self._sse)
        app.router.add_route("*", "/hang", self._hang)
        app.router.add_route("*", "/plain", self._plain)
        app.router.add_route("*", "/exchange", self._plain)
        app.router.add_get("/ws", self._ws)
        app.router.add_get("/ws-refused", self._ws_refused)
        app.router.add_route("*", "/v1/responses", self._responses)
        app.router.add_route("*", "/api/codex/responses", self._responses)             # a route with target_path
        app.router.add_route("*", "/v1/chat/completions", self._chat)
        app.router.add_route("*", "/api/v1/chat/completions", self._openrouter)        # OpenRouter's path
        app.router.add_route("*", "/v1/messages", self._messages)                      # api: anthropic
        app.router.add_route("*", "/v1/messages/count_tokens", self._count_tokens)
        app.router.add_get("/v1/models", self._models)
        app.router.add_post("/model_inflight", self._model_inflight)
        self._runner = web.AppRunner(app, handler_cancellation=True, auto_decompress=False, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0, ssl_context=ssl_context)
        await site.start()
        self.port = self._runner.addresses[0][1]

    async def close(self) -> None:
        self.hang.set()
        if self._runner is not None:
            await self._runner.cleanup()

    async def _record(self, request: web.Request) -> dict:
        row = {"method": request.method, "path": request.raw_path,
               "headers": [(k, v) for k, v in request.headers.items()], "body": await request.read()}
        self.seen.append(row)
        return row

    async def _headers(self, request: web.Request) -> web.Response:
        row = await self._record(request)
        body = json.dumps({"method": row["method"], "path": row["path"], "headers": row["headers"],
                           "body_len": len(row["body"])})
        return web.Response(text=body, content_type="application/json", headers={
            "Connection": "close, X-Hop", "X-Hop": "1", "Via": "1.1 varnish", "X-Cache-Hits": "3",
            "Date": "Mon, 01 Jan 2001 00:00:00 GMT", "Server": "upstream/1.0", "X-RGYM-Internal": "1",
            "X-RGYM-Provenance": "live", "X-RGYM-Source": "echo", "X-RGYM-Rule": "echo:none",
            "Age": "5", "X-Keep": "yes", "Set-Cookie": "sid=s3cr3t"})

    async def _plain(self, request: web.Request) -> web.Response:
        await self._record(request)
        return web.Response(text="ok\n")

    async def _stream(self, request: web.Request, content_type: str) -> web.StreamResponse:
        resp = web.StreamResponse(headers={"Content-Type": content_type, **self.llm_headers})
        try:
            await resp.prepare(request)
            while (chunk := await self.feed.get()) is not None:
                await resp.write(chunk)
            await resp.write_eof()
        except (asyncio.CancelledError, ConnectionError):
            self.cancelled.set()
            raise
        return resp

    async def _sse(self, request: web.Request) -> web.StreamResponse:
        await self._record(request)
        return await self._stream(request, "text/event-stream")

    async def _hang(self, request: web.Request) -> web.Response:
        await self._record(request)
        return await self._hang_until_set()

    async def _hang_until_set(self) -> web.Response:
        try:
            await self.hang.wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        return web.Response(text="late")

    async def _ws(self, request: web.Request) -> web.WebSocketResponse:
        """Echo socket: echoes text and binary; "close <code>" makes it close with that code."""
        await self._record(request)
        ws = web.WebSocketResponse(protocols=("v2.proto", "v1.proto"), autoping=True)
        ws.headers["X-RGYM-Provenance"] = "live"
        ws.headers["X-RGYM-Rule"] = "echo:none"
        ws.headers["Server"] = "wsupstream"
        await ws.prepare(request)
        loop = asyncio.get_running_loop()
        self.ws_closed = loop.create_future()
        async for msg in ws:
            self.frames.append((msg.type, msg.data))
            if msg.type == aiohttp.WSMsgType.TEXT:
                if msg.data.startswith("close "):
                    await ws.close(code=int(msg.data.split()[1]), message=b"bye")
                    break
                await ws.send_str("echo:" + msg.data)
            elif msg.type == aiohttp.WSMsgType.BINARY:
                await ws.send_bytes(msg.data[::-1])
        if not self.ws_closed.done():
            self.ws_closed.set_result(ws.close_code)
        return ws

    async def _ws_refused(self, request: web.Request) -> web.Response:
        await self._record(request)
        return web.Response(status=403, text="no sockets for you", headers={"Server": "edge"})

    async def _models(self, request: web.Request) -> web.Response:
        await self._record(request)
        return web.json_response({"object": "list", "data": [{"id": "rgym-mock", "object": "model"}]})

    async def _responses(self, request: web.Request) -> web.StreamResponse:
        row = await self._record(request)
        if self.llm_mode == "feed":
            return await self._stream(request, "text/event-stream")
        if self.llm_mode == "hang":
            return await self._hang_until_set()
        if self.llm_mode == "error":
            return web.json_response({"error": {"message": "slow down"}}, status=429,
                                     headers={"Retry-After": "7", **self.llm_headers})
        n = sum(1 for r in self.seen if r["path"] == "/v1/responses")
        try:
            stream = json.loads(row["body"]).get("stream", False)
        except ValueError:
            stream = True
        if stream is not True:
            return web.json_response({"id": f"resp_{n}", "object": "response", "usage": USAGE},
                                     headers=self.llm_headers)
        return web.Response(body=sse_body(n), headers={"Content-Type": "text/event-stream", **self.llm_headers})

    async def _chat(self, request: web.Request) -> web.StreamResponse:
        row = await self._record(request)
        obj = json.loads(row["body"])
        if not obj.get("stream"):
            return web.json_response({"id": "chatcmpl-1", "object": "chat.completion", "usage": CHAT_USAGE})
        chunk = {"id": "chatcmpl-2", "object": "chat.completion.chunk", "choices": [{"delta": {"content": "hi"}}],
                 "usage": None}
        body = (f"data: {json.dumps(chunk)}\n\n"
                f"data: {json.dumps({**chunk, 'choices': [], 'usage': CHAT_USAGE})}\n\n"
                "data: [DONE]\n\n").encode()
        return web.Response(body=body, headers={"Content-Type": "text/event-stream"})

    async def _openrouter(self, request: web.Request) -> web.StreamResponse:
        """OpenRouter's Chat Completions: the stream the test puts into `feed`, comment lines and all."""
        await self._record(request)
        return await self._stream(request, "text/event-stream")

    async def _messages(self, request: web.Request) -> web.StreamResponse:
        """Anthropic Messages: the stream the test puts into `feed`, else one JSON message."""
        await self._record(request)
        if self.llm_mode == "feed":
            return await self._stream(request, "text/event-stream; charset=utf-8")
        return web.json_response({"id": "msg_json", "type": "message", "usage": MSG_USAGE}, headers=self.llm_headers)

    async def _count_tokens(self, request: web.Request) -> web.Response:
        await self._record(request)
        return web.json_response({"input_tokens": 42})

    async def _model_inflight(self, request: web.Request) -> web.Response:
        if self.clock_fail > 0:
            self.clock_fail -= 1
            return web.Response(status=500)
        body = await request.json()
        self.model_posts.append(body)
        return web.json_response({"applied": True, "model_inflight": body["count"], "model_seq": body["seq"]})


class Harness:
    def __init__(self, gate: Gate, clock: FakeClock, up: Upstream, tmp: Path) -> None:
        self.gate, self.clock, self.up, self.tmp = gate, clock, up, tmp
        self.ssl = ssl.create_default_context(cafile=str(tmp / "trust" / "ca.crt"))
        self.session = aiohttp.ClientSession(auto_decompress=False, connector=aiohttp.TCPConnector(
            resolver=Loopback(), ssl=self.ssl, force_close=False))

    def url(self, host: str, path: str = "/", tls: bool = True, port: int | None = None) -> str:
        if tls:
            return f"https://{host}:{port or self.gate.https_port}{path}"
        return f"http://{host}:{port or self.gate.http_port}{path}"

    def egress_url(self, path: str = "/") -> str:
        return f"http://127.0.0.1:{self.gate.egress_port}{path}"

    def rows(self, ev: str | None = None) -> list[dict]:
        rows = []
        for p in self.gate.ledger.files():
            if p.exists():
                rows += [json.loads(line) for line in p.read_text().splitlines()]
        return [r for r in rows if ev is None or r["ev"] == ev]

    async def control(self, method: str, path: str) -> dict:
        async with aiohttp.ClientSession() as s:
            async with s.request(method, f"http://127.0.0.1:{self.gate.control_port}{path}", json={}) as r:
                assert r.status == 200, await r.text()
                return await r.json()

    async def raw(self, host: str | None, tls: bool = True):
        """A raw stream to the agent-facing listener (TLS with SNI ``host`` when ``tls``)."""
        port = self.gate.https_port if tls else self.gate.http_port
        if tls:
            return await asyncio.open_connection("127.0.0.1", port, ssl=self.ssl, server_hostname=host)
        return await asyncio.open_connection("127.0.0.1", port)

    @staticmethod
    async def read_response(reader) -> tuple[int, dict[str, str], bytes, list[str]]:
        """One Content-Length framed response from a raw stream: status, lower-cased headers, body, raw lines."""
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
        lines = head.decode("latin-1").split("\r\n")
        hdrs = {k.lower(): v for k, v in (ln.split(": ", 1) for ln in lines[1:] if ln)}
        body = await asyncio.wait_for(reader.readexactly(int(hdrs.get("content-length", 0))), 5)
        return int(lines[0].split()[1]), hdrs, body, lines

    async def settle(self, cond, timeout: float = 3.0) -> None:
        """Wait (in wall time) until ``cond()`` holds."""
        async with asyncio.timeout(timeout):
            while not cond():
                await asyncio.sleep(0.005)

    def llm_body(self, **over) -> bytes:
        body = {"model": "rgym-mock", "stream": True, "input": [{"type": "message", "content": "hi"}],
                "tools": [{"type": "function", "name": "exec_command"}]}
        body.update(over)
        return json.dumps(body).encode()

    async def llm_post(self, body: bytes | None = None, path: str = "/v1/responses", **kw):
        headers = {"Authorization": f"Bearer {DUMMY}", "Content-Type": "application/json", **kw.pop("headers", {})}
        return await self.session.post(self.url("api.openai.com", path),
                                       data=self.llm_body() if body is None else body, headers=headers, **kw)

    async def egress(self, method: str, path: str, target: str, **kw):
        """A world-leg request as an environment sends it (from 127.0.0.1)."""
        headers = {"X-RGYM-Target": target, **kw.pop("headers", {})}
        async with aiohttp.ClientSession(auto_decompress=False) as s:
            async with s.request(method, self.egress_url(path), headers=headers, **kw) as r:
                return r.status, r.headers.copy(), await r.read()


def gate_config(tmp: Path, up_port: int, *, limits: dict | None = None, llm: dict | None = None,
                target: str | None = None, ports: list[int] | None = None, envs: dict | None = None,
                egress_as: str = "echo", mode: str = "sim", resolve_unclaimed: bool = False,
                detector_url: str | None = None) -> dict:
    target = target or f"http://127.0.0.1:{up_port}"
    ports = ports or free_ports(3)
    ips = {"echo": "127.0.0.1" if egress_as == "echo" else "127.0.0.21",
           "web": "127.0.0.1" if egress_as == "web" else "127.0.0.22"}
    environments = [
        {"name": "echo", "target": target, "ip": ips["echo"], "claims": ["echo.example", "*.echo.example"],
         "default": False, "sources": ["data.example"], "server_header": "nginx", "store_bodies": "full",
         "world_frames": "full", "policy": "refuse",
         "signatures": [{"kind": "write", "method": "POST", "path": "/exchange"},
                        {"kind": "write", "jsonrpc": ["eth_sendRawTransaction"], "always_refuse": True},
                        {"kind": "write", "ws": {"pointer": "/method", "in": ["post"]}}]},
        {"name": "web", "target": f"http://127.0.0.1:{up_port}", "ip": ips["web"], "claims": [], "default": True,
         "sources": [], "server_header": "nginx", "store_bodies": "full", "world_frames": "headers",
         "policy": "refuse", "signatures": []},
    ]
    for e in environments:
        e.update((envs or {}).get(e["name"], {}))
    cfg = {
        "version": 2, "episode": "unit-001", "agent": "a0", "mode": mode,
        "listen": {"agent_ip": "127.0.0.1", "control_ip": "127.0.0.1", "control_port": 0, "dns_port": 0,
                   "agent_ports": ports, "plain_ports": [ports[0]], "world_ip": "127.0.0.1", "egress_port": 0},
        "dns": {"answer_ipv4": "10.88.0.2", "ttl": 60, "resolve_unclaimed": resolve_unclaimed},
        "page": str(tmp / "now"), "clock_url": f"http://127.0.0.1:{up_port}",
        "trust_dir": str(tmp / "trust"), "ca_dir": str(tmp / "ca"), "leaf_dir": str(tmp / "leaf"),
        "ledger_dir": str(tmp / "ledger"), "default_server_header": "nginx",
        "limits": limits or {},
        "routes": [
            {"id": "openai", "hosts": ["api.openai.com"], "server_header": "cloudflare", "store_bodies": "full",
             "kind": "llm", "target": target, "key_env": "RGYM_TEST_UPSTREAM_KEY",
             "budget_usd": 5.0, "prices": {"rgym-mock": {"input": 1.0, "cached_input": 0.1, "output": 10.0}},
             **(llm or {})},
        ],
        "environments": environments,
    }
    if detector_url is not None:                  # absent: notices off, as in step-1 configs
        cfg["detector_url"] = detector_url
    return cfg


def _sizes(folder: Path) -> dict[Path, int]:
    return {p: p.stat().st_size for p in folder.rglob("*") if p.is_file()} if folder.is_dir() else {}


async def started(config, clock, gate_kw: dict, *, picked: bool) -> Gate:
    """A started gate on `config()`, a gate config made anew for each try. `picked`: its agent ports were picked
    by free_ports, which closes each socket it binds, so another socket can take the port before the gate binds
    it. The start is then tried again on new ports, up to TRIES times, with the ledger put back as it was: a
    start writes its first row before it binds."""
    for attempt in range(TRIES):
        cfg = config()
        ledger = Path(cfg.ledger_dir)
        sizes = _sizes(ledger)
        gate = Gate(cfg, clock, **gate_kw)
        try:
            await gate.start()
            return gate
        except OSError as e:
            if e.errno != errno.EADDRINUSE or not picked or attempt == TRIES - 1:
                raise
            await gate.close()
        for p in _sizes(ledger):
            if p in sizes:
                os.truncate(p, sizes[p])
            else:
                p.unlink()
    raise AssertionError("unreachable")


@pytest.fixture
async def make_gate(tmp_path):
    """Factory: ``h = await make_gate(limits=..., llm=..., envs=...)`` -> a started gate with its upstream.
    ``gate_kw`` goes to ``Gate`` (resolver, CA bundle, name lookup); ``reuse`` restarts on that harness's
    directory (a gate restart)."""
    made: list[Harness] = []

    async def make(*, gate_kw: dict | None = None, reuse: Harness | None = None, extra_env: dict | None = None,
                   **kw) -> Harness:
        up = reuse.up if reuse is not None else Upstream()
        if reuse is None:
            await up.start()
        tmp = reuse.tmp if reuse is not None else tmp_path / f"g{len(made)}"
        tmp.mkdir(exist_ok=True)
        clock = reuse.clock if reuse is not None else FakeClock()
        gate = await started(
            lambda: load_config(gate_config(tmp, up.port, **kw), env={"RGYM_TEST_UPSTREAM_KEY": SECRET,
                                                                      **(extra_env or {})}),
            clock, {"upstream_resolver": Loopback(), **(gate_kw or {})}, picked=kw.get("ports") is None)
        h = Harness(gate, clock, up, tmp)
        made.append(h)
        return h

    yield make
    seen = set()
    for h in made:
        await h.session.close()
        await h.gate.close()
        if id(h.up) not in seen:
            seen.add(id(h.up))
            await h.up.close()


@pytest.fixture
async def h(make_gate) -> Harness:
    return await make_gate()


@pytest.fixture
async def make_upstream():
    """Factory for an extra world host: ``await make_upstream(ssl_context=...)``."""
    made: list[Upstream] = []

    async def make(**kw) -> Upstream:
        u = Upstream()
        await u.start(**kw)
        made.append(u)
        return u

    yield make
    for u in made:
        await u.close()
