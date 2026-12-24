"""A run config (schema rgym/run/v1) loaded over its task: what load_run gives for the configs of the example task
under fixtures/example, how the layers combine, which providers a run keeps and what budget each gets, the run's
name, the effective run config a run directory keeps as run.yaml, and the one reader of that file. Small folders;
no Docker."""

import re
import shutil
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from rgym import harness, manifest, roots, runfile
from rgym.driver import compose
from rgym.driver import compose as compose_mod
from rgym.driver import episode as episode_mod
from rgym.driver import run as run_mod
from rgym.driver import summary
from rgym.driver.episode import Episode, EpisodeError
from rgym.manifest import ManifestError
from rgym.viewer.index import Record

EXAMPLE = Path(__file__).resolve().parent / "fixtures" / "example"
PRICE_CHECK = EXAMPLE / "tasks" / "relivegym" / "price-check"
KEY_LIST = Path(__file__).resolve().parent / "fixtures" / "schema_keys.yaml"
KEYS = {"OPENAI_API_KEY": "sk-1", "ANTHROPIC_API_KEY": "sk-2", "OPENROUTER_API_KEY": "sk-3"}
NOW = datetime(2026, 12, 5, 14, 12, 30, tzinfo=timezone.utc)
MINUTE = f"{NOW:%Y%m%d-%H%M}"           # how a run's name states the minute it was made in
WINDOW = {"start": "2026-03-01T00:00:00Z", "end": "+2d"}


def _task(tmp_path, **keys):
    """A small task of its own with no data, <tmp_path>/tasks/demo/desk-watch: one environment of the task's and
    rgym's `web`, two providers, an instruction, a wake message, a default schedule of one wake, and a second
    variant with defaults of its own. `keys` replace top-level keys of its task.yaml."""
    d = tmp_path / "tasks" / "demo" / "desk-watch"
    (d / "envs" / "desk").mkdir(parents=True)
    (d / "envs" / "desk" / "env.yaml").write_text(yaml.safe_dump({
        "schema": "rgym/env/v1", "name": "desk", "hosts": ["desk.example"],
        "modes": {"sim": "authored", "real": "authored"}, "config": {"roster": "none", "limits": {"rows": 10}}}))
    for name, text in (("instructions/default.md", "Watch the desk until {{window.end}}. You may spend {{budget_usd}}"
                                                  " ({{prices}}). Start a session with {{run}}.\n"),
                       ("wakes/setup.md", "This is the first run.\n")):
        (d / name).parent.mkdir(exist_ok=True)
        (d / name).write_text(text)
    (d / "configs").mkdir()
    doc = {"schema": "rgym/task/v1", "name": "desk-watch", "summary": "Watch a desk.",
           "world": {"environments": {"desk": {"use": "./envs/desk"}, "web": {"use": "web"}},
                     "models": ["openai", "anthropic"]},
           "assets": {"instruction": "instructions/default.md", "wake_messages": {"setup": "wakes/setup.md"}},
           "grader": None,
           "variants": {"w1": {"window": dict(WINDOW)},
                        "long": {"window": {"start": WINDOW["start"], "end": "+14d"},
                                 "defaults": {"budget_usd": 20, "clock": {"short_wait_ms": 50},
                                              "limits": {"cpus": 2}}}},
           "defaults": {"variant": "w1", "budget_usd": 3, "budget_usd_per_day": 3,
                        "schedule": {"first_run": "setup", "wakes": [{"id": "setup", "limit": "window"}]},
                        "clock": {"preset": "instant-model-call", "coalesce_short_ms": 5000},
                        "checkpoints": {"every": "1d"}}}
    (d / "task.yaml").write_text(yaml.safe_dump({**doc, **keys}, sort_keys=False))
    return d


def _config(folder, file="codex", /, **keys):
    """A config of the task in `folder`, configs/<file>.yaml: Codex with a model of the openai provider, and
    `keys`."""
    doc = {"schema": "rgym/run/v1", "agent": {"harness": "codex", "model": "gpt-5.6-luna"}, **keys}
    f = folder / "configs" / f"{file}.yaml"
    f.write_text(yaml.safe_dump(doc, sort_keys=False))
    return f


def _refused(*args, **kw):
    """The problems a load_run refuses with, one per line."""
    with pytest.raises(ManifestError) as err:
        manifest.load_run(*args, **{"env": KEYS, **kw})
    return "\n".join(getattr(p, "line", str(p)) for p in err.value.errors)


# ------------------------------------------------------------------ the example task's configs
def test_every_config_of_the_example_task_loads_as_the_run_it_declares(tmp_path):
    configs = {**manifest.task_configs(PRICE_CHECK), "timeprobe": PRICE_CHECK / "tests/configs/timeprobe.yaml"}
    assert list(configs) == ["claude-code", "codex", "command", "hermes", "opencode", "quickstart", "timeprobe"]
    runs = {name: manifest.load_run(f, env=KEYS) for name, f in configs.items() if name != "command"}
    said = {n: (x.variant, x.agent.profile, x.agent.model, [r.id for r in x.world.routes]) for n, x in runs.items()}
    assert said == {
        "claude-code": ("s001", "claude-code", "claude-sonnet-5-5", ["anthropic"]),
        "codex": ("s001", "codex", "gpt-5.6-luna", ["openai"]),
        "hermes": ("s001", "hermes", "gpt-5.6-luna", ["openai"]),
        "opencode": ("s001", "opencode", "openai/gpt-5.6-luna", ["openrouter"]),
        "quickstart": ("quickstart", "codex", "gpt-5.6-luna", ["openai"]),
        "timeprobe": ("zero", "command", None, ["openai", "anthropic", "openrouter"])}
    codex, probe = runs["codex"], runs["timeprobe"]
    # the task's layer for the harness, its features for it, its default schedule, the config's budget
    assert codex.agent.image == "rgym-agent-relivegym.price-check-codex:dev" and codex.cli_features == ("sleep_tool",)
    assert runs["claude-code"].cli_features == () and codex.world.routes[0].llm.budget_usd == 20
    assert [w.id for w in codex.session.wakes] == ["start"] and codex.session.first_run == "start"
    assert codex.checkpoints == {"every": "1d", "at": "00:00Z"} and "{{" not in codex.instruction
    assert (codex.clock.end - codex.clock.start).days == 14 and manifest.clock_rates(codex.clock)[1] == manifest.CREEP
    # the user's own program: no wake of the task's, the layer on the agent base, the config's own checkpoints
    assert probe.session == manifest.Session() and probe.checkpoints == {"every": "6h"}
    assert probe.agent.image == "rgym-agent-relivegym.price-check-command:dev" and probe.clock.coalesce_short_ms == 0
    assert probe.agent.firing_root == "program" and compose.detector_env(probe)["RGYM_FIRING_ROOT"] == "program"
    assert "<command that starts your agent>" in probe.instruction and "$3" in probe.instruction
    # the template names a file tree its user makes: refused with the folder it was looked for in, until it exists
    said = _refused(configs["command"])
    assert "agent.assets.files[0]: ./my_agent does not exist (read against" in said and "configs)" in said
    copy = tmp_path / "tasks" / "relivegym" / "price-check"
    shutil.copytree(PRICE_CHECK, copy)
    (copy / "configs" / "my_agent" / "workspace").mkdir(parents=True)
    own = manifest.load_run(copy / "configs" / "command.yaml", env={"OPENAI_API_KEY": "sk-1"})
    assert own.session.wakes == () and len(own.session.start) == len(own.session.crontab_extra) == 1
    assert own.world.agent.seed[-1] == copy / "configs" / "my_agent" and [r.id for r in own.world.routes] == ["openai"]
    schedule = manifest.resolve_schedule(own)
    assert (schedule.harness, schedule.start[0].wake, schedule.crontab[0].wake) == ("command", None, None)


