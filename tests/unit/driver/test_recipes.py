"""Recipes and local builds (src/rgym/driver/recipes.py), on the toy content root under fixtures/toy_content/:
its recipe asks no source, so every test here runs it for real, as a process of its own."""

import json
import shutil
import socket
from datetime import datetime, timezone
from pathlib import Path

import pytest

from rgym.driver import artifacts, cli, recipes, registry

CONTENT = Path(__file__).resolve().parent / "fixtures" / "toy_content"
ROWS, TRUTH, LATE, NOTES = ("toy-letters-rows-v1", "toy-letters-truth-v1", "toy-letters-late-truth-v1",
                            "toy-letters-notes-v1")


def at(day: int, hour: int = 0) -> datetime:
    return datetime(2026, 3, day, hour, tzinfo=timezone.utc)


def quiet(line: str) -> None:
    pass


@pytest.fixture
def toy(monkeypatch, tmp_path):
    """(entries, data folder): the tests run from the toy content root, so rgym reads its registry as the current
    folder's, before its own, and finds the toy recipe under it; the data folder is empty."""
    monkeypatch.chdir(CONTENT)
    root = tmp_path / "data"
    monkeypatch.setenv("RGYM_DATA_ROOT", str(root))
    return recipes.registered(), root


def build(root: Path, first: int, end: int, made: int):
    """Build the days [first, end) of March 2026; `made` is the day of December 2026 the build is dated."""
    result = recipes.build(ROWS, window=(at(first), at(end)), root=root, say=quiet,
                           now=datetime(2026, 12, made, 9, tzinfo=timezone.utc))
    return result, recipes.get(result.build_id, root=root)


def test_a_recipe_run_builds_its_artifacts_under_one_build_id_and_a_run_resolves_to_them(toy, tmp_path, monkeypatch,
                                                                                        capsys):
    entries, root = toy
    assert cli.main(["data", "build", ROWS, "--window", "2026-03-01T00:00:00Z", "2026-03-03T00:00:00Z", "--yes"]) == 0
    [b] = recipes.builds(root)
    assert Path(capsys.readouterr().out.strip()) == b.path(ROWS)

    # the rows and their truth: two local builds of one build id, each with its own digest, manifest, stamp, record
    for name in (ROWS, TRUTH):
        rec, m = b.record(name), artifacts.read_manifest(b.manifest(name))
        assert rec["build_id"] == b.id and rec["artifacts"] == b.artifacts
        assert rec["registered_digest"] == entries[name]["digest"] != rec["digest"] == m["digest"]
        assert rec["window"] == {"start": "2026-03-01T00:00:00Z", "end": "2026-03-03T00:00:00Z"}
        assert artifacts.check(b.path(name), m) == [] and artifacts.is_verified(b.path(name), m["digest"])
    assert sorted(p.name for p in (b.path(ROWS) / "days").iterdir()) == ["2026-03-01.jsonl", "2026-03-02.jsonl"]
    # bytes that are the registry's are the registered artifact: its folder and a stamp, no record of a build
    notes = root / artifacts.dir_name(NOTES, entries[NOTES]["digest"])
    assert b.path(NOTES) == notes and notes.is_dir() and b.record(NOTES) is None
    assert artifacts.is_verified(notes, entries[NOTES]["digest"])
    assert LATE not in b.artifacts                       # the recipe skipped it: the window lacks its day
    assert not any((root / ".staging").iterdir()) and (root / ".build").is_dir()

    # a run inside the window takes that build for both artifacts, and its record says a local build
    chosen = recipes.choose([ROWS, TRUTH], start=at(1), end=at(2, 12), root=root)
    entry = recipes.run_entry(chosen, ROWS)
    assert chosen.id == b.id and (entry["origin"], entry["resolved"]) == ("local build", "local-build")
    assert (entry["path"], entry["digest"], entry["build"]["id"]) == (str(b.path(ROWS)), b.artifacts[ROWS], b.id)
    assert recipes.run_entry(chosen, NOTES)["origin"] == "registered"

    assert cli.main(["data", "build", "toy-letters-nothing-v1", "--yes"]) == 2         # not a registered name

    # a recipe whose source refuses this machine gives its reason and registers nothing
    refusing = tmp_path / "recipe.py"
    refusing.write_text("from rgym import recipe\n\n\ndef build(run):\n    run.say('asking the source')\n"
                        "    raise recipe.Unreachable('toy.invalid refused this machine (HTTP 451)')\n\n\n"
                        "raise SystemExit(recipe.main(build))\n")
    found = recipes.recipe_file                          # the toy entries get the refusing script, the others theirs
    monkeypatch.setattr(recipes, "recipe_file", lambda e: refusing if e["name"].startswith("toy-") else found(e))
    with pytest.raises(recipes.RecipeError) as err:
        recipes.build(ROWS, root=root, say=quiet)
    assert err.value.code == 1 and "toy.invalid refused this machine (HTTP 451)" in err.value.lines
    assert [x.id for x in recipes.builds(root)] == [b.id] and not any((root / ".staging").iterdir())


