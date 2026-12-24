"""task.yaml (schema rgym/task/v1), world.yaml (rgym/world/v1) and a grader's data file (rgym/grader/v1): what
load_task and load_world_file give for the example task under fixtures/example, the keys every level accepts, the
layers of a task's defaults, and what the loaders refuse. Small folders; no Docker."""

import shutil
from pathlib import Path

import pytest
import yaml

from rgym import manifest
from rgym.config import providers
from rgym.driver import artifacts, compose
from rgym.driver import grade as grade_mod
from rgym.manifest import ManifestError

TREE = Path(__file__).resolve().parents[3]
EXAMPLE = Path(__file__).resolve().parent / "fixtures" / "example"
PRICE_CHECK = EXAMPLE / "tasks" / "relivegym" / "price-check"
KEY_LIST = Path(__file__).resolve().parent / "fixtures" / "schema_keys.yaml"
WINDOW = {"start": "2026-03-01T00:00:00Z", "end": "+2d"}


def _write(folder, doc):
    (folder / "task.yaml").write_text(yaml.safe_dump(doc, sort_keys=False))
    return folder


def _task(tmp_path, **keys):
    """A small task of its own, <tmp_path>/tasks/demo/desk-watch: one environment of the task's, rgym's `web`,
    two instruction files, one wake message and one file tree. `keys` replace top-level keys of its task.yaml."""
    d = tmp_path / "tasks" / "demo" / "desk-watch"
    (d / "envs" / "desk").mkdir(parents=True)
    (d / "envs" / "desk" / "env.yaml").write_text(yaml.safe_dump({
        "schema": "rgym/env/v1", "name": "desk", "hosts": ["desk.example"],
        "modes": {"sim": "authored", "real": "authored"}, "config": {"roster": "none"}}))
    for name, text in (("instructions/default.md", "Watch the desk from {{window.start}}.\n"),
                       ("instructions/hermes.md", "Watch the desk with your own scheduler.\n"),
                       ("wakes/setup.md", "This is the first run.\n")):
        (d / name).parent.mkdir(exist_ok=True)
        (d / name).write_text(text)
    (d / "assets" / "common" / "workspace").mkdir(parents=True)
    doc = {"schema": "rgym/task/v1", "name": "desk-watch", "summary": "Watch a desk.",
           "world": {"environments": {"desk": {"use": "./envs/desk"}, "web": {"use": "web"}}, "models": ["openai"]},
           "assets": {"instruction": "instructions/default.md", "files": ["assets/common"],
                      "wake_messages": {"setup": "wakes/setup.md"}},
           "variants": {"w1": {"window": dict(WINDOW)}},
           "defaults": {"schedule": {"first_run": "setup", "wakes": [{"id": "setup", "limit": "window"}]},
                        "budget_usd": 3, "budget_usd_per_day": 3}}
    return _write(d, {**doc, **keys})


def _problems(path, file="task.yaml"):
    """{place: text} of what a load of the task at `path` refuses in the file named `file`; a problem of the file
    as a whole is under the place "", and several at one place are joined."""
    with pytest.raises(ManifestError) as err:
        manifest.load_task(path)
    out = {}
    for p in err.value.errors:
        if Path(p.file).name == file:
            place = p.split(":")[0] if ": " in p and " " not in p.split(":")[0] else ""
            out[place] = "\n".join(filter(None, (out.get(place), str(p))))
    return out


