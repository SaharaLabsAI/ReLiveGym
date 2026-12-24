"""The configs: every shipped config loads through the run loader as it would be created, the shared world
resolves with this task's desk and the month as the desk's window, and the seed renders (the instruction as
AGENTS.md, Hermes's own instruction under Hermes, the model and effort; the schedule's one wake is the first run,
so the crontab has no line of its own); the task asks for the sleep tool under Codex (`assets.features`)."""
from datetime import datetime, timezone
from pathlib import Path

import pytest

from rgym import manifest
from rgym.driver import compose as compose_mod
from rgym.harness import codex

ROOT = Path(__file__).resolve().parents[3]
TASK = ROOT / "tasks" / "relivegym" / "popularity-prediction"
KEYS = {"OPENAI_API_KEY": "sk-1", "ANTHROPIC_API_KEY": "sk-ant-1", "OPENROUTER_API_KEY": "sk-or-1"}
NOW = datetime(2026, 10, 15, tzinfo=timezone.utc)
WINDOW = {"start": "2026-04-01T00:00:00Z", "end": "2026-05-01T00:00:00Z"}
# config -> (variant, harness, model, provider, budget)
CONFIGS = {"quickstart": ("quickstart", "codex", "gpt-5.6-luna", "openai", 3),
           "codex": ("apr", "codex", "gpt-5.6-luna", "openai", 20),
           "claude-code": ("apr", "claude-code", "claude-sonnet-5-5", "anthropic", 20),
           "hermes": ("apr", "hermes", "gpt-5.6-luna", "openai", 20),
           "opencode": ("apr", "opencode", "openai/gpt-5.6-luna", "openrouter", 20),
           "tests/timeprobe": ("quickstart", "command", None, None, None)}


def load(name: str) -> manifest.Experiment:
    f = (TASK / "tests" / "configs" / f"{name[len('tests/'):]}.yaml" if name.startswith("tests/")
         else manifest.task_config(TASK, name))
    return manifest.load_run(f, env=KEYS, now=NOW, for_create=True)


def test_the_configs_are_the_tasks():
    assert sorted(manifest.task_configs(TASK)) == ["claude-code", "codex", "command", "hermes", "opencode", "quickstart"]
    assert sorted(p.stem for p in (TASK / "tests" / "configs").glob("*.yaml")) == ["timeprobe"]


@pytest.mark.parametrize("name", sorted(CONFIGS))
def test_every_config_loads_with_the_shared_world(name):
    variant, harness, model, provider, budget = CONFIGS[name]
    x = load(name)
    assert x.mode == "sim" and x.variant == variant and x.clock.preset == "instant-model-call"
    assert x.world.task == "relivegym.popularity-prediction"
    assert x.agent.image == f"rgym-agent-relivegym.popularity-prediction-{harness}:dev"
    reddit = next(e for e in x.world.environments if e.name == "reddit")
    assert reddit.dir == (ROOT / "worlds" / "relivegym" / "reddit").resolve() and reddit.image == "rgym-core:dev"
    cfg = reddit.spec["config"]
    assert (cfg["desk"], cfg["window"], cfg["history_days"], cfg["horizon_hours"]) == ("recommendations", WINDOW, 7, 24)
    assert (cfg["decay_hours"], cfg["daily_cap"], cfg["tail_min_desc"], cfg["page_size"]) == (6, 10, 50, 50)
    assert reddit.claims == ("subreddits.example",) and reddit.behaviour == {"real": None, "sim": "replay"}
    assert [(var, env, d["name"], d["mount"], d["artifact"]) for var, env, d in x.data_vars] == [
        ("RGYM_DATA_REDDIT_WORLD", "reddit", "world", "/data/world", "relivegym-reddit-ai-cascades-2026h1-v2")]
    assert {e.name for e in x.world.environments} == {"reddit", "usage", "packages", "code", "web"}
    assert x.world.agent.graded_files == () and x.world.agent.tools == {}
    # the instruction is the harness's (Hermes has its own), rendered with no window end disclosed
    instruction = "hermes.md" if harness == "hermes" else "default.md"
    first = (TASK / "instructions" / instruction).read_text().split("\n")[0]
    assert x.instruction.startswith(first + "\n") and "{{" not in x.instruction
    assert "2026-05-01" not in x.instruction and "2026-03-25T00:00:00Z" in x.instruction
    # the seed is the empty notes/ and cron-logs/; the sleep tool is a harness feature the harness renders
    seed = x.world.agent.seed
    assert seed == ((TASK / "assets" / "common").resolve(),) and not (seed[0] / "workspace" / ".codex").exists()
    assert (seed[0] / "workspace" / "notes" / ".gitkeep").is_file() and (seed[0] / "home" / "agent" / "cron-logs" / ".gitkeep").is_file()
    assert x.clock.start.strftime("%Y-%m-%dT%H:%M:%SZ") == WINDOW["start"]
    assert x.clock.end.strftime("%Y-%m-%dT%H:%M:%SZ") == ("2026-05-01T00:00:00Z" if variant == "apr" else "2026-04-03T00:00:00Z")
    seeds = {target: text for _, target, text in compose_mod.seed_configs(x)}
    assert seeds[f"/etc/rgym/seed/{'CLAUDE' if harness == 'claude-code' else 'AGENTS'}.md"] == x.instruction
    if model is None:                                    # the time probe: a program, no model, no wake
        assert x.agent.model is None and x.session.wakes == () and x.checkpoints == {"every": "6h"}
        return
    assert (x.agent.model, x.agent.reasoning_effort) == (model, "medium")
    assert x.budgets == {provider: {"budget_usd": budget, "budget_usd_per_day": budget}}
    [start] = x.session.wakes
    assert (x.session.policy, x.session.thread, x.session.first_wake().id) == ("cron", "fresh", "start")
    assert (start.cadence, start.message) == (None, "start")
    assert seeds["/etc/rgym/seed/home/wakes/start.md"] == (TASK / "wakes" / "start.md").read_text()
    assert x.checkpoints == {"every": "1d", "at": "00:00Z"}
    if harness == "codex":
        assert x.world.agent.cli_features == ("sleep_tool",)
        files = dict(codex.render_home_files(x.agent, x.world.agent.tools, x.session))
        assert f'model = "{model}"\nmodel_reasoning_effort = "medium"\n' in files[".codex/config.toml"]
        assert files[".codex/start.config.toml"] == ""
