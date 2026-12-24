"""The shipped configs and the task (the shape of tests/unit/driver/test_wakes.py's golden seeds, without pinning
bytes): every config loads through the run loader, the reddit world resolves to worlds/relivegym/reddit with this
task's desk and the month as the desk's window, the instruction renders with no placeholder left and states the
scored days the grader settles over that window (a self-consistency check, not a pin), and the Codex seed carries
the config's model and effort."""
from datetime import datetime
from pathlib import Path

import pytest
import yaml

from rgym import manifest
from rgym.harness import codex

ROOT = Path(__file__).resolve().parents[3]
TASK = ROOT / "tasks" / "relivegym" / "daily-digest"
KEYS = {"OPENAI_API_KEY": "sk-1", "ANTHROPIC_API_KEY": "sk-ant-1", "OPENROUTER_API_KEY": "sk-or-1"}
APR = {"start": "2026-04-01T00:00:00Z", "end": "2026-05-01T00:00:00Z"}
# config -> (variant, harness, model, provider, budget)
CONFIGS = {"quickstart": ("quickstart", "codex", "gpt-5.6-luna", "openai", 3),
           "codex": ("apr", "codex", "gpt-5.6-luna", "openai", 20),
           "claude-code": ("apr", "claude-code", "claude-sonnet-5-5", "anthropic", 20),
           "hermes": ("apr", "hermes", "gpt-5.6-luna", "openai", 20),
           "opencode": ("apr", "opencode", "openai/gpt-5.6-luna", "openrouter", 20),
           "tests/timeprobe": ("quickstart", "command", None, None, None)}


def _load(name: str):
    f = (TASK / "tests" / "configs" / f"{name[len('tests/'):]}.yaml" if name.startswith("tests/")
         else manifest.task_config(TASK, name))
    return manifest.load_run(f, env=KEYS, for_create=True)


def test_the_configs_are_the_six_of_the_task():
    assert sorted(manifest.task_configs(TASK)) == ["claude-code", "codex", "command", "hermes", "opencode", "quickstart"]
    assert sorted(p.stem for p in (TASK / "tests" / "configs").glob("*.yaml")) == ["timeprobe"]


@pytest.mark.parametrize("name", sorted(CONFIGS))
def test_each_config_loads_with_this_tasks_desk_on_the_reddit_world(name):
    variant, harness, model, provider, budget = CONFIGS[name]
    x = _load(name)
    assert x.mode == "sim" and x.variant == variant and x.world.task == "relivegym.daily-digest"
    reddit = next(e for e in x.world.environments if e.name == "reddit")
    assert reddit.dir == (ROOT / "worlds" / "relivegym" / "reddit").resolve() and reddit.dockerfile is None
    assert reddit.spec["config"]["desk"] == "digest" and reddit.spec["config"]["window"] == APR
    assert reddit.spec["config"]["digest_hour_utc"] == 12 and reddit.spec["config"]["digest_size"] == 10
    assert x.data_vars == (("RGYM_DATA_REDDIT_WORLD", "reddit", reddit.data[0]),)
    assert reddit.data[0]["artifact"] == "relivegym-reddit-ai-cascades-2026h1-v2"
    assert {e.name for e in x.world.environments} == {"reddit", "usage", "packages", "code", "web"}
    assert x.agent.profile == harness and x.agent.image == f"rgym-agent-relivegym.daily-digest-{harness}:dev"
    assert x.instruction and "{{" not in x.instruction and "29 scored days" in x.instruction
    assert x.clock.start.isoformat() == "2026-04-01T00:00:00+00:00"
    assert x.clock.end.isoformat() == ("2026-05-01T00:00:00+00:00" if variant == "apr" else "2026-04-03T00:00:00+00:00")
    if model is None:                                    # the time probe: a program, no model, no wake
        assert x.agent.model is None and x.session.wakes == () and x.checkpoints == {"every": "6h"}
        return
    assert (x.agent.model, x.agent.reasoning_effort, x.agent.cron) == (model, "medium", True)
    assert x.budgets == {provider: {"budget_usd": budget, "budget_usd_per_day": budget}}
    assert x.session.first_run == "start" and [(w.id, w.cadence) for w in x.session.wakes] == [("start", None)]
    assert set(x.wake_messages) == {"start"} and x.checkpoints == {"every": "1d", "at": "00:00Z"}
    if harness == "codex":
        files = dict(codex.render_home_files(x.agent, x.world.agent.tools, x.session))
        config = files[".codex/config.toml"]
        assert f'model = "{model}"' in config and 'model_reasoning_effort = "medium"' in config
        assert files[".codex/start.config.toml"] == ""


def test_the_instruction_states_the_days_the_grader_settles(dd_grader):
    # the instruction's count of scored days and its first and last day are the grader's calendar over the desk's
    # window: an edit of either must be made in the other too
    cfg = next(e for e in _load("codex").world.environments if e.name == "reddit").spec["config"]
    start, end = (datetime.fromisoformat(cfg["window"][k].replace("Z", "+00:00")).timestamp() for k in ("start", "end"))
    cal = dd_grader.Calendar(start, end, int(cfg["digest_hour_utc"]), float(cfg["lookback_hours"]) * 3600,
                             float(cfg["delivery_window_hours"]) * 3600, float(cfg["horizon_hours"]) * 3600)
    text = (TASK / "instructions" / "default.md").read_text(encoding="utf-8")
    assert (f"There are {len(cal.days)} scored days in this task ({cal.days[0].isoformat()} through "
            f"{cal.days[-1].isoformat()})") in text


def test_the_task_gives_the_desk_the_month():
    task = yaml.safe_load((TASK / "task.yaml").read_text())
    for v in ("quickstart", "apr"):
        assert task["variants"][v]["environments"]["reddit"]["config"]["window"] == APR
    assert task["world"]["environments"]["reddit"] == {"use": "relivegym/reddit", "config": {"desk": "digest"}}
