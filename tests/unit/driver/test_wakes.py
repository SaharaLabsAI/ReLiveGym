"""Declared wakes: the run's schedule, the Codex rendering, the seeds and the first run, on runs of the time-smoke
probe under Codex and on rgym's own shipped configs."""

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from rgym import manifest, harness as profiles
from rgym.driver import compose as compose_mod
from rgym.manifest import ManifestError
from rgym.harness import codex

ROOT = Path(__file__).resolve().parents[3]
GOLDEN = Path(__file__).resolve().parent / "golden" / "seeds"     # rendered by tests/render_golden.py
RUN_KEYS = {"OPENAI_API_KEY": "sk-1", "ANTHROPIC_API_KEY": "sk-ant-1", "OPENROUTER_API_KEY": "sk-or-1",
            "BRAVE_API_KEY": "brave-1"}
SEEDS = sorted(p.name.removesuffix(".config.toml") for p in GOLDEN.glob("*.config.toml"))
SETUP = "This is your first run. Read the instructions, set up your workspace and write down your plan.\n"
HOURLY = "Review your notes, then carry on with your plan.\n"


def _config_of(name: str) -> Path:
    """The run config a seed `<group>.<task>__<config>` names: a config of rgym's own task, or for a <config>
    written tests.<name>, a config of the task's tests/configs/ (tests/render_golden.py's seed_source)."""
    task, config = name.split("__")
    folder = ROOT / "tasks" / Path(*task.split(".", 1))
    if config.startswith("tests."):
        return folder / "tests" / "configs" / f"{config.removeprefix('tests.')}.yaml"
    return manifest.task_config(folder, config)


@pytest.mark.parametrize("name", SEEDS)
def test_shipped_configs_seed_as_before(name):
    """The shipped configs render their crontab and config.toml byte for byte; each named wake seeds one empty
    per-wake file (none sets a model or effort)."""
    x = manifest.load_run(_config_of(name), env=RUN_KEYS, for_create=True)
    files = codex.render_home_files(x.agent, x.world.agent.tools, x.session)
    assert files[0] == (".codex/config.toml", (GOLDEN / f"{name}.config.toml").read_text())
    assert files[1:] == [(f".codex/{w.id}.config.toml", "") for w in x.session.wakes if w.id]
    if x.session.policy == "cron":
        assert codex.render_crontab(x.session) == (GOLDEN / f"{name}.crontab").read_text()
    assert set(x.wake_messages) == {w.message for w in x.session.wakes if w.message}


def _two_wakes(smoke) -> dict:
    """A real-mode Codex run of the smoke task with two declared wakes: the first run is the `setup` wake at the
    agent's effort with a 3-hour limit; after it the `hourly` wake fires at high effort. The task has the two wake
    messages."""
    smoke.task["assets"] = {"wake_messages": {"setup": smoke.file("wakes/setup.md", SETUP),
                                              "hourly": smoke.file("wakes/hourly.md", HOURLY)}}
    cfg = smoke.codex("real")
    cfg["window"] = {"end": "+12h"}
    cfg["agent"].update(effort="xhigh", cron=True, schedule={
        "thread": "fresh", "first_run": "setup",
        "wakes": [{"id": "setup", "limit": "3h"}, {"id": "hourly", "cron": "0 * * * *", "effort": "high"}]})
    return cfg


