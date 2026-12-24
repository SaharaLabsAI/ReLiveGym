"""The example world examples/garden: it is found by its name and loads as a world for a shell, the pages that print
its files print them as they are, and its environment answers in process. No Docker, no clock, no gate."""

import importlib.util
import json
import re
from datetime import datetime
from pathlib import Path

import yaml

from rgym import discovery, manifest
from rgym.driver import worldshell
from rgym.env.conformance import running

ROOT = Path(__file__).resolve().parents[2]
GARDEN = ROOT / "examples" / "garden"
HOST = "garden.example"


def _blocks(page: str) -> dict[str, str]:
    """Each block of a page that a line names as a file of the example ("`examples/garden/<path>`:"), by path."""
    text = (ROOT / page).read_text(encoding="utf-8")
    return dict(re.findall(r"`(examples/garden/[^`]+)`:\n\n```\w+\n(.*?)```\n", text, re.S))


def test_the_garden_is_a_world_by_its_name(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)                 # found in rgym's own content, from any folder
    assert manifest.find_world("examples/garden") == GARDEN / "world.yaml"
    assert manifest.find_world(str(GARDEN)) == GARDEN / "world.yaml"
    assert "examples/garden" in [w.name for w in discovery.worlds()]
    world = manifest.load_world_file(GARDEN / "world.yaml").world()
    assert [e.name for e in world.environments] == ["garden", "web"]
    shell = worldshell.open_world("examples/garden")
    assert [e.name for e in shell.environments] == ["garden", "web"] and shell.end is None
    assert manifest.format_time(shell.start) == "2026-03-01T09:00:00Z"        # the garden's span starts there
    x = manifest.load_run(shell.config, env={})     # no key, no data, no provider
    assert (x.agent.profile, x.agent.image, x.agent.cron, x.clock.preset, x.world.routes) == (
        "command", "rgym-agent-base:dev", False, "skip-idle", ())


def test_the_pages_print_the_example_s_files_as_they_are():
    printed = _blocks("docs/writing-an-environment.md")
    assert set(printed) == {"examples/garden/envs/garden/env.yaml", "examples/garden/envs/garden/garden_env.py",
                            "examples/garden/envs/garden/tests/test_garden.py"}
    for path, text in printed.items():
        assert (ROOT / path).read_text(encoding="utf-8") == text, path
    env_yaml = (GARDEN / "envs" / "garden" / "env.yaml").read_text(encoding="utf-8")
    assert f"```yaml\n{env_yaml}```" in (ROOT / "docs/reference/env-yaml.md").read_text(encoding="utf-8")
    world_yaml = (GARDEN / "world.yaml").read_text(encoding="utf-8")
    for page in ("docs/writing-an-environment.md", "docs/reference/task-yaml.md"):
        assert f"```yaml\n{world_yaml}```" in (ROOT / page).read_text(encoding="utf-8"), page


def _garden_module():
    folder = GARDEN / "envs" / "garden"
    spec = importlib.util.spec_from_file_location("_example_garden_env", folder / "garden_env.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod, yaml.safe_load((folder / "env.yaml").read_text(encoding="utf-8"))


def _ns(mod, text: str) -> int:
    return mod.to_ns(datetime.fromisoformat(text.replace("Z", "+00:00")))


async def test_the_garden_answers_in_process(tmp_path):
    mod, spec = _garden_module()
    env = mod.Garden(spec, mode="sim", state_dir=tmp_path, agent="a0")
    now = {"t": _ns(mod, "2026-03-01T09:00:00Z")}
    env.now_source = lambda: now["t"]
    async with running(env) as h:
        r = await h.request("POST", HOST, "/beds/1/plant", data={"seed": "bean"}, now="2026-03-01T09:00:15Z")
        raw = await r.read()
        assert json.loads(raw)["soil"] == "moist" and raw.endswith(b"}\n")    # a line: the prompt follows on its own
        r = await h.request("GET", HOST, "/beds/1", now="2026-03-04T09:00:21Z")
        assert json.loads(await r.read()) == {"t": "2026-03-04T09:00:21Z", "planted": "bean", "height_cm": 4.0,
                                              "soil": "dry"}
        await h.request("POST", HOST, "/beds/1/water", now="2026-03-04T09:00:30Z")
        now["t"] = _ns(mod, "2026-03-04T09:00:30Z")
        ws = await h.ws(HOST, "/notices", now="2026-03-04T09:00:30Z")
        due = env.timers.earliest()
        assert due == _ns(mod, "2026-03-06T09:00:30Z")       # two days after the watering
        now["t"] = due
        await env.timers.run_due(due)
        assert json.loads((await ws.receive(timeout=3)).data) == {"t": "2026-03-06T09:00:30Z", "bed": 1,
                                                                   "notice": "needs water"}
        r = await h.request("POST", HOST, "/beds/1/dig", now="2026-03-06T10:00:00Z")
        assert r.status == 403
