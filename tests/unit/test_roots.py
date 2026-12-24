"""Where rgym finds its own files (rgym.roots): the source tree of a checkout, the copy an installed package carries,
and the order in which content is looked for."""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from rgym import roots
from rgym.driver import registry

TREE = Path(__file__).resolve().parents[2]
TASK = "tasks/relivegym/price-check"
# What the exchanges and the Reddit recipes read from their own folders.
READ_BESIDE = ("worlds/relivegym/exchanges/build/generate_traces.py",
               "worlds/relivegym/exchanges/build/generator_params_v1.json",
               "worlds/relivegym/exchanges/build/limiters.yaml",
               "worlds/relivegym/exchanges/build/calibration/bitstamp.json",
               "worlds/relivegym/exchanges/build/calibration/coinbase.json",
               "worlds/relivegym/exchanges/build/calibration/coingecko.json",
               "worlds/relivegym/exchanges/build/calibration/okx.json",
               "worlds/relivegym/reddit/build/cells.yaml")

# Run in a fresh interpreter that imports rgym from an installed-style copy: every place a module reads rgym's own
# files from, a first-party task by its path, by its name and through a shipped config, the example world by its
# name (as `rgym bash --world` opens it, and as a run config's world_file), the registry with the recipe of every
# entry that has one, and what each image build would hand to Docker (the build is recorded, not run).
INSTALLED_PROBE = f"""
import json, subprocess
import rgym
from rgym import manifest, roots
from rgym.driver import artifacts, images, registry
from rgym.harness import codex

task = roots.first_party() / {TASK!r}
loaded = manifest.load_task(task)
world = loaded.world(loaded.default_variant)
by_name = manifest.find_task("relivegym/price-check")
run = manifest.load_run(manifest.run_target("relivegym/price-check", config="quickstart"),
                        env={{"OPENAI_API_KEY": "sk-1"}})
from rgym.driver import worldshell
shell = worldshell.open_world("examples/garden")
garden = manifest.load_run({{"schema": "rgym/run/v1", "world_file": "examples/garden",
                             "agent": {{"harness": "command", "cron": False}},
                             "window": {{"start": "2026-03-01T09:00:00Z"}}}}, env={{}})
calls = []
images.build(images.cli_names(), worlds=[task / "task.yaml"], exists=lambda tag: True,
             run=lambda argv, cwd: calls.append((argv, str(cwd))) or subprocess.CompletedProcess(argv, 0))
print(json.dumps({{
    "package": rgym.__file__,
    "places": [str(p) for p in (roots.first_party(), manifest.ROOT, registry.DEFAULT, artifacts.TREE,
                                images.context_root())],
    "env_dirs": [str(e.dir) for w in (world, run.world, garden.world) for e in w.environments],
    "worlds": [str(shell.world_file), str(garden.world.path)],
    "task_file": str(by_name),
    "run_task": str(run.world.path),
    "registry": len(registry.load()),
    "recipes": sorted({{str(registry.recipe_path(e)) for e in registry.load().values() if e["build"]}}),
    "feature_keys": codex.feature_keys(),
    "calls": calls,
}}))
"""


def test_an_installed_copy_reads_everything_from_the_content_it_carries(tmp_path):
    site = tmp_path / "site"
    shutil.copytree(TREE / roots.PACKAGE_SOURCE, site / "rgym", ignore=shutil.ignore_patterns("__pycache__"))
    roots.copy_shipped(TREE, site / "rgym" / roots.SHIPPED_DIR)      # what the wheel's build step adds
    content = (site / "rgym" / roots.SHIPPED_DIR).resolve()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    probe = tmp_path / "probe.py"
    probe.write_text(INSTALLED_PROBE)
    r = subprocess.run([sys.executable, str(probe)], cwd=elsewhere, capture_output=True, text=True, timeout=120,
                       env={**os.environ, "PYTHONPATH": str(site)})
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert Path(out["package"]).resolve().is_relative_to(site.resolve())
    for p in out["places"] + out["env_dirs"]:
        assert Path(p).resolve().is_relative_to(content), p
    assert Path(out["task_file"]) == Path(out["run_task"]) == content / TASK / "task.yaml"
    assert [Path(p) for p in out["worlds"]] == [content / "examples" / "garden" / "world.yaml"] * 2
    assert out["registry"] > 0 and out["feature_keys"]
    assert out["recipes"] and all(Path(p).is_relative_to(content) and Path(p).is_file() for p in out["recipes"])
    assert any("images/core/Dockerfile" in argv for argv, _ in out["calls"])
    for argv, cwd in out["calls"]:
        assert Path(cwd) == content
        used = [argv[argv.index("-f") + 1], argv[-1]]
        used += [a.split("=", 1)[1] for a in argv[argv.index("-f"):] if a.startswith("rgym-layers=")]
        for p in used:
            assert (Path(cwd) / p).exists(), (argv, p)