def test_a_task_runs_by_name_and_the_effective_run_config_says_all_of_it(monkeypatch):
    monkeypatch.chdir(EXAMPLE)                  # the fixture's tasks/ folder is where the name is looked for
    assert manifest.find_task("relivegym/price-check") == PRICE_CHECK / "task.yaml"
    src = manifest.run_target("relivegym/price-check", harness="codex")
    x = manifest.load_run(src, {"harness": "codex", "model": "gpt-5.6-luna"}, env=KEYS)
    cfg = x.run_config
    assert list(cfg) == ["schema", "name", "task", "task_path", "variant", "mode", "window", "clock", "agent",
                         "environments", "budgets", "writes", "checkpoints", "providers", "limits"]
    assert (cfg["name"], cfg["task"], cfg["task_path"], cfg["variant"], cfg["mode"]) == (
        "price-check", "relivegym/price-check", str(PRICE_CHECK), "quickstart", "sim")
    assert cfg["window"] == {"start": "2026-03-01T00:00:00Z", "end": "2026-03-03T00:00:00Z"}
    assert cfg["clock"] == {"preset": "instant-model-call", "rate_tools": [1, 1], "rate_model": [1, 1000000],
                            "short_wait_ms": 100, "coalesce_short_ms": 5000, "at_end": "end"}
    agent = dict(cfg["agent"])
    assert agent.pop("schedule") == {
        "first_run": ["start"],
        "wakes": [{"id": "start", "cron": None, "limit": "window", "message": "start", "message_file": None,
                   "model": None, "effort": None, "workdir": "/workspace", "instruction": None}],
        "start": [], "crontab": [], "restart": [], "thread": "fresh", "restart_wake": None,
        "workdir_crontabs": False}
    assert agent == {"harness": "codex", "model": "gpt-5.6-luna", "effort": None, "provider": "openai",
                     "features": ["sleep_tool"], "image": "rgym-agent-relivegym.price-check-codex:dev", "id": "a0",
                     "hostname": "devbox", "cron": True,
                     "assets": {"instruction": None, "files": [], "wake_messages": {}, "digest": None}}
    assert (cfg["environments"], cfg["writes"], cfg["checkpoints"]) == ({}, {}, {"every": "1d", "at": "00:00Z"})
    assert cfg["budgets"] == {"openai": {"budget_usd": 3, "budget_usd_per_day": 3}}
    assert cfg["limits"] == {"cpus": None, "memory": None, "pids": None}
    # the one provider the run keeps, whole: the key's name and never its value
    assert list(cfg["providers"]) == ["openai"] and cfg["providers"]["openai"]["target"] == "https://api.openai.com"
    assert cfg["providers"]["openai"]["key"] == {"env": "OPENAI_API_KEY", "scheme": "bearer"}
    assert "gpt-5.6-luna" in cfg["providers"]["openai"]["prices"] and "sk-1" not in x.source_text
    # it is a run config: read again it is the same run, as text and as a mapping
    assert manifest.load_run(cfg, env=KEYS) == x and manifest.load_run(yaml.safe_load(x.source_text), env=KEYS) == x
    # the shipped config is the same run with an effort; a task with no default config says which it ships
    quick = manifest.load_run(manifest.run_target("./tasks/relivegym/price-check", config="quickstart"), env=KEYS)
    assert quick.run_config == {**cfg, "agent": {**cfg["agent"], "effort": "medium"}}
    with pytest.raises(ManifestError, match=r"name a harness \(--harness\) or one of its configs \(--config "
                                            r"claude-code, codex, command, hermes, opencode, quickstart\)"):
        manifest.run_target("relivegym/price-check")
    with pytest.raises(ManifestError, match="no task relivegym/nosuch"):
        manifest.run_target("relivegym/nosuch", harness="codex")


def test_a_task_s_default_config_and_a_task_with_no_instruction_for_a_harness(tmp_path):
    # a task that names a default config is run as that config when neither a harness nor a config is given
    with_default = _task(tmp_path / "a")
    _config(with_default)
    doc = yaml.safe_load((with_default / "task.yaml").read_text())
    doc["defaults"]["run_config"] = "codex"
    (with_default / "task.yaml").write_text(yaml.safe_dump(doc, sort_keys=False))
    assert manifest.run_target(str(with_default)) == with_default / "configs" / "codex.yaml"
    assert manifest.run_target(str(with_default), harness="hermes")["task_path"] == str(with_default)
    with pytest.raises(ManifestError, match="has no config nightly .* it has codex"):
        manifest.run_target(str(with_default), config="nightly")
    with pytest.raises(ManifestError, match="--config codex names a config of a task"):
        manifest.run_target(str(with_default / "configs" / "codex.yaml"), config="codex")
    # by name under a harness, a task whose instruction is in its configs alone is refused with their names
    bare = _task(tmp_path / "b", assets={"wake_messages": {"setup": "wakes/setup.md"}})
    _config(bare, "builder", agent={"harness": "codex", "model": "gpt-5.6-luna",
                                    "assets": {"instruction": "task:instructions/default.md"}})
    _config(bare, "named", task="demo/desk-watch")      # it does not load (a config in a task's folder names no
    by_name = manifest.run_target(str(bare), harness="codex")       # task), so it is not offered
    said = _refused(by_name, {"harness": "codex", "model": "gpt-5.6-luna"})
    assert ("task demo/desk-watch has no instruction for a harness; run one of its configs: "
            "rgym run demo/desk-watch --config builder") in said and "--config named" not in said
    assert manifest.load_run(bare / "configs" / "builder.yaml", env=KEYS).instruction.startswith("Watch the desk")
    assert manifest.load_run(by_name, {"harness": "command"}, env={}).instruction is None     # a program needs none