def test_the_truth_that_grades_a_run_is_the_one_built_with_its_data(toy):
    entries, root = toy
    _, short = build(root, 1, 3, made=1)                 # 2026-03-01 and 02
    _, long = build(root, 1, 7, made=2)                  # to 2026-03-06: it holds the late truth's day
    notes = {"artifact": NOTES, "origin": "registered", "build": None}

    def truth(name, data, **kw):
        return recipes.truth(name, data=data, entries=entries, root=root, **kw)

    # no data entry of the truth's recipe is a local build: the registered truth, never a locally built one
    assert truth(TRUTH, {"toy.notes": notes}) == {"origin": "registered"}
    with pytest.raises(recipes.RecipeError):
        truth(TRUTH, {"toy.notes": notes}, have_registered=False)
    # local rows of one build beside a registered copy of another entry: that build's truth
    mixed = {"toy.rows": recipes.run_entry(short, ROWS), "toy.notes": notes}
    got = truth(TRUTH, mixed)
    assert (got["origin"], got["build"]["id"], got["path"]) == ("local build", short.id, str(short.path(TRUTH)))
    # a truth that build skipped cannot be given; the build that holds its day gives it
    with pytest.raises(recipes.RecipeError):
        truth(LATE, mixed)
    assert truth(LATE, {"toy.rows": recipes.run_entry(long, ROWS)})["path"] == str(long.path(LATE))
    # local data of two builds: no truth describes it
    with pytest.raises(recipes.RecipeError) as err:
        truth(TRUTH, {"toy.rows": recipes.run_entry(short, ROWS), "toy.more": recipes.run_entry(long, ROWS)})
    assert short.id in str(err.value) and long.id in str(err.value)
    # the build's truth is no longer on this machine
    shutil.rmtree(short.path(TRUTH))
    with pytest.raises(recipes.RecipeError, match=short.id):
        truth(TRUTH, mixed)

    # a window no build holds: a new run takes none, and a run cannot be moved past the window of the build it has
    assert recipes.choose([ROWS], start=at(1), end=at(8), root=root) is None
    assert recipes.run_window(at(1), at(7, 6)) == (at(1), at(8))
    recipes.check_end(long, ROWS, at(7))
    with pytest.raises(recipes.RecipeError):
        recipes.check_end(short, ROWS, at(5), run_name="r1", label="toy.rows")


def test_an_older_build_stays_after_a_newer_one_and_the_run_that_recorded_it_still_resolves_it(toy, tmp_path):
    entries, root = toy
    _, old = build(root, 1, 3, made=1)
    recorded = recipes.run_entry(old, ROWS)              # what a run made on the first build keeps
    _, new = build(root, 1, 6, made=2)
    assert new.id != old.id and old.path(ROWS).is_dir() and new.path(ROWS) != old.path(ROWS)

    # a new run takes the newest build that covers it; the earlier run is bound to the build it recorded
    assert recipes.choose([ROWS, TRUTH], start=at(1), end=at(2), root=root).id == new.id
    assert recipes.run_entry(recipes.bound(recorded["build"]["id"], ROWS, root=root), ROWS) == recorded

    # the same bytes built a third time keep their first folder and its record; a registered folder that lacks a
    # file (a fetch that stopped) gains it, and a stamp that keeps no counts does not vouch for it afterwards
    notes, digest = old.path(NOTES), entries[NOTES]["digest"]
    (notes / "notes.json").unlink()
    artifacts.stamp_path(notes).write_text(json.dumps({"version": 1, "path": str(notes.resolve()), "digest": digest,
                                                       "host": socket.gethostname()}))
    again, none = build(root, 1, 3, made=3)
    assert none is None and (again.built[ROWS].build_id, again.built[ROWS].path) == (old.id, old.path(ROWS))
    assert recipes.run_entry(recipes.bound(old.id, ROWS, root=root), ROWS) == recorded
    assert (notes / "notes.json").is_file() and not artifacts.is_verified(notes, digest)

    # a registered folder that is a link to a folder lacking a file is refused, not reported as built
    held = shutil.copytree(notes, tmp_path / "held")
    (held / "notes.json").unlink()
    shutil.rmtree(notes)
    notes.symlink_to(held, target_is_directory=True)
    with pytest.raises(recipes.RecipeError, match="notes.json"):
        build(root, 1, 3, made=4)
    assert not (held / "notes.json").exists()
    notes.unlink()

    # once its folder is gone the run is refused: another build has other bytes
    shutil.rmtree(old.path(ROWS))
    with pytest.raises(recipes.RecipeError, match=old.id):
        recipes.bound(old.id, ROWS, root=root, run_name="r1")