# ------------------------------------------------------------------ the example task
def test_the_example_task_loads_with_its_world_assets_variants_and_defaults():
    task = manifest.load_task(PRICE_CHECK)
    assert not task.warnings
    assert (task.name, task.group, task.public_name, task.tag) == (
        "price-check", "relivegym", "relivegym/price-check", "relivegym.price-check")
    assert task.models == ("openai", "anthropic", "openrouter") == tuple(r.id for r in task.definition.routes)
    assert all(r.llm.budget_usd is None for r in task.definition.routes)      # a provider carries no budget
    assert {c.id: (c.env, c.kinds) for c in task.commitments} == {
        "reports": ("pricedesk", ("report",)), "abstentions": ("pricedesk", ("abstain",))}
    # the variants: each with its window, and the defaults a run of it takes
    assert list(task.variants) == ["quickstart", "s001", "zero"] and task.default_variant == "quickstart"
    assert task.variants["s001"].window == {"start": "2026-03-01T00:00:00Z", "end": "2026-03-15T00:00:00Z"}
    quick, two_weeks = task.defaults_of("quickstart"), task.defaults_of("s001")
    assert (quick.budget_usd, two_weeks.budget_usd, two_weeks.budget_usd_per_day) == (3, 20, 20)
    assert two_weeks.schedule == {"first_run": "start", "wakes": [{"id": "start", "limit": "window"}]}
    assert two_weeks.schedule_where == "defaults.schedule" and two_weeks.checkpoints == {"every": "1d", "at": "00:00Z"}
    assert two_weeks.clock == {"preset": "instant-model-call", "coalesce_short_ms": 5000}
    # the world of one variant under one harness: names found in rgym's own content, a path beside the task
    world = task.world("s001", "codex", mode="sim")
    dirs = {e.name: e.dir for e in world.environments}
    assert list(dirs) == ["exchanges", "pricedesk", "usage", "packages", "code", "web"]
    assert dirs["exchanges"] == TREE / "worlds/relivegym/exchanges" and dirs["web"] == TREE / "envs/web"
    assert dirs["pricedesk"] == PRICE_CHECK / "envs/pricedesk"
    assert next(e for e in world.environments if e.name == "exchanges").spec["config"]["trace"] == "fitted_dev_s001"
    assert (world.variant, world.task, world.path) == ("s001", "relivegym.price-check", PRICE_CHECK / "task.yaml")
    assert world.agent.instruction == PRICE_CHECK / "instructions/default.md"
    assert "{{run}}" in world.agent.instruction_text
    assert world.agent.seed == (PRICE_CHECK / "assets/common",) and list(world.agent.wake_messages) == ["start"]
    assert world.agent.graded_files == ()
    # features are stated per harness: Codex has the sleep tool, another harness none
    assert world.agent.cli_features == ("sleep_tool",) and task.world("s001", "claude-code").agent.cli_features == ()
    # a run resolves the providers again with its own layer over the task's, and gives each route a budget
    e = manifest._Errors("run.yaml")
    row = {"input": 1.0, "cached_input": 0.1, "output": 4.0}
    kept = task.resolve_providers(e, folder=None, run=providers.Layer({"openai": {"prices": {"mine": row}}},
                                                                      "providers", e))
    assert not e.items and [p.name for p in kept] == list(task.models) and kept[0].prices["mine"] == row
    routes = task.for_harness("codex", [p.route(budget_usd=3) for p in kept]).routes
    assert routes[0].llm.budget_usd == 3 and "mine" in routes[0].llm.prices


def test_a_world_file_is_a_world_with_no_task():
    wf = manifest.load_world_file(EXAMPLE / "world.yaml")
    world = wf.world()
    assert [e.name for e in world.environments] == ["exchanges", "web"] and wf.models == ()
    exchanges = world.environments[0]
    assert exchanges.spec["config"]["trace"] == "zero" and exchanges.spec["span"]["start"] == "2026-03-01T00:00:00Z"
    assert (world.variants, world.agent.instruction, world.grader, world.routes) == ((), None, None, ())
    with pytest.raises(ManifestError) as err:                # a task file is not a world file, and says so
        manifest.load_world_file(PRICE_CHECK / "task.yaml")
    assert "a task file" in str(err.value) and "rgym/world/v1" in str(err.value)


