"""Every shipped config of the task, and the Codex config on every variant, loads as `rgym run` would create it
and renders its seed: the variant's roster reaches the `markets` environment's config, each market of the roster
is one wake that starts at the first run in the market's own folder with that market's instruction (the
harness's own where the task has one), the two data artifacts are declared, the budgets are the paper's cell ($20
total and per day; $3 for the two-day quickstart), and the harness's seed renders: Codex's with the sleep tool,
OpenCode's on the `openrouter` provider without it."""
from datetime import datetime, timezone
from pathlib import Path

import pytest

from rgym import manifest
from rgym.driver import compose as compose_mod
from rgym.harness import codex

TASK = Path(__file__).resolve().parents[3] / "tasks" / "relivegym" / "breakout-news"
KEYS = {"OPENAI_API_KEY": "sk-1", "ANTHROPIC_API_KEY": "sk-ant-1", "OPENROUTER_API_KEY": "sk-or-1"}
NOW = datetime(2026, 10, 15, tzinfo=timezone.utc)
ARTIFACTS = {"newswire": "relivegym-newswire-ccnews-v3", "markets": "relivegym-polymarket-2026h1-v3"}
CONFIGS = ["quickstart", "codex", "claude-code", "hermes", "opencode", "tests/timeprobe"]
VARIANTS = ["w10", "w13", "w17", "w10-crawl", "w13-crawl", "w17-crawl"]


def _load(name: str, variant: str | None = None):
    f = (TASK / "tests" / "configs" / f"{name[len('tests/'):]}.yaml" if name.startswith("tests/")
         else manifest.task_config(TASK, name))
    return manifest.load_run(f, {"variant": variant} if variant else None, env=KEYS, now=NOW, for_create=True)


@pytest.mark.parametrize("name,variant", [(c, None) for c in CONFIGS] + [("codex", v) for v in VARIANTS])
def test_every_config_loads_and_renders_its_seed(name, variant):
    x = _load(name, variant)
    roster = x.world.variant.split("-")[0].replace("quickstart", "w10")
    envs = {e.name: e for e in x.world.environments}
    assert envs["markets"].spec["config"]["roster"] == roster
    assert envs["newswire"].spec["config"].get("clock") == ("crawl" if x.world.variant.endswith("-crawl") else None)
    assert {n: [d["artifact"] for d in envs[n].data] for n in ARTIFACTS} == {k: [v] for k, v in ARTIFACTS.items()}
    assert {(var, env) for var, env, _ in x.data_vars} == {("RGYM_DATA_NEWSWIRE_INDEX", "newswire"),
                                                           ("RGYM_DATA_MARKETS_POLYMARKET", "markets")}
    assert x.world.agent.instruction is None and [p.name for p in x.world.agent.seed] == ["common"]
    if x.agent.profile == "command":                                 # the time probe: no model, no wake
        assert x.session.wakes == () and x.agent.model is None and x.checkpoints == {"every": "6h"}
        return
    markets = sorted(p.stem for p in (TASK / "instructions" / roster).glob("*.md"))
    assert len(markets) == 8
    assert sorted(w.id for w in x.session.wakes) == sorted(f"m{m}" for m in markets)
    assert set(x.session.first_run) == {w.id for w in x.session.wakes} and set(x.wake_messages) == {"start"}
    harness_dir = "hermes/" if x.agent.profile == "hermes" else ""
    for w in x.session.wakes:
        m = w.id[1:]
        assert w.cadence is None and w.workdir == f"/workspace/markets/{m}"
        assert Path(w.instruction) == TASK / "instructions" / roster / f"{harness_dir}{m}.md"
    seeds = {target: text for _, target, text in compose_mod.seed_configs(x)}
    mandate_file = "CLAUDE.md" if x.agent.profile == "claude-code" else "AGENTS.md"
    first = sorted(w.id for w in x.session.wakes)[0][1:]
    mandate = seeds[f"/etc/rgym/seed/workspace/markets/{first}/{mandate_file}"]
    assert mandate.startswith("# Task: breakout prediction for prediction markets, from news\n")
    assert "{{" not in mandate                                        # the placeholders are filled
    assert x.agent.reasoning_effort == "medium"
    cap = 3 if x.world.variant == "quickstart" else 20
    if x.agent.profile == "opencode":                                 # OpenCode: no sleep tool, OpenRouter
        assert x.budgets == {"openrouter": {"budget_usd": cap, "budget_usd_per_day": cap}}
        assert x.cli_features == () and x.agent.image == "rgym-agent-relivegym.breakout-news-opencode:dev"
        assert {".config/opencode/opencode.json", ".config/opencode/service.json"} <= {
            t.removeprefix("/etc/rgym/seed/home/") for t in seeds}
        assert compose_mod.cli_seed_files(x) == []
        return
    if x.agent.profile != "codex":
        return
    assert x.budgets == {"openai": {"budget_usd": cap, "budget_usd_per_day": cap}}
    files = dict(codex.render_home_files(x.agent, x.world.agent.tools, x.session))
    assert set(files) == {".codex/config.toml"} | {f".codex/m{m}.config.toml" for m in markets}
    assert [p for p, _ in compose_mod.cli_seed_files(x)] == ["/workspace/.codex/config.toml"]    # the sleep tool
    assert x.cli_features == ("sleep_tool",)


def test_the_opencode_config_is_the_codex_config():
    """configs/opencode.yaml is configs/codex.yaml but for the harness, OpenRouter's slug of the same model and
    the budgets' provider."""
    import yaml
    codex_cfg = yaml.safe_load(manifest.task_config(TASK, "codex").read_text())
    oc = yaml.safe_load(manifest.task_config(TASK, "opencode").read_text())
    assert {k: oc["agent"][k] for k in ("harness", "model")} == {"harness": "opencode", "model": "openai/gpt-5.6-luna"}
    oc["agent"].update({k: codex_cfg["agent"][k] for k in ("harness", "model")})
    oc["budgets"] = {"openai": oc["budgets"].pop("openrouter")}
    assert oc == codex_cfg