def test_the_key_tables_of_a_run_config_are_the_key_list_s():
    run = yaml.safe_load(KEY_LIST.read_text())["rgym/run/v1"]
    tables = {"top": manifest.RUN_KEYS, "window": manifest.WINDOW_KEYS, "clock": manifest.CLOCK_KEYS,
              "agent": manifest.RUN_AGENT_KEYS, "agent.assets": manifest.RUN_ASSETS_KEYS,
              "environments.<name>": manifest.RUN_ENV_KEYS, "budgets.<name>": manifest.BUDGET_KEYS,
              "environments.<name>.data.<name>": manifest.RUN_DATA_KEYS,
              "limits": compose.LIMIT_KEYS}
    assert {level: list(table) for level, table in tables.items()} == {level: run[level] for level in tables}
    # the harnesses a run config names: the four that drive a model, and the user's own program
    assert set(harness.NAMES) == {"codex", "claude-code", "opencode", "hermes", "command"}
    assert set(manifest._wake_harnesses()) == set(harness.NAMES) - {"command"}


# ------------------------------------------------------------------ the layers
def test_a_flag_lies_over_the_config_over_the_variant_over_the_task(tmp_path):
    task = _task(tmp_path)
    plain = manifest.load_run(_config(task), env=KEYS)
    assert (plain.variant, plain.budgets["openai"], plain.limits) == (
        "w1", {"budget_usd": 3, "budget_usd_per_day": 3}, None)
    # the variant's defaults over the task's, and the config over both: each budget key and each clock key alone
    f = _config(task, "long", variant="long", clock={"coalesce_short_ms": 0, "rate_model": [1, 2]},
                budgets={"openai": {"budget_usd_per_day": 7}}, limits={"memory": "4g"})
    long = manifest.load_run(f, env=KEYS)
    assert long.budgets["openai"] == {"budget_usd": 20, "budget_usd_per_day": 7}
    assert (long.clock.preset, long.clock.short_wait_ms, long.clock.coalesce_short_ms, long.clock.rate_model) == (
        "instant-model-call", 50, 0, (1, 2))
    assert long.limits == {"memory": "4g"} and (long.clock.end - long.clock.start).days == 14
    # a flag over the config: the variant and what follows from it, the budget of every provider, the clock
    flagged = manifest.load_run(f, {"variant": "w1", "budget": 5, "preset": "frozen", "at_end": "pause",
                                    "limits": "cpus=4", "model": "gpt-5.6-terra", "effort": "low"}, env=KEYS)
    assert flagged.variant == "w1" and (flagged.clock.end - flagged.clock.start).days == 2
    assert flagged.budgets["openai"] == {"budget_usd": 5, "budget_usd_per_day": 5} and flagged.limits == {"cpus": 4.0}
    # a layer that sets the preset drops the rates of the layers below; the other keys stay
    assert (flagged.clock.preset, flagged.clock.rate_model, flagged.clock.at_end) == ("frozen", manifest.CREEP, "pause")
    assert (flagged.clock.short_wait_ms, flagged.clock.coalesce_short_ms) == (100, 0)
    assert (flagged.agent.model, flagged.agent.reasoning_effort) == ("gpt-5.6-terra", "low")
    with pytest.raises(ValueError, match="unknown flag"):
        manifest.load_run(f, {"name": "x"}, env=KEYS)


def test_a_budget_key_written_null_is_given_by_the_layers_below(tmp_path):
    task = _task(tmp_path / "a")        # the task gives 3 and 3 a day, its variant `long` a total of 20
    x = manifest.load_run(_config(task, "nulls", variant="long", budgets={
        "openai": {"budget_usd": None, "budget_usd_per_day": None}, "anthropic": None}), env=KEYS)
    assert x.budgets == {"openai": {"budget_usd": 20, "budget_usd_per_day": 3}}
    # the effective run config writes null only where no layer gives a value, so it reads back as the same run
    bare = _task(tmp_path / "b", defaults={"variant": "w1", "budget_usd": 3})
    y = manifest.load_run(_config(bare), env=KEYS)
    assert y.run_config["budgets"] == {"openai": {"budget_usd": 3, "budget_usd_per_day": None}}
    assert manifest.load_run(y.run_config, env=KEYS).budgets == y.budgets


def test_a_key_written_null_inside_a_block_of_a_run_config_is_a_key_not_written(tmp_path):
    task = _task(tmp_path)
    plain = manifest.load_run(_config(task), env=KEYS)
    nulls = manifest.load_run(_config(task, "nulls", window={"start": None}, writes={"web": None},
                                      environments={"desk": None, "web": {"config": None}},
                                      providers={"openai": {"prices": None}, "anthropic": None}), env=KEYS)
    assert nulls.run_config == plain.run_config and nulls.clock == plain.clock
    # the places whose null says something keep it: no end, and a setting laid over the task's
    said = _refused(_config(task, "open", window={"end": None}))
    assert "window.end: a sim run of a task needs an end" in said
    over = manifest.load_run(_config(task, "over", environments={"desk": {"config": {"roster": None}}}), env=KEYS)
    assert over.world.environments[0].spec["config"]["roster"] is None


def test_a_run_s_problem_is_said_once_at_the_place_or_the_flag_that_wrote_it(tmp_path):
    task = _task(tmp_path)
    # a window that is wrong: the default wake whose limit is the window is not reported on top of it
    (line,) = _refused(_config(task, "open", window={"end": "2026-03-05"})).splitlines()
    assert "configs/open.yaml: window.end: write a time with an offset" in line
    # a budget for an environment that holds no paid key is the run config's problem, not the task's
    (line,) = _refused(_config(task, "paid", budgets={"web": {"budget_usd": 1}})).splitlines()
    assert "configs/paid.yaml: budgets.web: has no credentials to meter" in line
    # a value a flag gave is the flag's, of no file
    said = _refused(_config(task), {"effort": 5, "at_end": "x", "limits": "bogus"}).splitlines()
    assert sorted(x.split(":")[0] for x in said) == ["--at-end", "--effort", "--limits"]