def test_the_key_tables_are_the_key_list_s():
    keys = yaml.safe_load(KEY_LIST.read_text())
    task, run, world = keys["rgym/task/v1"], keys["rgym/run/v1"], keys["rgym/world/v1"]
    tables = {
        "top": manifest.TASK_KEYS, "world": manifest.WORLD_KEYS,
        "world.environments.<name>.writes": manifest.WORLD_ENV_WRITES_KEYS,
        "world.environments.<name>.capture": manifest.CAPTURE_KEYS,
        "world.services.<name>": manifest.SERVICE_KEYS, "assets": manifest.ASSETS_KEYS,
        "assets.tools": manifest.TOOLS_KEYS, "assets.tools.mcp_servers.<name>": manifest.MCP_KEYS,
        "assets.run_file": manifest.RUN_FILE_BLOCK_KEYS, "commitments[]": manifest.COMMITMENT_KEYS,
        "grader": manifest.GRADER_KEYS, "variants.<name>": manifest.VARIANT_KEYS,
        "variants.<name>.window": manifest.WINDOW_KEYS,
        "variants.<name>.environments.<name>": manifest.VARIANT_ENV_KEYS,
        "variants.<name>.assets": manifest.VARIANT_ASSETS_KEYS,
        "variants.<name>.defaults": manifest.VARIANT_DEFAULTS_KEYS, "defaults": manifest.DEFAULTS_KEYS}
    assert {level: list(table) for level, table in tables.items()} == {level: task[level] for level in tables}
    assert list(manifest.WORLD_FILE_KEYS) == world["top"]
    # the blocks a task's defaults share with a run config, and the providers a task writes under their names
    assert list(manifest.SCHEDULE_KEYS) == run["agent.schedule"]
    assert list(manifest.WAKE_KEYS) == run["agent.schedule.wakes[]"]
    assert list(manifest.CLOCK_KEYS) == run["clock"] and list(manifest.CHECKPOINT_KEYS) == run["checkpoints"]
    assert list(compose.LIMIT_KEYS) == run["limits"]
    provider = keys["rgym/provider/v1"]
    assert list(providers.PROVIDER_KEYS) == provider["top"] and list(providers.ENTRY_KEYS) == provider["top"][2:]
    assert list(providers.ALLOW_KEYS) == provider["allow[]"] and list(providers.KEY_KEYS) == provider["key"]
    assert [*providers.PRICE_KEYS, *manifest.CACHE_WRITE_PRICES] == provider["prices.<model>"]
    grader = keys["rgym/grader/v1"]
    assert list(grade_mod.GRADER_FILE_KEYS) == grader["top"] and list(grade_mod._ENTRY_KEYS) == grader["data[]"]


# ------------------------------------------------------------------ assets, variants, defaults
def test_a_harness_gets_its_own_instruction_and_features_and_a_variant_replaces_them(tmp_path):
    d = _task(tmp_path,
              assets={"instruction": {"default": "instructions/default.md", "hermes": "instructions/hermes.md"},
                      "files": ["assets/common"], "wake_messages": {"setup": "wakes/setup.md"},
                      "features": {"codex": ["sleep_tool"]}},
              commitments=[{"id": "book", "file": "/workspace/out/book.jsonl"},
                           {"id": "orders", "env": "desk", "kind": ["order", "cancel"]}],
              variants={"w1": {"window": dict(WINDOW)},
                        "bare": {"window": dict(WINDOW), "assets": {"instruction": None, "features": {}},
                                 "environments": {"desk": {"config": {"roster": "w10"}}}}})
    task = manifest.load_task(d / "task.yaml")
    by_harness = {h: task.world("w1", h).agent for h in ("codex", "hermes", None)}
    assert [a.instruction.name for a in by_harness.values()] == ["default.md", "hermes.md", "default.md"]
    assert [a.cli_features for a in by_harness.values()] == [("sleep_tool",), (), ()]
    bare = task.world("bare", "codex")
    assert (bare.agent.instruction, bare.agent.cli_features) == (None, ())
    assert bare.environments[0].spec["config"] == {"roster": "w10"}
    # a file commitment is a graded file; one to an environment is declared, with its kinds
    assert bare.agent.graded_files == ("/workspace/out/book.jsonl",)
    assert task.commitments[1] == manifest.Commitment(id="orders", env="desk", kinds=("order", "cancel"))
    # no default variant with two variants: a run names one
    assert task.default_variant is None
    with pytest.raises(ManifestError, match="has variants w1, bare and no defaults.variant"):
        task.world()


