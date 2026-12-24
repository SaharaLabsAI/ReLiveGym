"""The viewer's HTTP guard: which requests it answers at all. No run directory and no socket."""

import asyncio
from types import SimpleNamespace

from aiohttp import web
from aiohttp.test_utils import make_mocked_request

from rgym.viewer import server


def test_the_viewer_answers_only_a_request_for_this_machine_s_own_address():
    async def status(host, hosts=server.LOCAL_HOSTS, method="GET"):
        app = web.Application()
        app[server.VIEWER] = SimpleNamespace(hosts=frozenset(hosts))

        async def page(request):
            return web.Response(text="ok")
        r = await server._guard(make_mocked_request(method, "/", headers={"Host": host}, app=app), page)
        return r.status
    asked = ("127.0.0.1:7070", "LocalHost:7171", "[::1]:7070", "rebound.example:7070", "127.0.0.1.example:7070")
    assert [asyncio.run(status(h)) for h in asked] == [200, 200, 200, 403, 403]
    # a name the caller adds is answered too; reading is still all the viewer does
    assert asyncio.run(status("runs.example", hosts=(*server.LOCAL_HOSTS, "runs.example"))) == 200
    assert asyncio.run(status("127.0.0.1:7070", method="POST")) == 405
