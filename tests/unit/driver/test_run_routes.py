"""A run's providers and what its harness must support, and its harness features, on runs of the time-smoke probe
whose task also lists the openrouter preset."""

import pytest
import yaml

from rgym import manifest
from rgym.manifest import ManifestError
from rgym.harness import codex

KEYS = {"OPENAI_API_KEY": "sk-1", "OPENROUTER_API_KEY": "sk-or-1"}


def _two_providers(smoke, model="rgym-mock", harness="command", **agent):
    """A run of the smoke task, whose world has the mock provider (with a key) and the openrouter preset."""
    smoke.world["models"] = ["mock", "openrouter"]
    smoke.world["providers"]["mock"]["key"] = {"env": "OPENAI_API_KEY"}
    cfg = smoke("sim")
    cfg["agent"].update(model=model, harness=harness, **agent)
    cfg["budgets"] = {}
    return cfg


def _errors(load, cfg, env=KEYS):
    with pytest.raises(ManifestError) as e:
        load(cfg, env=env)
    return e.value.errors


def test_the_gate_gets_the_providers_that_price_the_runs_models(smoke, load):
    x = load(_two_providers(smoke), env={"OPENAI_API_KEY": "sk-1"})    # the other provider's key: not needed
    assert [r.id for r in x.world.routes] == ["mock"] and x.key_envs == ("OPENAI_API_KEY",)
    assert [r["id"] for r in yaml.safe_load(manifest.render_gate_yaml(x, 0))["routes"]] == ["mock"]
    assert x.agent.route_host == "api.openai.com"
    y = load(_two_providers(smoke, "openai/gpt-5.6-luna"), env=KEYS)
    assert [r.id for r in y.world.routes] == ["openrouter"] and y.agent.route_host == "openrouter.ai"
    assert any("OPENROUTER_API_KEY is not set" in e         # the kept provider's key is checked
               for e in _errors(load, _two_providers(smoke, "openai/gpt-5.6-luna"), {"OPENAI_API_KEY": "x"}))
    cfg = _two_providers(smoke)
    cfg["budgets"] = {"openrouter": {"budget_usd": 1}}                     # a provider the run does not keep
    assert any(e.startswith("budgets.openrouter:") for e in _errors(load, cfg))
    # a run that names no model keeps every provider it has a key for
    cfg = _two_providers(smoke)
    del cfg["agent"]["model"]
    assert [r.id for r in load(cfg, env=KEYS).world.routes] == ["mock", "openrouter"]


def test_a_model_priced_on_two_providers_needs_agent_provider(smoke, load):
    cfg = _two_providers(smoke, "openai/gpt-5.6-luna")
    smoke.world["providers"]["mock"]["prices"]["openai/gpt-5.6-luna"] = {"input": 1, "cached_input": 0.1, "output": 2}
    assert any(e.startswith("agent.model:") and "agent.provider" in e for e in _errors(load, cfg))
    cfg["agent"]["provider"] = "openrouter"
    x = load(cfg, env=KEYS)
    assert [r.id for r in x.world.routes] == ["openrouter"] and x.agent.route_host == "openrouter.ai"
    cfg["agent"]["provider"] = "nosuch"
    assert any(e.startswith("agent.provider:") for e in _errors(load, cfg))


def test_the_harness_checks_effort_and_provider(smoke, load, monkeypatch):
    cfg = _two_providers(smoke, "openai/gpt-5.6-luna", harness="codex")
    errs = _errors(load, cfg)
    assert any(e.startswith("agent.harness:") and "codex" in e and "openrouter" in e for e in errs), errs
    monkeypatch.setattr(codex, "validate_effort", lambda effort: None if effort == "medium" else f"no {effort}")
    cfg = _two_providers(smoke, harness="codex", effort="ultra")
    assert any(e.startswith("agent.effort:") for e in _errors(load, cfg))
    cfg["agent"]["effort"] = "medium"
    assert load(cfg, env=KEYS).agent.route_host == "api.openai.com"


def test_features_of_the_task_the_variant_and_the_run(smoke, load):
    """The run config's list replaces the variant's, which replaces the task's; a name the harness lacks is
    refused, with the names it has."""
    smoke.task["assets"] = {"features": {"codex": ["sleep_tool"]}}
    cfg = smoke.codex("sim")
    assert load(cfg).cli_features == ("sleep_tool",)
    window = smoke.task["variants"]["default"]["window"]
    smoke.task["variants"] = {"plain": {"window": window, "assets": {"features": {"codex": []}}},
                              "same": {"window": window}}
    cfg["variant"] = "plain"
    assert load(cfg).cli_features == ()
    cfg["variant"] = "same"
    assert load(cfg).cli_features == ("sleep_tool",)
    cfg["agent"]["features"] = []
    assert load(cfg).cli_features == ()
    cfg["agent"]["features"] = ["sleep_plugin"]
    with pytest.raises(ManifestError, match=r"agent.features: harness codex has no feature sleep_plugin \(it has "):
        load(cfg)
    plain = smoke("sim")                                    # the user's program: the task's codex list is not its own
    plain["variant"] = "same"
    assert load(plain).cli_features == ()
    plain["agent"]["features"] = ["sleep_tool"]
    with pytest.raises(ManifestError, match="agent.features"):
        load(plain)