def test_the_copy_keeps_file_modes_and_hidden_files_and_leaves_caches_and_keys_out(tmp_path):
    tree = tmp_path / "tree"
    for part in (*roots.FOLDERS, roots.PACKAGE_SOURCE):
        (tree / part).mkdir(parents=True)
    for name in roots.FILES:
        (tree / name).write_text("x\n")
    seed = tree / "tasks" / "t" / "seed"
    (seed / "program").mkdir(parents=True)
    (seed / "program" / "run").write_text("#!/bin/sh\n")
    (seed / "program" / "run").chmod(0o755)
    (seed / "notes").mkdir()
    (seed / "notes" / ".gitkeep").write_text("")
    (seed / ".env").write_text("OPENAI_API_KEY=sk-1\n")
    (seed / "__pycache__").mkdir()
    (seed / "__pycache__" / "m.cpython-312.pyc").write_bytes(b"")
    (tree / "shim" / "build").mkdir()
    (tree / "shim" / "build" / "libvtime.so").write_bytes(b"")
    (tree / "worlds" / "f" / "s" / "build").mkdir(parents=True)         # a recipe's folder: content, not build output
    (tree / "worlds" / "f" / "s" / "build" / "recipe.py").write_text("")
    dest = tmp_path / "out"
    (dest / "stale").mkdir(parents=True)
    roots.copy_shipped(tree, dest)
    out = dest / "tasks" / "t" / "seed"
    assert os.access(out / "program" / "run", os.X_OK) and (out / "notes" / ".gitkeep").is_file()
    assert not any(p.exists() for p in (out / ".env", out / "__pycache__", dest / "shim" / "build", dest / "stale"))
    assert all((dest / name).is_file() for name in roots.FILES) and (dest / roots.PACKAGE_SOURCE).is_dir()
    assert (dest / "worlds" / "f" / "s" / "build" / "recipe.py").is_file()
    (tree / "datasets").rmdir()
    with pytest.raises(FileNotFoundError, match="datasets"):
        roots.copy_shipped(tree, dest)


def test_the_copy_carries_every_recipe_the_registry_names_and_the_files_beside_it(tmp_path):
    """A recipe lives in a folder named build inside the content (worlds/<family>/<source>/build/). That folder is
    content, not build output: the copy holds every script the registry names and every file of its folder."""
    dest = tmp_path / "content"
    roots.copy_shipped(TREE, dest)
    recipes = {e["build"]["recipe"] for e in registry.load(TREE / "datasets" / "registry.yaml").values() if e["build"]}
    assert recipes, "no entry of datasets/registry.yaml names a recipe"
    beside = {str(p.relative_to(TREE)) for r in recipes for p in (TREE / r).parent.rglob("*")
              if p.is_file() and "__pycache__" not in p.parts and p.name != ".DS_Store"}
    assert beside >= {*recipes, *READ_BESIDE}
    assert sorted(p for p in beside if not (dest / p).is_file()) == []


def test_git_ignores_the_build_output_by_its_path_and_no_other_folder_named_build():
    """.gitignore names the build output as roots.BUILD_OUTPUT does, by its path from the root of the tree: the
    time library compiled in place (`make -C shim`) is never committed, and a recipe's folder is still tracked,
    which a bare `build/` would ignore."""
    lines = {line.strip() for line in (TREE / ".gitignore").read_text(encoding="utf-8").splitlines()}
    assert lines >= {f"/{p}/" for p in roots.BUILD_OUTPUT}
    assert not lines & {"build", "build/", "**/build", "**/build/"}


def test_a_checkout_is_its_own_root_and_the_current_folder_is_searched_first(tmp_path, monkeypatch):
    assert roots.source_tree() == TREE and roots.first_party() == TREE
    monkeypatch.chdir(tmp_path)
    assert roots.trees() == [roots.Root(".", tmp_path.resolve()), roots.Root("rgym", TREE)]
    # installed content packages lie between the two: all of them in a listing, none for a name with no prefix
    assert roots.search() == [roots.trees()[0], *roots.packages(), roots.trees()[1]]
    assert roots.search_for(None) == roots.trees()
    monkeypatch.chdir(TREE)
    assert roots.trees() == [roots.Root("rgym", TREE)]


def test_no_module_finds_rgyms_files_by_counting_folders_up_from_its_own():
    """Only rgym.roots knows where rgym's own files are: counted from a module's file, they are a checkout's,
    which an installed copy does not have."""
    upward = re.compile(r"__file__.*(parents\[|\.parent\.parent|dirname\(os\.path\.dirname)")
    hits = [f"{p.relative_to(TREE)}:{i}" for p in sorted((TREE / roots.PACKAGE_SOURCE).rglob("*.py"))
            if p.name != "roots.py"
            for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1) if upward.search(line)]
    assert hits == []
