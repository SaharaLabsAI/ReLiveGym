"""Control API of the clock on port 7000.

Callers: the driver (through the published loopback port), the gate (``/model_inflight``
only), the environments on the world network (``/env_deadline`` and ``/env_wait`` only)
and the healthcheck. Every
handler runs on the event-loop thread and only calls synchronous methods of ``ClockService``,
except the long polls and the proxies.

The driver reaches the environments and the detector's journal only through this API: those
proxies relay the peer's answer as received.

Pause, continue, fork:

- ``GET /time_state`` and ``GET /time_state/segments``: the clock's time state and the table it
  describes (``src/rgym/clock/timestate.py``). The driver calls the pair under a hold in sim and calls
  again when the body's length or hash is not the stated one.
- ``POST /window_end {end_iso}``: move the stated window end. 400 ``bad_time`` for an unreadable
  time, 409 ``not_after_now`` when the end plus the slack is not after the current virtual time.
- ``POST /gate/park`` and ``GET /gate/meters`` reach the gate (``/park``, ``/meters``) as the other
  gate routes do. ``POST /volumes/scan`` and ``POST /volumes/blobs`` reach the detector: the JSON
  body goes in, and the detector's answer is relayed chunk by chunk under an idle timeout, never
  held whole. A relay that fails after its first byte aborts the connection, so the driver sees a
  short body, never a complete one.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Callable

import aiohttp
from aiohttp import web

from .policy import PeerError
from .service import (ENV_NAME, ENV_WAIT_MAX_S, HOLD_NAME, MAX_ABS_NS, ClockService, NotAfterNow, ProxyPeer,
                      parse_rfc3339_ns)

PROXY_TIMEOUT_S = 8.0            # below the callers' 10 s
JOURNAL_COMMIT_TIMEOUT_S = 300.0  # a checkpoint's journal commit may take up to five minutes
SNAPSHOT_IDLE_S = 60.0           # an environment snapshot: no total, at most this long between chunks
GATE_METERS_TIMEOUT_S = 50.0     # the gate flushes its ledger before it answers; below the driver's 60 s
VOLUMES_IDLE_S = 600.0           # a volume scan or its blobs: no total, at most this long between chunks
LOG_LIMIT_MAX = 100_000
SERVICE: web.AppKey = web.AppKey("clock_service", ClockService)


class ApiError(Exception):
    def __init__(self, status: int, code: str, detail: str) -> None:
        super().__init__(detail)
        self.status, self.code, self.detail = status, code, detail


def _error(status: int, code: str, detail: str) -> web.Response:
    return web.json_response({"error": code, "detail": detail}, status=status)


@web.middleware
async def _errors(request: web.Request, handler):
    svc: ClockService = request.app[SERVICE]
    try:
        if not svc.ready and request.path != "/health":
            return _error(503, "not_ready", "the clock is not ready")
        return await handler(request)
    except ApiError as e:
        return _error(e.status, e.code, e.detail)
    except web.HTTPException as e:
        return _error(e.status, "not_found" if e.status == 404 else "bad_request", e.reason or "")
    except Exception as e:                         # a handler bug must not take the clock down
        svc._internal_error(f"control {request.method} {request.path}", e)
        return _error(500, "internal", f"{type(e).__name__}: {e}")


async def _body(request: web.Request) -> dict:
    raw = await request.read()
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        raise ApiError(400, "bad_request", "the body is not JSON") from None
    if not isinstance(data, dict):
        raise ApiError(400, "bad_request", "the body must be a JSON object")
    return data


def _name(value: Any, *, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str) or not HOLD_NAME.match(value):
        raise ApiError(400, "bad_name", "a hold name matches ^[a-z0-9][a-z0-9_-]{0,39}$")
    return value


def _int(data: dict, key: str, *, minimum: int) -> int:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum or value >= MAX_ABS_NS:
        raise ApiError(400, "bad_request", f"{key} must be an integer >= {minimum}")
    return value


async def health(request: web.Request) -> web.Response:
    if not request.app[SERVICE].ready:
        return _error(503, "not_ready", "page, segments and socket do not exist yet")
    return web.json_response({"ok": True})


async def state(request: web.Request) -> web.Response:
    return web.json_response(request.app[SERVICE].state())


async def hold(request: web.Request) -> web.Response:
    data = await _body(request)
    return web.json_response(request.app[SERVICE].hold(_name(data.get("name"))))


async def release(request: web.Request) -> web.Response:
    data = await _body(request)
    return web.json_response(request.app[SERVICE].release(_name(data.get("name"))))


async def wait_until(request: web.Request) -> web.Response:
    svc: ClockService = request.app[SERVICE]
    data = await _body(request)
    try:
        realtime_ns = parse_rfc3339_ns(data.get("realtime_iso"))
    except ValueError as e:
        raise ApiError(400, "bad_time", str(e)) from None
    timeout_s = data.get("timeout_s")
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not 0 < timeout_s <= 3600:
        raise ApiError(400, "bad_request", "timeout_s must satisfy 0 < timeout_s <= 3600")
    hold_name = _name(data.get("hold"), optional=True)
    keep = data.get("keep", False)
    if not isinstance(keep, bool):
        raise ApiError(400, "bad_request", "keep must be a boolean")
    return web.json_response(await svc.wait_until(realtime_ns, float(timeout_s), hold_name, keep=keep))


async def drop_deadline(request: web.Request) -> web.Response:
    """``POST /drop_deadline {realtime_iso, hold}``: remove the kept deadline of a ``wait_until`` with
    ``keep`` (the driver's, when it detaches); 200 with ``dropped: false`` when none is registered."""
    svc: ClockService = request.app[SERVICE]
    data = await _body(request)
    try:
        realtime_ns = parse_rfc3339_ns(data.get("realtime_iso"))
    except ValueError as e:
        raise ApiError(400, "bad_time", str(e)) from None
    return web.json_response(svc.drop_deadline(realtime_ns, _name(data.get("hold"), optional=True)))


async def hold_on_exit(request: web.Request) -> web.Response:
    data = await _body(request)
    pid, starttime = _int(data, "pid", minimum=1), _int(data, "starttime", minimum=0)
    return web.json_response(request.app[SERVICE].hold_on_exit(pid, starttime, _name(data.get("name"))))


async def log(request: web.Request) -> web.Response:
    try:
        since = int(request.query.get("since", "0"))
        limit = int(request.query.get("limit", "10000"))
    except ValueError:
        raise ApiError(400, "bad_request", "since and limit must be integers") from None
    if since < 0 or limit < 0:
        raise ApiError(400, "bad_request", "since and limit must not be negative")
    rows, last = request.app[SERVICE].log.read_raw(since, min(limit, LOG_LIMIT_MAX))
    body = b'{"rows":[' + b",".join(rows) + b'],"next":' + str(last).encode() + b"}"
    return web.Response(body=body, content_type="application/json")


def _env_name(value: Any) -> str:
    if not isinstance(value, str) or not ENV_NAME.match(value):
        raise ApiError(400, "bad_name", f"env must be an environment name matching {ENV_NAME.pattern}")
    return value


async def env_deadline(request: web.Request) -> web.Response:
    """``POST /env_deadline {env, at_ns, release, errors?}``: set the environment's one
    deadline (virtual realtime ns; null clears it) and, with ``release``, drop its hold ``env-<name>``, in
    one step. ``errors``: the environment's count of timer callbacks that raised, an increase logged.
    Answers ``{now_ns, holds}`` at once."""
    svc: ClockService = request.app[SERVICE]
    data = await _body(request)
    env = _env_name(data.get("env"))
    at_ns = data.get("at_ns")
    if at_ns is not None:
        at_ns = _int(data, "at_ns", minimum=0)
    release = data.get("release", False)
    if not isinstance(release, bool):
        raise ApiError(400, "bad_request", "release must be a boolean")
    errors = data.get("errors")
    if errors is not None:
        errors = _int(data, "errors", minimum=0)
    return web.json_response(svc.env_deadline(env, at_ns, release, errors))


async def env_wait(request: web.Request) -> web.Response:
    """``POST /env_wait {env, timeout_s}``: long poll until the environment's deadline is reached
    (``{reached: true, at_ns, now_ns}``) or the timeout (``reached: false``); at most 60 s."""
    svc: ClockService = request.app[SERVICE]
    data = await _body(request)
    env = _env_name(data.get("env"))
    timeout_s = data.get("timeout_s")
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not 0 < timeout_s <= ENV_WAIT_MAX_S:
        raise ApiError(400, "bad_request", f"timeout_s must satisfy 0 < timeout_s <= {ENV_WAIT_MAX_S:g}")
    return web.json_response(await svc.env_wait(env, float(timeout_s)))


async def model_inflight(request: web.Request) -> web.Response:
    svc: ClockService = request.app[SERVICE]
    data = await _body(request)
    count, seq = _int(data, "count", minimum=0), _int(data, "seq", minimum=1)
    applied = svc.set_model_inflight(count, seq)
    return web.json_response({"applied": applied, "model_inflight": svc.model_inflight, "model_seq": svc.model_seq})


async def time_state(request: web.Request) -> web.Response:
    """``GET /time_state``: ``{version, mode, v_realtime_ns, v_realtime_iso, t_wall_ns, holds, ended, end_iso,
    nsegments, segments_bytes, segments_sha256}``; the last three describe the body of the route below."""
    return web.json_response(request.app[SERVICE].time_state())


async def time_state_segments(request: web.Request) -> web.Response:
    """``GET /time_state/segments``: the table that maps real stamps to virtual ones, as a later
    clock needs it: each sealed record in order, then the page record when the table does not end
    with it, 32 bytes each."""
    return web.Response(body=request.app[SERVICE].page.table(), content_type="application/octet-stream")


async def window_end(request: web.Request) -> web.Response:
    """``POST /window_end {end_iso}``: the stated window end moves, ``ended`` is cleared and the hold
    ``window_end`` dropped, in one step. Answers ``{end_iso, ended, holds, v_realtime_iso}``."""
    svc: ClockService = request.app[SERVICE]
    data = await _body(request)
    try:
        end_ns = parse_rfc3339_ns(data.get("end_iso"))
    except ValueError as e:
        raise ApiError(400, "bad_time", str(e)) from None
    try:
        return web.json_response(svc.set_window_end(end_ns))
    except NotAfterNow as e:
        raise ApiError(409, "not_after_now", str(e)) from None


def _proxy(peer: str, method: str, path: str, *, body: bool = False, query: tuple[str, ...] = (),
           timeout: float = PROXY_TIMEOUT_S):
    async def handler(request: web.Request) -> web.Response:
        svc: ClockService = request.app[SERVICE]
        payload = await _body(request) if body else None
        target = path
        args = [f"{k}={request.query[k]}" for k in query if k in request.query]
        if args:
            target += "?" + "&".join(args)
        try:
            status, data = await svc.peers[peer].call(method, target, payload, timeout=timeout)
        except PeerError as e:
            return _error(502, "peer_unreachable", e.detail)
        return web.json_response(data, status=status)
    return handler


def _env(request: web.Request) -> ProxyPeer:
    """The environment named in the path, from RGYM_ENVS."""
    name = request.match_info["name"]
    peer = request.app[SERVICE].envs.get(name)
    if peer is None:
        raise ApiError(404, "unknown_env", f"no environment named {name!r}")
    return peer


def _detector(request: web.Request) -> ProxyPeer:
    return request.app[SERVICE].detector_api


def _relay(pick: Callable[[web.Request], ProxyPeer], method: str, path: str, *, timeout: float,
           body: bool = False):
    """The peer's status, content type and bytes, as received. No ``X-RGYM-Request`` goes out,
    so an environment serves its ``/rgym/*`` paths."""
    async def handler(request: web.Request) -> web.Response:
        peer = pick(request)
        payload = await _body(request) if body else None
        try:
            status, ctype, data = await peer.fetch(method, path, payload, timeout=timeout)
        except PeerError as e:
            return _error(502, "peer_unreachable", e.detail)
        return web.Response(status=status, body=data, headers={"Content-Type": ctype} if ctype else None)
    return handler


async def _stream(request: web.Request, peer: ProxyPeer, method: str, path: str, payload: Any = None, *,
                  idle: float, content_type: str | None = None) -> web.StreamResponse:
    """The peer's answer relayed chunk by chunk, never held whole: its status, its content type
    (``content_type`` instead for a 2xx answer, when given) and its bytes, with at most ``idle``
    seconds between chunks on either side and no total. A failure after the first byte aborts
    the connection, so the driver sees a short body, never a complete one."""
    try:
        async with peer.stream(method, path, payload, idle_timeout=idle) as up:
            resp = web.StreamResponse(status=up.status, reason=up.reason or None)
            resp.headers["Content-Type"] = (content_type if content_type and 200 <= up.status < 300
                                            else up.headers.get("Content-Type", "application/octet-stream"))
            for name in ("Content-Length", "Content-Encoding"):
                if name in up.headers:
                    resp.headers[name] = up.headers[name]
            try:
                await resp.prepare(request)
                async for chunk in up.content.iter_any():
                    async with asyncio.timeout(idle):                # a driver that stops reading
                        await resp.write(chunk)
                await resp.write_eof()
            except (TimeoutError, aiohttp.ClientError, OSError):
                if request.transport is not None:
                    request.transport.abort()
            return resp
    except PeerError as e:
        return _error(502, "peer_unreachable", e.detail)


async def env_snapshot(request: web.Request) -> web.StreamResponse:
    """``<env>/rgym/snapshot`` relayed chunk by chunk, never held whole. A failure after the
    first byte aborts the connection, so the driver sees a short body, never a complete one."""
    return await _stream(request, _env(request), "GET", "/rgym/snapshot", idle=SNAPSHOT_IDLE_S,
                         content_type="application/x-tar")


def _volumes(path: str):
    """``POST <path>`` of the detector (a scan of the agent's volumes, or the contents of blobs): the
    request's JSON body goes in (at most ``client_max_size``, 1 MiB), the answer comes back as a stream."""
    async def handler(request: web.Request) -> web.StreamResponse:
        return await _stream(request, _detector(request), "POST", path, await _body(request), idle=VOLUMES_IDLE_S)
    return handler


def make_app(svc: ClockService) -> web.Application:
    app = web.Application(middlewares=[_errors], client_max_size=1 << 20)
    app[SERVICE] = svc
    app.add_routes([
        web.get("/health", health),
        web.get("/state", state),
        web.post("/hold", hold),
        web.post("/release", release),
        web.post("/wait_until", wait_until),
        web.post("/drop_deadline", drop_deadline),
        web.post("/hold_on_exit", hold_on_exit),
        web.get("/log", log),
        web.post("/model_inflight", model_inflight),
        web.post("/env_deadline", env_deadline),
        web.post("/env_wait", env_wait),
        web.get("/time_state", time_state),
        web.get("/time_state/segments", time_state_segments),
        web.post("/window_end", window_end),
        web.get("/ps", _proxy("detector", "GET", "/ps", query=("threads",))),
        web.post("/threads", _proxy("detector", "POST", "/threads", body=True)),
        web.get("/gate/stats", _proxy("gate", "GET", "/stats")),
        web.post("/gate/flush", _proxy("gate", "POST", "/flush", body=True)),
        web.post("/gate/park", _proxy("gate", "POST", "/park", body=True)),
        web.get("/gate/meters", _proxy("gate", "GET", "/meters", timeout=GATE_METERS_TIMEOUT_S)),
        web.get("/env/{name}/health", _relay(_env, "GET", "/rgym/health", timeout=PROXY_TIMEOUT_S)),
        web.get("/env/{name}/snapshot", env_snapshot),
        web.post("/journal/commit", _relay(_detector, "POST", "/journal/commit", timeout=JOURNAL_COMMIT_TIMEOUT_S,
                                           body=True)),
        web.get("/journal/status", _relay(_detector, "GET", "/journal/status", timeout=PROXY_TIMEOUT_S)),
        web.get("/detector/health", _relay(_detector, "GET", "/health", timeout=PROXY_TIMEOUT_S)),
        web.post("/volumes/scan", _volumes("/volumes/scan")),
        web.post("/volumes/blobs", _volumes("/volumes/blobs")),
    ])
    return app
