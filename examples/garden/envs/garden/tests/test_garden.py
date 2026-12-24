"""Tests of the garden, in-process: no Docker, no clock, no gate. Times are passed as each request's instant."""
import json
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from rgym.env.conformance import (assert_no_wall_timers, assert_provenance_in_mode, assert_restart_equivalence,
                                  assert_stream_synced, assert_writes_contained, running)

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from garden_env import Garden, to_ns  # noqa: E402

SPEC = yaml.safe_load((HERE.parent / "env.yaml").read_text())
HOST = "garden.example"
pytestmark = pytest.mark.asyncio


def at(text: str) -> int:
    """An RFC 3339 time as nanoseconds."""
    return to_ns(datetime.fromisoformat(text.replace("Z", "+00:00")))


def garden(state_dir, mode="sim", now="2026-03-01T09:00:00Z"):
    """A Garden on its own state directory, with a stand-in for the clock's page that the test moves."""
    clock = SimpleNamespace(now=at(now))
    env = Garden(SPEC, mode=mode, state_dir=state_dir, agent="a0")
    env.now_source = lambda: clock.now
    return env, clock


async def body(r):
    return json.loads(await r.read())


async def test_plant_sleep_read(tmp_path):
    env, _ = garden(tmp_path)
    async with running(env) as h:
        r = await h.request("GET", HOST, "/beds/1", now="2026-03-01T09:00:09Z")
        assert await body(r) == {"t": "2026-03-01T09:00:09Z", "planted": None}
        r = await h.request("POST", HOST, "/beds/1/plant", data={"seed": "bean"}, now="2026-03-01T09:00:15Z")
        assert await body(r) == {"t": "2026-03-01T09:00:15Z", "planted": "bean", "height_cm": 0.0, "soil": "moist"}
        r = await h.request("GET", HOST, "/beds/1", now="2026-03-04T09:00:21Z")      # three days later
        assert await body(r) == {"t": "2026-03-04T09:00:21Z", "planted": "bean", "height_cm": 4.0, "soil": "dry"}
        r = await h.request("POST", HOST, "/beds/1/water", now="2026-03-04T09:00:30Z")
        assert await body(r) == {"t": "2026-03-04T09:00:30Z", "planted": "bean", "height_cm": 4.0, "soil": "moist"}
        r = await h.request("POST", HOST, "/beds/1/plant", data={"seed": "pea"}, now="2026-03-04T09:01:00Z")
        assert r.status == 409


async def test_eager_and_lazy_agree(tmp_path):
    """A listener makes the clock stop at the due time; without one, nothing stops. The bed is the same."""
    eager, clock = garden(tmp_path / "eager")
    lazy, _ = garden(tmp_path / "lazy")
    async with running(eager) as h:
        await h.request("POST", HOST, "/beds/1/plant", data={"seed": "bean"}, now="2026-03-01T09:00:15Z")
        clock.now = at("2026-03-01T10:00:00Z")
        ws = await h.ws(HOST, "/notices", now="2026-03-01T10:00:00Z")
        assert eager.timers.earliest() == at("2026-03-03T09:00:15Z")  # two days after the planting
        clock.now = at("2026-03-02T09:00:00Z")                       # a watering moves the due time
        await h.request("POST", HOST, "/beds/1/water", now="2026-03-02T09:00:00Z")
        due = eager.timers.earliest()
        assert due == at("2026-03-04T09:00:00Z")
        clock.now = due                                              # the clock lands on the due time
        await eager.timers.run_due(due)
        assert json.loads((await ws.receive(timeout=3)).data) == {"t": "2026-03-04T09:00:00Z", "bed": 1,
                                                                   "notice": "needs water"}
        assert eager.timers.earliest() is None                       # nothing more to wait for
        eager_bed = await body(await h.request("GET", HOST, "/beds/1", now="2026-03-05T12:00:00Z"))
    async with running(lazy) as h:
        await h.request("POST", HOST, "/beds/1/plant", data={"seed": "bean"}, now="2026-03-01T09:00:15Z")
        await h.request("POST", HOST, "/beds/1/water", now="2026-03-02T09:00:00Z")
        assert lazy.timers.earliest() is None                        # nobody listens: no timer at all
        lazy_bed = await body(await h.request("GET", HOST, "/beds/1", now="2026-03-05T12:00:00Z"))
    assert eager_bed == lazy_bed == {"t": "2026-03-05T12:00:00Z", "planted": "bean", "height_cm": 6.0,
                                     "soil": "dry"}


async def test_writes_are_contained_and_the_feed_is_synced(tmp_path):
    env, _ = garden(tmp_path)
    async with running(env) as h:
        await assert_writes_contained(h)                             # every declared write: never sent on
        r = await h.request("POST", HOST, "/beds/1/harvest", now="2026-03-01T09:00:00Z")
        assert r.status == 403 and r.headers["X-RGYM-Provenance"] == "refused"
        await assert_stream_synced(h, HOST, "/notices", now="2026-03-01T09:00:00Z")


async def test_no_wall_clock_timer_while_serving(tmp_path):
    env, _ = garden(tmp_path)
    async with running(env) as h:
        async with assert_no_wall_timers(h):
            await h.request("POST", HOST, "/beds/1/plant", data={"seed": "bean"}, now="2026-03-01T09:00:15Z")
            await h.request("GET", HOST, "/beds/1", now="2026-03-02T09:00:00Z")
            ws = await h.ws(HOST, "/notices", now="2026-03-02T09:00:00Z")
            await h.request("POST", HOST, "/beds/1/water", now="2026-03-02T09:00:05Z")
            await ws.close()


@pytest.mark.parametrize("mode", ["sim", "real"])
async def test_labels_in_both_modes(tmp_path, mode):
    env, _ = garden(tmp_path, mode=mode)
    async with running(env) as h:
        labels = await assert_provenance_in_mode(h, ("GET", HOST, "/beds/1"), ("POST", HOST, "/beds/1/dig"),
                                                 now="2026-03-01T09:00:00Z")
        assert labels == ["authored", "refused"]


async def test_restart_rebuilds_the_bed(tmp_path):
    async def setup(h):
        await h.request("POST", HOST, "/beds/1/plant", data={"seed": "bean"}, now="2026-03-01T09:00:15Z")
        await h.request("POST", HOST, "/beds/1/water", now="2026-03-02T21:00:00Z")

    await assert_restart_equivalence(lambda d: garden(d)[0], tmp_path / "state", setup=setup,
                                     requests=[("GET", HOST, "/beds/1", {"now": "2026-03-06T00:00:00Z"})])
