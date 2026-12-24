"""The gateway.

- Agent leg: listeners on every agent port (80 plain, the others TLS). A host goes to its model route,
  else to the environment that claims it, else to the default environment. Environments get
  HTTP/1.1 with the ``X-RGYM-*`` request headers and keep their own response headers; WebSocket
  upgrades are relayed to them. Model routes have their own path (``_model``; policy and metering in llm.py).
- World leg: the egress listener on ``world_ip:egress_port`` carries the environments' own
  outbound requests to the internet, after the source identity, ownership and egress-guard checks.
- Capture: both legs, headers, WebSocket open/close rows and frame files.
- Connection notices: every accepted agent-port connection gets an
  id, sent to the detector with its ports and written as ``client: {conn, port}`` in its rows.
- Streams that opt in: in sim, an
  environment whose 101 carries ``X-RGYM-Stream: sync`` gets exact accounting on that relayed socket
  (``SyncedStream``): agent frames stay in hand until the environment reports them handled, and
  ``POST /stream/sync`` on the control API answers once the environment's frames are on the agent's socket.
  The header is stripped like every ``X-RGYM-*`` header; every other socket, and real mode, behave as before.
  An agent that stops reading such a stream holds nothing past ``limits.stream_sync_timeout_s``: a write that
  blocks that long drops the agent's socket (``stream_slow_consumer``), and bytes waiting that long with none
  drained stop counting as in flight.
- A dead environment is a dead connection: when the
  environment's connection fails, times out or drops before a response head, the agent's connection is
  aborted, not answered with a gate-built page, in both modes (``_dropped``). The world leg keeps its
  page (``X-RGYM-Gate-Error: upstream_error | upstream_timeout``), which a pass-through environment turns
  into a drop of its own (``src/rgym/env/passthrough.py``), so a dead internet host reaches the agent the same
  way in real mode.
- Pause, continue, fork:
  - the park keeps model requests back before they go to the provider (``src/rgym/gate/park.py``; ``POST /park``,
    the ``park`` object of ``/stats``, ``parked_ms`` on the ``http`` row of a request that waited);
  - ``GET /meters`` gives the spend counters at a ledger position, and a fork's gate starts from the ones its
    parent had: the carry file becomes the ledger's first row, ``fork``, and the rebuild at start reads it
    (``src/rgym/gate/carry.py``);
  - the keys are replaced while the gate runs, through a Unix socket (``src/rgym/gate/keys.py``; one ``keys_reload``
    row with the names).
  A gate with no carry, whose park is never turned on and whose keys are never reloaded, behaves as before.
"""
from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import hashlib
import http
import io
import json
import logging
import os
import re
import socket
import ssl
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol

import aiohttp
import yarl
from aiohttp import web, web_response
from aiohttp.abc import AbstractResolver
from aiohttp.web_protocol import RequestHandler, RequestPayloadError
from multidict import CIMultiDict

from rgym.clock.page import iso
from rgym.env.signatures import host_matches, match_http, match_ws

from . import anthropic
from . import ca as ca_mod
from . import carry
from . import control
from . import ws as ws_mod
from .meter import EnvMeter
from .dns import NXDOMAIN, DnsServer, UpstreamNames, system_lookup
from .dns import build as dns_build
from .dns import classify as dns_classify
from .headers import (egress_response_headers, env_response_headers, imf, llm_response_headers, redact,
                      request_headers)
from .inflight import Counters, ModelNotifier, SyncedStream
from .keys import KeysListener
from .ledger import BodySink, FrameLog, Ledger
from .llm import JsonMeter, LlmCall, PolicyError, RouteMeter, check_body, decode_body, reasoning_effort
from .notices import ConnNotifier, new_conn_id
from .park import Park
from .public import PublicResolver
from .routes import (ANY_SOURCE, ANY_SOURCE_METHODS, AnyRoute, EnvRoute, GateConfig, Route, RouteTable, _is_ip, norm,
                     rekey, routable)
from .tls import SniContexts, sni_of

log = logging.getLogger("rgym.gate")

ABORT_CAPTURE_S = 120.0                 # wall time an aborted llm stream is still read for its usage
TICK_S = 1.0                            # ledger rotation check
FRAME_FLUSH_S = 5.0                     # frame files end a zstd frame this often
KEEPALIVE_S = 86400.0                   # an idle kept connection is closed after this (not while the park is on)
HANDSHAKE_CAP_S = 7 * 86400.0           # asyncio's own TLS handshake limit, far out: the park's limit is the one
_AIOHTTP_RETRIES = frozenset({"GET", "HEAD", "OPTIONS", "TRACE", "PUT", "DELETE"})   # aiohttp re-sends these itself
_BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})
_INLINE_BODY = 1 << 20
_RID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_TARGET_SCHEMES = {"https": ("https", True), "wss": ("https", True), "http": ("http", False), "ws": ("http", False)}
# The connection being adopted, ``{conn, port}``. Set in ``_adopt``'s task; the transport's callbacks run in
# a copy of that context, so the SNI callback's refusal rows name their connection.
_CLIENT: contextvars.ContextVar[dict | None] = contextvars.ContextVar("rgym_gate_client", default=None)
_POLICY_MESSAGES = {
    "invalid_json": "The request body must be a JSON object.",
    "store_not_allowed": "`store` and `background` are not supported.",
    "tool_type_not_allowed": "A tool type in `tools` is not supported.",
    "service_tier_not_allowed": "The requested `service_tier` is not supported.",
    "model_not_priced": "The model does not exist or you do not have access to it.",
    "plugin_not_allowed": "Plugins in `plugins` are not supported.",
    "model_fallback_not_allowed": "Model fallback (`models`) is not supported.",
    "unsupported_encoding": "Unsupported Content-Encoding.",
}


class Page(Protocol):
    def now(self) -> tuple[int, int]: ...       # (vmono_ns, v_realtime_ns)


class _Abort(Exception):
    """Abort the client connection without (further) response bytes."""


class _ClientGone(Exception):
    """A write toward the client failed (the client went away) or stalled past the limit."""

    def __init__(self, outcome: str = "client_abort") -> None:
        super().__init__(outcome)
        self.outcome = outcome


@dataclass
class _Exchange:
    """State of one request, from handler entry to its ledger row."""
    rid: str
    t0: int                                     # v_realtime_ns at handler entry: Date and X-RGYM-Now
    wall0: float
    method: str
    path: str                                   # raw request target, with query
    leg: str = "agent"                          # "agent" | "world"
    host: str | None = None
    route: AnyRoute | None = None               # agent leg: the model route or environment serving the host
    env: EnvRoute | None = None                 # the environment (both legs)
    status: int | None = None                   # status sent to the client
    up_status: int | None = None
    bytes_in: int = 0
    bytes_out: int = 0
    req_sha: str | None = None
    sink: BodySink | None = None                # body relayed from the target
    gate_body: bytes | None = None              # body of a gate-built response
    outcome: str | None = None                  # None: this request gets no (more) `http` row
    detail: str | None = None
    llm: LlmCall | None = None
    metered: tuple | None = None                # world leg with credentials: (EnvMeter, usd per request)
    sent: bool = False                          # handed to the upstream session
    wrote: bool = False                         # the request head went out on an upstream connection
    started: bool = False                       # response bytes were written to the client
    answered: bool = False                      # llm: the terminal event was written to the client
    counted: bool = False                       # holds one unit of model_inflight
    deferred: bool = False                      # a background task owns the ledger row
    logged: bool = False                        # the `http` row is written
    world_counted: bool = False                 # holds one unit of world_inflight
    write_timeout: float | None = None          # bound on one write toward the client
    up: aiohttp.ClientResponse | None = None
    dur_ms: float | None = None
    req_headers: list | None = None             # as received from the client, redacted
    resp_headers_orig: list | None = None       # as received from the target
    resp_headers: list | None = None            # as delivered to the client
    prov: dict | None = None                    # X-RGYM-Provenance / -Source / -Rule of the environment
    upstream: dict | None = None                # world leg: {scheme, host, port}
    client: dict | None = None                  # agent leg: the connection's {conn, port}
    arrival: int = 0                            # agent leg: the gate's request count at handler entry
    passed: bool = False                        # llm: past the park point, holds one unit of the park's upstream
    parked_ms: float | None = None              # llm: wall time it waited at the park; None: it did not wait

    @property
    def kind(self) -> str | None:
        if self.leg == "world":
            return "egress"
        return self.route.kind if self.route is not None else None

    @property
    def route_id(self) -> str | None:
        if self.leg == "world":
            return self.env.name if self.env is not None else None
        return self.route.id if self.route is not None else None

    @property
    def store(self) -> bool:
        src = self.route if self.leg == "agent" else self.env
        return src is not None and src.store_bodies == "full"


