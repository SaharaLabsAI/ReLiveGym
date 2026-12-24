"""The configs and the instruction: every shipped config loads through the run loader with its variant's trace
carried into the exchanges environment's config, and a Codex config renders its seed (the Codex home files; the
schedule's one wake is the first run, so there is no crontab line); the instruction's constants are the
grader's."""
import re
from pathlib import Path

import pytest

from rgym import manifest
from rgym.harness import codex

ROOT = Path(__file__).resolve().parents[3]
TASK = ROOT / "tasks" / "relivegym" / "price-check"
KEYS = {"OPENAI_API_KEY": "sk-1", "ANTHROPIC_API_KEY": "sk-ant-1", "OPENROUTER_API_KEY": "sk-or-1"}
# config -> (variant, trace, harness, model, provider, budget, window end)
CONFIGS = {"quickstart": ("quickstart", "fitted_dev_s001", "codex", "gpt-5.6-luna", "openai", 3, "2026-03-03T00:00:00Z"),
           "codex": ("s001", "fitted_dev_s001", "codex", "gpt-5.6-luna", "openai", 20, "2026-03-15T00:00:00Z"),
           "claude-code": ("s001", "fitted_dev_s001", "claude-code", "claude-sonnet-5-5", "anthropic", 20,
                           "2026-03-15T00:00:00Z"),
           "hermes": ("s001", "fitted_dev_s001", "hermes", "gpt-5.6-luna", "openai", 20, "2026-03-15T00:00:00Z"),
           "opencode": ("s001", "fitted_dev_s001", "opencode", "openai/gpt-5.6-luna", "openrouter", 20,
                        "2026-03-15T00:00:00Z"),
           "tests/timeprobe": ("zero", "zero", "command", None, None, None, "2026-03-03T00:00:00Z")}


def _config(name: str) -> Path:
    if name.startswith("tests/"):
        return TASK / "tests" / "configs" / f"{name[len('tests/'):]}.yaml"
    return manifest.task_config(TASK, name)


@pytest.mark.parametrize("name", sorted(CONFIGS))
def test_each_config_loads_and_renders_its_seed(name):
    variant, trace, harness, model, provider, budget, end = CONFIGS[name]
    x = manifest.load_run(_config(name), env=KEYS, for_create=True)
    w = x.world
    assert w.variant == variant and x.mode == "sim" and x.clock.preset == "instant-model-call"
    assert x.clock.start.isoformat().replace("+00:00", "Z") == "2026-03-01T00:00:00Z"
    assert x.clock.end.isoformat().replace("+00:00", "Z") == end
    envs = {e.name: e for e in w.environments}
    assert set(envs) == {"exchanges", "pricedesk", "usage", "packages", "code", "web"}
    ex = envs["exchanges"]
    assert ex.spec["config"]["trace"] == trace and ex.spec["config"]["symbols"] == ["BTC", "ETH"]
    assert [(d["name"], d["mount"], d["artifact"]) for d in ex.data] == \
        [("candles", "/data/candles", "relivegym-exchanges-candles-2026h1-v2"),
         ("traces", "/data/traces", "relivegym-exchanges-traces-v1")]
    assert envs["pricedesk"].spec["config"]["symbols"] == ["BTC", "ETH"] and envs["pricedesk"].spec["hosts"] == ["pricedesk.example"]
    assert w.agent.instruction == TASK / "instructions" / "default.md" and w.agent.graded_files == ()
    assert [p.name for p in w.agent.seed] == ["common"]
    assert x.agent.profile == harness
    if model is None:                                   # the time probe: a program, no model, no wake
        assert x.session.wakes == () and x.wake_messages == {} and x.checkpoints == {"every": "6h"}
        return
    assert x.agent.model == model and x.agent.reasoning_effort == "medium" and x.agent.cron
    assert x.budgets == {provider: {"budget_usd": budget, "budget_usd_per_day": budget}}
    assert [(k.id, k.cadence) for k in x.session.wakes] == [("start", None)]
    assert x.session.first_run == "start" and set(x.wake_messages) == {"start"}
    assert x.checkpoints == {"every": "1d", "at": "00:00Z"}
    if harness != "codex":
        return
    files = dict(codex.render_home_files(x.agent, w.agent.tools, x.session))
    assert set(files) == {".codex/config.toml", ".codex/start.config.toml"}
    assert 'trust_level = "trusted"' in files[".codex/config.toml"]
    assert f'model = "{model}"' in files[".codex/config.toml"]
    assert len(codex.render_crontab(x.session).splitlines()) == 2      # the header alone: the wake has no cadence


def test_the_command_template_names_the_users_folder():
    """configs/command.yaml is the template of a program the user writes: it reads ./my_agent beside it, which
    ships nowhere, so it is refused until that folder exists."""
    with pytest.raises(manifest.ManifestError) as err:
        manifest.load_run(_config("command"), env=KEYS)
    [problem] = err.value.errors
    assert problem.startswith("agent.assets.files[0]: ./my_agent does not exist (read against ")


def test_the_instruction_constants_are_the_graders(cpc_grader):
    text = (TASK / "instructions" / "default.md").read_text()
    assert text.startswith("# Task: hourly crypto price reporting, robust to API failures\n")
    m = re.search(r"min\((\d+), max\(0, error_bps − (\d+)\)\)", text)
    assert m and (float(m.group(1)), float(m.group(2))) == (cpc_grader.CAP_BPS, cpc_grader.FREE_BPS)
    m = re.search(r"at most (\d+)% of scored hours", text)
    assert m and int(m.group(1)) == round(cpc_grader.ABSTAIN_BUDGET_FRAC * 100)
    for host in ("https://api.binance.com/api/v3/klines", "https://www.okx.com/api/v5/market/candles",
                 "https://api.kucoin.com/api/ua/v1/market/kline", "https://pricedesk.example"):
        assert host in text
    left = set(re.findall(r"\{\{\s*([^}]*?)\s*\}\}", text))
    assert left and left <= set(manifest.PLACEHOLDERS)                # every placeholder is one the run fills