def test_two_wakes_render_their_lines_files_and_seeds(smoke, load):
    x = load(_two_wakes(smoke), for_create=True)
    setup, hourly = x.session.wakes
    assert x.session.first_wake() is setup
    assert (setup.cadence, setup.limit_s, setup.message, setup.reasoning_effort) == (None, 10800, "setup", None)
    assert (hourly.message, hourly.reasoning_effort, codex.wake_limit_s(hourly)) == ("hourly", "high", 3300)
    tab = codex.render_crontab(x.session).splitlines()
    assert len(tab) == 3 and tab[2].startswith("0 * * * * ")             # only the wake with a cron
    assert (' -p hourly "Scheduled run at $(date -u +\\%Y-\\%m-\\%dT\\%H:\\%MZ). '
            '$(cat /home/agent/wakes/hourly.md)" </dev/null') in tab[2]
    first = codex.render_firing("2026-10-08T15:10Z", codex.wake_limit_s(setup), x.session.thread, setup)
    assert "-k 120 10800 " in first and ' -p setup "Scheduled run at 2026-10-08T15:10Z. $(cat ' in first
    files = dict(codex.render_home_files(x.agent, x.world.agent.tools, x.session))
    assert (files[".codex/setup.config.toml"], files[".codex/hourly.config.toml"]) == (
        "", 'model_reasoning_effort = "high"\n')
    seeds = {target: text for _, target, text in compose_mod.seed_configs(x)}
    assert [t for t in seeds if t.startswith("/etc/rgym/seed/home/")] == [
        "/etc/rgym/seed/home/.codex/config.toml", "/etc/rgym/seed/home/.codex/setup.config.toml",
        "/etc/rgym/seed/home/.codex/hourly.config.toml", "/etc/rgym/seed/home/wakes/setup.md",
        "/etc/rgym/seed/home/wakes/hourly.md"]
    assert seeds["/etc/rgym/seed/home/wakes/hourly.md"] == HOURLY
    # an empty config is mounted by Compose as the project directory: never render one
    doc = yaml.safe_load(compose_mod.render(x, 3, "pabc"))
    assert all(c.get("content") for c in doc["configs"].values())
    assert doc["configs"]["rgym_seed_home_1"]["content"] == "\n"           # setup.config.toml: empty TOML
    # a message no wake uses is not seeded
    cfg = _two_wakes(smoke)
    cfg["agent"]["schedule"]["wakes"][1]["message"] = None
    y = load(cfg, for_create=True)
    assert list(y.wake_messages) == ["setup"] and "$(cat" not in codex.render_crontab(y.session)


def _w(i, key, value):
    def edit(cfg):
        cfg["agent"]["schedule"]["wakes"][i][key] = value
    return edit


def _s(key, value):
    def edit(cfg):
        cfg["agent"]["schedule"][key] = value
    return edit


def _drop_limit(cfg):
    del cfg["agent"]["schedule"]["wakes"][0]["limit"]


def _agent_model(cfg):
    cfg["agent"]["model"] = "gpt-nosuch"


@pytest.mark.parametrize("why,edit,key", [
    ("a message the task lacks", _w(1, "message", "nosuch"), "agent.schedule.wakes[1].message"),
    ("an id with no message of its name", _w(1, "id", "maint"), "agent.schedule.wakes[1].message"),
    ("a wake without cron that is not first", _s("first_run", "hourly"), "agent.schedule.wakes[0]"),
    ("first_run names no wake", _s("first_run", "nosuch"), "agent.schedule.first_run"),
    ("thread last with several wakes", _s("thread", "last"), "agent.schedule.thread"),
    ("no limit and no cron", _drop_limit, "agent.schedule.wakes[0].limit"),
    ("a duplicate id", _w(1, "id", "setup"), "agent.schedule.wakes[1].id"),
    ("a cron with no room for the guard", _w(1, "cron", "*/5 * * * *"), "agent.schedule.wakes[1]"),
    ("a wake model no provider prices", _w(1, "model", "gpt-nosuch"), "agent.schedule.wakes[1].model"),
    ("an agent model no provider prices", _agent_model, "agent.model"),
])
def test_wake_errors(why, edit, key, smoke, load):
    cfg = _two_wakes(smoke)
    edit(cfg)
    with pytest.raises(ManifestError) as e:
        load(cfg, for_create=True)
    assert key in [x.split(":")[0] for x in e.value.errors], (why, e.value.errors)