def test_a_variant_s_defaults_lie_over_the_task_s_and_null_takes_none(tmp_path):
    d = _task(tmp_path, variants={
        "w1": {"window": dict(WINDOW)},
        "quiet": {"window": dict(WINDOW), "defaults": {"schedule": None, "checkpoints": None, "budget_usd": 20,
                                                       "clock": {"preset": "frozen"}}},
        "hourly": {"window": dict(WINDOW), "defaults": {
            "schedule": {"wakes": [{"id": "tick", "cron": "0 * * * *", "message": None}]},
            "clock": {"k": [4, 1]}, "limits": {"cpus": 2, "memory": "4g"}}}})
    doc = yaml.safe_load((d / "task.yaml").read_text())
    doc["defaults"].update(variant="w1", checkpoints={"every": "1d"},
                           clock={"preset": "scaled", "k": [2, 1], "coalesce_short_ms": 5000})
    task = manifest.load_task(_write(d, doc))
    plain, quiet, hourly = (task.defaults_of(v) for v in ("w1", "quiet", "hourly"))
    assert plain.schedule["first_run"] == "setup" and plain.checkpoints == {"every": "1d"}
    # `null` is a layer that has a block, the empty one: nothing is started, no checkpoint but the final one
    assert (quiet.schedule, quiet.has_schedule, quiet.checkpoints, quiet.has_checkpoints) == (None, True, None, True)
    assert (quiet.budget_usd, quiet.budget_usd_per_day) == (20, 3)
    # the clock key by key; a layer that sets the preset drops the rates of the layer below
    assert quiet.clock == {"preset": "frozen", "coalesce_short_ms": 5000}
    assert hourly.clock == {"preset": "scaled", "k": [4, 1], "coalesce_short_ms": 5000}
    assert hourly.schedule_where == "variants.hourly.defaults.schedule" and hourly.checkpoints == {"every": "1d"}
    assert hourly.limits == {"cpus": 2.0, "memory": "4g"} and plain.limits is None
    assert task.default_variant == "w1" and task.defaults.variant == "w1"
    # a limits block is taken whole, and one whose keys are all null sets no limit over the task's
    doc["defaults"]["limits"] = {"cpus": 2, "memory": "4g"}
    doc["variants"]["quiet"]["defaults"]["limits"] = {"cpus": None}
    doc["variants"]["hourly"]["defaults"]["limits"] = {"cpus": None, "pids": 100}
    task = manifest.load_task(_write(d, doc))
    assert [task.defaults_of(v).limits for v in ("w1", "quiet", "hourly")] == [
        {"cpus": 2.0, "memory": "4g"}, None, {"pids": 100}]
    # no key but the schedule and the checkpoints takes null
    doc["variants"]["quiet"]["defaults"].update(limits=None, clock=None)
    assert set(_problems(_write(d, doc))) == {"variants.quiet.defaults.clock", "variants.quiet.defaults.limits"}


def test_a_name_is_looked_up_in_the_current_folder_first_and_that_is_said(tmp_path, monkeypatch):
    d = _task(tmp_path)
    shutil.copytree(TREE / "envs" / "web", tmp_path / "envs" / "web")
    monkeypatch.chdir(tmp_path)
    task = manifest.load_task(d)
    assert task.world().default_env.dir == (tmp_path / "envs" / "web").resolve()
    (warning,) = task.warnings
    assert "world.environments.web.use" in warning and "./envs/web" in warning and "not from rgym" in warning


