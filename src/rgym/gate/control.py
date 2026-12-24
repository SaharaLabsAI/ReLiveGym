"""Control API on port 7001: /health, /barrier, /stats, /usage, /flush, /stream/sync, /streams,
/park, /meters.

/usage is the model routes' meters alone, read-only, for the `usage` environment (envs/usage), which reaches this
port on the world network (RGYM_GATE_CONTROL).

/stream/sync is the environments' report on their synced streams:
body ``{"streams": {rid: n_written},
"handled": {rid: n_handled}}``, cumulative totals since each stream opened; the answer ``{"ok", "unconfirmed"}``
comes once the written frames are on the agent's socket, the stream closed, or the gate's wall limit passed.

The two routes of pause, continue and fork, which the driver reaches through the
clock's proxies (``/gate/park``, ``/gate/meters``):

- ``POST /park``, body ``{"on": true|false}``: turn the park on or off (src/rgym/gate/park.py). The answer is
  ``{"on": bool, "parked": n, "upstream": m}``: the new ``on``, and the counts as the call found them, so that
  turning the park off answers the number of requests it lets go. ``parked`` model requests wait in the gate;
  ``upstream`` model exchanges are beyond the park point and not finished. ``/stats`` has the object as
  ``park``, with the counts as they are at that moment. A body that is not this shape is 400 ``bad_request``
  and changes nothing.
- ``GET /meters``: ``{"seq": n, "meters": {...}}``, the ledger's sequence after a flush (as ``POST /flush``
  gives it, the rows of aborted model streams settled first) and the spend counters at that position, in the
  shape a fork's gate starts from (src/rgym/gate/carry.py). The caller stores ``meters`` and never looks inside.

The keys are not reloaded here: they never travel over HTTP (src/rgym/gate/keys.py)."""
from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

from aiohttp import web

if TYPE_CHECKING:
    from .proxy import Gate

_RID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")     # the X-RGYM-Request ids the gate issues and accepts
_SYNC_MAX = 4096                                  # streams named in one /stream/sync


def _counts(body: dict, key: str) -> dict[str, int]:
    value = body.get(key) or {}
    if not isinstance(value, dict) or len(value) > _SYNC_MAX or not all(
            isinstance(k, str) and _RID.match(k) and isinstance(v, int) and not isinstance(v, bool) and v >= 0
            for k, v in value.items()):
        raise ValueError(f"{key} must be an object of request id -> count >= 0")
    return value


def _error(status: int, code: str, detail: str) -> web.Response:
    return web.json_response({"error": code, "detail": detail}, status=status)


def make_app(gate: "Gate") -> web.Application:
    async def health(_request: web.Request) -> web.Response:
        if not gate.ready:
            return _error(503, "not_ready", "trust files or listeners are not up yet")
        return web.json_response({"ok": True})

    async def barrier(_request: web.Request) -> web.Response:
        if not gate.ready:
            return _error(503, "not_ready", "gate is not ready")
        return web.json_response(await gate.c.barrier())

    async def stats(_request: web.Request) -> web.Response:
        if not gate.ready:
            return _error(503, "not_ready", "gate is not ready")
        return web.json_response(gate.stats())

    async def usage(_request: web.Request) -> web.Response:
        if not gate.ready:
            return _error(503, "not_ready", "gate is not ready")
        return web.json_response(gate.usage())

    async def flush(_request: web.Request) -> web.Response:
        if not gate.ready:
            return _error(503, "not_ready", "gate is not ready")
        await gate.settle_captures()            # the `http` rows of aborted llm streams are on disk first
        return web.json_response({"seq": gate.ledger.flush(), "fsynced": True})

    async def stream_sync(request: web.Request) -> web.Response:
        if not gate.ready:
            return _error(503, "not_ready", "gate is not ready")
        try:
            body: Any = json.loads(await request.read() or b"{}")
            if not isinstance(body, dict):
                raise ValueError("the body must be a JSON object")
            streams, handled = _counts(body, "streams"), _counts(body, "handled")
        except ValueError as e:
            return _error(400, "bad_request", str(e))
        return web.json_response(await gate.stream_sync(streams, handled))

    async def stream_stats(_request: web.Request) -> web.Response:
        if not gate.ready:
            return _error(503, "not_ready", "gate is not ready")
        return web.json_response(gate.stream_stats())

    async def park(request: web.Request) -> web.Response:
        if not gate.ready:
            return _error(503, "not_ready", "gate is not ready")
        try:
            body: Any = json.loads(await request.read() or b"{}")
            if not isinstance(body, dict) or not isinstance(body.get("on"), bool):
                raise ValueError('the body must be {"on": true} or {"on": false}')
        except ValueError as e:
            return _error(400, "bad_request", str(e))
        return web.json_response(gate.set_park(body["on"]))

    async def meters(_request: web.Request) -> web.Response:
        if not gate.ready:
            return _error(503, "not_ready", "gate is not ready")
        await gate.settle_captures()            # as /flush: the row of every aborted llm stream comes first
        return web.json_response(gate.meters_snapshot())

    @web.middleware
    async def errors(request: web.Request, handler):
        try:
            return await handler(request)
        except web.HTTPException as e:
            return _error(e.status if e.status in (400, 404, 405) else 400, "bad_request", e.reason or "")

    app = web.Application(middlewares=[errors])
    app.router.add_get("/health", health)
    app.router.add_post("/barrier", barrier)
    app.router.add_get("/stats", stats)
    app.router.add_get("/usage", usage)
    app.router.add_post("/flush", flush)
    app.router.add_post("/stream/sync", stream_sync)
    app.router.add_get("/streams", stream_stats)
    app.router.add_post("/park", park)
    app.router.add_get("/meters", meters)
    return app


async def start(gate: "Gate", control_ip: str, port: int) -> tuple[web.AppRunner, int]:
    """Serve on ``control_ip`` and on 127.0.0.1 (the in-container healthcheck); returns the bound port."""
    runner = web.AppRunner(make_app(gate), access_log=None)
    await runner.setup()
    for host in dict.fromkeys([control_ip, "127.0.0.1"]):
        site = web.TCPSite(runner, host, port)
        await site.start()
        if not port:
            port = runner.addresses[0][1]       # tests bind port 0
    return runner, port
