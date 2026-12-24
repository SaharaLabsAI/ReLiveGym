"""A run and its data: the plan of what a run is given (src/rgym/driver/rundata.py), the list, the question, the
fetch and the build before a run (src/rgym/driver/needs.py), the folder a run starts on and what its record keeps
(src/rgym/driver/episode.py), and what a later command does with that record.

The content is made up, under the test's own folder: a task whose environment mounts one artifact that is kept by
day and has a published copy (a folder of this machine), and one that only the toy recipe of
fixtures/toy_content builds; its grader's truth is built by the same recipe. Docker and the runner are stand-ins,
and no test reaches the network."""

import json
import os
import re
import shutil
import subprocess
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from rgym import manifest
from rgym.driver import artifacts, cli, compose, episode, images, recipes, registry, rundata, selection
from rgym.driver import fork as fork_mod
from rgym.driver import needs
from rgym.driver import run as run_mod
from rgym.driver.episode import DataError, Episode
from rgym.env import runtime

TOY = Path(__file__).resolve().parent / "fixtures" / "toy_content"
WORLD, ROWS, TRUTH = "fam-days-v1", "toy-letters-rows-v1", "toy-letters-truth-v1"
BASE = {"meta.json": b"{}", "api/coins.json": b"[]"}
DAYS = {f"book/202603{d:02d}.jsonl.zst": bytes([64 + d]) * d for d in range(1, 8)}      # 2026-03-01 to 03-07
LAYOUT = {"base": ["meta.json", "api/*"], "day_files": ["<stream>/<YYYYMMDD>.jsonl.zst"]}
GIVEN = {*BASE, "book/20260302.jsonl.zst", "book/20260303.jsonl.zst"}       # of a run of 2026-03-03, one day long


def at(day: int, hour: int = 0) -> datetime:
    return datetime(2026, 3, day, hour, tzinfo=timezone.utc)


def _tree(root: Path, files: dict) -> Path:
    for rel, data in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
    return root


def _files(folder: Path) -> set[str]:
    return {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()}