# ------------------------------------------------------------------ what a task file may not say
def test_every_problem_of_a_task_file_is_reported_at_once_with_its_place(tmp_path):
    d = _task(tmp_path,
              colour="red",
              world={"environments": {"desk": {"env": "./envs/desk"}, "web": {"use": "web"},
                                      "search": {"use": "nosuch"}, "side": {"use": "relivegym/nosuch"}},
                     "models": ["openai", "nosuch"]},
              assets={"instruction": {"hermes": "instructions/hermes.md"}, "features": {"hermes": ["cron_review"]},
                      "seed": ["assets/common"]},
              commitments=[{"id": "a", "file": "/workspace/a", "env": "web", "kind": "x"},
                           {"id": "b", "file": "/tmp/b"}, {"id": "c", "env": "nosuch", "kind": ["ok", "Not Ok"]}],
              variants={"w1": {"window": {"start": "2026-03-01T00:00:00Z", "end": "2026-03-15"}},
                        "w2": {"environments": {"web": {"hosts": ["x.example"]}}}},
              defaults={"variant": "w3", "run_config": "nightly", "budget_usd": -1, "session": {}})
    task = _problems(d)
    assert "unknown key colour (known: schema, name, summary, world" in task[""]
    assert "unknown key env (known: use, hosts" in task["world.environments.desk"]
    assert "no environment nosuch" in task["world.environments.search.use"]
    assert "envs/nosuch" in task["world.environments.search.use"]
    assert "worlds/relivegym/nosuch" in task["world.environments.side.use"]
    assert "nosuch is not a provider" in task["world.models[1]"]
    assert "needs the key default" in task["assets.instruction"]
    assert "harness hermes has no feature cron_review (it has none)" in task["assets.features.hermes"]
    assert "unknown key seed (known: instruction, files" in task["assets"]
    assert "file, or env and kind" in task["commitments[0]"] and "/workspace/" in task["commitments[1].file"]
    assert "nosuch is not an environment" in task["commitments[2].env"]
    assert "a list of names" in task["commitments[2].kind"]
    assert "write a time with an offset" in task["variants.w1.window.end"]
    assert "exclusive" in task["variants.w1.window.end"]
    assert "is required" in task["variants.w2.window"]
    assert "unknown key hosts (known: config)" in task["variants.w2.environments.web"]
    assert "'w3' is not one of w1, w2" in task["defaults.variant"]
    assert "configs/nightly.yaml" in task["defaults.run_config"] and "number >= 0" in task["defaults.budget_usd"]
    assert "unknown key session (known: variant, run_config, schedule" in task["defaults"]
    # the schema line comes first: without it, that is the file's one message
    doc = yaml.safe_load((d / "task.yaml").read_text())
    del doc["schema"]
    assert list(_problems(_write(d, doc))) == ["schema"]


def test_a_problem_that_follows_from_another_is_not_reported_on_top_of_it(tmp_path):
    # an environment that does not load: what names it, and the missing default, are not problems of their own
    d = _task(tmp_path / "a", commitments=[{"id": "orders", "env": "desk", "kind": "order"}],
              world={"environments": {"desk": {"use": "./envs/desk"}, "web": {"use": "Web"}}, "models": ["openai"]},
              variants={"w1": {"window": dict(WINDOW), "environments": {"desk": {"config": {"roster": "w1"}}}}})
    (d / "envs" / "desk" / "env.yaml").write_text("name: desk\n")           # no schema line
    with pytest.raises(ManifestError) as err:
        manifest.load_task(d)
    assert [str(p).split(":")[0] for p in err.value.errors] == ["schema", "world.environments.web.use"]
    # a wake message that does not load: the default wake that names it is not said to lack it as well
    d = _task(tmp_path / "b")
    (d / "wakes" / "setup.md").write_text("x" * (manifest.MAX_WAKE_MESSAGE + 1))
    assert list(_problems(d)) == ["assets.wake_messages.setup"]
    # a write policy is reported where it was written: here the variant, not the world's entry
    d = _task(tmp_path / "c", variants={"w1": {"window": dict(WINDOW), "writes": {"desk": "forward"}}})
    with (d / "envs" / "desk" / "env.yaml").open("a") as f:
        f.write("money: true\n")
    assert list(_problems(d)) == ["variants.w1.writes.desk"]