def test_a_schedule_and_checkpoints_are_taken_whole_and_null_is_the_empty_one(tmp_path):
    task = _task(tmp_path)
    default = manifest.load_run(_config(task), env=KEYS)
    assert default.session.first_run == "setup" and default.checkpoints == {"every": "1d"}
    assert default.wake_messages == {"setup": "This is the first run.\n"}
    none = manifest.load_run(_config(task, "bare", checkpoints=None, agent={
        "harness": "codex", "model": "gpt-5.6-luna", "schedule": None}), env=KEYS)
    assert none.session == manifest.Session() and none.checkpoints is None
    assert (none.run_config["agent"]["schedule"], none.run_config["checkpoints"]) == (None, None)
    assert manifest.load_run(none.run_config, env=KEYS) == none      # and stays empty when it is read again
    own = manifest.load_run(_config(task, "hourly", checkpoints={"every": "6h", "at": "03:00Z"}, agent={
        "harness": "codex", "model": "gpt-5.6-luna", "schedule": {
            "wakes": [{"id": "tick", "cron": "0 * * * *", "message": None}],
            "start": ["cd /workspace && python3 warm.py"]}}), env=KEYS)
    assert [w.id for w in own.session.wakes] == ["tick"] and own.session.first_run == ()   # not merged
    assert own.session.start == ("cd /workspace && python3 warm.py",) and own.checkpoints["at"] == "03:00Z"
    # `command` starts no wake: it takes no default that has one, and one of its own is refused
    program = manifest.load_run(_config(task, "program", agent={"harness": "command"}), env={})
    assert program.session == manifest.Session() and program.world.routes == ()
    said = _refused(_config(task, "bad", agent={"harness": "command", "effort": "low", "schedule": {
        "first_run": "tick", "wakes": [{"id": "tick", "limit": "1h"}]}}), env={})
    assert ("agent.schedule.wakes: the command harness takes no wakes; write the commands in agent.schedule.start"
            in said)
    assert "agent.effort: the command harness takes no effort" in said


def test_a_run_s_own_settings_assets_and_paths(tmp_path):
    task = _task(tmp_path)
    (tmp_path / "mine" / "tree" / "workspace").mkdir(parents=True)
    (tmp_path / "mine" / "note.md").write_text("Mine, until {{window.end}}.\n")
    (tmp_path / "mine" / "run.yaml").write_text(yaml.safe_dump({
        "schema": "rgym/run/v1", "task": "../tasks/demo/desk-watch", "name": "mine",
        "agent": {"harness": "codex", "model": "gpt-5.6-luna",
                  "assets": {"instruction": "./note.md", "files": ["./tree"],
                             "wake_messages": {"setup": "task:wakes/setup.md"}}},
        "environments": {"desk": {"config": {"roster": "w10", "limits": {"rows": 3}}}}}, sort_keys=False))
    x = manifest.load_run(tmp_path / "mine" / "run.yaml", env=KEYS)
    desk = next(v for v in x.world.environments if v.name == "desk")
    assert desk.spec["config"] == {"roster": "w10", "limits": {"rows": 3}}
    assert any("this run changes settings of the task: desk.roster, desk.limits.rows" in w for w in x.warnings)
    assert x.instruction == "Mine, until 2026-03-03T00:00:00Z.\n"
    assert x.world.agent.seed == (tmp_path / "mine" / "tree",)
    # every path of the effective run config is absolute, and the task is named by where it is
    assets = x.run_config["agent"]["assets"]
    assert assets["instruction"] == str(tmp_path / "mine" / "note.md")
    assert assets["files"] == [str(tmp_path / "mine" / "tree")]
    assert assets["wake_messages"] == {"setup": str(task / "wakes" / "setup.md")}
    assert (x.run_config["task"], x.run_config["task_path"], x.run_config["name"]) == (
        "demo/desk-watch", str(task), "mine")
    # a config in a task's own folder names no task; one anywhere else must
    said = _refused(_config(task, "named", task="demo/desk-watch"))
    assert "task: a config in a task's configs/ or tests/configs/ folder names no task" in said
    assert "task: is required" in _refused({"schema": "rgym/run/v1", "agent": {"harness": "codex"}})
    said = _refused(_config(task, "wrong", colour=1, variant="w9", agent={"harness": "program"}))
    assert "unknown key colour (known: schema, name, task, task_path, world_file, variant" in said
    assert "variant: 'w9' is not one of w1, long" in said


def test_a_wake_s_message_file_may_lie_in_a_hidden_folder_of_a_file_tree(tmp_path):
    task = _task(tmp_path)
    tree = tmp_path / "tree"
    (tree / "workspace" / ".agents").mkdir(parents=True)
    (tree / "workspace" / ".agents" / "wake.md").write_text("Look at the desk.\n")

    def config(path):
        return _config(task, "hidden", agent={
            "harness": "codex", "model": "gpt-5.6-luna", "assets": {"files": [str(tree)]},
            "schedule": {"first_run": "look", "wakes": [{"id": "look", "limit": "1h", "message_file": path}]}})
    x = manifest.load_run(config("/workspace/.agents/wake.md"), env=KEYS)
    assert x.session.wakes[0].message_file == "/workspace/.agents/wake.md"
    # a part that is `.` or `..` is still no path of a file tree
    assert "agent.schedule.wakes[0].message_file" in _refused(config("/workspace/.agents/../.agents/wake.md"))


def test_a_run_leaves_out_a_data_entry_its_environment_marks_optional(tmp_path):
    task = _task(tmp_path)
    env_file = task / "envs" / "desk" / "env.yaml"
    for name in ("core.json", "extra.json"):
        (task / "envs" / "desk" / name).write_text("{}\n")
    env_file.write_text(yaml.safe_dump({**yaml.safe_load(env_file.read_text()), "data": [
        {"name": "core", "mount": "/data/core", "manifest": "core.json"},
        {"name": "extra", "mount": "/data/extra", "manifest": "extra.json", "optional": True}]}))
    whole = manifest.load_run(_config(task), env=KEYS)
    assert [(env, entry["name"]) for _, env, entry in whole.data_vars] == [("desk", "core"), ("desk", "extra")]
    # left out, the environment does not have the entry: nothing to find on the host, nothing mounted, no variable
    less = manifest.load_run(_config(task, "less", environments={"desk": {"data": {"extra": False}}}), env=KEYS)
    assert [(env, entry["name"]) for _, env, entry in less.data_vars] == [("desk", "core")]
    assert [d["name"] for d in less.world.environments[0].spec["data"]] == ["core"]
    assert less.run_config["environments"] == {"desk": {"data": {"extra": False}}}
    assert manifest.load_run(less.run_config, env=KEYS) == less
    said = _refused(_config(task, "bad", environments={
        "desk": {"data": {"core": False, "extra": True, "nosuch": False}}, "nowhere": {"config": {}}}))
    assert "environments.desk.data.core: only an optional entry can be left out" in said
    assert "environments.desk.data.extra: must be false" in said
    assert "environments.desk.data.nosuch: is not a data entry of environment desk (core, extra)" in said
    assert "environments.nowhere: is not an environment of this run (desk, web)" in said


