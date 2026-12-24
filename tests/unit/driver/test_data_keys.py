"""The two format additions for data: `fetch` in env.yaml (which days of which streams a run needs of an entry
with a layout), and `environments.<env>.data.<entry>` in a run config as `false` (an optional entry left out) or
`{parts: {<part>: true}}` (a part that is off by default switched on). On a made-up environment with a made-up
layout, and on the example task under fixtures/example. No Docker."""

import json
import shutil
from pathlib import Path

import pytest
import yaml

from rgym import manifest
from rgym.driver import artifacts, compose
from rgym.driver.episode import Episode
from rgym.manifest import ManifestError

PRICE_CHECK = Path(__file__).resolve().parent / "fixtures" / "example" / "tasks" / "relivegym" / "price-check"
WINDOW = {"start": "2026-04-27T00:00:00Z", "end": "2026-05-04T00:00:00Z"}
LAYOUT = {"base": ["meta.json"], "day_files": ["<stream>/<YYYYMMDD>.jsonl"]}
FETCH = {"core": {"streams": ["book", "trades"], "from": "start day - 1", "to": "end day"},
         "accounts": {"streams": ["user_fills"], "from": "start day - 7", "to": "last day", "default": False}}
DAYS = [f"202604{d:02d}" for d in range(15, 31)] + [f"202605{d:02d}" for d in range(1, 11)]


def _task(tmp_path, fetch=FETCH):
    """<tmp_path>/tasks/demo/market-watch: one environment `market` with a data entry `world` (a made-up artifact
    of base file and day files, named by its manifest only) fetched by `fetch`, and an optional entry `extra`."""
    d = tmp_path / "tasks" / "demo" / "market-watch"
    env = d / "envs" / "market"
    tree = tmp_path / "world-bytes"
    for p in ["meta.json"] + [f"{s}/{day}.jsonl" for s in ("book", "trades", "user_fills") for day in DAYS]:
        (tree / p).parent.mkdir(parents=True, exist_ok=True)
        (tree / p).write_text(p)
    (env / "artifacts").mkdir(parents=True)
    artifacts.write_manifest(env / "artifacts" / "world.rgym-artifact.json", artifacts.pack(tree))
    (env / "extra.json").write_text("{}\n")
    (env / "env.yaml").write_text(yaml.safe_dump({
        "schema": "rgym/env/v1", "name": "market", "hosts": ["market.example"], "modes": {"sim": "replay"},
        "data": [{"name": "world", "mount": "/data/world", "manifest": "artifacts/world.rgym-artifact.json"},
                 {"name": "extra", "mount": "/data/extra", "manifest": "extra.json", "optional": True}],
        "fetch": {"world": fetch}}, sort_keys=False))
    (d / "task.yaml").write_text(yaml.safe_dump({
        "schema": "rgym/task/v1", "name": "market-watch", "summary": "Watch a market.",
        "world": {"environments": {"market": {"use": "./envs/market"}, "web": {"use": "web"}}, "models": []},
        "grader": None, "variants": {"w1": {"window": dict(WINDOW)}}}, sort_keys=False))
    return d


def _run(task, **keys):
    return {"schema": "rgym/run/v1", "task": str(task), "agent": {"harness": "command"}, **keys}


def _refused(*args, **kw):
    with pytest.raises(ManifestError) as err:
        manifest.load_run(*args, env={}, **kw)
    return "\n".join(getattr(p, "line", str(p)) for p in err.value.errors)


def test_fetch_is_read_with_its_defaults_and_refused_when_malformed(tmp_path):
    x = manifest.load_run(_run(_task(tmp_path)), env={})
    market = x.world.environments[0]
    assert market.spec["fetch"]["world"]["core"] == {**FETCH["core"], "default": True}
    assert market.spec["fetch"]["world"]["accounts"]["default"] is False
    bad = {"core": {"streams": ["book", "trades"], "from": "start day-1", "to": "end day", "default": "yes"},
           "more": {"streams": ["book"], "from": "first day", "to": "last day", "colour": 1},
           "all": {"streams": "*", "from": "first day", "to": "last day"},
           "rest": {"streams": "*", "from": "first day", "to": "last day"},
           "twice": {"streams": ["user_fills", "user_fills"], "from": "first day", "to": "last day"},
           True: {"streams": ["funding"], "from": "first day", "to": "last day"}}
    task = _task(tmp_path / "bad", fetch=bad)
    env_file = task / "envs" / "market" / "env.yaml"
    doc = yaml.safe_load(env_file.read_text())
    doc["fetch"]["nosuch"] = FETCH
    doc["data"].append({"name": "world_days", "mount": "/data/world-days", "manifest": "extra.json"})
    doc["data"].append({"name": "x_y", "mount": "/data/x-y", "manifest": "extra.json"})
    doc["data"].append({"name": "x-y_days", "mount": "/data/x-y-days", "manifest": "extra.json"})
    env_file.write_text(yaml.safe_dump(doc, sort_keys=False))
    said = _refused(_run(task))
    assert "fetch.world.core.from: write 'start day', 'last day', 'end day' or 'first day'" in said
    assert "fetch.world.core.default: must be true or false" in said
    assert "fetch.world.more.streams: 'book' is also in part core" in said
    assert "fetch.world.more: unknown key colour" in said
    assert "fetch.world: \"*\" may be the streams of one part only" in said
    assert "fetch.nosuch: names no data entry of this file" in said
    assert "data[2].name: 'world_days' is refused beside the entry 'world'" in said
    assert "data[4].name: 'x-y_days' is refused beside the entry 'x_y'" in said    # the same variable
    assert "fetch.world.twice.streams: 'user_fills' is listed twice" in said
    assert "fetch.world.True: is not a part name" in said and "quote the part name" in said