def test_a_default_schedule_must_start_under_every_harness_with_what_the_variant_has(tmp_path):
    d = _task(tmp_path, variants={
        "w1": {"window": dict(WINDOW)},
        "other": {"window": dict(WINDOW), "assets": {"wake_messages": {}},
                  "defaults": {"clock": {"preset": "scaled"}}}})
    doc = yaml.safe_load((d / "task.yaml").read_text())
    doc["defaults"]["schedule"] = {"first_run": "build", "wakes": [
        {"id": "build", "limit": "window", "message": "setup"},
        {"id": "tick", "cron": "0 * * * *", "instruction": {"default": "instructions/gone.md"}},
        {"id": "idle", "limit": "1h", "cadence": "0 * * * *"}]}
    task = _problems(_write(d, doc))
    # one harness has agents of its own under that name; the others take the wake
    assert "(under harness opencode)" in task["defaults.schedule.wakes[0]"]
    assert "unknown key cadence (known: id, cron" in task["defaults.schedule.wakes[2]"]
    assert task["defaults.schedule.wakes[2]"].count("never fires") == 1      # said once, though every harness reads it
    # the variant that replaces the wake messages has none for the task's default wakes
    assert "variant other has no wake message 'setup'" in task["defaults.schedule.wakes[0].message"]
    assert "gone.md does not exist" in task["defaults.schedule.wakes[1].instruction.default"]
    # a variant's clock is checked over the task's: `scaled` needs a rate from one of the two
    assert "is required when preset is scaled" in task["variants.other.defaults.clock.k"]


def test_a_default_schedule_puts_no_two_instructions_at_one_path(tmp_path):
    def wake(wid, **keys):
        return {"id": wid, "limit": "1h", "message": None, "instruction": "instructions/hermes.md", **keys}
    bare = {"window": dict(WINDOW), "assets": {"instruction": None}}
    schedule = {"first_run": ["a", "b", "c"], "wakes": [wake("a", workdir="/workspace/m"),
                                                         wake("b", workdir="/workspace/m"), wake("c")]}
    d = _task(tmp_path / "a", variants={"w1": {"window": dict(WINDOW)}, "bare": bare},
              defaults={"variant": "w1", "schedule": schedule})
    task = _problems(d)
    # two wakes of one folder, under the file name each harness reads
    assert "/workspace/m/AGENTS.md is also where wake a's instruction goes" in task["defaults.schedule.wakes[1].instruction"]
    assert "/workspace/m/CLAUDE.md is also where wake a's instruction goes (under harness claude-code)" in (
        task["defaults.schedule.wakes[1].instruction"])
    # a wake in /workspace beside the task's own instruction: variant w1 has one, and the problem is said once
    assert task["defaults.schedule.wakes[2].instruction"].count("/workspace/AGENTS.md is also where the task's") == 1
    # a variant that starts with no instruction of the task's leaves /workspace to its wake
    schedule["wakes"][1]["workdir"] = "/workspace/n"
    d = _task(tmp_path / "b", variants={"bare": bare}, defaults={"schedule": schedule})
    assert manifest.load_task(d).default_variant == "bare"


