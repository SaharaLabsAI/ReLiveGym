"""rgym.services.echo."""

from rgym.services import echo


async def test_now_returns_the_gate_time_header(serve):
    c = await serve(echo.make_app())
    r = await c.get("/now", headers={"X-RGYM-Now": "2026-04-01T09:00:00.000000Z"})
    assert r.status == 200
    assert r.content_type == "text/plain"
    assert await r.read() == b"2026-04-01T09:00:00.000000Z\n"
    assert "Date" not in r.headers                  # nothing in a response comes from the wall clock

    r = await c.get("/now")
    assert r.status == 400
    assert "error" in await r.json()


async def test_headers_lists_request_headers_lower_cased(serve):
    c = await serve(echo.make_app())
    r = await c.get("/headers", headers={"X-RGYM-Agent": "a0", "X-Probe": "1"})
    assert r.status == 200
    seen = await r.json()
    assert seen["x-rgym-agent"] == "a0" and seen["x-probe"] == "1"
    assert all(k == k.lower() for k in seen)
    assert "host" in seen


async def test_health_and_everything_else(serve):
    c = await serve(echo.make_app())
    r = await c.get("/health")
    assert r.status == 200 and await r.json() == {"ok": True}
    for method, path in [("GET", "/"), ("GET", "/nope"), ("POST", "/now"), ("POST", "/headers")]:
        r = await c.request(method, path, headers={"X-RGYM-Now": "x"})
        assert r.status == 404, (method, path)