def test_a_world_file_runs_with_no_task(tmp_path):
    cfg = {"schema": "rgym/run/v1", "world_file": str(EXAMPLE / "world.yaml"),
           "agent": {"harness": "command", "cron": False}, "window": {"start": "2026-03-01T09:00:00Z"}}
    x = manifest.load_run(cfg, env={})
    assert [v.name for v in x.world.environments] == ["exchanges", "web"] and x.world.grader is None
    assert (x.variant, x.clock.end, x.clock.preset, x.agent.image) == (None, None, "skip-idle", "rgym-agent-base:dev")
    assert x.run_config["world_file"] == str(EXAMPLE / "world.yaml") and "task" not in x.run_config
    assert "window.start: is required in sim" in _refused({**cfg, "window": {}})
    both = _refused({**cfg, "task": "relivegym/price-check"})
    assert "world_file: a run has a task or a world file, not both" in both


def test_a_world_file_is_a_name_or_a_path_by_the_one_rule(tmp_path, monkeypatch):
    """`world_file` follows the rule of `task`: a value that starts with ./, ../ or / is a path; anything else is a
    world's name, examples/<name>, found in rgym's own content from any folder."""
    monkeypatch.chdir(tmp_path)                                 # no checkout here: the name is rgym's
    cfg = {"schema": "rgym/run/v1", "world_file": "examples/garden", "agent": {"harness": "command", "cron": False},
           "window": {"start": "2026-03-01T09:00:00Z"}}
    x = manifest.load_run(cfg, env={})
    garden = manifest.find_world("examples/garden")
    assert garden.parent.name == "garden" and garden.parent.parent.name == "examples"
    assert x.run_config["world_file"] == str(garden) and [v.name for v in x.world.environments] == ["garden", "web"]
    shutil.copytree(garden.parent, tmp_path / "mine")
    assert manifest.load_run({**cfg, "world_file": "./mine"}, env={}).run_config["world_file"] == \
        str((tmp_path / "mine" / "world.yaml").resolve())
    assert "world_file: 'mine/world.yaml' is neither a world's name (examples/garden) nor a path" in \
        _refused({**cfg, "world_file": "mine/world.yaml"})
    assert "world_file: no world examples/nosuch (looked for" in _refused({**cfg, "world_file": "examples/nosuch"})


def test_a_run_is_refused_in_a_mode_that_one_of_its_environments_cannot_run_in(tmp_path):
    real = {"schema": "rgym/run/v1", "mode": "real", "window": {"end": "+2d"},
            "agent": {"harness": "codex", "model": "gpt-5.6-luna"}}
    # the example's exchanges and its price desk only replay: `real: null` in their env.yaml
    said = _refused({**real, "task_path": str(PRICE_CHECK), "variant": "s001"}, for_create=True, now=NOW)
    assert "world.environments.exchanges: cannot run in real (modes.real is null in its env.yaml)" in said
    assert "world.environments.pricedesk: cannot run in real" in said and "world.environments.web" not in said
    # a task whose environments all answer in real mode runs in it
    x = manifest.load_run({**real, "task_path": str(_task(tmp_path))}, env=KEYS, for_create=True, now=NOW)
    assert x.mode == "real" and x.clock.start is None


# ------------------------------------------------------------------ the providers a run keeps, and their budgets
def test_a_run_keeps_the_providers_of_its_models_and_each_needs_a_budget_and_a_key(tmp_path):
    task = _task(tmp_path)
    x = manifest.load_run(_config(task), env={"OPENAI_API_KEY": "sk-1"})       # the other provider's key is not needed
    assert [r.id for r in x.world.routes] == ["openai"] and x.key_envs == ("OPENAI_API_KEY",)
    assert list(x.run_config["providers"]) == ["openai"] and x.agent.route == "openai"
    # a key that is not set refuses the run; a load that starts nothing only says so
    no_key = _refused(_config(task), env={})
    assert "OPENAI_API_KEY is not set (provider openai). Export it, or put it in .env" in no_key
    dry = manifest.load_run(_config(task), env={}, keys_required=False)
    assert any("OPENAI_API_KEY is not set (provider openai)" in w for w in dry.warnings)
    # a row for a provider the run does not keep, and for no provider at all
    said = _refused(_config(task, "rows", budgets={"anthropic": {"budget_usd": 1}, "nosuch": {"budget_usd": 1}}))
    assert "budgets.anthropic: the run does not keep provider anthropic (it keeps openai)" in said
    assert "budgets.nosuch: is not a provider or an environment of this run" in said
    # a harness calls fixed hosts: a model of a provider that answers another one is refused, with both named
    said = _refused(_config(task, "cross", agent={"harness": "codex", "model": "claude-sonnet-5-5"}))
    assert ("harness codex cannot call provider anthropic, which answers api.anthropic.com (it calls "
            "api.openai.com)") in said
    said = _refused(_config(task, "feature", agent={"harness": "hermes", "model": "gpt-5.6-luna",
                                                    "features": ["cron_review"]}))
    assert "agent.features: harness hermes has no feature cron_review (it has none)" in said
    # no budget from any layer: no run. A flag gives one to every provider the run keeps
    bare = _task(tmp_path / "bare", defaults={"variant": "w1"})
    assert ("no budget for provider openai: give --budget USD, or budgets.openai.budget_usd in the run config"
            in _refused(_config(bare)))
    assert manifest.load_run(_config(bare), {"budget": 2.5}, env=KEYS).world.routes[0].llm.budget_usd == 2.5
    # a provider of the run's own layer: a price added to the preset is in the run, and in what it records
    row = {"input": 1.0, "cached_input": 0.1, "output": 4.0}
    mine = manifest.load_run(_config(task, "mine", providers={"openai": {"prices": {"my-model": row}}},
                                     agent={"harness": "codex", "model": "my-model"}), env=KEYS)
    assert mine.run_config["providers"]["openai"]["prices"]["my-model"] == row and "$1.00" in mine.instruction