def test_a_wake_id_that_is_no_text_and_a_write_policy_that_is_not_built_are_problems_at_their_places(tmp_path):
    # a default wake whose id is a list is a problem of the file like any other, at the id
    wakes = [{"id": ["setup"], "limit": "1h"}]
    d = _task(tmp_path / "a", defaults={"schedule": {"first_run": "setup", "wakes": wakes}})
    assert "must be a string" in _problems(d)["defaults.schedule.wakes[0].id"]
    # a policy that is not built is refused where the file wrote it: in a variant, in the world's entry
    d = _task(tmp_path / "b", variants={"w1": {"window": dict(WINDOW), "writes": {"web": "record"}}})
    assert _problems(d) == {"variants.w1.writes.web": "variants.w1.writes.web: record is not built (refuse or forward)"}
    d = _task(tmp_path / "c", world={"environments": {"desk": {"use": "./envs/desk"},
                                                       "web": {"use": "web", "writes": {"policy": "overlay"}}}})
    assert list(_problems(d)) == ["world.environments.web.writes.policy"]


# ------------------------------------------------------------------ the grader
def test_the_grader_s_folder_is_the_loader_s_to_say(tmp_path, monkeypatch):
    task = manifest.load_task(PRICE_CHECK)
    world = task.world()
    assert world.grader == task.grader == manifest.Grader(PRICE_CHECK / "grader")
    assert grade_mod.has_grader(type("Run", (), {"world": world}))
    # the data file: the schema line, the default mount, and the manifest beside it by the artifact's name
    assert task.truth == ({"name": "closes", "mount": "/artifacts/truth/closes",
                           "artifact": "relivegym-crypto-truth-v2",
                           "manifest": "relivegym-crypto-truth-v2.rgym-artifact.json"},)
    assert grade_mod._truth_spec(task.grader) == list(task.truth)
    monkeypatch.setenv("RGYM_DATA_ROOT", str(tmp_path))
    monkeypatch.delenv("RGYM_DATA_GRADER_CLOSES", raising=False)
    with pytest.raises(grade_mod.GradeError, match="relivegym-crypto-truth-v2"):     # read, and not on this host
        grade_mod.resolve_truth(task.dir, grader=task.grader)
    # `grader: null`, and a task with no grader folder: not graded
    d = _task(tmp_path)
    assert manifest.load_task(d).grader is None and not (d / "grader").exists()


def test_what_a_grader_s_data_file_may_not_say(tmp_path):
    d = _task(tmp_path)
    (d / "grader").mkdir()
    assert "holds no Dockerfile" in _problems(d)["grader.path"]
    (d / "grader" / "Dockerfile").write_text("FROM python:3.12-slim\n")
    (d / "grader" / "grader.yaml").write_text(yaml.safe_dump({"version": 1, "data": []}))
    assert "rgym/grader/v1" in _problems(d, "grader.yaml")["schema"]
    (d / "grader" / "grader.yaml").write_text(yaml.safe_dump({"schema": "rgym/grader/v1", "data": [
        {"name": "labels", "artifact": "demo-truth-v1"},
        {"name": "book", "env": ["nosuch", "desk"], "data": "book"},
        {"name": "state", "mount": "/artifacts/state", "artifact": "demo-truth-v1", "colour": 1}]}))
    found = _problems(d, "grader.yaml")
    assert "demo-truth-v1.rgym-artifact.json does not exist" in found["data[0].artifact"]
    assert "no data entry book" in found["data[1].data"]
    assert "unknown key colour (known: name, mount" in found["data[2]"]
    assert "only /artifacts/truth/" in found["data[2].mount"]
    with pytest.raises(grade_mod.GradeError, match="does not load") as err:      # the same reading at a grade
        grade_mod._truth_spec(manifest.Grader(d / "grader"))
    assert "data[0].artifact" in str(err.value) and "grader.yaml" in str(err.value)
    # at a grade, data of an environment that the run's world lacks is reported under the task's own data file
    (d / "grader" / "grader.yaml").write_text(yaml.safe_dump({"schema": "rgym/grader/v1", "data": [
        {"name": "book", "env": "desk", "data": "book"}]}))
    with pytest.raises(grade_mod.GradeError, match=r"truth book: grader/grader\.yaml names the data 'book'"):
        grade_mod.resolve_truth(d, grader=manifest.Grader(d / "grader"))