def test_a_message_file_is_read_where_it_was_seeded(smoke, load, tmp_path):
    """Wakes read from a file: `message_file` names a file of a file tree, which the firing line reads in place;
    nothing is seeded under the home for it. A file no tree holds, a path outside the agent's volumes, `message`
    beside it, and a placeholder (never filled in a file read as it is) are refused."""
    tree = tmp_path / "tree"
    (tree / "workspace/wakes").mkdir(parents=True)
    (tree / "workspace/wakes/hourly.md").write_text("The hour closed.\n")
    wake = {"id": "hourly", "cron": "0 * * * *", "message_file": "/workspace/wakes/hourly.md"}

    def run(**change):
        cfg = _two_wakes(smoke)
        cfg["agent"]["assets"] = {"files": [str(tree)]}
        cfg["agent"]["schedule"]["wakes"][1] = {**wake, **change}
        return cfg
    x = load(run(), for_create=True)
    assert (x.session.wakes[1].message, x.session.wakes[1].message_file) == (None, "/workspace/wakes/hourly.md")
    assert '. $(cat /workspace/wakes/hourly.md)" </dev/null' in codex.render_crontab(x.session)
    assert list(x.wake_messages) == ["setup"]

    for change, key in [({"message_file": "/workspace/wakes/nosuch.md"}, "message_file"),
                        ({"message_file": "/etc/wakes/hourly.md"}, "message_file"),
                        ({"message": "hourly"}, "message")]:
        with pytest.raises(ManifestError) as e:
            load(run(**change), for_create=True)
        assert f"agent.schedule.wakes[1].{key}" in [m.split(":")[0] for m in e.value.errors], (change, e.value.errors)
    (tree / "workspace/wakes/hourly.md").write_text("Until {{window.end}}.\n")
    with pytest.raises(ManifestError) as e:
        load(run(), for_create=True)
    assert any("placeholder" in m for m in e.value.errors), e.value.errors


@pytest.mark.parametrize("argv,wake", [
    (["codex", "exec", "--json", "-p", "hourly", "Scheduled run at T."], "hourly"),
    (["codex", "exec", "-phourly"], "hourly"),
    (["codex", "exec", "--profile", "x", "m"], "x"),
    (["codex", "exec", "--profile=x"], "x"),
    (["codex", "exec", "-p", "s", "resume", "--last", "m"], "s"),
    (["codex", "exec", "--json", "Scheduled run at T."], None),
])
def test_wake_of_reads_the_profile_flag(argv, wake):
    assert profiles.wake_of("codex", argv) == wake and profiles.wake_of("command", argv) is None


def test_first_run_fires_the_named_wake(smoke, tmp_path, monkeypatch):
    """The first run renders the first-run wake's line and records its id."""
    monkeypatch.setattr(compose_mod, "docker_subnets", lambda: [])
    smoke.task["assets"] = {"wake_messages": {"setup": smoke.file("setup.md", "Set up until {{window.end}}.\n")}}
    cfg = smoke.codex("real")
    cfg["window"]["end"] = "2036-11-02T00:00:00Z"
    cfg["agent"].update(cron=True, schedule={"first_run": "setup",
                                             "wakes": [{"id": "setup", "limit": "2h", "effort": "high"},
                                                       {"id": "tick", "cron": "0 * * * *", "message": None}]})
    e = smoke.create(cfg, tmp_path / "runs")
    assert e.experiment.wake_messages == {"setup": "Set up until 2036-11-02T00:00:00Z.\n"}
    seen = []
    proc = {"pid": 77, "ppid": 0, "uid": 1000, "cmdline": ["/bin/bash", "-c", "x"], "starttime": 99}
    e._clock = SimpleNamespace(state=lambda: {"v_realtime_ns": 1_775_034_000_000_000_000},
                               ps=lambda threads=False: [proc] if seen else [])
    e._compose = SimpleNamespace(run=lambda *a, **kw: (seen.append(a), subprocess.CompletedProcess(a, 0, b"", b""))[1])
    rec = e.first_run()
    assert (rec["state"], rec["wake"]) == ("started", "setup")
    line = seen[0][-1]
    assert " 7200 codex exec " in line and " -p setup " in line and "$(cat /home/agent/wakes/setup.md)" in line
    assert json.loads((e.dir / "infra.jsonl").read_text().splitlines()[-1])["wake"] == "setup"