def test_a_run_that_names_no_model_keeps_the_providers_it_has_a_key_for(tmp_path):
    task = _task(tmp_path)
    f = _config(task, "program", agent={"harness": "command"})
    one = manifest.load_run(f, env={"OPENAI_API_KEY": "sk-1"})
    assert one.budgets == {"openai": {"budget_usd": 3, "budget_usd_per_day": 3}} and one.agent.route is None
    left_out = "leaves out the providers whose key is not set: anthropic (ANTHROPIC_API_KEY)"
    assert any(left_out in w for w in one.warnings)
    # no key at all: the run starts, and the agent can call no model; the money placeholders have their texts
    none = manifest.load_run(f, env={})
    assert none.world.routes == () and none.budgets == {} and none.key_envs == ()
    assert any("the agent can call no model" in w for w in none.warnings)
    assert "You may spend $3 (the price of the model called)" in none.instruction
    # a provider it names is the one it keeps, and must have its key; a model only chooses the provider
    named = manifest.load_run(_config(task, "named", agent={"harness": "command", "provider": "anthropic"}), env=KEYS)
    assert [r.id for r in named.world.routes] == ["anthropic"]
    assert "ANTHROPIC_API_KEY is not set (provider anthropic)" in _refused(
        _config(task, "named", agent={"harness": "command", "provider": "anthropic"}), env={})
    model = manifest.load_run(_config(task, "model", agent={"harness": "command", "model": "gpt-5.6-luna",
                                                             "run_command": "python3 agent.py"}), env=KEYS)
    assert [r.id for r in model.world.routes] == ["openai"]
    assert "Start a session with python3 agent.py." in model.instruction
    assert "input $0.20" in model.instruction and model.run_config["agent"]["run_command"] == "python3 agent.py"
    assert "agent.run_command: is for the command harness only" in _refused(
        _config(task, "codex2", agent={"harness": "codex", "model": "gpt-5.6-luna", "run_command": "x"}))


def test_a_harness_that_drives_a_model_keeps_only_the_providers_it_can_call(tmp_path):
    task = _task(tmp_path)
    one = manifest.load_run(_config(task, "plain", agent={"harness": "codex"}), env=KEYS)
    assert [r.id for r in one.world.routes] == ["openai"] and list(one.budgets) == ["openai"]
    assert any("leaves out the providers harness codex cannot call (anthropic" in w for w in one.warnings)
    assert manifest.load_run(one.run_config, env=KEYS) == one
    # it needs the key of a provider it can call: the key of another one does not serve it
    said = _refused(_config(task, "claude", agent={"harness": "claude-code"}), env={"OPENAI_API_KEY": "sk-1"})
    assert said.count("\n") == 0 and "ANTHROPIC_API_KEY is not set (provider anthropic)" in said
    dry = manifest.load_run(task / "configs" / "claude.yaml", env={}, keys_required=False)
    assert dry.world.routes == () and any("ANTHROPIC_API_KEY is not set" in w for w in dry.warnings)
    # on a task whose agent can call no model, a model and a harness that drives one are refused; a program runs
    world = {"environments": {"desk": {"use": "./envs/desk"}, "web": {"use": "web"}}, "models": []}
    none = _task(tmp_path / "none", world=world)
    said = _refused(_config(none))
    assert said.count("\n") == 0 and said.endswith(
        "agent.model: gpt-5.6-luna is on no provider of this task (world.models is empty)")
    assert "agent.harness: harness codex drives a model, and this task lists no provider" in _refused(
        _config(none, "plain", agent={"harness": "codex"}))
    program = manifest.load_run(_config(none, "program", agent={"harness": "command"}), env={})
    assert program.world.routes == () and "You may spend $3 " in program.instruction


def test_a_model_with_no_provider_of_its_own_is_one_problem_and_one_with_no_price_has_a_price_text(tmp_path):
    task = _task(tmp_path)
    row = {"input": 1.0, "cached_input": 0.1, "output": 4.0}
    # a model that two providers price: the one problem, and nothing that would follow from its provider
    writes = {"cache_write_5m": 1.25, "cache_write_1h": 2.0}
    said = _refused(_config(task, "two", providers={"anthropic": {"prices": {"gpt-5.6-luna": {**row, **writes}}}},
                            agent={"harness": "opencode", "model": "gpt-5.6-luna"}), env={})
    assert said.count("\n") == 0 and "is priced on several model providers (openai, anthropic)" in said
    # a provider that does not resolve: its own problem alone, though the run names it for a model and a budget
    said = _refused(_config(task, "near", providers={"ep": {"stands_in_for": "openai", "url": "http://localhost:8000",
                                                            "key": "none", "prices": {"my-model": row}}},
                            agent={"harness": "codex", "model": "my-model", "provider": "ep"},
                            budgets={"ep": {"budget_usd": 5}}))
    assert said.count("\n") == 0 and "providers.ep.url" in said
    # an endpoint that is not metered serves a task whose instruction states the prices
    local = manifest.load_run(_config(
        task, "local", agent={"harness": "codex", "model": "my-model", "provider": "local"},
        providers={"local": {"stands_in_for": "openai", "url": "http://llm.example.org:8000/v1", "key": "none",
                             "unpriced": "allow"}}, budgets={"local": {"budget_usd": 5}}), env={})
    assert "You may spend $5 (no price is set for this model: its calls are not metered)" in local.instruction
    assert any("its calls are not metered" in w for w in local.warnings) and local.key_envs == ()


# ------------------------------------------------------------------ the run's name, and what the run directory keeps
@pytest.fixture
def docker_free(tmp_path, monkeypatch):
    """Episode.create with no Docker (conftest's fake images), no keys of the shell's and no user folder."""
    monkeypatch.setattr(compose_mod, "docker_subnets", lambda: [])
    monkeypatch.setenv("RGYM_CONFIG_DIR", str(tmp_path / "user"))
    for name, value in KEYS.items():
        monkeypatch.setenv(name, value)
    return tmp_path / "runs"


