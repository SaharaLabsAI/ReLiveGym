"""Every shipped config of the time probe loads as `rgym run` would create it and renders its harness's seed; the
OpenCode configs are their Codex configs but for these fields: the harness, OpenRouter's slug of the same model
and the budgets' provider (the sleep tool is a feature of the task under Codex only, so OpenCode runs without
it on the same variant)."""
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from rgym import manifest
from rgym.driver import compose as compose_mod

TASK = Path(__file__).resolve().parents[3] / "tasks" / "probes" / "time"
CONFIGS = manifest.task_configs(TASK)
KEYS = {"ANTHROPIC_API_KEY": "sk-ant-1", "OPENAI_API_KEY": "sk-1", "OPENROUTER_API_KEY": "sk-or-1"}
NOW = datetime(2026, 10, 19, tzinfo=timezone.utc)
COPIES = {"opencode-ticks": "codex-ticks", "opencode": "codex"}     # OpenCode config -> Codex config


@pytest.mark.parametrize("name", sorted(CONFIGS))
def test_every_config_loads_and_renders_its_seed(name):
    x = manifest.load_run(CONFIGS[name], env=KEYS, now=NOW, for_create=True)
    seeds = {t.removeprefix("/etc/rgym/seed/home/"): text for _, t, text in compose_mod.seed_configs(x)}
    variant = name.rsplit("-", 1)[1] if name.endswith(("-ticks", "-waits")) else "sleeps"
    assert x.world.variant == variant
    assert x.agent.image == f"rgym-agent-{x.agent.profile}:dev"         # the probe has no task layer
    if x.agent.profile == "claude-code":
        assert seeds["/etc/rgym/seed/CLAUDE.md"] and x.session.first_wake().id in ("ticks", "sleeps", "ct_waits")
        assert [r.id for r in x.world.routes] == ["anthropic"]
        assert ".claude/settings.json" in seeds and x.cli_features == ()
        return
    assert seeds["/etc/rgym/seed/AGENTS.md"] and x.session.first_wake().id in ("ticks", "sleeps", "cx_waits")
    if x.agent.profile == "opencode":
        assert [r.id for r in x.world.routes] == ["openrouter"]
        assert {".config/opencode/opencode.json", ".config/opencode/service.json"} <= set(seeds)
        assert x.cli_features == () and compose_mod.cli_seed_files(x) == []
    elif x.agent.profile == "hermes":
        assert [r.id for r in x.world.routes] == ["openai"] and ".hermes/config.yaml" in seeds
    else:
        assert x.agent.profile == "codex" and [r.id for r in x.world.routes] == ["openai"]
        assert ".codex/config.toml" in seeds
        assert x.cli_features == (() if x.world.variant == "ticks" else ("sleep_tool",))


@pytest.mark.parametrize("oc_name, codex_name", sorted(COPIES.items()))
def test_the_opencode_configs_copy_their_codex_configs(oc_name, codex_name):
    codex_cfg = yaml.safe_load(CONFIGS[codex_name].read_text())
    oc = yaml.safe_load(CONFIGS[oc_name].read_text())
    assert {k: oc["agent"][k] for k in ("harness", "model")} == {"harness": "opencode", "model": "openai/gpt-5.6-luna"}
    oc["agent"].update({k: codex_cfg["agent"][k] for k in ("harness", "model")})
    oc["budgets"] = {"openai": oc["budgets"].pop("openrouter")}
    assert oc == codex_cfg
