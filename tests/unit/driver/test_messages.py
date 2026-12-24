"""What a load says when a file is wrong: each problem with its place and its file, an unknown key with the keys
its level accepts, the `schema` line, and the parsers under the places and names of rgym's own formats."""

import re

import pytest

from rgym import manifest
from rgym.manifest import ManifestError

AGENT = manifest.Agent(id="a0", image="rgym-agent-codex:dev", cron=True, profile="codex")


def test_an_unknown_key_names_the_key_the_file_and_the_keys_its_level_accepts(tmp_path, smoke, load):
    file = tmp_path / "task.yaml"
    e = manifest._Errors(file)
    manifest._mapping({"use": "web", "env": "web"}, "world.environments.web", ("use", "hosts", "config"), e)
    e.add("variants.w10.window.end", "must be later than window.start")
    with pytest.raises(ManifestError) as err:
        e.check()
    first = err.value.errors[0]
    assert first.split(":")[0] == "world.environments.web" and first.file == str(file)
    assert "unknown key env" in first and "use, hosts, config" in first
    assert err.value.files == (str(file),)
    report = str(err.value).splitlines()                     # the file once, then one line per problem
    assert str(file) in report[0] and [x.split(":")[0] for x in report[1:]] == [
        "  - world.environments.web", "  - variants.w10.window.end"]
    cfg = smoke("sim")                                       # a load that reads no file: the problems alone
    cfg["agent"]["colour"] = "red"
    with pytest.raises(ManifestError) as err:
        load(cfg)
    assert str(err.value).startswith("agent: unknown key colour (known: ") and err.value.files == ()


def test_what_is_wrong_in_an_environment_s_own_file_is_reported_under_that_file(tmp_path):
    d = tmp_path / "envs" / "desk"
    d.mkdir(parents=True)
    (d / "env.yaml").write_text("schema: rgym/env/v1\nname: counter\nmodes: {real: pass-through, sim: refuse}\n"
                                "colour: red\n")
    task, env = str(tmp_path / "task.yaml"), str((d / "env.yaml").resolve())
    e = manifest._Errors(task)
    manifest._world_env("market", {"use": str(d)}, tmp_path, "nginx", e)
    found = {(p.file, p.split(":")[0]): str(p) for p in e.items}
    assert set(found) == {(env, "name"), (env, "unknown key colour (known"), (task, "world.environments.market")}
    assert "counter" in found[env, "name"] and "desk" in found[env, "name"]
    assert "desk" in found[task, "world.environments.market"]
    e = manifest._Errors()                                   # with no file, the place says whose env.yaml it is
    manifest._world_env("market", {"use": str(d)}, tmp_path, "nginx", e)
    assert "world.environments.market(env.yaml).name" in [p.split(":")[0] for p in e.items]
    assert all(p.file is None for p in e.items)


def test_the_schema_line_is_required_is_the_file_s_own_kind_and_is_not_newer():
    def read(raw, **kw):
        e = manifest._Errors("task.yaml")
        return manifest._schema(raw, "task", e, **kw), " | ".join(e.items)
    assert read({"schema": "rgym/task/v1", "name": "t"}) == (True, "")
    ok, missing = read({"name": "t"})
    assert not ok and missing.startswith("schema: ") and "rgym/task/v1" in missing
    ok, other = read({"schema": "rgym/env/v1"})
    assert not ok and "an environment file" in other and "rgym/task/v1" in other
    ok, newer = read({"schema": "rgym/task/v2"})
    assert not ok and "newer" in newer and manifest.UPGRADE_COMMAND in newer and manifest.rgym_version() in newer
    ok, packaged = read({"schema": "rgym/task/v2"}, package=("some-content", "0.2.0"))
    assert not ok and "some-content 0.2.0" in packaged and manifest.UPGRADE_COMMAND not in packaged
    assert not read({"schema": "rgym/task/latest"})[0] and not read(["schema"])[0]


def test_the_parsers_read_a_run_config_s_blocks_under_their_own_names():
    e = manifest._Errors()
    clock = manifest._clock({"preset": "instant-model-call"}, "sim", e, None,
                            window={"start": "2026-03-01T00:00:00Z", "end": "+2d"})
    agent = manifest._agent({"harness": "codex", "model": "m", "effort": "low", "provider": "openai",
                             "features": ["sleep_tool"], "schedule": None}, e, also=("schedule", "assets"))
    schedule = manifest._session({"first_run": "setup", "wakes": [
        {"id": "setup", "limit": "window"}, {"id": "hourly", "cron": "5 * * * *", "effort": "high"}]}, agent, e, clock)
    assert not e.items, e.items
    assert (clock.end - clock.start).days == 2 and clock.preset == "instant-model-call"
    assert (agent.id, agent.cron, agent.image, agent.profile) == ("a0", True, "", "codex")
    assert (agent.reasoning_effort, agent.route, agent.cli_features) == ("low", "openai", ("sleep_tool",))
    assert (schedule.policy, schedule.crontab, schedule.first_run) == ("cron", "seeded", "setup")
    setup, hourly = schedule.wakes
    assert setup.limit_s == 2 * 86400 and (hourly.cadence, hourly.reasoning_effort) == ("5 * * * *", "high")
    # nothing to install without a wake that has `cron`; each wake's own folder with workdir_crontabs
    first_only = manifest._session({"first_run": "setup", "wakes": [{"id": "setup", "limit": "1h"}]}, agent, e)
    folders = manifest._session({"workdir_crontabs": True, "first_run": ["a"], "wakes": [
        {"id": "a", "limit": "1h", "workdir": "/workspace/a"}]}, agent, e)
    assert (first_only.crontab, folders.crontab) == ("none", "per_workdir") and not e.items


def test_the_parsers_report_under_the_place_they_are_called_from():
    e = manifest._Errors()
    manifest._clock({"k": [1, 2]}, "sim", e, None, where="defaults.clock", window_where="variants.w10.window",
                    window={"start": "2026-03-02T00:00:00Z", "end": "2026-03-01T00:00:00Z"})
    manifest._agent({"harness": "claude", "profile": "codex"}, e)      # no harness's name, and a key of no format
    manifest._session({"policy": "cron", "first_run": "next_slot", "thread": "last", "wakes": [
        {"id": "a", "cadence": "0 * * * *"}, {"id": "b", "limit": "1h"}]}, AGENT, e, where="defaults.schedule")
    manifest._budgets({"openai": {"total_usd": 3}}, e)
    manifest._world_agent({"files": ["trees/common"], "seed": []}, None, e)
    manifest._variants({"w10": {"assets": {"instruction": 3}, "window": {}}}, None, set(), e)
    places = [m.split(":")[0] for m in e.items]
    for place in ("variants.w10.window.end", "defaults.clock.k", "agent.harness", "agent",
                  "defaults.schedule", "defaults.schedule.first_run", "defaults.schedule.wakes[0]",
                  "defaults.schedule.wakes[1]", "defaults.schedule.thread", "budgets.openai", "assets.files[0]",
                  "assets", "variants.w10.assets.instruction"):
        assert place in places, (place, e.items)
    text = "\n".join(e.items)
    assert "must be later than window.start" in text                    # the other key, by its short name
    assert "unknown key profile" in text and "unknown key policy" in text and "unknown key cadence" in text
    said = "\n".join(m for m in e.items if "unknown key" not in m)        # but for a key as the file wrote it
    assert not re.search(r"\b(arm|episode|profile|session|cadence)\b", said), said