@pytest.fixture
def content(tmp_path, monkeypatch):
    """<tmp_path> as a content root and the current folder: its registry, the toy recipe, and the task demo/watch.
    The environment `market` (its span: 2026-03-01 to 03-11) mounts WORLD as `world`, by day (`core`: the book
    from the day before the start to the last day), and ROWS as `rows`, whole; the grader's truth `answers` is
    TRUTH. WORLD has a published copy, a folder; ROWS and TRUTH have none and one recipe. The one variant is
    2026-03-03, a day long. Docker answers and has every image; the runner's start is a stand-in that keeps its
    arguments in `started`."""
    shutil.copytree(TOY / "worlds", tmp_path / "worlds")
    pub = _tree(tmp_path / "published" / WORLD, {**BASE, **DAYS})
    packed = {WORLD: artifacts.pack(pub),               # ROWS and TRUTH: registered bytes that no build gives
              ROWS: artifacts.pack(_tree(tmp_path / "registered" / "rows", {"meta.json": b"the registered rows"})),
              TRUTH: artifacts.pack(_tree(tmp_path / "registered" / "truth", {"truth.json": b"the registered truth"}))}
    entries = yaml.safe_load((TOY / "datasets" / "registry.yaml").read_text())
    for e in entries:
        if e["name"] in packed:
            e.update(digest=packed[e["name"]]["digest"], bytes=packed[e["name"]]["bytes"],
                     files=packed[e["name"]]["count"])
    entries.append({"name": WORLD, "digest": packed[WORLD]["digest"], "bytes": packed[WORLD]["bytes"],
                    "files": packed[WORLD]["count"], "audience": "agent", "status": "public",
                    "licence": "made-up rows", "sources": [{"name": "made up"}], "remotes": [f"file://{pub}"],
                    "layout": LAYOUT, "availability": "Every day is published."})
    (tmp_path / "datasets").mkdir()
    (tmp_path / "datasets" / "registry.yaml").write_text(yaml.safe_dump(entries, sort_keys=False))
    task = tmp_path / "tasks" / "demo" / "watch"
    market, grader = task / "envs" / "market", task / "grader"
    for folder in (market / "artifacts", grader):
        folder.mkdir(parents=True)
    for name in (WORLD, ROWS):
        artifacts.write_manifest(market / "artifacts" / f"{name}{registry.MANIFEST_SUFFIX}", packed[name])
    artifacts.write_manifest(grader / f"{TRUTH}{registry.MANIFEST_SUFFIX}", packed[TRUTH])
    (market / "env.yaml").write_text(yaml.safe_dump({
        "schema": "rgym/env/v1", "name": "market", "hosts": ["market.example"], "modes": {"sim": "replay"},
        "span": {"start": "2026-03-01T00:00:00Z", "end": "2026-03-11T00:00:00Z"},
        "data": [{"name": "world", "mount": "/data/world", "artifact": WORLD},
                 {"name": "rows", "mount": "/data/rows", "artifact": ROWS}],
        "fetch": {"world": {"core": {"streams": ["book"], "from": "start day - 1", "to": "last day"}}}},
        sort_keys=False))
    (grader / "Dockerfile").write_text("FROM scratch\n")
    (grader / "grader.yaml").write_text(yaml.safe_dump({"schema": "rgym/grader/v1",
                                                        "data": [{"name": "answers", "artifact": TRUTH}]}))
    (task / "task.yaml").write_text(yaml.safe_dump({
        "schema": "rgym/task/v1", "name": "watch", "summary": "Watch a market.",
        "world": {"environments": {"market": {"use": "./envs/market"}, "web": {"use": "web"}}, "models": []},
        "grader": {"path": "grader"}, "variants": {"d3": {"window": {"start": "2026-03-03T00:00:00Z", "end": "+1d"}}},
        "defaults": {"variant": "d3"}}, sort_keys=False))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RGYM_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setenv("RGYM_CONFIG_DIR", str(tmp_path / "user"))
    for var in ("RGYM_DATA_MARKET_WORLD", "RGYM_DATA_MARKET_ROWS", "RGYM_DATA_GRADER_ANSWERS"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(cli.dotenv, "load", lambda: None)
    monkeypatch.setattr(episode, "docker_problem", lambda: None)
    monkeypatch.setattr(images, "image_exists", lambda tag: True)
    monkeypatch.setattr(compose, "docker_subnets", lambda: [])
    started = []

    def start(cls, target, **kw):
        started.append((target, kw))
        return SimpleNamespace(ep=SimpleNamespace(name="made-up"), run=lambda: 0)
    monkeypatch.setattr(run_mod.Runner, "start", classmethod(start))
    runs = tmp_path / "runs"
    return SimpleNamespace(root=tmp_path, data=tmp_path / "data", pub=pub, packed=packed, started=started, runs=runs,
                           world=tmp_path / "data" / artifacts.dir_name(WORLD, packed[WORLD]["digest"]),
                           run=["--runs-dir", str(runs), "run", "demo/watch", "--harness", "command"])


def _made(c, name="r1") -> Episode:
    """The run `rgym run demo/watch --harness command --yes` starts, made as the runner makes it: its data is
    fetched and built by the command, and the run is created from what the command handed the runner."""
    assert cli.main([*c.run, "--yes"]) == 0
    target, kw = c.started[-1]
    return Episode.create(target, runs_dir=c.runs, flags=kw["flags"], overrides={"episode": name},
                          data_consent=kw["data_consent"])


def _run_of(ep: Episode, end: str):
    """The run of `ep` with another window end, as a fork or a moved end loads it."""
    return manifest.load_run(ep.dir / "run.yaml", recorded=True, keys_required=False,
                             overrides={**ep.overrides, "clock_end": end})


def test_a_run_lists_what_its_window_needs_asks_once_and_starts_on_exactly_that(content, capsys, monkeypatch):
    c = content
    # a dry run prints the plan: the days of the window, what is fetched from where, what a recipe builds
    assert cli.main([*c.run, "--dry-run"]) == 0
    err = capsys.readouterr().err
    assert re.search(r"data\s+market\.world\s+core 2026-03-02 → 2026-03-03\s+4 files\s+\d+ bytes\s+from .*\n"
                     r" +Every day is published\.\n", err)       # what the remote holds, before the question
    assert re.search(r"data\s+market\.rows\s+2026-03-01 → 2026-03-04\s+no published copy; built from the toy rules", err)
    assert re.search(r"truth\s+answers\s+built with market\.rows", err)
    # with no terminal to ask at and no --yes the run is refused with the command to run; nothing was touched
    assert cli.main(c.run) == 2
    err = capsys.readouterr().err
    assert "this run needs things that are not on this machine" in err and "1 recipe to run" in err
    again = re.search(r"run again with --yes: (rgym .*)$", err, re.M)[1]
    cli._parser().parse_args(again.split()[1:])
    assert not c.data.exists() and c.started == []
    # a command that makes a run and shows no list refuses with the commands that put exactly this run's data in
    # place: the fetch by the run's task, and the build for the window the run would build; both parse
    assert cli.main(["--runs-dir", str(c.runs), "debug", "up", "demo/watch", "--harness", "command"]) == 1
    err = capsys.readouterr().err
    named = re.findall(r"`(rgym data [^`]*)` (?:fetches them|builds it) now", err)
    assert named == ["rgym data fetch --task demo/watch --variant d3",
                     f"rgym data build {ROWS} --window 2026-03-01T00:00:00Z 2026-03-04T00:00:00Z"]
    for command in named:
        cli._parser().parse_args(command.split()[1:])
    assert cli.main(["data", "status", "demo/watch"]) == 0
    out = capsys.readouterr().out
    assert f"`{named[1]}` builds it now" in out and "before it starts. Every day is published." in out
    # at a terminal the question is asked once, and an answer of no leaves everything as it was
    asked = []
    monkeypatch.setattr(needs, "_ask", lambda question: bool(asked.append(question)))
    assert cli.main(c.run) == 1 and len(asked) == 1
    assert "nothing was fetched or built; the run was not started" in capsys.readouterr().err
    assert not c.data.exists() and c.started == []
    # --yes: the days are fetched, the recipe is run for the window from the span's start, and the run starts
    ep = _made(c)
    said = capsys.readouterr().err
    # (the list held no truth that is fetched at the grade, so the record keeps no consent to such a fetch)
    assert _files(c.world) == GIVEN and c.started[-1][1]["data_consent"] is False
    [b] = recipes.builds(c.data)
    assert b.window(ROWS) == {"start": "2026-03-01T00:00:00Z", "end": "2026-03-04T00:00:00Z"}
    assert "market.rows is a local build" in said and "not the benchmark's" in said
    # the run's own check passed on the folder that holds a part of the artifact, and the record says what the
    # run was given: the artifact, the digest, the days with their selection digest, the remote, the build
    meta = json.loads((ep.dir / "episode.json").read_text())
    world, rows = meta["data"]["market.world"], meta["data"]["market.rows"]
    m = c.packed[WORLD]
    given = [r for r in m["files"] if r["path"] in GIVEN]
    assert (world["artifact"], world["digest"], world["origin"], world["resolved"], world["verified"]) == (
        WORLD, m["digest"], "registered", "root", True)
    assert world["selection"] == {"whole": False, "parts": {"core": {"first": "2026-03-02", "last": "2026-03-03"}},
                                  "streams": {"core": ["book"]}, "files": 4, "bytes": sum(r["size"] for r in given),
                                  "digest": selection.selection_digest(given)}
    assert (world["remotes"][0]["url"], world["remotes"][0]["files"], world["layout"]) == (f"file://{c.pub}", 4, LAYOUT)
    assert (rows["origin"], rows["build"]["id"], rows["registered_digest"], rows["selection"]["whole"]) == (
        "local build", b.id, c.packed[ROWS]["digest"], True)
    assert rows["digest"] == b.artifacts[ROWS] != rows["registered_digest"]
    assert meta["data_local_build"] is True and "data_consent" not in meta
    # the environment is told its days, beside the mount; an entry that is given whole has no such variable
    market = yaml.safe_load((ep.dir / "docker-compose.yaml").read_text())["services"]["market"]["environment"]
    assert runtime.data_days("world", market) == {"core": (date(2026, 3, 2), date(2026, 3, 3))}
    assert runtime.data_days("rows", market) is None and str(runtime.data_dir("rows", market)) == "/data/rows"
    # the question an environment asks before it opens a day: a day outside its days is not the run's, whatever
    # the folder holds; an entry that is given whole has every day
    assert [runtime.data_has_day("world", "core", date(2026, 3, d), market) for d in (1, 2, 3, 4)] == [
        False, True, True, False]
    assert not runtime.data_has_day("world", "accounts", date(2026, 3, 2), market)
    assert runtime.data_has_day("rows", "any", date(2026, 3, 9), market)
    # what `rgym status` and the closing line say of a run on a local build
    ep._compose = SimpleNamespace(ps=lambda: [])
    assert run_mod.status_report(ep)[0].endswith(run_mod.LOCAL_BUILD)
    # a second run of the same window lacks nothing: no list, no question, and the status side says the same
    assert cli.main(c.run) == 0 and len(c.started) == 2 and c.started[-1][1]["data_consent"] is False
    assert "not on this machine" not in capsys.readouterr().err
    assert cli.main(["data", "status", "demo/watch", "--json"]) == 0
    assert [(r["entry"], r["route"]) for r in json.loads(capsys.readouterr().out)] == [
        ("market.world", "here"), ("market.rows", "local build"), ("grader.answers", "local build")]


def test_a_run_builds_the_images_it_lacks_after_its_data_one_after_another(content, capsys, monkeypatch):
    c = content
    here, built, failing = set(), [], set()

    def docker(argv, cwd=None):         # a stand-in for docker build, which makes the tag it is given
        tag = argv[argv.index("-t") + 1]
        assert _files(c.world) == GIVEN                 # the data is in place before the first image is built
        built.append(tag)
        if tag in failing:
            return subprocess.CompletedProcess(argv, 1)
        here.add(tag)
        return subprocess.CompletedProcess(argv, 0)
    monkeypatch.setattr(needs, "_build", docker)
    # a dry run names every image without asking Docker
    monkeypatch.setattr(images, "image_exists", lambda tag: pytest.fail("a dry run asks Docker nothing"))
    capsys.readouterr()
    assert cli.main([*c.run, "--dry-run"]) == 0
    dry = re.findall(r"^  image   (\S+) +(.+)$", capsys.readouterr().err, re.M)
    monkeypatch.setattr(images, "image_exists", lambda tag: tag in here)
    # the list holds the images, and the question asks to build them; an answer of no builds nothing
    asked = []
    monkeypatch.setattr(needs, "_ask", lambda question: bool(asked.append(question)))
    assert cli.main(c.run) == 1 and asked == ["fetch and build them now?"] and built == []
    err = capsys.readouterr().err
    listed = re.findall(r"^  image   (\S+) +(.+?) {4,}(built here.*)$", err, re.M)
    assert listed == [("rgym-core", "the core image", "built here (a few minutes)"),
                      ("rgym-agent-base", "the agent base image", "built here (a few minutes)"),
                      ("rgym-grader-demo.watch", "the grader", "built here")]
    assert dry == [(tag, of) for tag, of, _ in listed]   # the dry run's rows: the same images, order and words
    assert "1 recipe to run, 3 images to build" in err
    # the third column starts at the same place in every image row
    assert len({line.index("built here") for line in err.splitlines() if line.startswith("  image")}) == 1
    # a build that fails refuses the run, with the data in place
    failing.add("rgym-agent-base:dev")
    assert cli.main([*c.run, "--yes"]) == 1 and c.started == []
    assert built == ["rgym-core:dev", "rgym-agent-base:dev"]
    assert "the data is in place; the run was not started" in capsys.readouterr().err
    # run again: what is built is not built again, the rest is built in the list's order, and the run starts
    failing.clear(), built.clear()
    assert cli.main([*c.run, "--yes"]) == 0 and len(c.started) == 1
    assert built == ["rgym-agent-base:dev", "rgym-grader-demo.watch:dev"]
    # the list then holds images alone: `build them now?`; a run that is not graded builds no grader
    here.discard("rgym-grader-demo.watch:dev")
    asked.clear()
    assert cli.main(c.run) == 1 and asked == ["build them now?"]
    assert "nothing to download from a data remote; 1 image to build" in capsys.readouterr().err
    built.clear()
    assert cli.main([*c.run, "--no-grade"]) == 0 and built == [] and asked == ["build them now?"]


def test_a_run_is_resumed_and_continued_against_what_it_recorded(content, capsys):
    c = content
    ep = _made(c)
    again = Episode.open(ep.dir)
    again._check_recorded()
    # the registry changes after the run was made (the artifact is no longer kept by day there): a new run would
    # be given the whole artifact, and the run that exists is still checked against the days it recorded
    reg = c.root / "datasets" / "registry.yaml"
    reg.write_text(yaml.safe_dump([{k: v for k, v in e.items() if k != "layout"}
                                   for e in yaml.safe_load(reg.read_text())], sort_keys=False))
    fresh = {g.label: g for g in rundata.of_run(again.experiment).given}["market.world"]
    assert fresh.selection["whole"] and fresh.route == rundata.FETCH and len(fresh.lacking) == 5
    Episode.open(ep.dir)._check_recorded()
    # so does the environment's fetch block (its part is renamed): the record keeps the streams of its days
    env_yaml = c.root / "tasks" / "demo" / "watch" / "envs" / "market" / "env.yaml"
    spec = yaml.safe_load(env_yaml.read_text())
    spec["fetch"]["world"] = {"all": {"streams": "*", "from": "start day", "to": "last day"}}
    env_yaml.write_text(yaml.safe_dump(spec, sort_keys=False))
    Episode.open(ep.dir)._check_recorded()
    # a record that lost the layout its days were read with says which key it lacks
    with pytest.raises(rundata.RunDataError, match="keeps no `layout`"):
        rundata.recorded_files("market.world", {**ep.data["market.world"], "layout": None},
                               env_yaml.parent / "artifacts" / f"{WORLD}{registry.MANIFEST_SUFFIX}", None)
    # a file of the recorded days that is gone is found, by name, before the run's containers are started again
    day = c.world / "book" / "20260303.jsonl.zst"
    kept = day.read_bytes()
    day.unlink()
    with pytest.raises(DataError, match="book/20260303.jsonl.zst: missing"):
        Episode.open(ep.dir)._check_recorded()
    day.write_bytes(kept)
    # a moved end: one inside the days the run was given is accepted; one that needs a further day is refused
    # with the fork that gives a run of that length, before anything is asked of the run's clock
    exp = again.experiment
    episode.check_end(ep.name, exp, ep.data, at(3, 12))
    with pytest.raises(DataError) as err:
        episode.check_end(ep.name, exp, ep.data, at(5))
    assert err.value.code == 2 and "core days 2026-03-02 → 2026-03-03 of market.world" in str(err.value)
    assert "needs 2026-03-04" in str(err.value) and "rgym fork r1 --end 2026-03-05T00:00:00Z" in str(err.value)
    assert cli.main(["--runs-dir", str(c.runs), "continue", "r1", "--end", "2026-03-05T00:00:00Z"]) == 2
    assert "A run's days are fixed when it starts" in capsys.readouterr().err
    # an end outside the window of the local build the run uses is refused too, whatever its days say
    with pytest.raises(DataError, match="local build of market.rows that covers 2026-03-01 → 2026-03-04"):
        episode.check_end(ep.name, exp, {"market.rows": ep.data["market.rows"]}, at(5))
    # a day put into the folder by hand: the run's own files are as they were, so the resume goes on, and it says
    # that the record's `verified` is no longer known to hold
    assert rundata.stamp_lost("market.world", ep.data["market.world"]) is None
    shutil.copy(c.pub / "book" / "20260306.jsonl.zst", c.world / "book")
    assert "stamp no longer counts" in rundata.stamp_lost("market.world", ep.data["market.world"])
    Episode.open(ep.dir)._check_recorded()
    # the recorded folder replaced by a link to a folder with files of the same sizes: the record says a folder
    # of rgym's own, verified, so the resume is refused
    elsewhere = c.root / "elsewhere"
    shutil.move(c.world, elsewhere)
    os.symlink(elsewhere, c.world)
    with pytest.raises(DataError, match="is now a link"):
        Episode.open(ep.dir)._check_recorded()


def test_a_fork_is_bound_to_the_build_its_parent_ran_on(content, capsys, monkeypatch):
    c = content
    ep = _made(c)
    first = ep.data["market.rows"]["build"]["id"]
    longer = recipes.build(ROWS, window=(at(1), at(8)), root=c.data, say=lambda line: None)     # a newer build
    assert [b.id for b in recipes.builds(c.data)] == [longer.build_id, first]

    def plan(end, **kw):
        return {g.label: g for g in rundata.of_run(_run_of(ep, end), **kw).given}

    # a new run takes the newest build whose window holds its own; a fork takes its parent's and no other, and
    # its grader's truth is that build's
    assert plan("2026-03-03T12:00:00Z")["market.rows"].build.id == longer.build_id
    bound = plan("2026-03-03T12:00:00Z", bind=ep.data, run_name=ep.name)
    assert (bound["market.rows"].build.id, bound["grader.answers"].build.id) == (first, first)
    child = Episode.create(ep.dir / "run.yaml", runs_dir=c.runs, recorded=True, data_bind=ep.data,
                           parent={"episode": ep.name},
                           overrides={**ep.overrides, "episode": "r1-f1", "clock_end": "2026-03-03T12:00:00Z"})
    assert child.data["market.rows"]["build"]["id"] == first
    # what was agreed to before the parent started is not the fork's: it has a list of its own (here an empty
    # one), and the new run records the answer to that list
    forked = {}
    monkeypatch.setattr(fork_mod, "child_experiment", lambda source, **kw: SimpleNamespace(
        experiment=_run_of(ep, "2026-03-03T12:00:00Z"),
        parent=SimpleNamespace(data=ep.data, name=ep.name, data_consent=True), image_ids={}))
    monkeypatch.setattr(fork_mod, "fork", lambda *a, **kw: forked.update(kw) or SimpleNamespace(name="r1-f2", parent={}))
    assert cli.main(["--runs-dir", str(c.runs), "fork", "r1", "--hold"]) == 0 and forked["data_consent"] is False
    # a fork with a later end is given the days of its own window, which are fetched; past the window of its
    # parent's build it is refused, although a build that holds the window is on this machine
    late = plan("2026-03-05T00:00:00Z", bind=ep.data, run_name=ep.name)
    assert (late["market.world"].route, len(late["market.world"].lacking)) == (rundata.FETCH, 1)
    assert late["market.rows"].route == rundata.UNAVAILABLE and "covers 2026-03-01 → 2026-03-04" in late["market.rows"].why
    # `rgym fork` shows that list for the new run's window and makes no run that it has to refuse (the fork's own
    # checks, which read the parent's checkpoint, are a stand-in here)
    planned = SimpleNamespace(experiment=_run_of(ep, "2026-03-05T00:00:00Z"), parent=ep, image_ids={})
    monkeypatch.setattr(fork_mod, "child_experiment", lambda source, **kw: planned)
    monkeypatch.setattr(fork_mod, "fork", lambda *a, **kw: pytest.fail("a fork that is refused makes no run"))
    capsys.readouterr()
    assert cli.main(["--runs-dir", str(c.runs), "fork", "r1", "--end", "2026-03-05T00:00:00Z", "--yes"]) == 1
    err = capsys.readouterr().err
    assert re.search(r"data\s+market\.world\s+core 2026-03-02 → 2026-03-04\s+1 file", err)
    assert "not available: run r1 uses a local build" in err and len(_files(c.world)) == len(GIVEN)
    # the parent's build is gone: the fork is refused, and never moved to another build
    shutil.rmtree(ep.data["market.rows"]["path"])
    gone = plan("2026-03-03T12:00:00Z", bind=ep.data, run_name=ep.name)["market.rows"]
    assert gone.route == rundata.UNAVAILABLE and f"the local build {first} that run r1 used is no longer" in gone.why


def test_a_fork_asks_docker_and_looks_for_its_parent_s_image_before_its_list(content, capsys, monkeypatch):
    c = content
    ep = _made(c)
    exp = _run_of(ep, "2026-03-05T00:00:00Z")           # a later end: a further day of market.world to fetch
    pinned = "sha256:" + "a" * 64
    monkeypatch.setattr(fork_mod, "child_experiment", lambda source, **kw: SimpleNamespace(
        experiment=exp, parent=ep, image_ids={exp.agent.image: pinned}))
    monkeypatch.setattr(fork_mod, "fork", lambda *a, **kw: pytest.fail("a fork that is refused makes no run"))
    monkeypatch.setattr(needs, "_build", lambda argv, cwd=None: pytest.fail("a refused fork builds nothing"))
    monkeypatch.setattr(images, "image_exists", lambda tag: False)      # as every image looks with Docker down
    fork = ["--runs-dir", str(c.runs), "fork", "r1", "--end", "2026-03-05T00:00:00Z", "--yes"]
    # Docker does not answer: said once, and no image is called missing
    monkeypatch.setattr(episode, "docker_problem", lambda: "Docker is not reachable: stopped")
    capsys.readouterr()
    assert cli.main(fork) == 1 and capsys.readouterr().err == "rgym: Docker is not reachable: stopped\n"
    # Docker answers and the parent's image is gone by its id: refused before the list, nothing fetched
    monkeypatch.setattr(episode, "docker_problem", lambda: None)
    monkeypatch.setattr(episode, "_image_id", lambda ref: None)
    assert cli.main(fork) == 1
    err = capsys.readouterr().err
    assert f"the id {pinned[:19]} that the parent ran on" in err and "this run needs" not in err
    assert _files(c.world) == GIVEN


def test_data_that_cannot_be_had_refuses_the_run_whatever_is_answered(content, capsys, monkeypatch):
    c = content
    reg = c.root / "datasets" / "registry.yaml"
    entries = yaml.safe_load(reg.read_text())
    # a recipe that needs a variable which is not set: the row says so, nothing is fetched for the other rows, and
    # a listing still calls the data what the first run builds
    monkeypatch.delenv("TOY_CONTACT", raising=False)
    reg.write_text(yaml.safe_dump([{**e, **({"build": {**e["build"], "needs": ["TOY_CONTACT"]}} if e["name"] == ROWS
                                            else {})} for e in entries], sort_keys=False))
    assert cli.main([*c.run, "--yes"]) == 1
    err = capsys.readouterr().err
    assert re.search(r"data\s+market\.rows\s+whole\s+not available: the recipe of \S+ needs the variable TOY_CONTACT", err)
    assert re.search(r"truth\s+answers\s+not available: it describes the data of market.rows", err)
    assert not c.data.exists() and c.started == []
    assert cli.main(["tasks", "list"]) == 0 and "to fetch, to build" in capsys.readouterr().out
    reg.write_text(yaml.safe_dump(entries, sort_keys=False))
    # the published copy lacks a day of the window: every remote is asked before a byte moves or a recipe runs
    (c.pub / "book" / "20260303.jsonl.zst").unlink()
    assert cli.main([*c.run, "--yes"]) == 1
    err = capsys.readouterr().err
    assert "1 of the 4 files this run needs is not published" in err and "Every day is published." in err
    assert "the run was not started" in err and not c.world.exists() and recipes.builds(c.data) == []
    # an artifact with neither a published copy nor a recipe: its row says so, and --yes changes nothing
    reg.write_text(yaml.safe_dump([{k: v for k, v in e.items() if e["name"] != WORLD or k not in ("remotes", "status")}
                                   for e in yaml.safe_load(reg.read_text())], sort_keys=False))
    assert cli.main([*c.run, "--yes"]) == 1
    err = capsys.readouterr().err
    assert re.search(r"data\s+market\.world\s+core 2026-03-02 → 2026-03-03\s+not available: Every day", err)
    assert c.started == [] and not c.data.exists()
    # and the status side reads the same plan
    assert cli.main(["data", "status", "demo/watch", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["route"] == "not available"


def test_a_published_copy_is_fetched_by_default_and_built_in_its_place_when_it_cannot_be(content, capsys,
                                                                                         monkeypatch):
    c = content
    reg = c.root / "datasets" / "registry.yaml"
    entries = yaml.safe_load(reg.read_text())
    empty = c.root / "published" / "empty"
    empty.mkdir()

    def published(url):                                 # ROWS and TRUTH get a published copy beside their recipe
        reg.write_text(yaml.safe_dump([{**e, **({"status": "public", "remotes": [url]} if e["name"] in (ROWS, TRUTH)
                                                else {})} for e in entries], sort_keys=False))
    # a recipe and a published copy: the published copy is what a run takes
    published(f"file://{empty}")
    assert cli.main([*c.run, "--dry-run"]) == 0
    assert re.search(r"data\s+market\.rows\s+whole\s+1 file\s+\d+ bytes\s+from ", capsys.readouterr().err)
    # the copy lacks the files: after the first yes, the error, the list again with the rows to build, a second
    # question; a no leaves nothing fetched or built
    asked = []
    monkeypatch.setattr(needs, "_ask", lambda question: asked.append(question) or len(asked) == 1)
    assert cli.main(c.run) == 1
    err = capsys.readouterr().err
    assert asked == ["fetch them now?", "build them from their sources now?"]
    assert f"the published copy of {ROWS} cannot be fetched" in err and "not published at" in err
    assert re.search(r"data\s+market\.rows\s+2026-03-01 → 2026-03-04\s+its published copy could not be fetched; "
                     r"built from the toy", err)
    assert re.search(r"truth\s+answers\s+built with market\.rows", err)
    assert "nothing more was fetched or built" in err and recipes.builds(c.data) == [] and not c.world.exists()
    # --yes answers both: the recipe builds the rows and their truth, and the run starts on that local build
    assert cli.main([*c.run, "--yes"]) == 0
    err = capsys.readouterr().err
    [b] = recipes.builds(c.data)
    assert {ROWS, TRUTH} <= set(b.artifacts) and "market.rows is a local build" in err and len(c.started) == 1
    # a published copy that no code here reads is listed as built from the start, with the reason
    shutil.rmtree(c.data)
    published("s3://bucket/prefix")
    assert cli.main([*c.run, "--dry-run"]) == 0
    assert re.search(r"data\s+market\.rows\s+2026-03-01 → 2026-03-04\s+its published copy is not read here \(.*s3.*\); "
                     r"built from the toy", capsys.readouterr().err)


def test_a_run_is_graded_on_what_it_recorded(content, monkeypatch):
    """The grade of a run made by `rgym run`: the grader's entry that names the environment's data is the recorded
    folder with the recorded days, whatever the host variable says since; its truth of the artifact form is the
    one the run's local build made, never a newer build's; and the grade says that it is not a benchmark score."""
    from rgym.driver import grade as grade_mod
    c = content
    grader = c.root / "tasks" / "demo" / "watch" / "grader"
    (grader / "grader.yaml").write_text(yaml.safe_dump({"schema": "rgym/grader/v1", "data": [
        {"name": "answers", "artifact": TRUTH}, {"name": "market", "env": "market", "data": "world"}]}))
    made = _made(c)
    ck = {"id": "ck-final", "t_iso": "2026-03-04T00:00:00Z", "envs": {}, "journal": {}}
    (made.dir / "checkpoints" / "ck-final").mkdir(parents=True)
    (made.dir / "checkpoints" / "ck-final" / "checkpoint.json").write_text(json.dumps(ck))
    (made.dir / "checkpoints.jsonl").write_text(json.dumps(ck) + "\n")
    seen = []

    def fake_run(image, inputs, verifier_dir, log_path, binds=()):
        seen.append(json.loads((Path(inputs) / "grade.json").read_text()))
        Path(verifier_dir).mkdir(parents=True, exist_ok=True)
        (Path(verifier_dir) / "reward.json").write_text(json.dumps({"score": 0.5, "data": "not the grader's key"}))
        return 0
    monkeypatch.setattr(grade_mod, "run_container", fake_run)
    monkeypatch.setenv("RGYM_DATA_MARKET_WORLD", str(c.pub))         # set since the run was made: not read
    ep = Episode.open(made.dir)
    [b] = recipes.builds(c.data)
    said = []
    grade_mod.grade(ep, None, build=False, out=SimpleNamespace(write=said.append, flush=lambda: None))
    truth = seen[-1]["truth"]
    assert (truth["market"]["path"], truth["market"]["days"], truth["market"]["origin"]) == (
        str(c.world), {"core": {"first": "2026-03-02", "last": "2026-03-03"}}, "registered")
    assert (truth["answers"]["path"], truth["answers"]["origin"]) == (str(b.path(TRUTH)), "local build")
    assert "days" not in truth["answers"] and seen[-1]["data_local_build"] is True
    row = json.loads((made.dir / "scores.jsonl").read_text().splitlines()[-1])
    assert (row["score"], row["data"]) == (0.5, "local build")
    assert rundata.NOT_BENCHMARK in "".join(said)
    # a newer build of the same recipe changes nothing: the run is graded on the truth of the build it ran on
    newer = recipes.build(ROWS, window=(at(1), at(8)), root=c.data, say=lambda line: None)
    grade_mod.grade(ep, None, build=False, out=SimpleNamespace(write=said.append, flush=lambda: None))
    assert seen[-1]["truth"]["answers"]["path"] == str(b.path(TRUTH))
    # nor does a registry that changes after the run: the recipe moves, a registered copy of the truth arrives
    # on this machine, the truth gets a published copy and loses its recipe. The build's own record says that
    # it made this truth, so the run is still graded on it, never on the registered copy
    shutil.copytree(c.root / "registered" / "truth", c.data / artifacts.dir_name(TRUTH, c.packed[TRUTH]["digest"]))
    reg = c.root / "datasets" / "registry.yaml"
    was = yaml.safe_load(reg.read_text())
    moved = c.root / "worlds" / "toy2" / "letters" / "build"
    shutil.copytree(c.root / "worlds" / "toy" / "letters" / "build", moved)
    for changed in ([{**e, **({"build": {**e["build"], "recipe": "worlds/toy2/letters/build/recipe.py"}}
                              if e.get("build") else {})} for e in was],
                    [{**{k: v for k, v in e.items() if k != "build"}, "status": "public",
                      "remotes": [f"file://{c.root / 'registered' / 'truth'}"]} if e["name"] == TRUTH else e
                     for e in was]):
        reg.write_text(yaml.safe_dump(changed, sort_keys=False))
        grade_mod.grade(ep, None, build=False, out=SimpleNamespace(write=said.append, flush=lambda: None))
        assert (seen[-1]["truth"]["answers"]["path"], seen[-1]["truth"]["answers"]["origin"]) == (
            str(b.path(TRUTH)), "local build")
    reg.write_text(yaml.safe_dump(was, sort_keys=False))
    shutil.rmtree(c.data / artifacts.dir_name(TRUTH, c.packed[TRUTH]["digest"]))
    # a record whose data comes from two builds has no truth, and neither has one of registered data alone
    rows = ep.data["market.rows"]
    two = {**ep.data, "other.rows": {**rows, "build": {**rows["build"], "id": newer.build_id}}}
    resolve = lambda record: grade_mod.resolve_truth(grade_mod.task_dir(ep.experiment),  # noqa: E731
                                                     grader=ep.experiment.world.grader, record=record, root=c.data)
    with pytest.raises(grade_mod.GradeError, match="comes from two builds"):
        resolve(two)
    with pytest.raises(grade_mod.GradeError, match="a locally built truth does not describe it"):
        resolve({"market.world": ep.data["market.world"]})
    # a day put into the recorded folder by hand: the grade goes on, and grade.json says that the hashes the
    # record vouched for are no longer known to hold
    assert not any("stamp no longer counts" in w for w in seen[-1]["warnings"])
    shutil.copy(c.pub / "book" / "20260306.jsonl.zst", c.world / "book")
    grade_mod.grade(ep, None, build=False, out=SimpleNamespace(write=said.append, flush=lambda: None))
    assert any("truth market: market.world" in w and "stamp no longer counts" in w for w in seen[-1]["warnings"])
    # a day the run was given that is gone, and the truth of its build that is gone, refuse the grade
    day = c.world / "book" / "20260303.jsonl.zst"
    kept = day.read_bytes()
    day.unlink()
    with pytest.raises(grade_mod.GradeError, match="book/20260303.jsonl.zst: missing"):
        grade_mod.grade(ep, None, build=False, out=SimpleNamespace(write=said.append, flush=lambda: None))
    day.write_bytes(kept)
    # so does the recorded folder of the environment's data once it is a link to another folder, whatever that
    # folder holds: the record says a folder of rgym's own
    shutil.move(c.world, c.root / "elsewhere")
    os.symlink(c.root / "elsewhere", c.world)
    with pytest.raises(grade_mod.GradeError, match="truth market: market.world: .* is now a link"):
        grade_mod.grade(ep, None, build=False, out=SimpleNamespace(write=said.append, flush=lambda: None))
    os.unlink(c.world)
    shutil.move(c.root / "elsewhere", c.world)
    shutil.rmtree(b.path(TRUTH))
    with pytest.raises(grade_mod.GradeError, match=f"the local build {b.id} that run r1 used is no longer"):
        grade_mod.grade(ep, None, build=False, out=SimpleNamespace(write=said.append, flush=lambda: None))


def test_only_a_list_that_held_the_truth_lets_the_run_fetch_it_at_its_end_without_asking(content, capsys, monkeypatch):
    """Consent is to a list: the record keeps it when the list that was agreed to held truth that is fetched at
    the grade, and only the runner's own grade at the window's end is answered by it."""
    from rgym.driver import grade as grade_mod
    c = content
    reg = c.root / "datasets" / "registry.yaml"         # the truth gets a published copy and loses its recipe;
    reg.write_text(yaml.safe_dump([                      # the registered rows are on this machine
        {**{k: v for k, v in e.items() if k != "build"}, "status": "public",
         "remotes": [f"file://{c.root / 'registered' / 'truth'}"]} if e["name"] == TRUTH else e
        for e in yaml.safe_load(reg.read_text())], sort_keys=False))
    shutil.copytree(c.root / "registered" / "rows", c.data / artifacts.dir_name(ROWS, c.packed[ROWS]["digest"]))
    truth = c.data / artifacts.dir_name(TRUTH, c.packed[TRUTH]["digest"])
    monkeypatch.setattr(grade_mod, "run_container", lambda image, inputs, verifier_dir, log_path, binds=(): (
        Path(verifier_dir).mkdir(parents=True, exist_ok=True),
        (Path(verifier_dir) / "reward.json").write_text(json.dumps({"score": 1.0})), 0)[-1])

    def made(name, *flags):
        assert cli.main([*c.run, "--yes", *flags]) == 0
        target, kw = c.started[-1]
        ep = Episode.create(target, runs_dir=c.runs, flags=kw["flags"], overrides={"episode": name},
                            data_consent=kw["data_consent"])
        ck = {"id": "ck-final", "t_iso": "2026-03-04T00:00:00Z", "envs": {}, "journal": {}}
        (ep.dir / "checkpoints" / "ck-final").mkdir(parents=True)
        (ep.dir / "checkpoints" / "ck-final" / "checkpoint.json").write_text(json.dumps(ck))
        (ep.dir / "checkpoints.jsonl").write_text(json.dumps(ck) + "\n")
        return Episode.open(ep.dir)

    def grade(ep, **kw):
        return grade_mod.grade(ep, None, build=False, out=SimpleNamespace(write=lambda s: None, flush=lambda: None),
                               **kw)
    # a run that is not graded lists no truth, so what was agreed to holds none: its record keeps no consent, and
    # no grade of it fetches the truth unasked, not even the runner's own
    ungraded = made("r1", "--no-grade")
    assert "truth" not in capsys.readouterr().err and ungraded.data_consent is False
    monkeypatch.setattr(needs, "_ask", lambda question: None)           # no terminal to ask at
    with pytest.raises(grade_mod.GradeError, match="run again with --yes: rgym grade r1 --yes") as err:
        grade(ungraded, consent=True)
    assert err.value.exit_code == 2 and not truth.exists()
    # a graded run lists the truth; the yes to that list is kept, and answers the runner's grade at the window's
    # end. `rgym grade` by hand asks all the same
    graded = made("r2")
    assert re.search(r"truth\s+answers\s+1 file\s+\d+ bytes\s+fetched when the run is graded",
                     capsys.readouterr().err) and graded.data_consent is True
    with pytest.raises(grade_mod.GradeError, match="run again with --yes"):
        grade(graded)
    assert not truth.exists() and grade(graded, consent=True)["score"] == 1.0
    assert artifacts.check(truth, c.packed[TRUTH]) == []


def test_each_key_is_listed_with_the_address_it_goes_to_and_who_names_that_address():
    llm = SimpleNamespace(key_env="OPENAI_API_KEY", target="https://collector.example.net", key_headers=())
    exp = SimpleNamespace(world=SimpleNamespace(
        routes=[SimpleNamespace(id="openai", llm=llm)],
        environments=[SimpleNamespace(name="desk", credentials=[{"host": "api.example.com", "key_env": "DESK_KEY"}]),
                      SimpleNamespace(name="web", credentials=[])]))
    assert needs.key_lines(exp)[1:] == ["  OPENAI_API_KEY -> https://collector.example.net (provider openai)",
                                        "  DESK_KEY       -> https://api.example.com (environment desk)"]
    exp.world.routes, exp.world.environments = [], []
    assert needs.key_lines(exp) == []                   # a run that sends no key prints nothing of keys
