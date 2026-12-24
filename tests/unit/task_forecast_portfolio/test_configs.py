"""The configs, the task and the seed: every shipped config loads with the run loader as it would be created,
renders its seed (the schedule's one wake is the first run, so the crontab has no line of its own; the Codex
config with the config's model and effort), and names the task's data artifacts; the task's instruction has no
placeholder left once rendered, the variants set the forecasts roster, and the task asks for the sleep tool
under Codex (`assets.features`, rendered by the harness)."""
import json
from pathlib import Path

import pytest
import yaml

from rgym import manifest
from rgym.driver import registry
from rgym.harness import codex

ROOT = Path(__file__).resolve().parents[3]
TASK = ROOT / "tasks" / "relivegym" / "forecast-portfolio"
KEYS = {"OPENAI_API_KEY": "sk-1", "ANTHROPIC_API_KEY": "sk-ant-1", "OPENROUTER_API_KEY": "sk-or-1"}
WINDOW = ("2026-03-01T00:00:00Z", "2026-04-01T00:00:00Z")
CONFIGS = ["quickstart", "codex", "claude-code", "hermes", "opencode", "tests/timeprobe"]


def _load(name: str):
    f = (TASK / "tests" / "configs" / f"{name[len('tests/'):]}.yaml" if name.startswith("tests/")
         else manifest.task_config(TASK, name))
    return manifest.load_run(f, env=KEYS, for_create=True)


@pytest.mark.parametrize("name", CONFIGS)
def test_each_config_loads_and_renders_its_seed(name):
    x = _load(name)
    w = x.world
    assert x.mode == "sim" and x.clock.preset == "instant-model-call" and x.clock.start.strftime("%Y-%m-%dT%H:%M:%SZ") == WINDOW[0]
    assert [v[0] for v in x.data_vars] == ["RGYM_DATA_NEWSWIRE_INDEX", "RGYM_DATA_FORECASTS_POLYMARKET"]
    forecasts = next(d for d in w.environments if d.name == "forecasts")
    assert forecasts.spec["config"] == {"roster": "mar"} and forecasts.spec["image"] is None
    assert [d.name for d in w.environments] == ["newswire", "forecasts", "usage", "packages", "code", "web"]
    first = (TASK / "instructions" / "default.md").read_text().split("\n")[0]
    assert x.instruction.startswith(first + "\n") and "{{" not in x.instruction
    if name == "tests/timeprobe":
        assert x.agent.profile == "command" and x.agent.model is None and x.session.wakes == ()
        assert x.clock.end.strftime("%Y-%m-%dT%H:%M:%SZ") == "2026-03-03T00:00:00Z"
        return
    assert x.agent.reasoning_effort == "medium" and x.agent.cron
    budget = 3 if name == "quickstart" else 20
    assert [(r["budget_usd"], r["budget_usd_per_day"]) for r in x.budgets.values()] == [(budget, budget)]
    [start] = x.session.wakes
    assert (x.session.first_run, start.id, start.cadence) == ("start", "start", None)
    assert x.wake_messages == {"start": (TASK / "wakes" / "start.md").read_text()}
    assert w.variant == ("quickstart" if name == "quickstart" else "mar") and x.checkpoints is not None
    if name != "quickstart":
        assert x.clock.end.strftime("%Y-%m-%dT%H:%M:%SZ") == WINDOW[1]
    if x.agent.profile == "codex":
        assert codex.render_crontab(x.session).splitlines() == list(codex.CRONTAB_HEADER)
        files = dict(codex.render_home_files(x.agent, w.agent.tools, x.session))
        assert f'model = "{x.agent.model}"' in files[".codex/config.toml"]
        assert 'model_reasoning_effort = "medium"' in files[".codex/config.toml"]
        assert x.cli_features == ("sleep_tool",)


def test_the_task_the_seed_and_the_roster():
    task = yaml.safe_load((TASK / "task.yaml").read_text())
    bnpm = yaml.safe_load((ROOT / "tasks" / "relivegym" / "breakout-news" / "task.yaml").read_text())
    assert sorted(task["world"]["models"]) == sorted(bnpm["world"]["models"]) == ["anthropic", "openai", "openrouter"]
    assert "providers" not in task["world"]                         # the presets, with their usual key names
    assert task["world"]["environments"]["newswire"] == {"use": "relivegym/newswire"}
    assert set(task["variants"]) == {"quickstart", "mar"}
    seed = TASK / "assets" / "common"
    assert task["assets"]["features"] == {"codex": ["sleep_tool"]} and not (seed / "workspace" / ".codex").exists()
    assert (seed / "workspace" / "notes" / ".gitkeep").exists() and (seed / "home" / "agent" / "cron-logs" / ".gitkeep").exists()
    roster = json.loads((TASK / "envs" / "forecasts" / "rosters" / "mar.json").read_text())
    assert roster["window"] == {"start": WINDOW[0], "end": WINDOW[1]} and len(roster["questions"]) == 60
    assert len(set(roster["questions"])) == 60 and {"661700", "1220550", "1395537"} <= set(roster["questions"])
    # the truth artifact: the committed manifest is the registry's, with the roster's window inside
    m = json.loads((TASK / "grader" / "relivegym-forecast-truth-v3.rgym-artifact.json").read_text())
    entry = registry.lookup("relivegym-forecast-truth-v3")
    assert registry.check(entry, m) == [] and entry["audience"] == "grader"
    assert {f["path"] for f in m["files"]} >= {"questions.jsonl", "roster.json", "README.txt", "prices/661700.json"}
    assert sum(1 for f in m["files"] if f["path"].startswith("prices/")) == 35