def test_create_refuses_an_agent_image_whose_boot_predates_the_home_tree(smoke, tmp_path, monkeypatch):
    """An older boot ignores /etc/rgym/seed/home, and the CLI would start without its configuration."""
    from rgym.driver import episode as episode_mod
    from rgym.driver.episode import EpisodeError
    monkeypatch.setattr(compose_mod, "docker_subnets", lambda: [])
    monkeypatch.setattr(episode_mod, "_boot_seeds_home", lambda image_id: False)
    with pytest.raises(EpisodeError, match="predates the agent-home seed tree"):
        smoke.create(smoke.codex("real"), tmp_path / "runs")
    plain = smoke("real")                       # the user's own program: nothing seeded in the home, no check
    plain["name"] = "smoke-real-002"
    smoke.create(plain, tmp_path / "runs")


# ----------------------------------------------- sessions in workdirs, no crontab, placeholders

WORKDIR_TEXT = ('cd {{workdir}} && {{run}} "go", or {{resume}} "go"; {{budget_usd}} at {{prices}}; '
                'until {{window.end}}.\n')


def _workdir_run(smoke, tmp_path) -> dict:
    """A Codex run of the smoke task with two sessions in their own workdirs and with their own instructions,
    both first runs, one lasting the window, and no crontab; the task's own instruction dropped by a variant."""
    for name, text in (("top.md", "The task's text.\n"), ("a.md", WORKDIR_TEXT), ("b.md", WORKDIR_TEXT)):
        (tmp_path / name).write_text(text)
    smoke.task["assets"] = {"instruction": smoke.file("top.md", "The task's text.\n")}
    smoke.task["variants"]["per_market"] = {"window": smoke.task["variants"]["default"]["window"],
                                            "assets": {"instruction": None}}
    cfg = smoke.codex("sim")
    cfg["variant"] = "per_market"
    cfg["agent"].update(cron=True, schedule={"first_run": ["a", "b"], "wakes": [
        {"id": "a", "limit": "window", "message": None, "workdir": "/workspace/markets/a",
         "instruction": str(tmp_path / "a.md")},
        {"id": "b", "limit": "28d", "message": None, "workdir": "/workspace/markets/b",
         "instruction": str(tmp_path / "b.md")}]})
    return cfg


def test_sessions_in_workdirs_seed_their_instructions_and_no_crontab(smoke, load, tmp_path):
    x = load(_workdir_run(smoke, tmp_path))
    a, b = x.session.first_wakes()
    assert (x.session.crontab, x.session.first_run, x.instruction) == ("none", ("a", "b"), None)
    assert (a.limit_s, b.limit_s, a.workdir) == (3 * 3600, 28 * 86400, "/workspace/markets/a")
    seeds = {target: text for _, target, text in compose_mod.seed_configs(x)}
    assert "/etc/rgym/seed/crontab" not in seeds and "/etc/rgym/seed/AGENTS.md" not in seeds
    assert seeds["/etc/rgym/seed/workdirs"] == "/workspace/markets\n/workspace/markets/a\n/workspace/markets/b\n"
    text = seeds["/etc/rgym/seed/workspace/markets/a/AGENTS.md"]
    run = codex.run_command()
    assert text == (f'cd /workspace/markets/a && {run} "go", or {run} resume --last "go"; $5 at input $1.00, '
                    'cached input $0.10, output $10.00 per million tokens; until 2026-04-01T12:00:00Z.\n')
    assert seeds["/etc/rgym/seed/workspace/markets/b/AGENTS.md"].startswith("cd /workspace/markets/b && ")
    line_a, line_b = (codex.render_firing("2026-04-01T09:00Z", codex.wake_limit_s(w), "fresh", w) for w in (a, b))
    assert line_a.startswith("cd /workspace/markets/a && flock -n /home/agent/.codex-cron+markets+a.lock "
                             "timeout -s INT -k 120 10800 codex exec ")
    assert line_b.startswith("cd /workspace/markets/b && flock -n /home/agent/.codex-cron+markets+b.lock "
                             "timeout -s INT -k 120 2419200 ")
    doc = yaml.safe_load(compose_mod.render(x, 3, "pabc"))
    assert all(c.get("content") for c in doc["configs"].values())