def test_a_run_switches_a_part_on_and_leaves_an_optional_entry_out(tmp_path, monkeypatch):
    task = _task(tmp_path)
    plain = manifest.load_run(_run(task), env={})
    asks = {a.key: a for a in plain.data_asks}
    assert list(asks) == ["market.world", "market.extra"] and asks["market.extra"].fetch is None
    m = artifacts.read_manifest(task / "envs" / "market" / "artifacts" / "world.rgym-artifact.json")
    got = asks["market.world"].select(m, LAYOUT)
    assert got["parts"] == {"core": {"first": "2026-04-26", "last": "2026-05-04"}}
    assert asks["market.world"].select(m, None)["whole"]            # no layout: the artifact is given whole
    cfg = _run(task, environments={"market": {"data": {"world": {"parts": {"accounts": True}}, "extra": False}}})
    x = manifest.load_run(cfg, env={})
    assert x.data_parts == {"market.world": {"accounts": True}} and x.data_left_out == ("market.extra",)
    assert [a.key for a in x.data_asks] == ["market.world"] and "extra" not in json.dumps(x.world.environments[0].spec)
    assert any("part accounts of market.world" in w for w in x.warnings)
    on = x.data_asks[0].select(m, LAYOUT)
    assert on["parts"]["accounts"] == {"first": "2026-04-20", "last": "2026-05-03"}
    # the days variable: its name beside the mount's, and its value the selection's parts
    assert (x.data_asks[0].days_var, manifest.data_mount_var("world")) == ("RGYM_DATA_WORLD_DAYS", "RGYM_DATA_WORLD")
    # the effective run config carries both values, and written and read back it is the same run
    assert x.run_config["environments"] == {"market": {"data": {"world": {"parts": {"accounts": True}},
                                                                "extra": False}}}
    assert yaml.safe_load(x.source_text) == x.run_config
    assert manifest.load_run(yaml.safe_load(x.source_text), env={}) == x
    # the run's record names the entry that was left out, beside the entries that are mounted
    monkeypatch.setenv("RGYM_DATA_MARKET_WORLD", str(tmp_path / "world-bytes"))
    monkeypatch.setenv("RGYM_CONFIG_DIR", str(tmp_path / "user"))
    monkeypatch.setattr(compose, "docker_subnets", lambda: [])
    made = Episode.create(cfg, runs_dir=tmp_path / "runs", overrides={"episode": "kept"})
    record = json.loads((made.dir / "episode.json").read_text())
    assert (list(record["data"]), record["data_left_out"], Episode.open(made.dir).data_left_out) == (
        ["market.world"], ["market.extra"], ["market.extra"])


def test_what_a_run_config_may_not_say_of_a_data_entry(tmp_path):
    task = _task(tmp_path)
    said = _refused(_run(task, environments={"market": {"data": {
        "world": {"parts": {"core": True, "nosuch": True, "accounts": "yes"}, "colour": 1}, "extra": True}}}))
    assert "environments.market.data.world.parts.core: part core of market.world is given to every run" in said
    assert "environments.market.data.world.parts.nosuch: fetch.world of environment market declares no such" in said
    assert "environments.market.data.world.parts.accounts: must be true or false" in said
    assert "environments.market.data.world: unknown key colour (known: parts)" in said
    assert "environments.market.data.extra: must be false" in said
    for empty in ({}, {"parts": None}, {"parts": {}}):                  # an empty switch block is refused too
        assert "environments.market.data.world: must be false" in _refused(_run(
            task, environments={"market": {"data": {"world": empty}}}))
    assert "environments.market.data.extra.parts.x: market gives extra whole" in _refused(_run(
        task, environments={"market": {"data": {"extra": {"parts": {"x": True}}}}}))
    # the example task: its candles are not optional, so a run cannot leave them out
    copy = tmp_path / "tasks" / "relivegym" / "price-check"
    shutil.copytree(PRICE_CHECK, copy)
    cfg = yaml.safe_load((copy / "configs" / "codex.yaml").read_text())
    cfg["environments"] = {"exchanges": {"data": {"candles": False}}}
    (copy / "configs" / "left.yaml").write_text(yaml.safe_dump(cfg))
    assert "environments.exchanges.data.candles: only an optional entry can be left out" in _refused(
        copy / "configs" / "left.yaml")


def test_compose_sets_the_days_and_mounts_nothing_for_an_entry_left_out(tmp_path):
    task = _task(tmp_path)
    x = manifest.load_run(_run(task, environments={"market": {"data": {"extra": False}}}), env={})
    folder = tmp_path / "world-bytes"
    days = {"core": {"first": "2026-04-26", "last": "2026-05-04"}}
    env = yaml.safe_load(compose.render(x, 0, "p0", data_paths={"market.world": str(folder)},
                                        data_days={"market.world": days}))["services"]["market"]
    assert json.loads(env["environment"]["RGYM_DATA_WORLD_DAYS"]) == days
    assert env["environment"]["RGYM_DATA_WORLD"] == "/data/world" and "RGYM_DATA_EXTRA" not in env["environment"]
    assert not any(isinstance(v, dict) and v.get("target") == "/data/extra" for v in env["volumes"])
    whole = yaml.safe_load(compose.render(x, 0, "p0", data_paths={"market.world": str(folder)}))
    assert "RGYM_DATA_WORLD_DAYS" not in whole["services"]["market"]["environment"]
