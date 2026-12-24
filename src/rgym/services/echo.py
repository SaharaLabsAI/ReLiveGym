"""echo — the trivial replayed host.

    python -m rgym.services.echo          # listens on 0.0.0.0:8080

The service has no clock of its own: `/now` returns the `X-RGYM-Now` value the
gate attached to the request (the page time at request start), so the
same code is the "live" and the "replayed" host of the smoke world. Nothing
it sends depends on the wall clock; that includes the `Date` header, which
aiohttp would otherwise stamp with real time (the gate replaces `Date` on
everything it relays, so the agent never sees the difference).

Environment: RGYM_STATE_DIR (default /state) is accepted and unused.
"""

from __future__ import annotations

import json
import sys
from typing import Sequence

from aiohttp import hdrs, web

HOST = "0.0.0.0"
PORT = 8080
NOW_HEADER = "X-RGYM-Now"


class _Response(web.Response):
    """A response without aiohttp's wall-clock `Date` header."""

    async def _prepare_headers(self) -> None:
        await super()._prepare_headers()
        self._headers.popall(hdrs.DATE, None)


def _json(status: int, obj: object) -> web.Response:
    return _Response(status=status, body=json.dumps(obj).encode(), content_type="application/json")


def _error(status: int, code: str, detail: str) -> web.Response:
    return _json(status, {"error": code, "detail": detail})


async def handle(request: web.Request) -> web.Response:
    if request.method == "GET":
        if request.path == "/health":
            return _json(200, {"ok": True})
        if request.path == "/now":
            now = request.headers.get(NOW_HEADER)
            if now is None:
                return _error(400, "no_time", f"request carries no {NOW_HEADER} header")
            return _Response(body=(now + "\n").encode(), content_type="text/plain")
        if request.path == "/headers":
            seen: dict[str, str] = {}
            for name, value in request.headers.items():      # repeated names are joined, as a proxy would
                key = name.lower()
                seen[key] = f"{seen[key]}, {value}" if key in seen else value
            return _json(200, seen)
    return _error(404, "not_found", f"{request.method} {request.path}")


def make_app() -> web.Application:
    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handle)
    return app


def main(argv: Sequence[str] | None = None) -> int:
    web.run_app(make_app(), host=HOST, port=PORT, print=None, access_log=None, shutdown_timeout=2.0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