class GateProtocol(RequestHandler):
    """aiohttp's request-handler protocol with the per-connection state behind ``inflight``.

    After a WebSocket upgrade (``rgym_ws``) the connection is busy only while one of its frames is being
    handled (``rgym_frames``), never merely because the relay is open."""

    def __init__(self, manager: "GateServer", *, loop: asyncio.AbstractEventLoop, **kwargs: Any) -> None:
        super().__init__(manager, loop=loop, **kwargs)
        self.rgym_gate: "Gate" = manager.rgym_gate
        self.rgym_pending = False                 # bytes received that no handler has taken up
        self.rgym_running = False                 # handler entry .. ledger row written
        self.rgym_discard = False                 # the rest of this connection's input is thrown away
        self.rgym_lost = False
        self.rgym_ws = False                      # upgraded to a relayed WebSocket
        self.rgym_frames = 0                      # frames of this connection in hand
        self.rgym_timer: asyncio.TimerHandle | None = None
        self.rgym_client: dict | None = None      # {conn, port}, set at adopt; lives and dies with the connection
        # a synced stream: bytes waiting for an agent that has drained none of them for this
        # many wall seconds stop counting as in flight; they wait in the socket for the client, as on a real host
        self.rgym_stall_s: float | None = None
        self.rgym_buf_mark: tuple[int, float] | None = None   # (bytes waiting, monotonic time) at the last progress

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.rgym_gate.c.conns.add(self)
        super().connection_made(transport)

    def data_received(self, data: bytes) -> None:
        if data:
            self.rgym_gate.c.activity += 1
            if not (self.rgym_ws or self.rgym_running or self.rgym_discard or self._force_close or self._close):
                self.rgym_pending = True
                if self.rgym_timer is None:
                    self.rgym_timer = self._loop.call_later(self.rgym_gate.cfg.limits.header_timeout_s,
                                                          self._rgym_header_timeout)
        super().data_received(data)

    def connection_lost(self, exc: BaseException | None) -> None:
        c = self.rgym_gate.c
        c.activity += 1
        self.rgym_lost = True
        self.rgym_pending = False
        self._rgym_cancel_timer()
        if not self.rgym_running:                 # a running handler keeps the connection busy until its row is written
            c.conns.discard(self)
        super().connection_lost(exc)

    def handle_error(self, request, status=500, exc=None, message=None):
        self.rgym_enter()                         # a response aiohttp builds by itself (parse errors)
        try:
            if status == 400 and "'Host' header" in (message or ""):
                # aiohttp's parser refuses an HTTP/1.1 request without Host before any handler runs
                self.rgym_gate._refused("http", None, "no_host", client=self.rgym_client)
            return super().handle_error(request, status, exc, message)
        except BaseException:                   # no response follows, so finish_response will not exit for us
            self.rgym_gate.c.activity += 1
            self.rgym_exit()
            raise

    async def finish_response(self, request, resp, start_time):
        try:
            return await super().finish_response(request, resp, start_time)
        finally:
            if self.rgym_running:                 # only after handle_error: the gate handler exits by itself
                self.rgym_gate.c.activity += 1
                self.rgym_exit()

    def rgym_enter(self) -> None:
        self.rgym_pending = False
        self.rgym_running = True
        self._rgym_cancel_timer()

    def rgym_exit(self) -> None:
        self.rgym_running = False
        if self.rgym_lost:
            self.rgym_gate.c.conns.discard(self)

    def rgym_frame(self, delta: int) -> None:
        self.rgym_frames += delta
        self.rgym_gate.c.activity += 1

    def rgym_busy(self) -> bool:
        if self.rgym_pending or self.rgym_running or self._messages or self.rgym_frames:
            return True
        waiting = self._rgym_buffered()
        if waiting <= 0:
            self.rgym_buf_mark = None
            return False
        if self.rgym_stall_s is None:
            return True
        now = time.monotonic()                  # a failure guard on the wall clock, as the gate's other limits
        mark = self.rgym_buf_mark
        if mark is None or waiting < mark[0]:   # the agent drained some: progress
            self.rgym_buf_mark = (waiting, now)
            return True
        return now - mark[1] < self.rgym_stall_s

    def _rgym_buffered(self) -> int:
        """Bytes written to this connection that are not yet on the wire (the TLS layer's ciphertext too)."""
        t = self.transport
        if t is None:
            return 0
        try:
            n = t.get_write_buffer_size()
            raw = getattr(getattr(t, "_ssl_protocol", None), "_transport", None)   # ciphertext not yet on the wire
            return n + (raw.get_write_buffer_size() if raw is not None else 0)
        except Exception:
            return 0

    def _rgym_cancel_timer(self) -> None:
        if self.rgym_timer is not None:
            self.rgym_timer.cancel()
            self.rgym_timer = None

    def _rgym_header_timeout(self) -> None:
        self.rgym_timer = None
        if self.rgym_pending and not self.rgym_running:
            wait = self.rgym_gate.park.respite(self.rgym_gate.cfg.limits.header_timeout_s)
            if wait is not None:                # the agent may be frozen in mid-send (a pause): not cut for that
                self.rgym_timer = self._loop.call_later(wait, self._rgym_header_timeout)
                return
            self.rgym_pending = False
            self.rgym_gate.c.client_timeouts += 1
            if self.transport is not None:
                self.transport.abort()


    def _process_keepalive(self) -> None:
        # aiohttp's close of an idle kept connection (KEEPALIVE_S). A paused agent's idle connections stay: the
        # close time moves on while the park is on (src/rgym/gate/park.py), and aiohttp then asks again at that time.
        wait = self.rgym_gate.park.respite(KEEPALIVE_S)
        if wait is not None and hasattr(self, "_next_keepalive_close_time"):
            self._next_keepalive_close_time = max(self._next_keepalive_close_time, self._loop.time() + wait)
        super()._process_keepalive()


class GateServer(web.Server):
    """``web.Server`` whose protocol factory returns ``GateProtocol`` (the one subclass hook)."""

    rgym_gate: "Gate"

    def __call__(self) -> RequestHandler:
        return GateProtocol(self, loop=self._loop, **self._kwargs)


def _parse_target(value: str) -> tuple[str, str, bool, str, int] | None:
    """``X-RGYM-Target: https://host[:port]`` (schemes https, http, wss, ws)
    -> (scheme as given, http scheme, tls, host, port)."""
    try:
        u = yarl.URL(value.strip())
    except (ValueError, TypeError):
        return None
    scheme = (u.scheme or "").lower()
    if (scheme not in _TARGET_SCHEMES or not u.raw_host or u.user is not None or u.password is not None
            or u.raw_query_string or u.raw_fragment or u.raw_path not in ("", "/")):
        return None
    http_scheme, tls = _TARGET_SCHEMES[scheme]
    port = u.port or (443 if tls else 80)
    return scheme, http_scheme, tls, norm(u.raw_host), port


def _authority(host: str, port: int, tls: bool) -> str:
    return host if port == (443 if tls else 80) else f"{host}:{port}"


def _ws_protocols(headers) -> list[str]:
    return [p.strip() for v in headers.getall("Sec-WebSocket-Protocol", []) for p in v.split(",") if p.strip()]


def _stream_opt_in(headers: list[tuple[str, str]]) -> bool:
    """The environment's 101 asks for exact accounting (``X-RGYM-Stream: sync``)."""
    return any(k.lower() == "x-rgym-stream" and v.strip().lower() == "sync" for k, v in headers)


def _is_ws_upgrade(request: web.BaseRequest) -> bool:
    if request.method != "GET":
        return False
    tokens = {t.strip().lower() for v in request.headers.getall("Upgrade", []) for t in v.split(",")}
    # offered subprotocols are accepted here only to quiet aiohttp's "no overlap" warning: the check is the shape
    return "websocket" in tokens and web.WebSocketResponse(protocols=_ws_protocols(request.headers)).can_prepare(
        request).ok