def test_a_run_is_named_after_its_stem_and_the_minute_and_a_taken_name_gets_a_suffix(tmp_path, docker_free,
                                                                                      monkeypatch):
    task = _task(tmp_path)
    assert manifest.run_name("price-check", NOW) == f"price-check-{MINUTE}" and MINUTE.endswith("05-1412")
    long_stem = manifest.run_name("a-very-long-stem-of-a-run-config", NOW)      # cut to 22, no dash left at its end
    assert long_stem == f"a-very-long-stem-of-a-{MINUTE}" and len(long_stem) + len("-99") <= 40
    x = manifest.load_run(_config(task), env=KEYS, now=NOW, for_create=True)
    assert (x.episode, x.stamped, x.run_config["name"]) == (f"desk-watch-{MINUTE}", True, "desk-watch")
    assert manifest.load_run(_config(task, name="mine"), env=KEYS, now=NOW, for_create=True).episode == f"mine-{MINUTE}"
    # the folder is what takes the name: a second run of the same minute gets the next one, and keeps it
    taken = [episode_mod._make_run_dir(docker_free, x.episode, suffix=True).name for _ in range(3)]
    assert taken == [f"desk-watch-{MINUTE}", f"desk-watch-{MINUTE}-2", f"desk-watch-{MINUTE}-3"]
    made = [Episode.create(_config(task), runs_dir=docker_free) for _ in range(2)]
    assert all(re.fullmatch(r"desk-watch-\d{8}-\d{4}(-2)?", ep.name) for ep in made) and made[0].name != made[1].name
    for ep in made:
        again = Episode.open(ep.dir)
        assert again.experiment.episode == again.overrides["episode"] == ep.name
        assert f"episode: {ep.name}\n" in (ep.dir / "gate.yaml").read_text()
    # a name that is given is the whole name, and is used once
    named = Episode.create(_config(task), runs_dir=docker_free, overrides={"episode": "my-run"})
    assert named.name == "my-run" and not named.experiment.stamped
    with pytest.raises(EpisodeError, match="already exists"):
        Episode.create(_config(task), runs_dir=docker_free, overrides={"episode": "my-run"})
    # the runner takes a run config as a file or as a mapping, and leaves the name to the folder's making
    assert run_mod.declares_run(named.experiment.run_config) and run_mod.declares_run(str(_config(task)))
    assert not run_mod.declares_run("my-run")
    asked = {}
    stop = EpisodeError("made up to here")

    def create(cls, target, runs_dir, overrides):
        asked.update(target=target, overrides=overrides)
        raise stop
    monkeypatch.setattr(run_mod.Episode, "create", classmethod(create))
    with pytest.raises(EpisodeError, match="made up to here"):
        run_mod.Runner.start(named.experiment.run_config, runs_dir=docker_free)
    assert asked["target"]["task"] == "demo/desk-watch" and asked["overrides"]["episode"] is None


def test_the_run_directory_keeps_run_yaml_and_the_run_is_loaded_from_it_alone(tmp_path, docker_free):
    task = _task(tmp_path)
    made = Episode.create(_config(task, limits={"cpus": 2}), runs_dir=docker_free, overrides={"episode": "kept"})
    assert sorted(p.name for p in made.dir.iterdir()) == [
        "docker-compose.yaml", "episode.json", "exec", "gate.yaml", "restore", "run.yaml", "schedule.json"]
    created = made.experiment
    assert yaml.safe_load((made.dir / "run.yaml").read_text()) == created.run_config
    assert "cpus: 2.0" in (made.dir / "docker-compose.yaml").read_text()        # the run config's limits on `main`
    # the task's defaults, the packaged preset's layer and the user's folder change; the recorded run does not
    doc = yaml.safe_load((task / "task.yaml").read_text())
    doc["defaults"].update(budget_usd=99, checkpoints={"every": "2d"}, clock={"preset": "frozen"})
    doc["world"]["providers"] = {"openai": {"prices": {
        "gpt-5.6-luna": {"input": 9.0, "cached_input": 9.0, "output": 9.0}}}}
    (task / "task.yaml").write_text(yaml.safe_dump(doc, sort_keys=False))
    (tmp_path / "user" / "providers").mkdir(parents=True)
    (tmp_path / "user" / "providers" / "openai.yaml").write_text(
        "schema: rgym/provider/v1\nname: openai\nunpriced: allow\n")
    again = Episode.open(made.dir).experiment
    assert again == created and again.source_text == (made.dir / "run.yaml").read_text()
    route = again.world.routes[0].llm
    assert route.prices["gpt-5.6-luna"]["input"] == 0.2 and route.unpriced == "refuse"
    # a new run of the same config takes the new layers
    fresh = manifest.load_run(_config(task), env=KEYS, providers_dir=tmp_path / "user" / "providers")
    assert (fresh.budgets["openai"]["budget_usd"], fresh.world.routes[0].llm.unpriced) == (99, "allow")
    # a fork's child is made from the parent's run.yaml as recorded: the providers it wrote, under a name given
    child = Episode.create(runfile.path(made.dir), runs_dir=docker_free, recorded=True,
                           overrides={"episode": "child", "clock_end": "2026-03-05T00:00:00Z"})
    assert child.experiment.world.routes[0].llm.unpriced == "refuse"
    assert yaml.safe_load((child.dir / "run.yaml").read_text())["providers"] == created.run_config["providers"]
    # what can change after the start stays an override of the run, laid over the file
    moved = manifest.load_run(made.dir / "run.yaml", recorded=True, env=KEYS, overrides={
        "episode": "kept", "clock_end": "2026-03-05T00:00:00Z", "budgets": {"openai": {"budget_usd": 9}}})
    assert manifest.format_time(moved.clock.end) == "2026-03-05T00:00:00Z"
    assert moved.budgets["openai"] == {"budget_usd": 9, "budget_usd_per_day": 3}


def test_a_file_that_is_no_run_config_is_said_to_be_one_with_its_problem(tmp_path, docker_free):
    task = _task(tmp_path)
    bare, broken = task / "configs" / "bare.yaml", task / "configs" / "broken.yaml"
    bare.write_text("agent: {harness: codex, model: gpt-5.6-luna}\n")
    broken.write_text("schema: rgym/run/v1\nagent: {harness: codex, model: [\n")
    # no schema line, no YAML, no file: each is said as a run config's problem, under the file
    for f, said in ((bare, "schema: is required (rgym/run/v1)"), (broken, "is not valid YAML"),
                    (task / "configs" / "missing.yaml", "cannot be read")):
        with pytest.raises(ManifestError) as err:
            Episode.create(f, runs_dir=docker_free)
        assert [(Path(p.file).name, said in p) for p in err.value.errors] == [(f.name, True)]
    with pytest.raises(ManifestError, match=r"schema: is required \(rgym/run/v1\)"):
        run_mod.Runner.start(str(bare), runs_dir=docker_free)
    with pytest.raises(ManifestError, match=r"schema: is required \(rgym/run/v1\)"):    # a file of no schema
        Episode.create({"episode": "e", "world": "w.yaml"}, runs_dir=docker_free, flags={"budget": 1})