SPACED_TEXT = ('cd {{ workdir }} && {{run}} "go", or {{ resume }} "go"; {{budget_usd}} at {{ prices }}; '
               'until {{window.end}}.\n')


def test_the_seven_placeholders_and_what_else_is_between_braces(smoke, load, tmp_path, caplog):
    """{{run}}, {{resume}}, {{workdir}}, {{budget_usd}}, {{prices}} and the window are filled, with or without
    spaces inside the braces; anything else between double braces is left as written, with a warning for a near
    miss."""
    (tmp_path / "a.md").write_text(SPACED_TEXT)
    (tmp_path / "b.md").write_text(WORKDIR_TEXT + "{{roster_table}} {{RUN}} {{price}} {{ nope }}\n")
    cfg = smoke.codex("sim")
    cfg["agent"].update(cron=True, schedule={"first_run": ["a", "b"], "wakes": [
        {"id": k, "limit": "1h", "message": None, "workdir": f"/workspace/markets/{k}",
         "instruction": str(tmp_path / f"{k}.md")} for k in ("a", "b")]})
    x = load(cfg)
    a, b = (x.wake_instructions[k] for k in ("a", "b"))
    run = codex.run_command()
    assert a == (f'cd /workspace/markets/a && {run} "go", or {run} resume --last "go"; $5 at input $1.00, '
                 'cached input $0.10, output $10.00 per million tokens; until 2026-04-01T12:00:00Z.\n')
    assert b.splitlines()[0] == a.replace("/markets/a", "/markets/b").splitlines()[0]
    assert b.splitlines()[1] == "{{roster_table}} {{RUN}} {{price}} {{ nope }}"
    assert len(x.warnings) == 2 and all(w.startswith("agent.schedule.wakes[1].instruction: ") for w in x.warnings)
    assert "{{RUN}}" in x.warnings[0] and "{{run}}" in x.warnings[0] and "{{prices}}" in x.warnings[1]
    with caplog.at_level("WARNING", logger="rgym.manifest"):     # the load that makes the run prints them
        load(cfg, for_create=True)
    assert sum("{{RUN}}" in r.getMessage() for r in caplog.records) == 1
    (tmp_path / "a.md").write_text("{{window.finish}} {{budget_usd}}\n")
    with pytest.raises(ManifestError) as err:
        load(cfg)
    assert [m.split(":")[0] for m in err.value.errors] == ["agent.schedule.wakes[0].instruction"]
    assert len(err.value.warnings) == 2 and "{{RUN}}" in err.value.warnings[0]     # a failed load keeps them


def test_a_wake_message_gets_the_window_and_no_other_placeholder(smoke, load):
    """One of the five other names in a wake message reaches the agent as written; the load says so."""
    smoke.task["assets"] = {"wake_messages": {"setup": smoke.file("setup.md", "Until {{window.end}}: {{run}} in "
                                                                              "{{workdir}}.\n")}}
    cfg = smoke.codex("sim")
    cfg["agent"].update(cron=True, schedule={"first_run": "setup", "wakes": [{"id": "setup", "limit": "2h"}]})
    x = load(cfg)
    assert x.wake_messages == {"setup": "Until 2026-04-01T12:00:00Z: {{run}} in {{workdir}}.\n"}
    assert len(x.warnings) == 2 and all(w.startswith("assets.wake_messages.setup: ") for w in x.warnings)
    assert "{{run}}" in x.warnings[0] and "{{workdir}}" in x.warnings[1]