def test_every_entry_of_rgyms_own_registry_is_planned_or_says_why_not(monkeypatch, tmp_path):
    """rgym's own registry against the tree, with nothing run: an entry with a recipe is planned with every entry
    that names the same recipe; a variable the recipe needs is asked for before anything starts; an entry with no
    route says what can be had and names the two ways to put a folder in place."""
    monkeypatch.chdir(tmp_path)                          # no registry and no .env of the current folder
    entries = registry.load()
    for var in {v for e in entries.values() if e["build"] for v in e["build"]["needs"]}:
        monkeypatch.delenv(var, raising=False)
        monkeypatch.delenv("RGYM_UPSTREAM_" + var, raising=False)
    planned = 0
    for name, entry in entries.items():
        build = entry["build"]
        if build and not build["needs"]:
            p = recipes.plan(name)
            assert p.script == registry.recipe_path(entry).resolve()
            assert set(p.names) == {n for n, e in entries.items() if e["build"] and e["build"]["recipe"] == p.recipe}
            assert set(p.about) == set(p.names) and build["source"] in p.about[name]
            planned += 1
            continue
        with pytest.raises(recipes.RecipeError) as err:
            recipes.plan(name)
        said = str(err.value)
        if build:
            assert err.value.code == 1 and any(var in said for var in build["needs"]), name
        elif entry["remotes"]:                          # no recipe, a published copy: fetching is its route
            assert f"rgym data fetch {name}" in said, name
        else:
            assert entry["availability"] in said and f"rgym debug data link {name} DIR" in said, name
    assert planned


def test_every_command_a_refusal_names_parses(tmp_path):
    """The commands fix_hint, an entry with no recipe, the refusals of a linked folder and the fetch's own lines
    print are commands the parser accepts."""
    import re
    from rgym.driver import datafetch
    entries = [{"name": "x-a-v1", "remotes": ["hf://datasets/o/r@" + "a" * 40], "build": {"recipe": "r.py"}},
               {"name": "x-b-v1", "build": {"recipe": "r.py"}}, {"name": "x-c-v1", "availability": "Ask its owner."},
               {"name": "x-d-v1"}]
    said = [artifacts.fix_hint(e, manifest="/m/other.json") for e in entries]
    said += [line for e in entries for line in recipes._not_built(e["name"], e)]
    linked = tmp_path / "x-a-v1-000000000000"
    linked.symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(datafetch.FetchError) as err:      # a fetch into a linked folder
        datafetch._refuse_link(datafetch.Want(entries[0], {}, []), linked, [])
    said += err.value.lines
    said += [line for e in entries for line in datafetch._other_route(e, later=True)]   # a fetch that failed
    said.append(datafetch._unvouched("x-a-v1", linked))   # files added to a folder no stamp vouches for
    # the data commands; "rgym" followed by another word is prose ("which rgym does not change")
    commands = {c.strip("`").rstrip(",;)") for line in said
                for c in re.findall(r"`?rgym (?:data|debug) [^`,;)]*", line)}
    assert any(c.startswith("rgym debug data link") for c in commands)
    assert any(c.startswith("rgym debug data unlink") for c in commands)
    assert {"rgym data fetch x-d-v1", "rgym data verify x-a-v1"} <= commands
    for c in commands:
        cli._parser().parse_args(c.split()[1:])


def test_a_window_shorter_than_a_second_is_refused_by_rgym(toy):
    with pytest.raises(recipes.RecipeError, match="START must lie before END") as err:
        recipes.plan(ROWS, window=["2026-03-01T00:00:00.4Z", "2026-03-01T00:00:00.9Z"])
    assert err.value.code == 2


def test_a_build_is_not_run_on_the_end_of_input_and_the_refusal_without_a_terminal_names_the_command(toy, monkeypatch,
                                                                                                    capsys):
    import io
    import os
    import sys
    _, root = toy
    window = ["--window", "2026-03-01T00:00:00Z", "2026-03-03T00:00:00Z"]
    master, slave = os.openpty()
    os.write(master, b"\x04")                           # Ctrl-D at the question
    monkeypatch.setattr(sys, "stdin", os.fdopen(slave, "r"))
    try:
        assert cli.main(["data", "build", ROWS, *window]) == 1
    finally:
        os.close(master)
        sys.stdin.close()
    assert "nothing was built" in capsys.readouterr().err and recipes.builds(root) == []
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    assert cli.main(["data", "build", ROWS, *window]) == 2
    assert f"run again with --yes: rgym data build {ROWS} {' '.join(window)} --yes" in capsys.readouterr().err
