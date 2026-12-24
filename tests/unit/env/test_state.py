"""/rgym/health and /rgym/snapshot: served only to callers without X-RGYM-Request."""
import io
import tarfile

from rgym.env.conformance import running
from rgym.env.runtime import Environment

SPEC = {"name": "api", "hosts": ["api.example.com"], "modes": {"real": "pass-through", "sim": "refuse"},
        "writes": {"classifier": "generic", "policy": "refuse", "signatures": []}}


async def test_health_and_snapshot_for_non_agent_callers(tmp_path):
    (tmp_path / "a0").mkdir()
    (tmp_path / "a0" / "book.json").write_text('{"n": 1}')
    async with running(Environment, SPEC, mode="sim", state_dir=tmp_path) as h:
        r = await h.client.get("/rgym/health")
        assert await r.json() == {"ok": True, "env": "api", "mode": "sim"}
        r = await h.client.get("/rgym/snapshot")
        assert r.status == 200 and r.content_type == "application/x-tar"
        with tarfile.open(fileobj=io.BytesIO(await r.read())) as tar:
            assert tar.extractfile("state/a0/book.json").read() == b'{"n": 1}'
        assert (await h.client.get("/rgym/other")).status == 404
        assert h.egress.requests == []


async def test_agent_traffic_to_rgym_paths_is_ordinary_traffic():
    async with running(Environment, SPEC) as h:
        r = await h.request("GET", "api.example.com", "/rgym/health")
        assert r.headers["X-RGYM-Provenance"] == "live" and (await r.json())["path"] == "/rgym/health"
        assert [s.path for s in h.egress.requests] == ["/rgym/health"]