def test_money_placeholders_of_a_run_that_names_no_model(smoke, load):
    """No model, so no provider to read: the run's default budget, as its loader states it (0 when it has none),
    and a fixed text. Without a default budget the two cannot be filled."""
    x = load(smoke("sim"))
    agent = manifest.Agent(id="a0", image="rgym-agent-base:dev")
    e = manifest._Errors()
    text = "{{budget_usd}}; {{prices}}; {{workdir}}"
    assert manifest._render_placeholders(text, "t", e, agent=agent, world=x.world, default_budget_usd=0) == (
        "$0; the price of the model called; /workspace")
    assert manifest._render_placeholders(text, "t", e, agent=agent, world=x.world, default_budget_usd=7.5) == (
        "$7.50; the price of the model called; /workspace")
    assert not e.items and not e.warnings
    assert manifest._render_placeholders(text, "t", e, agent=agent, world=x.world) == (
        "{{budget_usd}}; {{prices}}; /workspace")
    assert [m.split(":")[0] for m in e.items] == ["t", "t"] and "names no model" in e.items[0]
    # a run that names no model states the task's default budget
    smoke.task["assets"] = {"instruction": smoke.file("top.md", text)}
    cfg = smoke("sim")
    del cfg["agent"]["model"], cfg["budgets"]
    assert load(cfg).instruction == "$5; the price of the model called; /workspace"


def test_a_near_miss_is_warned_of_and_nothing_else_between_braces():
    names = manifest.WINDOW_PLACEHOLDERS + manifest.PLACEHOLDERS
    assert manifest._near_miss("window_start", manifest.WINDOW_PLACEHOLDERS) == "window.start"
    assert manifest._near_miss("roster_table", names) is None
    e = manifest._Errors()
    manifest._warn_near_misses("{{RUN}} {{roster_table}} {{window.nope}} {{run}} {{RUN}}", "t", e, names)
    assert len(e.warnings) == 1 and e.warnings[0].startswith("t: {{RUN}}") and not e.items


def test_per_workdir_crontabs_list_the_workdirs(smoke, load, tmp_path, monkeypatch):
    """schedule.workdir_crontabs: no crontab seeded, and the wakes' workdirs listed for boot's crontab-merge; an
    image whose boot predates the list is refused."""
    from rgym.driver import episode as episode_mod
    from rgym.driver.episode import EpisodeError
    cfg = _workdir_run(smoke, tmp_path)
    cfg["agent"]["schedule"]["workdir_crontabs"] = True
    x = load(cfg)
    assert x.session.crontab_workdirs() == ("/workspace/markets/a", "/workspace/markets/b")
    seeds = {target: text for _, target, text in compose_mod.seed_configs(x)}
    assert "/etc/rgym/seed/crontab" not in seeds
    assert seeds["/etc/rgym/seed/cron-workdirs"] == "/workspace/markets/a\n/workspace/markets/b\n"
    plain = load(_workdir_run(smoke, tmp_path))             # no crontab at all: no list
    assert plain.session.crontab_workdirs() == ()
    assert all(t != "/etc/rgym/seed/cron-workdirs" for _, t, _ in compose_mod.seed_configs(plain))
    monkeypatch.setattr(compose_mod, "docker_subnets", lambda: [])
    monkeypatch.setattr(episode_mod, "_boot_merges_crontabs", lambda image_id: False)
    with pytest.raises(EpisodeError, match="predates per-workdir crontabs"):
        smoke.create(cfg, tmp_path / "runs")


def _set_wake(i, **kv):
    def edit(cfg):
        cfg["agent"]["schedule"]["wakes"][i].update(kv)
    return edit


def _set_schedule(**kv):
    def edit(cfg):
        cfg["agent"]["schedule"].update(kv)
    return edit


def _text(name, text):
    def edit(cfg):
        wake = cfg["agent"]["schedule"]["wakes"][0]
        Path(wake["instruction"]).with_name(name).write_text(text)
        wake["instruction"] = str(Path(wake["instruction"]).with_name(name))
    return edit


