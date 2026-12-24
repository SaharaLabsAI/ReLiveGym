"""The smoke probe's `echo` environment: the trivial host rgym.services.echo,
served as the authored behaviour of an environment on the runtime.

    python -m echo_env              # PYTHONPATH=/opt/rgym-env; serves 0.0.0.0:8080

The runtime supplies the rest of the contract: `/rgym/health` and
`/rgym/snapshot` for non-agent callers, the X-RGYM-Provenance / X-RGYM-Source /
X-RGYM-Rule headers (`authored`), and no wall-clock `Date`. With
`classifier: none` every request is a read, so echo answers exactly as
rgym.services.echo does (404 for anything but /now, /headers and /health).
"""

from __future__ import annotations

from aiohttp import web

from rgym.env.runtime import Environment, run
from rgym.services import echo


class Echo(Environment):
    async def authored(self, req: web.Request) -> web.StreamResponse:
        return await echo.handle(req)


if __name__ == "__main__":
    run(Echo)