def test_a_run_is_opened_again_without_its_keys_and_a_stack_that_starts_again_asks_for_them(tmp_path, docker_free,
                                                                                            monkeypatch):
    made = Episode.create(_config(_task(tmp_path)), runs_dir=docker_free, overrides={"episode": "kept"})
    created = made.experiment
    for name in KEYS:
        monkeypatch.delenv(name)
    again = Episode.open(made.dir)
    opened = again.experiment                   # to grade it, to watch it, to stop it: no key is needed
    assert (opened.world, opened.instruction) == (created.world, created.instruction)
    assert any("OPENAI_API_KEY is not set (provider openai)" in w for w in opened.warnings)
    with pytest.raises(ManifestError, match=r"OPENAI_API_KEY is not set \(provider openai\)"):
        again._check_keys()                     # what a resume asks before it starts the stack
    monkeypatch.setenv("OPENAI_API_KEY", "sk-1")
    again._check_keys()


def test_a_run_that_names_no_model_keeps_the_budget_its_agent_was_told(tmp_path, docker_free, monkeypatch):
    task = _task(tmp_path)
    f = _config(task, "program", agent={"harness": "command"})
    flagged = Episode.create(f, runs_dir=docker_free, overrides={"episode": "flagged"}, flags={"budget": 7})
    plain = Episode.create(f, runs_dir=docker_free, overrides={"episode": "plain"})
    was = {ep.name: ep.experiment for ep in (flagged, plain)}
    assert "You may spend $7 " in was["flagged"].instruction and "You may spend $3 " in was["plain"].instruction
    assert was["flagged"].budgets["openai"] == {"budget_usd": 7, "budget_usd_per_day": 7}
    assert (flagged.overrides["default_budget_usd"], plain.overrides["default_budget_usd"]) == (7, 3)
    # the task's default changes: each run, opened again, is the run that was made, its text included
    doc = yaml.safe_load((task / "task.yaml").read_text())
    doc["defaults"]["budget_usd"] = 99
    (task / "task.yaml").write_text(yaml.safe_dump(doc, sort_keys=False))
    for ep in (flagged, plain):
        assert Episode.open(ep.dir).experiment == was[ep.name]
    # a fork's child takes its parent's file and overrides, and so the same text
    child = Episode.create(runfile.path(flagged.dir), runs_dir=docker_free, recorded=True,
                           overrides={**flagged.overrides, "episode": "child"})
    assert child.experiment.instruction == was["flagged"].instruction
    # a run that names a model has no such amount to keep: its text states its provider's budget
    assert "default_budget_usd" not in Episode.create(_config(task), runs_dir=docker_free).overrides
    # the runner hands the command line's flags to the load that makes the run
    asked = {}

    def create(cls, target, runs_dir, overrides, flags=None):
        asked.update(flags=flags)
        raise EpisodeError("made up to here")
    monkeypatch.setattr(run_mod.Episode, "create", classmethod(create))
    with pytest.raises(EpisodeError, match="made up to here"):
        run_mod.Runner.start(str(f), runs_dir=docker_free, flags={"budget": 7})
    assert asked == {"flags": {"budget": 7}}


def test_a_run_keeps_the_folders_its_environments_were_found_in(tmp_path, docker_free, monkeypatch):
    task = _task(tmp_path)
    project = tmp_path / "project"              # a folder with an environment `web` of its own
    shutil.copytree(roots.first_party() / "envs" / "web", project / "envs" / "web")
    monkeypatch.chdir(project)
    made = Episode.create(_config(task), runs_dir=docker_free, overrides={"episode": "here"})
    created = made.experiment
    web = next(v for v in created.world.environments if v.name == "web")
    assert web.dir == project / "envs" / "web" and made.overrides["environment_dirs"]["web"] == str(web.dir)
    assert any("environment web comes from ./envs/web, not from rgym" in w for w in created.warnings)
    # opened from another folder it has the same environments: the name is not looked up again
    monkeypatch.chdir(tmp_path)
    assert Episode.open(made.dir).experiment.world == created.world
    assert manifest.load_run(_config(task), env=KEYS).world != created.world        # a new run there takes rgym's
    shutil.rmtree(project / "envs")
    with pytest.raises(ManifestError, match="environment web was found in .* when the run was made"):
        Episode.open(made.dir).experiment


def test_one_reader_serves_a_run_yaml_to_every_reader_of_a_run_directory(tmp_path, docker_free):
    task = _task(tmp_path)
    made = Episode.create(_config(task, agent={"harness": "claude-code", "model": "claude-sonnet-5-5", "effort": "low",
                                               "schedule": {"first_run": "setup", "wakes": [
                                                   {"id": "setup", "limit": "1h"},
                                                   {"id": "tick", "cron": "0 * * * *", "message": None,
                                                    "model": "claude-haiku-4-5", "effort": "high"}]}}),
                          runs_dir=docker_free, overrides={"episode": "new"})
    said = runfile.read(made.dir)
    assert (said.file.name, said.agent, said.harness, said.model, said.effort, said.mode) == (
        "run.yaml", "a0", "claude-code", "claude-sonnet-5-5", "low", "sim")
    assert said.wakes == {"setup": {"model": "claude-sonnet-5-5", "effort": "low"},
                          "tick": {"model": "claude-haiku-4-5", "effort": "high"}}
    # a folder with no run.yaml, and a run.yaml that is not a mapping, give the neutral answer
    assert runfile.read(tmp_path).harness is None and runfile.path(tmp_path) is None
    old = tmp_path / "old"
    old.mkdir()
    (old / "notes.yaml").write_text(yaml.safe_dump({"episode": "old", "agent": {"profile": "codex"}}))
    assert runfile.path(old) is None and runfile.read(old).harness is None      # a file that is no run.yaml
    (old / "run.yaml").write_text("[]\n")
    assert runfile.read(old).harness is None and runfile.read(old).agent == "a0"
    # the readers that go through it: the run report, the collection of a run's record, the viewer
    assert summary._profile(made.dir) == "claude-code"
    assert Episode.open(made.dir)._profile() == "claude-code"
    record = Record(made.dir, follow=False)
    assert (record.profile, list(record.wakes)) == ("claude-code", ["setup", "tick"])
    program = Episode.create(_config(task, "program", agent={"harness": "command"}), runs_dir=docker_free,
                             overrides={"episode": "program"})
    assert Record(program.dir, follow=False).profile == summary._profile(program.dir) == "command"
    assert ("cron-logs", "/home/agent/cron-logs") in Episode.open(program.dir)._record_paths