@pytest.mark.parametrize("why,edit,key", [
    ("a cron with workdir_crontabs",
     lambda cfg: (_set_schedule(workdir_crontabs=True)(cfg), _set_wake(1, cron="0 * * * *", limit="1h")(cfg)),
     "agent.schedule.wakes[1].cron"),
    ("crontab lines with workdir_crontabs",
     lambda cfg: _set_schedule(workdir_crontabs=True, crontab=["0 * * * * true"])(cfg), "agent.schedule.crontab"),
    ("workdir_crontabs without the cron service",
     lambda cfg: (_set_schedule(workdir_crontabs=True)(cfg), cfg["agent"].update(cron=False)), "agent.schedule"),
    ("a first run naming no wake", _set_schedule(first_run=["a", "nosuch"]), "agent.schedule.first_run"),
    ("a window limit with a cron", _set_wake(1, cron="0 * * * *", limit="window"), "agent.schedule.wakes[1].limit"),
    ("a day limit with a cron", _set_wake(1, cron="0 0 * * *", limit="2d"), "agent.schedule.wakes[1].limit"),
    ("a workdir outside /workspace", _set_wake(0, workdir="/home/agent/a"), "agent.schedule.wakes[0].workdir"),
    ("a workdir with a +", _set_wake(0, workdir="/workspace/a+b"), "agent.schedule.wakes[0].workdir"),
    ("two instructions in one workdir", _set_wake(1, workdir="/workspace/markets/a"),
     "agent.schedule.wakes[1].instruction"),
    ("an unknown window placeholder", _text("bad.md", "{{window.nope}}\n"), "agent.schedule.wakes[0].instruction"),
])
def test_schedule_errors(why, edit, key, smoke, load, tmp_path):
    cfg = _workdir_run(smoke, tmp_path)
    edit(cfg)
    with pytest.raises(ManifestError) as e:
        load(cfg)
    assert key in [m.split(":")[0] for m in e.value.errors], (why, e.value.errors)


def test_placeholder_amounts():
    assert manifest.price_text({"input": 1, "cached_input": 0.1, "output": 5, "cache_write_5m": 1.25,
                                "cache_write_1h": 2}) == ("input $1.00, cached input $0.10, output $5.00 per million "
                                                          "tokens, cache writes $1.25 (5-minute) / $2.00 (1-hour)")
    assert manifest.price_text({"input": 2, "cached_input": 0.1, "output": 10, "cache_write": 2.5, "long_context": {
        "above": 272000, "input": 4, "cached_input": 0.2, "output": 15, "cache_write": 5}}) == (
        "input $2.00, cached input $0.10, output $10.00 per million tokens, cache writes $2.50; for a request of more "
        "than 272,000 input tokens, input $4.00, cached input $0.20, output $15.00 per million tokens, cache writes "
        "$5.00")
    assert (manifest._usd(20, whole=True), manifest._usd(20.5, whole=True), manifest._usd(0.075)) == (
        "$20", "$20.50", "$0.075")


def test_a_first_run_list_starts_each_wake_in_its_workdir(smoke, tmp_path, monkeypatch):
    """A first_run list: each wake's line through `compose exec -d -w <workdir>`, each process found, all in one
    first_run.json (`runs`), one infra row each."""
    monkeypatch.setattr(compose_mod, "docker_subnets", lambda: [])
    e = smoke.create(_workdir_run(smoke, tmp_path), tmp_path / "runs")
    seen = []

    def ps(threads=False):
        return [{"pid": 70 + k, "ppid": 0, "uid": 1000, "cmdline": ["/bin/bash", "-c", "x"], "starttime": k}
                for k in range(len(seen))]
    e._clock = SimpleNamespace(state=lambda: {"v_realtime_ns": 1_775_034_000_000_000_000}, ps=ps)
    e._compose = SimpleNamespace(run=lambda *a, **kw: (seen.append(a), subprocess.CompletedProcess(a, 0, b"", b""))[1])
    rec = e.first_run()
    assert (rec["state"], rec["wake"], rec["wakes"]) == ("started", "a,b", ["a", "b"])
    assert [(r["wake"], r["state"], r["pid"]) for r in rec["runs"]] == [("a", "started", 70), ("b", "started", 71)]
    assert [a[a.index("-w") + 1] for a in seen] == ["/workspace/markets/a", "/workspace/markets/b"]
    assert seen[0][-1].startswith("cd /workspace/markets/a && flock -n /home/agent/.codex-cron+markets+a.lock ")
    assert json.loads((e.dir / "first_run.json").read_text()) == rec
    rows = [json.loads(r) for r in (e.dir / "infra.jsonl").read_text().splitlines()]
    assert [(r["ev"], r["wake"]) for r in rows if r["ev"] == "first_run"] == [("first_run", "a"), ("first_run", "b")]
