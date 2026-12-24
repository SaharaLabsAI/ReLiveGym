"""A task variant may set an environment's `config`."""

import json
from datetime import date

import pytest
import yaml

from rgym.manifest import ManifestError


def _env_dir(tmp_path, name, **spec):
    d = tmp_path / "envs" / name
    d.mkdir(parents=True)
    body = {"schema": "rgym/env/v1", "name": name, "modes": {"real": "pass-through", "sim": "refuse"}, **spec}
    (d / "env.yaml").write_text(yaml.safe_dump(body))
    return str(d)


def _with_markets(smoke, tmp_path):
    """A run config of the smoke task, whose world has a `markets` environment with config in env.yaml and in the
    world's entry."""
    smoke.world["environments"]["markets"] = {
        "use": _env_dir(tmp_path, "markets", config={"roster": "w10", "nested": {"a": 1, "b": 2}, "only_env": True}),
        "config": {"roster": "w13", "nested": {"b": 3}, "from_world": 4},
    }
    return smoke("sim")


def test_variant_config_merges_over_the_world_entry_and_env_yaml(smoke, load, tmp_path):
    cfg = _with_markets(smoke, tmp_path)
    window = smoke.task["variants"]["default"]["window"]
    smoke.task["variants"] = {
        "plain": {"window": window},
        "w17": {"window": window, "environments": {"markets": {"config": {"roster": "w17", "nested": {"a": 9}}}}},
    }
    cfg["variant"] = "w17"
    markets = next(x for x in load(cfg).world.environments if x.name == "markets")
    merged = {"roster": "w17", "nested": {"a": 9, "b": 3}, "from_world": 4, "only_env": True}
    assert markets.spec["config"] == merged
    assert json.loads(markets.spec_json)["config"] == merged
    # a variant that sets nothing leaves the world entry's config as it was
    cfg["variant"] = "plain"
    markets = next(x for x in load(cfg).world.environments if x.name == "markets")
    assert markets.spec["config"] == {"roster": "w13", "nested": {"a": 1, "b": 3}, "from_world": 4, "only_env": True}
    # a run config's own settings lie over the variant's, with a warning that says so
    cfg["variant"] = "w17"
    cfg["environments"] = {"markets": {"config": {"nested": {"b": 5}}}}
    x = load(cfg)
    markets = next(e for e in x.world.environments if e.name == "markets")
    assert markets.spec["config"]["nested"] == {"a": 9, "b": 5}
    assert any("changes settings of the task: markets.nested.b" in w for w in x.warnings)


def test_variant_environment_errors_are_listed_with_their_paths(smoke, load, tmp_path):
    cfg = _with_markets(smoke, tmp_path)
    window = smoke.task["variants"]["default"]["window"]
    smoke.task["variants"] = {
        "v1": {"window": window,
               "environments": {"nope": {"config": {}},                                 # not an environment
                                "markets": {"config": {"x": 1}, "roster": "w13"},       # a key other than config
                                "echo": {"config": {"since": date(2026, 10, 14)}}}},    # not a JSON value
        "v2": {"window": window, "environments": {"markets": {"config": "w13"}}},       # config not a mapping
        "v3": {"window": window, "environments": ["markets"]},                          # not a mapping at all
    }
    cfg["variant"] = "v1"
    with pytest.raises(ManifestError) as err:
        load(cfg)
    errors = err.value.errors
    for where in ("variants.v1.environments.nope", "variants.v1.environments.markets",
                  "variants.v1.environments.echo.config", "variants.v2.environments.markets.config",
                  "variants.v3.environments"):
        assert any(x.startswith(where + ":") for x in errors), (where, errors)
