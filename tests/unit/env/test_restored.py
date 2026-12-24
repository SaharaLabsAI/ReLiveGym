"""A start on a restored state: the marker's check
in the background, `restored` in /rgym/health, the record that replaces the marker, the snapshot without markers,
`restart_loses`, and the conformance kit's assert_restart_equivalence."""
import asyncio
import io
import json
import tarfile

import pytest

from rgym.env.conformance import assert_restart_equivalence, running
from rgym.env.runtime import RESTORED, RESTORED_DONE, Environment, context

SPEC = {"name": "notes", "hosts": ["notes.example"], "modes": {"real": "authored", "sim": "authored"},
        "writes": {"classifier": "none", "policy": "refuse", "signatures": []}}
LINEAGE = {"parent": "e-1", "checkpoint": "ck-3", "t_ns": 1780272000000000000}


class Gated(Environment):
    """Its check waits for `release`, then returns or raises what the test set."""

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self.release = asyncio.Event()
        self.outcome: dict | Exception = {"ok": True, "detail": "fine"}
        self.calls: list[dict] = []

    async def check_restored(self, info):
        self.calls.append(info)
        await self.release.wait()
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


class Notes(Environment):
    """A note per agent in `<state>/<agent>.txt`: POST appends, GET reads; the check compares a saved count."""

    async def authored(self, req):
        f = self.state_dir / f"{context(req).agent}.txt"
        if req.method == "POST":
            self.state_dir.mkdir(parents=True, exist_ok=True)
            with open(f, "a") as out:
                out.write((await req.read()).decode() + "\n")
            (self.state_dir / "count.json").write_text(json.dumps(len(f.read_text().splitlines())))
        return self.response(200, f.read_text() if f.is_file() else "", content_type="text/plain")

    async def check_restored(self, info):
        lines = sum(len(p.read_text().splitlines()) for p in self.state_dir.glob("*.txt"))
        saved = json.loads((self.state_dir / "count.json").read_text())
        return {"ok": lines == saved, "detail": f"{lines} lines, {saved} saved"}


async def health(h) -> dict:
    return await (await h.client.get("/rgym/health")).json()


async def settle(h) -> dict:
    for _ in range(200):
        doc = await health(h)
        if doc.get("restored", {}).get("state") != "checking":
            return doc
        await asyncio.sleep(0.01)
    raise AssertionError("the check did not end")


async def test_no_marker_changes_nothing(tmp_path):
    env = Gated(SPEC, mode="sim", state_dir=tmp_path)
    async with running(env) as h:
        assert await health(h) == {"ok": True, "env": "notes", "mode": "sim"}
        assert env.calls == [] and env.restored is None and env.restart_loses == ()


async def test_the_check_runs_in_the_background_and_its_record_replaces_the_marker(tmp_path):
    (tmp_path / RESTORED).write_text(json.dumps(LINEAGE))
    (tmp_path / "a0").mkdir()
    (tmp_path / "a0" / "x.json").write_text("{}")
    env = Gated(SPEC, mode="sim", state_dir=tmp_path)
    async with running(env) as h:
        doc = await health(h)                                   # served while the check waits
        assert doc["ok"] is True and doc["restored"] == {"state": "checking", "detail": None, **LINEAGE}
        env.release.set()
        doc = await settle(h)
        assert doc["ok"] is True and doc["restored"] == {"state": "ok", "detail": "fine", **LINEAGE}
        assert env.calls == [LINEAGE]
        assert not (tmp_path / RESTORED).exists() and json.loads((tmp_path / RESTORED_DONE).read_text()) == doc["restored"]
        r = await h.client.get("/rgym/snapshot")
        with tarfile.open(fileobj=io.BytesIO(await r.read())) as tar:
            names = tar.getnames()
        assert "state/a0/x.json" in names and not any(".rgym-restored" in n for n in names)
    again = Gated(SPEC, mode="sim", state_dir=tmp_path)         # a restart: reported, not checked again
    async with running(again) as h:
        assert (await health(h))["restored"]["state"] == "ok" and again.calls == []


@pytest.mark.parametrize("outcome", [RuntimeError("world differs"), {"ok": False, "detail": "a0: cash"}])
async def test_a_failed_or_raising_check_is_failed_and_health_stays_ok(tmp_path, outcome):
    (tmp_path / RESTORED).write_text(json.dumps(LINEAGE))
    env = Gated(SPEC, mode="sim", state_dir=tmp_path)
    env.outcome = outcome
    env.release.set()
    async with running(env) as h:
        doc = await settle(h)
    assert doc["ok"] is True and doc["restored"]["state"] == "failed"
    assert "world differs" in doc["restored"]["detail"] if isinstance(outcome, Exception) else \
        doc["restored"]["detail"] == "a0: cash"


async def test_a_stop_during_the_check_keeps_the_marker(tmp_path):
    (tmp_path / RESTORED).write_text(json.dumps(LINEAGE))
    env = Gated(SPEC, mode="sim", state_dir=tmp_path)
    async with running(env) as h:
        assert (await health(h))["restored"]["state"] == "checking"
    assert (tmp_path / RESTORED).is_file() and not (tmp_path / RESTORED_DONE).exists()


async def test_restart_loses_and_restart_equivalence(tmp_path):
    spec = {**SPEC, "restart_loses": ["rate-limit window", "open sockets"]}
    assert Environment(spec, mode="sim").restart_loses == ("rate-limit window", "open sockets")

    async def setup(h):
        for text in ("one", "two"):
            await h.request("POST", "notes.example", "/n", data=text)

    got = await assert_restart_equivalence(lambda d: Notes(spec, mode="sim", state_dir=d), tmp_path / "state",
                                           setup=setup, requests=[("GET", "notes.example", "/n")])
    assert got["restored"]["state"] == "ok" and got["answers"][0][0] == 200
    (tmp_path / "state" / "count.json").write_text("5")      # a view the state does not give: the check fails
    with pytest.raises(AssertionError, match="failed"):
        await assert_restart_equivalence(lambda d: Notes(spec, mode="sim", state_dir=d), tmp_path / "state",
                                         restored_dir=tmp_path / "again", requests=[])