class Gate:
    """One gate process. ``page`` is any object with ``now() -> (vmono_ns, v_realtime_ns)``.

    ``upstream_resolver``, ``upstream_ssl`` and ``name_lookup`` replace the system resolver, CA bundle
    and DNS existence check on the world side (tests).

    ``restore_dir`` is the episode's restore directory, where a fork's carry is looked for; ``keys_socket`` is
    the path of the socket the keys are reloaded through. With None (the default of both) the gate looks for
    no carry and makes no socket; ``python -m rgym.gate`` gives both."""

    def __init__(self, cfg: GateConfig, page: Page, *, upstream_resolver: AbstractResolver | None = None,
                 upstream_ssl: ssl.SSLContext | None = None,
                 name_lookup: Callable[[str], str] | None = None,
                 restore_dir: str | os.PathLike | None = None,
                 keys_socket: str | os.PathLike | None = None) -> None:
        self.cfg = cfg                          # replaced as a whole when the keys are reloaded (reload_keys)
        self.page = page
        self.table = RouteTable(cfg.routes, cfg.environments)
        self.c = Counters()
        self.meters: dict[str, RouteMeter] = {r.id: RouteMeter(r.budget_usd, r.budget_usd_per_day)
                                              for r in cfg.routes}
        self.env_meters: dict[str, EnvMeter] = {e.name: EnvMeter(e.budget_usd) for e in cfg.environments
                                                if e.credentials}
        self.park = Park()
        self._restore_dir = restore_dir
        self._keys = KeysListener(keys_socket, self.reload_keys) if keys_socket is not None else None
        self.abort_capture_s = ABORT_CAPTURE_S
        self.ready = False
        self.http_port = self.https_port = self.dns_port = self.control_port = self.egress_port = 0
        self.ports: dict[int, bool] = {}        # bound agent port -> TLS
        self.ledger: Ledger = None              # type: ignore[assignment]
        self.ca: ca_mod.CA = None               # type: ignore[assignment]
        self._env_by_ip = {e.ip: e for e in cfg.environments}
        self._upstream_resolver = upstream_resolver
        self._upstream_ssl = upstream_ssl
        self._names = UpstreamNames(name_lookup or system_lookup)
        self._sni: SniContexts | None = None
        self._session: aiohttp.ClientSession | None = None          # agent leg: model routes, environments
        self._egress_session: aiohttp.ClientSession | None = None   # world leg: the internet
        self._notifier: ModelNotifier | None = None
        self.conn_notices = ConnNotifier(cfg.detector_url)
        self._server: GateServer | None = None
        self._egress_server: web.Server | None = None
        self._egress_listener: asyncio.AbstractServer | None = None
        self._listeners: list[socket.socket] = []
        self._dns: DnsServer | None = None
        self._control: web.AppRunner | None = None
        self._tasks: set[asyncio.Task] = set()
        self._captures: set[asyncio.Task] = set()       # background usage captures of aborted llm streams
        self._frame_logs: set[FrameLog] = set()
        self.streams: dict[str, SyncedStream] = {}      # synced relays by the rid of their upgrade (sim)
        self._dialling: dict[str, asyncio.Future] = {}  # agent-leg upgrades being dialled (sim), by rid
        self.stream_expired = 0                 # agent frames the gate released itself (never reported handled)
        self.stream_unconfirmed = 0             # syncs that timed out on a stream
        self.stream_slow = 0                    # agents dropped for not reading a synced stream
        self.provenance_mismatches = 0          # agent-leg responses an environment flagged (X-RGYM-Provenance-Check)
        self._tick_task: asyncio.Task | None = None
        self._patched: tuple[Any, Any] | None = None
        self._closed = False

    # ---- lifecycle ---------------------------------------------------------------
    async def start(self) -> None:
        cfg, lim = self.cfg, self.cfg.limits
        loop = asyncio.get_running_loop()
        self.ca = ca_mod.ensure(cfg.ca_dir)
        ca_mod.write_trust(cfg.trust_dir, self.ca, cfg.agent_ip)
        self.ledger = Ledger(cfg.ledger_dir, now=self.page.now, episode=cfg.episode, agent=cfg.agent,
                             secrets=cfg.secrets)
        forked = self._adopt_carry()            # a fork's first row; CarryError when the carry is unusable
        rebuilt = self._rebuild_meters(forked)
        self.ledger.write("gate_start", mode=cfg.mode, config_sha256=cfg.sha256, version=2, budgets=rebuilt)
        self._sni = SniContexts(self.ca, cfg.leaf_dir, self.table, self._tls_refused)

        trace = aiohttp.TraceConfig()

        async def _reused(_session, ctx, _params) -> None:
            if isinstance(ctx.trace_request_ctx, dict):
                ctx.trace_request_ctx["reused"] = True

        async def _wrote(_session, ctx, _params) -> None:
            if isinstance(ctx.trace_request_ctx, dict):
                ctx.trace_request_ctx["x"].wrote = True

        trace.on_connection_reuseconn.append(_reused)
        trace.on_request_headers_sent.append(_wrote)
        trace.on_request_end.append(ws_mod.on_request_end)

        def session(connector: aiohttp.TCPConnector) -> aiohttp.ClientSession:
            return aiohttp.ClientSession(
                auto_decompress=False, cookie_jar=aiohttp.DummyCookieJar(), trust_env=False,
                max_line_size=65536, max_field_size=65536,
                skip_auto_headers={"User-Agent", "Accept", "Accept-Encoding", "Content-Type"},
                timeout=aiohttp.ClientTimeout(total=None, sock_connect=lim.connect_timeout_s),
                connector=connector, trace_configs=[trace])

        self._session = session(aiohttp.TCPConnector(limit=0, ssl=ssl.create_default_context()))
        # the world leg reaches public addresses only (src/rgym/gate/public.py); tests inject their own resolver
        self._egress_session = session(aiohttp.TCPConnector(
            limit=0, ssl=self._upstream_ssl or ssl.create_default_context(),
            resolver=self._upstream_resolver or PublicResolver()))
        self._notifier = ModelNotifier(self.c, cfg.clock_url)
        self._notifier.start()
        self.conn_notices.start()

        # responses aiohttp builds by itself (parse errors, oversized headers) get the page Date too
        self._patched = (web_response.rfc822_formatted_time, web_response.SERVER_SOFTWARE)
        web_response.rfc822_formatted_time = lambda: imf(self.page.now()[1])
        web_response.SERVER_SOFTWARE = cfg.default_server_header

        kw = dict(handler_cancellation=True, auto_decompress=False, max_line_size=65536, max_field_size=65536,
                  keepalive_timeout=KEEPALIVE_S, access_log=None)
        self._server = GateServer(self._handle, **kw)
        self._server.rgym_gate = self
        self._egress_server = web.Server(self._egress_handle, **kw)

        self._dns = DnsServer(self._on_dns)
        await self._dns.start(cfg.agent_ip, cfg.dns_port)
        self.dns_port = self._dns.port
        for port in cfg.agent_ports:
            tls = port not in cfg.plain_ports
            bound = self._listen(loop, cfg.agent_ip, port, self._sni.default if tls else None)
            self.ports[bound] = tls
        self.http_port = next((p for p, tls in self.ports.items() if not tls), 0)
        self.https_port = next((p for p, tls in self.ports.items() if tls), 0)
        self._egress_listener = await loop.create_server(self._egress_server, cfg.world_ip, cfg.egress_port)
        self.egress_port = self._egress_listener.sockets[0].getsockname()[1]
        self._control, self.control_port = await control.start(self, cfg.control_ip, cfg.control_port)
        if self._keys is not None:
            await self._keys.start()            # a socket that cannot be made is logged: the gate runs on
        self._tick_task = loop.create_task(self._tick())
        self.ready = True
        log.info("gate ready: agent %s (dns %d, ports %s), egress %s:%d, control %s:%d", cfg.agent_ip,
                 self.dns_port, sorted(self.ports), cfg.world_ip, self.egress_port, cfg.control_ip,
                 self.control_port)

    def _listen(self, loop: asyncio.AbstractEventLoop, host: str, port: int, ctx) -> int:
        sock = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.listen(128)
        sock.setblocking(False)
        self._listeners.append(sock)
        bound = sock.getsockname()[1]
        loop.add_reader(sock, self._on_accept, sock, ctx, bound)
        return bound

    def _on_accept(self, lsock: socket.socket, ctx, gate_port: int) -> None:
        """Synchronous accept: a connection counts from here, before any handshake byte is read.

        It gets its id here, and the detector's notice is queued (never awaited)."""
        for _ in range(128):
            try:
                sock, addr = lsock.accept()
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                return
            self.c.activity += 1
            self.c.handshaking += 1
            client = {"conn": new_conn_id(), "port": addr[1] if isinstance(addr, tuple) and len(addr) > 1 else None}
            self.conn_notices.notify(client["conn"], client["port"], gate_port, self.page.now()[1])
            self._spawn(self._adopt(sock, ctx, client))

    async def _adopt(self, sock: socket.socket, ctx, client: dict) -> None:
        loop = asyncio.get_running_loop()
        _CLIENT.set(client)

        def protocol() -> GateProtocol:
            p = self._server()                  # type: ignore[misc]
            p.rgym_client = client
            return p

        try:
            sock.setblocking(False)
            if ctx is None:
                await loop.connect_accepted_socket(protocol, sock)
            else:                               # the handshake's limit is the park's: it does not run in a pause
                async with self.park.limit(self.cfg.limits.handshake_timeout_s):
                    await loop.connect_accepted_socket(protocol, sock, ssl=ctx,
                                                       ssl_handshake_timeout=HANDSHAKE_CAP_S)
        except asyncio.CancelledError:
            sock.close()
            raise
        except Exception as e:                  # failed or refused handshake; the SNI callback wrote the row
            log.debug("handshake failed: %r", e)
            sock.close()
        finally:
            self.c.handshaking -= 1
            self.c.activity += 1

    def _spawn(self, coro) -> asyncio.Task:
        t = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)
        return t

    async def _tick(self) -> None:
        """Rotate the ledger at the top of each page-clock hour; flush and close frame files."""
        last_flush = time.monotonic()
        while True:
            await asyncio.sleep(TICK_S)
            try:
                now_v = self.page.now()[1]
                self.ledger.maybe_rotate(now_v)
                flush = time.monotonic() - last_flush >= FRAME_FLUSH_S
                if flush:
                    last_flush = time.monotonic()
                for fl in list(self._frame_logs):
                    fl.tick(now_v, flush=flush)
            except Exception:
                log.exception("ledger tick failed")

    async def close(self) -> None:
        """Stop accepting, finish or cancel what is in flight, fsync the ledger."""
        if self._closed:
            return
        self._closed = True
        self.ready = False
        loop = asyncio.get_running_loop()
        for s in self._listeners:
            loop.remove_reader(s)
            s.close()
        if self._egress_listener is not None:
            self._egress_listener.close()
        if self._dns is not None:
            await self._dns.close()
        for srv in (self._server, self._egress_server):
            if srv is not None:
                srv.pre_shutdown()              # idle keep-alive connections end at once
                await srv.shutdown(timeout=1.0)
        for t in list(self._tasks):
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        if self._tick_task is not None:
            self._tick_task.cancel()
            await asyncio.gather(self._tick_task, return_exceptions=True)
        if self._control is not None:
            await self._control.cleanup()
        if self._keys is not None:
            await self._keys.close()
        if self._notifier is not None:
            await self._notifier.close()
        await self.conn_notices.close()
        for s in (self._session, self._egress_session):
            if s is not None:
                await s.close()
        for fl in list(self._frame_logs):
            fl.close()
        if self._patched is not None:
            web_response.rfc822_formatted_time, web_response.SERVER_SOFTWARE = self._patched
        if self.ledger is not None:
            self.ledger.close()

    def stats(self) -> dict:
        c = self.c
        return {"requests": c.requests, "inflight": c.inflight, "activity": c.activity,
                "dns_queries": c.dns_queries, "refused": c.refused, "client_timeouts": c.client_timeouts,
                "ledger_seq": self.ledger.seq, "model_inflight": c.model_inflight,
                "world_requests": c.world_requests, "world_inflight": c.world_inflight, "ws_open": c.ws_open,
                "alerts": c.alerts, "llm": {rid: m.stats() for rid, m in self.meters.items()},
                "metered": {name: m.stats() for name, m in self.env_meters.items()},
                "conn_notices": self.conn_notices.stats(), "streams": self.stream_counts(),
                "provenance_mismatches": self.provenance_mismatches, "park": self.park.state()}

    # ---- pause, continue, fork -----------------------------------------------------------------------------
    def set_park(self, on: bool) -> dict:
        """``POST /park``: turn the park on or off (src/rgym/gate/park.py). The answer is ``{"on", "parked",
        "upstream"}`` with the new ``on`` and the counts as the call found them: turning it off answers the
        number of requests it lets go as ``parked``. Setting it to what it is changes nothing."""
        changed = on != self.park.on
        found = self.park.set(on)
        if changed:
            log.info("park %s: %d parked, %d upstream", "on" if on else "off", found["parked"], found["upstream"])
        return found

    def meters_snapshot(self) -> dict:
        """``GET /meters``: the ledger's sequence after a flush and the spend counters at that position, as a
        fork's gate takes them (src/rgym/gate/carry.py). Both are read in one loop step, so no row lies between
        them. The handler settles the usage captures of aborted streams first, as ``POST /flush`` does."""
        return {"seq": self.ledger.flush(), "meters": carry.meters_state(self.meters, self.env_meters)}

    def reload_keys(self, values: dict[str, str]) -> dict:
        """A key reload (src/rgym/gate/keys.py): the value of every variable of ``values`` that
        this gate uses is replaced wherever the gate holds it, in one step: the model routes' keys, the
        values of their ``key_headers``, the environments' credentials, and the secrets the ledger redacts
        (which keep the replaced values too). A request that is waiting at the park, or that arrives from now
        on, goes out with the new values; one that is already with the provider is not touched.

        One ledger row ``keys_reload`` records it: the names this gate uses, and how many other names came
        with them. Those other names are not written: they are whatever the caller sent, and only a name of
        this gate's own configuration is known not to be a value. The answer lists them for the caller."""
        cfg, updated, unknown = rekey(self.cfg, values)
        if updated:
            self.cfg = cfg
            self.ledger.set_secrets(cfg.secrets)
        try:
            self.ledger.write("keys_reload", updated=updated, unknown=len(unknown))
        except Exception:
            log.exception("ledger row not written for keys_reload")
        log.info("keys reloaded: %s (%d unknown name(s))", ", ".join(updated) or "none", len(unknown))
        return {"ok": True, "updated": updated, "unknown": unknown}

    def _adopt_carry(self) -> bool:
        """A fork's gate, at its first start, writes the carry as the ledger's first row
        ``fork``, ahead of ``gate_start``; ``_rebuild_meters`` then starts the spend counters from that row,
        now and at every later start. The file is read only while the ledger holds no row at all, so it is
        never taken twice. Returns whether the row was written now. ``CarryError`` when the file is there and
        unusable: the gate must not start a fork on wrong totals."""
        if self._restore_dir is None or self.ledger.seq:
            return False
        carried = carry.load(self._restore_dir)
        if carried is None:
            return False
        self.ledger.write("fork", parent=carried["parent"], meters=carried["meters"])
        self.ledger.flush()                     # the totals are on disk before anything is spent on top of them
        log.info("fork of %s at checkpoint %s: the spend counters start from its totals",
                 carried["parent"]["episode"], carried["parent"]["checkpoint"])
        return True

    def _unparked(self, x: _Exchange, seconds: float) -> None:
        """A request stops waiting at the park, let go or because its client left. From here on it is
        a request that arrived now: its page time is the present one (the begin row, ``Date`` and the budget
        day follow it), and the wait is taken out of ``dur_wall_ms``. ``parked_ms`` on its ``http`` row is the
        one trace of the wait."""
        x.parked_ms = seconds * 1000
        x.wall0 += seconds
        x.t0 = self.page.now()[1]

    # ---- synced streams ------------------------------------------------------------------
    def stream_counts(self) -> dict:
        """The synced relays open now and the episode's failure counts (they reach status.json and
        end.json through ``/stats``): agent frames released unreported, syncs unconfirmed, agents dropped as
        slow consumers."""
        return {"synced": len(self.streams), "unhandled": self.stream_expired, "unconfirmed": self.stream_unconfirmed,
                "slow_consumers": self.stream_slow}

    def stream_stats(self) -> dict:
        """``GET /streams`` on the control API: the synced relays and the failure counts."""
        return {"synced": len(self.streams), "in_hand": sum(s.in_hand for s in self.streams.values()),
                "expired": self.stream_expired, "unconfirmed": self.stream_unconfirmed,
                "slow_consumers": self.stream_slow,
                "streams": [{"rid": s.rid, "conn": s.conn, "env": s.env, "received": s.received, "written": s.written,
                             "in_hand": s.in_hand, "expired": s.expired} for s in self.streams.values()]}

    def _stream_sync_timeout(self) -> float:
        return float(self.cfg.limits.stream_sync_timeout_s)

    def _dial_begin(self, rid: str) -> asyncio.Future | None:
        """Sim: a sync naming this rid while it is dialled waits for the dial (the environment may sync right
        after its 101, before this side has read it)."""
        if self.cfg.mode != "sim":
            return None
        fut = asyncio.get_running_loop().create_future()
        self._dialling[rid] = fut
        return fut

    def _dial_end(self, rid: str, fut: asyncio.Future | None) -> None:
        if fut is None:
            return
        if self._dialling.get(rid) is fut:
            del self._dialling[rid]
        if not fut.done():
            fut.set_result(None)

    def _open_stream(self, rid: str, conn: str, env: str, busy: Callable[[int], None]) -> SyncedStream:
        old = self.streams.pop(rid, None)
        if old is not None:
            old.close()
        s = SyncedStream(rid, conn, busy, timeout_s=self._stream_sync_timeout(), on_expire=self._stream_expired,
                         on_slow=self._stream_slow, env=env)
        self.streams[rid] = s
        s.take()                                # the opening: the environment's on-open code is frame 0
        return s

    def _close_stream(self, s: SyncedStream) -> None:
        s.close()
        if self.streams.get(s.rid) is s:
            del self.streams[s.rid]

    def _stream_expired(self, s: SyncedStream, frames: int, held_ms: float) -> None:
        self.stream_expired += frames
        log.warning("stream %s (%s): %d agent frame(s) never reported handled, released", s.rid, s.env, frames)
        self.ledger.write("stream_unhandled", rid=s.rid, conn=s.conn, env=s.env, frames=frames, held_ms=held_ms)

    def _stream_slow(self, s: SyncedStream) -> None:
        """The relay could not write to an agent that stopped reading within ``stream_sync_timeout_s``: it
        drops the agent's socket, as servers drop slow consumers."""
        self.stream_slow += 1
        log.warning("stream %s (%s): the agent stopped reading; its socket is dropped", s.rid, s.env)
        try:
            self.ledger.write("stream_slow_consumer", rid=s.rid, conn=s.conn, env=s.env, written=s.written,
                              wait_s=s.timeout_s)
        except Exception:
            log.exception("ledger row not written for stream_slow_consumer %s", s.rid)

    async def stream_sync(self, streams: dict[str, int], handled: dict[str, int]) -> dict:
        """``POST /stream/sync``: answer once the environment's frames written on each listed stream (totals)
        are written to the agent, or the stream closed, or ``stream_sync_timeout_s`` passed; then release the
        agent frames up to each ``handled`` total. Unknown rids answer as closed."""
        loop = asyncio.get_running_loop()
        end = loop.time() + self._stream_sync_timeout()
        for rid in {*streams, *handled}:
            fut = self._dialling.get(rid)
            if fut is not None and not fut.done():
                try:
                    await asyncio.wait_for(asyncio.shield(fut), max(0.0, end - loop.time()))
                except asyncio.TimeoutError:
                    pass
        unconfirmed: list[str] = []
        for rid, n in streams.items():
            s = self.streams.get(rid)
            if s is not None and not await s.wait_written(n, end - loop.time()):
                unconfirmed.append(rid)
                self.stream_unconfirmed += 1
                try:
                    self.ledger.write("stream_unconfirmed", rid=rid, conn=s.conn, env=s.env, written=s.written,
                                      wanted=n)
                except Exception:
                    log.exception("ledger row not written for stream_unconfirmed %s", rid)
        for rid, n in handled.items():           # after the replies are on the agent's socket: no gap between them
            s = self.streams.get(rid)
            if s is not None:
                s.handled_to(n)
        return {"ok": not unconfirmed, "unconfirmed": unconfirmed}

    def usage(self) -> dict:
        """The model routes' meters at this page instant (control /usage): `v_realtime_ns`, and per route its id,
        hosts and `RouteMeter.usage`."""
        now_v = self.page.now()[1]
        return {"v_realtime_ns": now_v,
                "routes": [{"id": r.id, "hosts": list(r.hosts), **self.meters[r.id].usage(now_v)}
                           for r in self.cfg.routes]}

    def _rebuild_meters(self, forked: bool = False) -> dict:
        """Spend (total and today's, on the page clock) from the `http` rows of earlier runs. A fork's
        ledger starts with a `fork` row (``_adopt_carry``): its meters are the totals to start from, and the
        later rows are folded in over them as in any ledger. ``CarryError`` when that row cannot be used, or
        when the one just written (``forked``) does not read back as the first row: a ledger file that was
        damaged before this start would otherwise put the counters at zero without a word."""
        now_v = self.page.now()[1]
        rows = self.ledger.iter_rows()
        first = next(rows, None)
        rows.close()
        if isinstance(first, dict) and first.get("ev") == "fork":
            carry.restore_meters(carry.check_meters(first.get("meters"), "the ledger's fork row: meters"),
                                 self.meters, self.env_meters, now_v)
        elif forked:
            raise carry.CarryError(f"{self.ledger.path}: the fork row does not read back as the ledger's first row")
        elif (first is not None and self._restore_dir is not None
              and (Path(self._restore_dir) / carry.CARRY_FILE).exists()):
            # by the contract the file is ignored once the ledger has rows; said aloud, because an episode
            # that was meant to be a fork and is not would otherwise show only as a budget that starts at zero
            log.warning("the carry in %s is ignored: this ledger has rows and does not start with a fork row",
                        self._restore_dir)
        for row in self.ledger.iter_rows(b'"llm":{'):
            if row.get("ev") != "http" or row.get("kind") != "llm":
                continue
            m, llm, v = self.meters.get(row.get("route")), row.get("llm"), row.get("v_realtime_ns")
            if m is not None and isinstance(llm, dict) and isinstance(v, int):
                m.replay(llm, v, now_v)
        for row in self.ledger.iter_rows(b'"metered":{'):
            em, metered = self.env_meters.get(row.get("env")), row.get("metered")
            if row.get("ev") == "http" and row.get("leg") == "world" and em is not None and isinstance(metered, dict):
                em.replay(metered)
        return {**{rid: {"calls": m.calls, "usd": m.spent, "usd_day": m.spent_day} for rid, m in self.meters.items()},
                **{name: {"requests": m.requests, "usd": m.spent} for name, m in self.env_meters.items()}}

    # ---- DNS and TLS callbacks ------------------------------------------------------
    def _refused(self, stage: str, host: str | None, reason: str, method: str | None = None,
                 path: str | None = None, *, client: dict | None = None, **extra: Any) -> None:
        self.c.refused += 1
        if stage in ("tls", "http"):            # an agent-port connection: its {conn, port}
            extra["client"] = client
        self.ledger.write("refused", stage=stage, host=host, reason=reason, method=method, path=path, **extra)

    def _tls_refused(self, host: str | None, reason: str) -> None:
        self._refused("tls", host, reason, client=_CLIENT.get())

    async def _on_dns(self, wire: bytes, proto: str) -> bytes | None:
        self.c.activity += 1
        try:
            query = dns_classify(wire, self.table)
            if query is None:
                return None
            if query.verdict is None:           # an unclaimed name: the default environment's
                if self.cfg.resolve_unclaimed:
                    query.verdict = await self._names.verdict(query.qname)
                    query.reason = {"nxdomain": "nxdomain_upstream", "servfail": "resolver_error"}.get(query.verdict)
                else:
                    query.verdict, query.reason = NXDOMAIN, "unclaimed"
            reply, info = dns_build(query, self.cfg.answer_ipv4, self.cfg.ttl)
            if info is not None:
                self.c.dns_queries += 1
                try:
                    self.ledger.write("dns", proto=proto, **info)
                    if info["reason"] in ("unroutable", "unclaimed"):
                        self._refused("dns", info["qname"], info["reason"])
                except Exception:
                    log.exception("ledger row not written for dns %s", info["qname"])
            return reply
        finally:
            self.c.activity += 1

    # ---- request handling, shared by both legs ------------------------------------------
    async def _run(self, request: web.BaseRequest, x: _Exchange, fn) -> web.StreamResponse | None:
        resp: web.StreamResponse | None = None
        try:
            try:
                resp = await fn(request, x)
            except _Abort:
                resp = None
            except _ClientGone as e:
                self._client_gone(x, e.outcome)
                resp = None
            except asyncio.CancelledError:
                self._client_gone(x)
                raise
            except Exception as e:              # anything unexpected becomes a gate-built 502
                log.exception("handler error on %s %s", x.method, x.host)
                x.outcome, x.detail = "gate_error", type(e).__name__
                resp = None
                if not x.started:
                    try:
                        resp = await self._reply(request, x, 502, "server_error", "gate_error", "Bad gateway")
                    except (_ClientGone, Exception):
                        resp = None
        finally:
            if not x.deferred:
                self._finish_logged(x)
        return resp

    async def _handle(self, request: web.BaseRequest) -> web.StreamResponse:
        proto: GateProtocol = request.protocol          # type: ignore[assignment]
        proto.rgym_enter()
        self.c.requests += 1
        x = _Exchange(rid=uuid.uuid4().hex[:16], t0=self.page.now()[1], wall0=time.monotonic(),
                      method=request.method, path=request.raw_path, client=proto.rgym_client,
                      arrival=self.c.requests)
        try:
            resp = await self._run(request, x, self._exchange)
        finally:
            self.c.activity += 1                # response completion (or its abort)
            proto.rgym_exit()
        if resp is None:
            if request.transport is not None:
                request.transport.abort()
            raise asyncio.CancelledError()
        return resp

    async def _read_body(self, request: web.BaseRequest, x: _Exchange) -> bytes | web.StreamResponse:
        """Steps 5, 6: Expect, then the whole request body (raw bytes) under the cap and the body timeout."""
        lim = self.cfg.limits
        declared = request.content_length
        if declared is not None and declared > lim.max_request_body:
            x.outcome = "too_large"
            return await self._reply(request, x, 413, "invalid_request_error", "request_too_large",
                                     "Request body too large")
        if request.headers.get("Expect", "").strip().lower() == "100-continue" and not request.content.is_eof():
            request.transport.write(b"HTTP/1.1 100 Continue\r\n\r\n")
        chunks: list[bytes] = []
        try:
            async with self.park.limit(lim.body_timeout_s):     # not while the agent may be frozen (a pause)
                async for chunk in request.content.iter_any():
                    x.bytes_in += len(chunk)
                    if x.bytes_in > lim.max_request_body:
                        break
                    chunks.append(chunk)
        except TimeoutError:
            x.outcome = "client_timeout"
            raise _Abort() from None
        except ConnectionError:
            raise _ClientGone() from None
        except RequestPayloadError:             # broken chunked framing and the like
            return await self._reply(request, x, 400, "invalid_request_error", "bad_request", "Bad request")
        if x.bytes_in > lim.max_request_body:
            x.outcome = "too_large"
            return await self._reply(request, x, 413, "invalid_request_error", "request_too_large",
                                     "Request body too large")
        return b"".join(chunks)

    def _begin(self, x: _Exchange) -> None:
        """Step 8: the begin row is on disk before anything goes to the target."""
        fields: dict[str, Any] = dict(rid=x.rid, leg=x.leg, host=x.host, method=x.method, path=x.path,
                                      route=x.route_id, kind=x.kind, env=x.env.name if x.env else None,
                                      req_headers=x.req_headers)
        if x.leg == "world":
            fields["upstream"] = x.upstream
        else:
            fields["client"] = x.client
        self.ledger.write("http_begin", x.t0, **fields)
        x.outcome = "client_abort"              # what the row says if the handler is cancelled from here on

    async def _forward(self, request: web.BaseRequest, x: _Exchange, session: aiohttp.ClientSession,
                       url: yarl.URL, pairs: list, body: bytes, timeout: aiohttp.ClientTimeout,
                       respond: Callable[[_Exchange, aiohttp.ClientResponse], list]) -> web.StreamResponse:
        """Steps 9, 10: send, then relay the status, ``respond``'s headers and every chunk as it arrives."""
        x.sent = True
        x.sink = self.ledger.sink(x.store)
        failure: tuple[int, str, str] | None = None
        try:
            x.up = up = await self._send(x, session, url, CIMultiDict(pairs), body, timeout)
            x.up_status = up.status
            x.resp_headers_orig = redact(up.headers.items())
            resp = web.StreamResponse(status=up.status, reason=up.reason or None)
            for k, v in respond(x, up):
                resp.headers.add(k, v)
            x.status = up.status
            await self._to_agent(x, resp.prepare(request))
            x.resp_headers = redact(resp.headers.items())
            meter = None
            if x.llm is not None:
                # some backends stream with no Content-Type at all: a streamed request's answer
                # without one is metered as SSE
                ctype = up.headers.get("Content-Type", "").strip().lower()
                if not ("text/event-stream" in ctype or (not ctype and x.llm.stream)):
                    x.llm.meter = JsonMeter()
                meter = x.llm.meter
            async for chunk in up.content.iter_any():
                terminal = meter.feed(chunk) if meter is not None else False
                await self._to_agent(x, resp.write(chunk))
                x.sink.write(chunk)             # hash and store what was actually transferred
                x.bytes_out += len(chunk)
                if terminal:
                    x.answered = True
                    self._release(x)            # the agent has the terminal event: Codex starts its next tool now
            await self._to_agent(x, resp.write_eof())
            x.outcome = "ok"
            return resp
        except TimeoutError as e:
            failure = (504, "upstream_timeout", type(e).__name__)
        except (aiohttp.ClientError, OSError) as e:
            failure = (502, "upstream_error", type(e).__name__)
        status, code, detail = failure
        x.outcome, x.detail = code, detail
        if x.started or self._dropped(x):
            raise _Abort()
        return await self._reply(request, x, status, "server_error", code,
                                 "Upstream timeout" if status == 504 else "Upstream error")

    @staticmethod
    def _dropped(x: _Exchange) -> bool:
        """An environment that gave no response head leaves the agent a dead connection, not a page.

        True on the agent leg to an environment: the row keeps its outcome (``upstream_error`` or
        ``upstream_timeout``) and says ``decision: dropped``; the caller raises ``_Abort`` and ``_handle``
        aborts the transport. The world leg keeps the gate-built page: a definitive answer the
        environment's client does not re-send, whose ``X-RGYM-Gate-Error`` the environment reads and, for
        these two codes, turns into a drop toward the agent (``src/rgym/env/passthrough.py``). The model routes
        keep their page too (they answer as their API would)."""
        if x.leg != "agent" or x.env is None:
            return False
        x.prov = {"provenance": None, "source": None, "rule": None, "decision": "dropped"}
        return True

    async def _send(self, x: _Exchange, session: aiohttp.ClientSession, url: yarl.URL, headers: CIMultiDict,
                    body: bytes, timeout: aiohttp.ClientTimeout) -> aiohttp.ClientResponse:
        """One upstream request; re-sent once when a pooled connection died before any response byte.

        aiohttp re-sends the methods in ``_AIOHTTP_RETRIES`` once by itself when the connection dies before
        a response head (as built in aiohttp 3.14: kept-alive or not); the gate re-sends the other methods
        once when a kept-alive connection died. Either re-send carries the same ``X-RGYM-Request``, so an
        environment must answer a request id the same way each time: one that drops a request must
        drop it again when it comes back on a fresh connection (the runtime does so by itself, at once:
        ``src/rgym/env/runtime.py``). ``x.wrote`` is set by the session's trace hook once the request head is
        on a connection."""
        method = x.method
        for attempt in (0, 1):
            x.wrote = False
            ctx: dict = {"x": x}
            # a large body goes out in slices, yielding to the loop between them
            data = None if not body else body if len(body) <= _INLINE_BODY else io.BytesIO(body)
            try:
                return await session.request(method, url, headers=headers, data=data, allow_redirects=False,
                                             timeout=timeout, trace_request_ctx=ctx)
            except (aiohttp.ServerDisconnectedError, aiohttp.ClientOSError) as e:
                if (attempt == 0 and ctx.get("reused") and method not in _AIOHTTP_RETRIES
                        and not isinstance(e, aiohttp.ClientConnectorError)):
                    continue
                raise
        raise AssertionError("unreachable")

    async def _to_agent(self, x: _Exchange, aw) -> None:
        """A write toward the client (the agent, or an environment on the world leg)."""
        try:
            if x.write_timeout is None:
                await aw
            else:                               # a client that stops reading must not hold the request forever;
                async with self.park.limit(x.write_timeout):        # a frozen one (a pause) is not such a client
                    await aw
        except ConnectionError:
            raise _ClientGone() from None
        except TimeoutError:
            if x.write_timeout is None:
                raise
            raise _ClientGone("client_timeout") from None
        x.started = True

    async def _reply(self, request: web.BaseRequest, x: _Exchange, status: int, typ: str, code: str, message: str,
                     *, close: bool = False, server: str | None = None,
                     json_body: bool | None = None, api: str | None = None) -> web.StreamResponse:
        """A gate-built response, written in full before the handler returns. Model routes get a JSON
        error body, in the Messages API's shape on an anthropic route (``api``, default the route's);
        everything else gets a plain-text body. On the world leg the
        ``X-RGYM-Gate-Error`` header names the cause for the environment. On the agent leg the row labels the
        bytes as the gate's, flagged guessed, as the environment labels them on the world leg."""
        if json_body is None:
            json_body = isinstance(x.route, Route) and x.leg == "agent"
        if api is None and isinstance(x.route, Route):
            api = x.route.api
        if json_body and api == anthropic.API:
            body, ctype = anthropic.error_body(status, message), "application/json"
        elif json_body:
            body = json.dumps({"error": {"message": message, "type": typ, "code": code}},
                              separators=(",", ":")).encode()
            ctype = "application/json"
        else:
            body = (http.HTTPStatus(status).phrase + "\n").encode()
            ctype = "text/plain; charset=utf-8"
        if server is None:
            src = x.route if x.leg == "agent" else None
            server = src.server_header if src is not None else self.cfg.default_server_header
        headers = {"Content-Type": ctype, "Date": imf(x.t0), "Server": server}
        if x.leg == "world":
            headers["X-RGYM-Gate-Error"] = code
        resp = web.Response(status=status, body=body, headers=headers)
        if close or not request.content.is_eof():
            resp.force_close()                  # the unread request body is not parsed as a next request
            if isinstance(request.protocol, GateProtocol):
                request.protocol.rgym_discard = True
        x.status, x.gate_body, x.bytes_out = status, body, len(body)
        if x.leg == "agent":
            x.prov = {"provenance": "refused", "source": "gate", "rule": f"gate:{code};guessed", "decision": None}
        await self._to_agent(x, resp.prepare(request))
        x.resp_headers = redact(resp.headers.items())
        await self._to_agent(x, resp.write_eof())
        return resp

    def _release(self, x: _Exchange) -> None:
        if x.counted:
            x.counted = False
            self.c.model_exit()

    def _client_gone(self, x: _Exchange, outcome: str = "client_abort") -> None:
        """Client abort: release the model count now; an llm stream is still read for its usage."""
        self._release(x)
        if x.outcome is None:
            if x.route is not None and x.status is None and not x.logged:
                x.outcome = "client_abort"      # aborted while its body was being read
            return
        if x.outcome != "client_abort" or not x.sent:
            return                              # the outcome was already decided (a gate-built reply was cut off)
        if x.answered:                          # it had the whole answer, and left before the upstream closed
            x.outcome, x.detail = "ok", "client_closed"
            return
        x.outcome = outcome
        up = x.up
        if x.llm is not None and up is not None and x.llm.meter.terminal is None and not up.content.is_eof():
            x.deferred = True
            x.dur_ms = (time.monotonic() - x.wall0) * 1000
            t = self._spawn(self._capture(x))
            self._captures.add(t)
            # the row is written when the task ends, however it ends (a task cancelled before its
            # first step never runs its own `finally`)
            t.add_done_callback(lambda t, x=x: self._capture_done(t, x))

    async def _capture(self, x: _Exchange) -> None:
        assert x.up is not None and x.llm is not None
        try:
            async with asyncio.timeout(self.abort_capture_s):
                async for chunk in x.up.content.iter_any():
                    if x.llm.meter.feed(chunk):
                        break
        except (TimeoutError, aiohttp.ClientError, OSError):
            pass

    def _capture_done(self, task: asyncio.Task, x: _Exchange) -> None:
        self._captures.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("usage capture failed (rid %s): %r", x.rid, task.exception())
        self._finish_logged(x)

    async def settle_captures(self) -> None:
        """End every background usage capture now; each writes its `http` row before this returns.

        Called by ``POST /flush``: the ledger the driver collects next then holds the row of every
        aborted llm stream (with the usage if it had arrived, else the estimate)."""
        tasks = list(self._captures)
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for fl in list(self._frame_logs):
            fl.flush()

    def _finish_logged(self, x: _Exchange) -> None:
        """``_finish`` for callers that must go on whatever happens: a failed write is logged, not raised."""
        try:
            self._finish(x)
        except Exception:
            log.exception("ledger row not written for %s %s (rid %s)", x.method, x.host, x.rid)

    def _finish(self, x: _Exchange) -> None:
        """Step 11: release the model count and write the request's `http` row (if it gets one)."""
        self._release(x)
        if x.passed:                            # no longer upstream of the park: this is where its row is written
            x.passed = False
            self.park.done()
        if x.up is not None:
            x.up.close()                        # a no-op once the body was read to its end
        if x.outcome is None or x.logged:
            return
        outcome, x.outcome = x.outcome, None    # exactly one row
        x.logged = True
        store = x.store
        if x.sink is not None and x.gate_body is None:
            resp_sha = x.sink.commit()
        else:
            if x.sink is not None:
                x.sink.commit()
            resp_sha = self.ledger.put(x.gate_body or b"", store)
        llm = metered = None
        if x.llm is not None and x.sent:
            llm = x.llm.settle(billable=self._billable(x, outcome), now_v=self.page.now()[1])
        if x.metered is not None and x.sent:
            meter, price = x.metered
            charged = self._billable(x, outcome)
            cum = meter.charge(price) if charged else meter.spent
            metered = {"charged": charged, "usd": (price if charged else 0.0), "usd_cum": round(cum, 6),
                       "requests": meter.requests}
        dur = x.dur_ms if x.dur_ms is not None else (time.monotonic() - x.wall0) * 1000
        row: dict[str, Any] = dict(
            rid=x.rid, leg=x.leg, host=x.host, method=x.method, path=x.path, route=x.route_id, kind=x.kind,
            env=x.env.name if x.env else None, status=x.status, bytes_in=x.bytes_in, bytes_out=x.bytes_out,
            req_sha256=x.req_sha, resp_sha256=resp_sha, dur_wall_ms=round(dur, 3), outcome=outcome,
            detail=x.detail, llm=llm, req_headers=x.req_headers, resp_headers_orig=x.resp_headers_orig,
            resp_headers=x.resp_headers)
        if x.leg == "agent":
            prov = x.prov or {}
            row.update(provenance=prov.get("provenance"), source=prov.get("source"), rule=prov.get("rule"),
                       decision=prov.get("decision"), client=x.client)
            if prov.get("provenance_check"):    # the environment's label broke the runtime's rules: flagged, counted
                row["provenance_check"] = prov["provenance_check"]
                self.provenance_mismatches += 1
        else:
            row["upstream"] = x.upstream
            if metered is not None:
                row["metered"] = metered
        if x.parked_ms is not None:             # it waited at the park: the row's one difference
            row["parked_ms"] = round(x.parked_ms, 3)
        self.ledger.write("http", **row)

    @staticmethod
    def _billable(x: _Exchange, outcome: str) -> bool:
        """The upstream accepted the request: a status below 400 (a WebSocket's 101 included), or no answer
        after the request head went out (a connect, DNS or TLS timeout sent nothing)."""
        up = x.up_status if x.up_status is not None else (101 if x.status == 101 else None)
        if up is not None:
            return up < 400
        return x.wrote and outcome in ("client_abort", "upstream_timeout")

    # ---- agent leg --------------------------------------------------------------------
    def _rgym_headers(self, x: _Exchange, request: web.BaseRequest, is_tls: bool) -> list[tuple[str, str]]:
        """The headers an environment gets on the agent leg (never sent beyond the world network)."""
        sock = request.transport.get_extra_info("sockname") if request.transport is not None else None
        port = sock[1] if isinstance(sock, tuple) and len(sock) > 1 else 0
        return [("X-RGYM-Now", iso(x.t0)), ("X-RGYM-Agent", self.cfg.agent), ("X-RGYM-Episode", self.cfg.episode),
                ("X-RGYM-Request", x.rid), ("X-RGYM-Port", str(port)), ("X-RGYM-Scheme", "https" if is_tls else "http")]

    async def _exchange(self, request: web.BaseRequest, x: _Exchange) -> web.StreamResponse:
        is_tls, sni = sni_of(request.transport)

        # 1. host and route
        if x.method == "CONNECT" or not x.path.startswith("/"):
            return await self._reply(request, x, 400, "invalid_request_error", "bad_request", "Bad request")
        hosts = request.headers.getall("Host", [])
        if len(hosts) != 1 or not norm(hosts[0]):
            self._refused("http", None, "no_host", x.method, x.path, client=x.client)
            return await self._reply(request, x, 400, "invalid_request_error", "bad_request", "Bad request")
        x.host = norm(hosts[0])
        route = self.table.match(x.host)
        if is_tls:
            if x.host != sni or route is None:
                dialled = self.table.match(sni) if sni else None
                self._refused("http", x.host, "sni_host_mismatch", x.method, x.path, client=x.client)
                return await self._reply(request, x, 421, "invalid_request_error", "misdirected_request",
                                         "Misdirected request",
                                         server=dialled.server_header if dialled else None,
                                         json_body=isinstance(dialled, Route),
                                         api=dialled.api if isinstance(dialled, Route) else None)
        elif route is None:
            self._refused("http", x.host, "unroutable", x.method, x.path, client=x.client)
            raise _Abort()
        x.route = route
        x.req_headers = redact(request.headers.items())
        if isinstance(route, Route):
            return await self._model(request, x, route)
        x.env = route
        return await self._environment(request, x, route, is_tls)

    async def _model(self, request: web.BaseRequest, x: _Exchange, route: Route) -> web.StreamResponse:
        lim = self.cfg.limits
        # 3. every Upgrade is refused on model routes: Codex falls back to HTTP streaming, which is metered
        if "Upgrade" in request.headers:
            x.outcome = "ws_refused"
            return await self._reply(request, x, 426, "invalid_request_error", "websocket_unavailable",
                                     "WebSocket transport is not available; use HTTP.", close=True)
        # 4. allowlist
        if (x.method, x.path.split("?", 1)[0]) not in route.allow:
            self._refused("http", x.host, "not_allowed", x.method, x.path, client=x.client)
            return await self._reply(request, x, 404, "invalid_request_error", "unknown_url", "Unknown request URL")
        # in flight from here, not from the begin row: reading and checking a prompt of hundreds of KB took
        # 0.1-0.5 s, during which a sim clock ran at 1:1 (measured); every exit
        # path releases the count in _finish (step 11)
        self.c.model_enter()
        x.counted = True
        # 5, 6. the body
        body = await self._read_body(request, x)
        if isinstance(body, web.StreamResponse):
            return body
        x.req_sha = self.ledger.put(body, x.store)
        # 7. body policy and budgets
        totals = self.meters[route.id]
        anth = route.api == anthropic.API       # Anthropic Messages (src/rgym/gate/anthropic.py)
        call: LlmCall | None = None             # a bodiless method is forwarded unmetered: no model, no usage
        if x.method in _BODY_METHODS:
            try:
                decoded = decode_body(body, request.headers.get("Content-Encoding", ""), lim.max_request_body)
                obj = (anthropic.check_body if anth else check_body)(route, decoded)
            except PolicyError as e:
                x.outcome, x.detail = "policy", e.detail
                return await self._reply(request, x, e.status, "invalid_request_error", e.code,
                                         _POLICY_MESSAGES.get(e.code, "Bad request"))
            if anth:                            # count_tokens: judged by the same policy, never billed
                if x.path.split("?", 1)[0] not in anthropic.UNBILLED_PATHS:
                    call = anthropic.llm_call(route, totals, obj, len(decoded))
            else:
                model = obj.get("model") if isinstance(obj.get("model"), str) else None
                call = LlmCall(route=route, totals=totals, model=model, request_json_len=len(decoded),
                               reasoning_effort=reasoning_effort(obj), stream=obj.get("stream") is True)
        why = totals.exhausted(x.t0)
        # the park point (src/rgym/gate/park.py): read and checked, not yet in the ledger or with the provider. While
        # the park is on the request waits here, with its unit of model_inflight; once let go it is a request
        # that arrives now (_unparked), so the budget is checked again: spend, or the day, may have changed
        if why is None and await self.park.wait(x.arrival, lambda seconds: self._unparked(x, seconds)):
            why = totals.exhausted(x.t0)
        if why is not None:
            x.outcome, x.detail = "budget_exhausted", why
            if anth:                            # 400, not 429: Claude Code retries 429 and 5xx, never 400
                return await self._reply(request, x, 400, "invalid_request_error", "insufficient_quota",
                                         anthropic.BUDGET_MESSAGE)
            return await self._reply(request, x, 429, "insufficient_quota", "insufficient_quota",
                                     "You exceeded your current quota, please check your plan and billing "
                                     "details.")
        x.llm = call
        self.park.passed()                      # upstream from here until its `http` row (_finish)
        x.passed = True
        # 8, 9. begin row, then upstream
        self._begin(x)
        has_body = request.content_length is not None or "Transfer-Encoding" in request.headers
        agent_pairs = request.headers.items()
        if anth:
            agent_pairs = anthropic.request_pairs(agent_pairs, route.key_scheme)
        pairs = request_headers(agent_pairs, kind="llm", body_len=len(body), has_body=has_body,
                                key=self.cfg.keys.get(route.id), key_scheme=route.key_scheme,
                                add=[(h, self.cfg.env_keys[k]) for h, k in route.key_headers]
                                + ([("Host", fh)] if (fh := route.upstream_host(x.host)) else []))
        url = yarl.URL(route.target + route.upstream_path(x.path), encoded=True)
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=lim.connect_timeout_s, sock_read=lim.llm_idle_timeout_s)
        if x.llm is not None:
            totals.calls += 1
        x.write_timeout = lim.llm_idle_timeout_s     # no total on llm routes: bound every step instead
        date = imf(x.t0)

        def respond(x: _Exchange, up: aiohttp.ClientResponse) -> list:
            # a declared model is live in both modes: the row says so, with the route as its source
            x.prov = {"provenance": "live", "source": route.id, "rule": None, "decision": None}
            return llm_response_headers(up.headers.items(), date=date, server=route.server_header,
                                        extra_keep=route.profile_resp_headers, api=route.api)
        return await self._forward(request, x, self._session, url, pairs, body, timeout, respond)

    @staticmethod
    def _env_respond(x: _Exchange, up: aiohttp.ClientResponse) -> list:
        assert x.env is not None
        hdrs, x.prov = env_response_headers(up.headers.items(), date=imf(x.t0), server=x.env.server_header)
        return hdrs

    async def _environment(self, request: web.BaseRequest, x: _Exchange, env: EnvRoute,
                           is_tls: bool) -> web.StreamResponse:
        lim = self.cfg.limits
        if _is_ws_upgrade(request):
            return await self._ws_agent(request, x, env, is_tls)
        body = await self._read_body(request, x)
        if isinstance(body, web.StreamResponse):
            return body
        x.req_sha = self.ledger.put(body, x.store)
        self._begin(x)
        has_body = request.content_length is not None or "Transfer-Encoding" in request.headers
        pairs = request_headers(request.headers.items(), kind="env", body_len=len(body), has_body=has_body,
                                add=self._rgym_headers(x, request, is_tls))
        url = yarl.URL(env.target + x.path, encoded=True)
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=lim.connect_timeout_s, sock_read=lim.env_idle_timeout_s)
        x.write_timeout = lim.env_idle_timeout_s
        return await self._forward(request, x, self._session, url, pairs, body, timeout, self._env_respond)

    async def _ws_agent(self, request: web.BaseRequest, x: _Exchange, env: EnvRoute,
                        is_tls: bool) -> web.StreamResponse:
        """WebSocket, agent side: dial the environment, then accept the agent's socket and relay."""
        lim = self.cfg.limits
        proto: GateProtocol = request.protocol          # type: ignore[assignment]
        self._begin(x)
        x.sent = True
        x.write_timeout = lim.env_idle_timeout_s
        pairs = request_headers(request.headers.items(), kind="env", body_len=0, has_body=False,
                                add=self._rgym_headers(x, request, is_tls), ws=True)
        url = yarl.URL(env.target + x.path, encoded=True)
        date = imf(x.t0)
        conn = uuid.uuid4().hex[:16]
        d: ws_mod.Dialled | None = None
        failure: BaseException | None = None
        sync: SyncedStream | None = None
        dialling = self._dial_begin(x.rid)
        try:
            d = await ws_mod.dial(self._session, url, headers=CIMultiDict(pairs),
                                  protocols=_ws_protocols(request.headers), timeout_s=lim.env_idle_timeout_s)
        except (ws_mod.DialRefused, aiohttp.ClientError, OSError) as e:      # OSError includes TimeoutError
            failure = e
        finally:
            if d is not None and dialling is not None and _stream_opt_in(d.headers):
                sync = self._open_stream(x.rid, conn, env.name, proto.rgym_frame)   # sim only: _dial_begin's rule
                proto.rgym_stall_s = sync.timeout_s   # bytes an agent stopped reading stop counting after this
            self._dial_end(x.rid, dialling)
        if isinstance(failure, ws_mod.DialRefused):
            hdrs, x.prov = env_response_headers(failure.headers, date=date, server=env.server_header)
            return await self._ws_refused(request, x, failure, hdrs)
        if isinstance(failure, TimeoutError):
            return await self._dial_failed(request, x, 504, "upstream_timeout", failure)
        if failure is not None:
            return await self._dial_failed(request, x, 502, "upstream_error", failure)
        assert d is not None
        hdrs, x.prov = env_response_headers(d.headers, date=date, server=env.server_header, ws=True)
        x.resp_headers_orig = redact(d.headers)
        proto.rgym_ws = True
        try:
            return await self._ws_accept(request, x, d, hdrs, conn=conn, keep=True, busy=proto.rgym_frame, guard=None,
                                         on_open=lambda: setattr(proto, "rgym_running", False), sync=sync)
        finally:
            if sync is not None:
                self._close_stream(sync)

    async def _dial_failed(self, request: web.BaseRequest, x: _Exchange, status: int, code: str,
                           e: BaseException) -> web.StreamResponse:
        x.outcome, x.detail = code, type(e).__name__
        if self._dropped(x):
            raise _Abort()
        return await self._reply(request, x, status, "server_error", code,
                                 "Upstream timeout" if status == 504 else "Upstream error")

    async def _ws_refused(self, request: web.BaseRequest, x: _Exchange, e: ws_mod.DialRefused,
                          hdrs: list) -> web.StreamResponse:
        """The far end refused the handshake: its answer goes back as an ordinary response."""
        if e.status < 200 or e.status == 101:  # a 101 that is not a valid upgrade, or an interim status
            return await self._dial_failed(request, x, 502, "upstream_error", e)
        x.up_status = x.status = e.status
        x.resp_headers_orig = redact(e.headers)
        resp = web.Response(status=e.status, reason=e.reason or None, body=e.body)
        for k, v in hdrs:
            if k.lower() not in ("content-length", "content-encoding"):
                resp.headers.add(k, v)
        resp.force_close()
        x.sink = self.ledger.sink(x.store)
        x.sink.write(e.body)
        x.bytes_out = len(e.body)
        await self._to_agent(x, resp.prepare(request))
        x.resp_headers = redact(resp.headers.items())
        await self._to_agent(x, resp.write_eof())
        x.outcome = "ok"
        return resp

    async def _ws_accept(self, request: web.BaseRequest, x: _Exchange, d: ws_mod.Dialled, hdrs: list, *,
                         conn: str, keep: bool, busy: Callable[[int], None], guard: Callable[[str], bool] | None,
                         on_open: Callable[[], None], sync: SyncedStream | None = None) -> web.StreamResponse:
        """Accept the client's socket with the far end's subprotocol and headers, log the upgrade, relay.
        ``sync``: the connection's exact accounting (a synced agent-leg relay in sim)."""
        cws = web.WebSocketResponse(protocols=(d.protocol,) if d.protocol else (), compress=False,
                                    autoping=False, autoclose=False, max_msg_size=0)
        for k, v in hdrs:
            cws.headers.add(k, v)
        try:
            await self._to_agent(x, cws.prepare(request))
        except BaseException:
            ws_mod.abort_client_ws(d.ws)
            raise
        x.status = 101
        x.resp_headers = redact(cws.headers.items())
        x.outcome = "ok"
        self._finish_logged(x)                  # the `http` row of the upgrade itself
        frames = self.ledger.frames(conn, keep)
        self._frame_logs.add(frames)
        st = ws_mod.WsState(conn=conn, frames=frames)
        common = dict(conn=conn, rid=x.rid, leg=x.leg, env=x.env.name if x.env else None)
        if x.leg == "agent":
            common["client"] = x.client         # ws_open and ws_close
        opened = False
        try:
            fields: dict[str, Any] = dict(**common, host=x.host, path=x.path, req_headers=x.req_headers,
                                          resp_headers=x.resp_headers, resp_headers_orig=x.resp_headers_orig,
                                          subprotocol=d.protocol)
            if x.leg == "agent":
                prov = x.prov or {}
                fields.update(provenance=prov.get("provenance"), source=prov.get("source"), rule=prov.get("rule"),
                              decision=prov.get("decision"))
                if sync is not None:
                    fields["synced"] = True
            else:
                fields["upstream"] = x.upstream
            try:
                self.ledger.write("ws_open", **fields)
            except Exception:
                log.exception("ledger row not written for ws_open %s", conn)
            self.c.ws_open += 1
            opened = True
            on_open()                           # from here on, busy only while a frame is in hand
            transport = request.transport
            await ws_mod.relay(cws, d.ws, st, now=lambda: self.page.now()[1], busy=busy,
                               write_timeout=self.cfg.limits.env_idle_timeout_s,
                               abort_client=transport.abort if transport is not None else (lambda: None),
                               guard=guard, sync=sync, limit=self.park.limit)
        finally:
            if opened:
                self.c.ws_open -= 1
            if st.code is None:
                st.by, st.code = "client", 1006
            frames.close()
            self._frame_logs.discard(frames)
            if not d.ws.closed:
                ws_mod.abort_client_ws(d.ws)
            try:
                self.ledger.write("ws_close", **common, code=st.code, reason=st.reason, by=st.by,
                                  frames_in=frames.frames["c2s"], frames_out=frames.frames["s2c"],
                                  bytes_in=frames.bytes["c2s"], bytes_out=frames.bytes["s2c"])
            except Exception:
                log.exception("ledger row not written for ws_close %s", conn)
        return cws

    # ---- world leg (egress) -----------------------------------------------------------
    async def _egress_handle(self, request: web.BaseRequest) -> web.StreamResponse:
        self.c.world_requests += 1
        self.c.world_inflight += 1
        x = _Exchange(rid="w-" + uuid.uuid4().hex[:16], t0=self.page.now()[1], wall0=time.monotonic(),
                      method=request.method, path=request.raw_path, leg="world", world_counted=True)
        try:
            resp = await self._run(request, x, self._egress)
        finally:
            self._world_release(x)
        if resp is None:
            if request.transport is not None:
                request.transport.abort()
            raise asyncio.CancelledError()
        return resp

    def _world_release(self, x: _Exchange) -> None:
        if x.world_counted:
            x.world_counted = False
            self.c.world_inflight -= 1

    def _world_frame(self, delta: int) -> None:
        self.c.world_inflight += delta

    def _guard_candidates(self, env: EnvRoute) -> list[tuple[int, Any]]:
        """Signatures that refuse on a match: every write, or only ``always_refuse`` ones under ``forward``."""
        idx, sigs = env.guard
        return [(i, s) for i, s in zip(idx, sigs) if env.policy != "forward" or s.always_refuse]

    def _guard_http(self, env: EnvRoute, host: str, method: str, paths: list[str], body: bytes,
                    encoding: str) -> tuple[int, Any] | None:
        """The first refusing signature that matches any of ``paths`` (the percent-decoded path and the raw
        one, as the environment runtime matches them: `/exchang%65` is `/exchange` to the host)."""
        cands = self._guard_candidates(env)
        if not cands:
            return None
        sigs = [s for _, s in cands]
        try:
            doc = decode_body(body, encoding, self.cfg.limits.max_request_body)
        except PolicyError:                     # a body the guard cannot read: its body conditions count as met
            doc = body
            sigs = [dataclasses.replace(s, body=None, jsonrpc=None) for s in sigs]
        for p in paths:
            hit = match_http(sigs, host, method, p, doc)
            if hit is not None:
                return cands[hit[0]]
        return None

    def _with_credentials(self, pairs: list, creds: list) -> list:
        """The environment's credentials for the host replace any header of the same name the agent's
        client sent. The values exist only here; the capture holds the request as the environment sent it."""
        names = {c.header.lower() for c in creds}
        return [(k, v) for k, v in pairs if k.lower() not in names] + [
            (c.header, self.cfg.env_keys[c.key_env]) for c in creds]

    def _alert(self, x: _Exchange, env: EnvRoute, index: int, channel: str, **extra: Any) -> None:
        self.c.alerts += 1
        log.warning("egress guard: %s %s %s%s refused (%s:%d)", env.name, x.method, x.host, x.path, env.name, index)
        try:
            self.ledger.write("alert", kind="egress_guard", env=env.name, signature=index, rule=f"{env.name}:{index}",
                              method=x.method, host=x.host, path=x.path, rid=x.rid, channel=channel, **extra)
        except Exception:
            log.exception("ledger row not written for alert (rid %s)", x.rid)

    async def _egress(self, request: web.BaseRequest, x: _Exchange) -> web.StreamResponse:
        """The world leg: identify the environment, check ownership and the guard, forward to the internet."""
        lim = self.cfg.limits
        peer = request.transport.get_extra_info("peername") if request.transport is not None else None
        ip = peer[0] if isinstance(peer, tuple) and peer else None
        env = self._env_by_ip.get(ip)
        x.req_headers = redact(request.headers.items())
        if env is None:
            self._refused("egress", None, "unknown_source", x.method, x.path, env=None, source=ip)
            return await self._reply(request, x, 403, "forbidden", "unknown_source", "Forbidden")
        x.env = env
        rid = request.headers.get("X-RGYM-Request", "")
        if _RID_RE.match(rid):
            x.rid = rid
        if x.method == "CONNECT" or not x.path.startswith("/"):
            return await self._reply(request, x, 400, "invalid_request_error", "bad_request", "Bad request")
        target = _parse_target(request.headers.get("X-RGYM-Target", ""))
        if target is None:
            self._refused("egress", None, "bad_target", x.method, x.path, env=env.name)
            return await self._reply(request, x, 400, "invalid_request_error", "bad_target", "Bad request")
        given, scheme, tls, host, port = target
        x.host, x.upstream = host, {"scheme": given, "host": host, "port": port}
        if _is_ip(host):                        # names only: an IP literal would bypass the public-address resolver
            self._refused("egress", host, "ip_literal", x.method, x.path, env=env.name)
            return await self._reply(request, x, 403, "forbidden", "ip_literal", "Forbidden")
        hosts = request.headers.getall("Host", [])
        if len(hosts) == 1 and not routable(norm(hosts[0])):
            hosts = []                          # the listener's own address (a client that set none): the target's
        if hosts and (len(hosts) != 1 or norm(hosts[0]) != host):
            self._refused("egress", host, "host_mismatch", x.method, x.path, env=env.name)
            return await self._reply(request, x, 400, "invalid_request_error", "host_mismatch", "Bad request")
        if not self.table.owns(env, host):
            # the `*` source: an unclaimed host, honoured in real mode only and for reads only (GET, HEAD;
            # no WebSocket upgrade); otherwise the usual refusal, its row naming the pattern it would have matched
            wildcard = self.table.any_source(env, host)
            reads = x.method in ANY_SOURCE_METHODS and not _is_ws_upgrade(request)
            if not (wildcard and reads and self.cfg.mode == "real"):
                self._refused("egress", host, "not_owned", x.method, x.path, env=env.name,
                              **({"pattern": ANY_SOURCE} if wildcard else {}))
                return await self._reply(request, x, 403, "forbidden", "not_owned", "Forbidden")
        authority = _authority(host, port, tls)
        # without a Host of its own (or with the listener's address) the request gets the target's
        fwd = list(request.headers.items()) if hosts else (
            [(k, v) for k, v in request.headers.items() if k.lower() != "host"] + [("Host", authority)])
        creds = [c for c in env.credentials if host_matches(c.host, host)]
        if creds:
            meter = self.env_meters[env.name]
            if meter.exhausted():               # the environment relays it, flagged as the gate's
                x.outcome, x.detail = "budget_exhausted", "budget_usd"
                return await self._reply(request, x, 429, "rate_limit", "budget_exhausted", "Too Many Requests")
            fwd = self._with_credentials(fwd, creds)
            prices = [c.usd_per_request for c in creds]
            x.metered = (meter, None if None in prices else sum(prices))
        if _is_ws_upgrade(request):
            return await self._egress_ws(request, x, env, tls, authority, fwd)
        body = await self._read_body(request, x)
        if isinstance(body, web.StreamResponse):
            return body
        x.req_sha = self.ledger.put(body, x.store)
        raw = x.path.split("?", 1)[0]
        paths = [request.path] + ([raw] if raw != request.path else [])
        hit = self._guard_http(env, host, x.method, paths, body, request.headers.get("Content-Encoding", ""))
        if hit is not None:
            self._alert(x, env, hit[0], "http", req_sha256=x.req_sha, req_headers=x.req_headers)
            return await self._reply(request, x, 403, "forbidden", "egress_guard", "Forbidden")
        self._begin(x)
        has_body = request.content_length is not None or "Transfer-Encoding" in request.headers
        pairs = request_headers(fwd, kind="egress", body_len=len(body), has_body=has_body)
        url = yarl.URL(f"{scheme}://{authority}{x.path}", encoded=True)
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=lim.connect_timeout_s, sock_read=lim.env_idle_timeout_s)
        x.write_timeout = lim.env_idle_timeout_s
        return await self._forward(request, x, self._egress_session, url, pairs, body, timeout,
                                   lambda x, up: egress_response_headers(up.headers.items()))

    async def _egress_ws(self, request: web.BaseRequest, x: _Exchange, env: EnvRoute, tls: bool, authority: str,
                         fwd: list) -> web.StreamResponse:
        lim = self.cfg.limits
        self._begin(x)
        x.sent = True
        x.write_timeout = lim.env_idle_timeout_s
        pairs = request_headers(fwd, kind="egress", body_len=0, has_body=False, ws=True)
        url = yarl.URL(f"{'wss' if tls else 'ws'}://{authority}{x.path}", encoded=True)
        try:
            d = await ws_mod.dial(self._egress_session, url, headers=CIMultiDict(pairs),
                                  protocols=_ws_protocols(request.headers), timeout_s=lim.env_idle_timeout_s)
        except ws_mod.DialRefused as e:
            return await self._ws_refused(request, x, e, egress_response_headers(e.headers))
        except TimeoutError as e:
            return await self._dial_failed(request, x, 504, "upstream_timeout", e)
        except (aiohttp.ClientError, OSError) as e:
            return await self._dial_failed(request, x, 502, "upstream_error", e)
        x.resp_headers_orig = redact(d.headers)
        conn = uuid.uuid4().hex[:16]
        cands = self._guard_candidates(env)
        host = x.host or ""

        def guard(text: str) -> bool:
            if not cands:
                return False
            hit = match_ws([s for _, s in cands], host, text, x.path)
            if hit is None:
                return False
            self._alert(x, env, cands[hit[0]][0], "ws", conn=conn,
                        frame_sha256=hashlib_sha256(text))
            return True

        return await self._ws_accept(request, x, d, egress_response_headers(d.headers, ws=True), conn=conn,
                                     keep=env.world_frames == "full", busy=self._world_frame, guard=guard,
                                     on_open=lambda: self._world_release(x))


def hashlib_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()
