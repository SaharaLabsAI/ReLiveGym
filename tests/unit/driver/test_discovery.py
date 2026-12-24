"""Content found by name (src/rgym/discovery.py) in the current folder, in installed content packages
(src/rgym/roots.py: packages) and in rgym's own content: the order, the line for a hidden name, the packages that are
refused, when a package's code runs, the data registry a package brings, a package's task loaded and run by
name, the listings and the cards of `rgym tasks` and `rgym envs` with a package installed, a package's content as
declared data for `rgym data status` and the clean-up, and the images of a package's task built by name. The
content package is made up in a temporary folder, with a hand-written dist-info so that its entry points resolve;
nothing is installed and nothing is fetched. No Docker."""

import importlib
import json
import logging
import re
import shutil
import subprocess
import sys
from importlib import metadata
from pathlib import Path

import pytest
import yaml

from rgym import discovery, manifest, roots
from rgym.driver import artifacts, cli, compose as compose_mod, images, registry, worldinfo
from rgym.driver.episode import Episode
from rgym.manifest import ManifestError

EXAMPLE = Path(__file__).resolve().parent / "fixtures" / "example"
ARTIFACT = "acme-ledger-v1"
KEYS = {"OPENAI_API_KEY": "sk-1"}
ENTRY_POINTS = "[rgym.tasks]\n{p} = {m}:tasks\n[rgym.envs]\n{p} = {m}:envs\n[rgym.datasets]\n{p} = {m}:datasets\n"


def _dist_info(site, dist, module, prefix, version="1.0.0", entry_points=ENTRY_POINTS):
    """What an installer writes beside a package, by hand: the name, the version and the entry points."""
    info = site / f"{dist.replace('-', '_')}-{version}.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {dist}\nVersion: {version}\n")
    (info / "entry_points.txt").write_text(entry_points.format(p=prefix, m=module))


def _package(site, dist="acme-content", module="acme_content", prefix="acme", versions=None, **info):
    """A made-up content package in the folder `site`: the module `module` with the environment `ledger` (a
    Dockerfile and one data entry of its own), the task `orders`, which reaches that environment by a relative
    path, and a registry with the artifact, its manifest and its recipe. Returns the module's folder."""
    pkg = site / module
    ledger, orders = pkg / "envs" / "ledger", pkg / "tasks" / "orders"
    for d in (ledger / "artifacts", ledger / "build", orders, pkg / "datasets", site / "rows"):
        d.mkdir(parents=True, exist_ok=True)
    (site / "rows" / "book.jsonl").write_text('{"order": 1}\n')
    m = artifacts.pack_to(site / "rows", ledger / "artifacts" / f"{ARTIFACT}{registry.MANIFEST_SUFFIX}")
    (pkg / "datasets" / "registry.yaml").write_text(yaml.safe_dump([{
        "name": ARTIFACT, "digest": m["digest"], "bytes": m["bytes"], "files": m["count"], "audience": "agent",
        "status": "build-only", "licence": "made-up rows", "sources": [{"name": "made up"}],
        "build": {"recipe": "envs/ledger/build/recipe.py", "source": "nothing", "time": "a second"}}]))
    (ledger / "build" / "recipe.py").write_text("")
    (ledger / "Dockerfile").write_text("FROM rgym-core:dev\n")
    (ledger / "env.yaml").write_text(yaml.safe_dump({
        "schema": "rgym/env/v1", "name": "ledger", "hosts": ["ledger.example"], "image": "Dockerfile",
        "modes": {"sim": "authored", "real": "authored"},
        "data": [{"name": "book", "mount": "/data/book", "artifact": ARTIFACT}]}))
    (orders / "instruction.md").write_text("Keep the ledger until {{window.end}}.\n")
    (orders / "task.yaml").write_text(yaml.safe_dump({
        "schema": "rgym/task/v1", "name": "orders", "summary": "Keep a ledger of orders.",
        "world": {"environments": {"ledger": {"use": "../../envs/ledger"}, "web": {"use": "web"}},
                  "models": ["openai"]},
        "assets": {"instruction": "instruction.md"}, "grader": None,
        "variants": {"w1": {"window": {"start": "2026-03-01T00:00:00Z", "end": "+2d"}}},
        "defaults": {"variant": "w1", "budget_usd": 3, "budget_usd_per_day": 3}}, sort_keys=False))
    (pkg / "__init__.py").write_text(
        "from pathlib import Path\n_HERE = Path(__file__).resolve().parent\n"
        "tasks, envs, datasets = _HERE / 'tasks', _HERE / 'envs', _HERE / 'datasets'\n"
        + (f"RGYM_VERSIONS = {versions!r}\n" if versions is not None else ""))
    _dist_info(site, dist, module, prefix, **info)
    importlib.invalidate_caches()           # a module written after its folder was first searched
    return pkg


@pytest.fixture
def site(tmp_path, monkeypatch):
    """A folder on the module search path, as a site-packages folder is, for made-up packages, whose
    distributions are the only ones installed; and a current folder with no content of its own. The modules a
    test's packages bring are forgotten after it."""
    folder = tmp_path / "site"
    folder.mkdir()
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(tmp_path / "elsewhere")
    monkeypatch.syspath_prepend(str(folder))
    # only what a test puts in the folder is installed, whatever the interpreter running the tests has
    monkeypatch.setattr(roots, "_entry_points", lambda: [
        point for dist in metadata.distributions(path=[str(folder)]) for point in dist.entry_points])
    roots.forget_packages()
    before = set(sys.modules)
    yield folder
    for name in set(sys.modules) - before:
        if name.partition(".")[0].startswith("acme"):
            del sys.modules[name]
    roots.forget_packages()


def _names(found):
    return {f.name: f.origin for f in found}


def test_names_are_found_in_the_current_folder_then_in_packages_then_in_rgym(site, tmp_path, monkeypatch):
    pkg = _package(site)
    assert roots.packages() == (roots.Package("acme-content", "1.0.0", "acme", pkg / "tasks", pkg / "envs",
                                              pkg / "datasets"),) and roots.refused() == ()
    assert [type(r).__name__ for r in roots.search()] == ["Root", "Package", "Root"]
    # a package's names carry its prefix, beside rgym's own; each answer has the name and the prefix together
    envs = _names(discovery.environments())
    assert (envs["acme/ledger"], envs["web"], envs["relivegym/newswire"]) == ("acme-content", "rgym", "rgym")
    assert _names(discovery.tasks())["acme/orders"] == "acme-content"
    task = discovery.find(discovery.TASK, "acme/orders")
    assert (task.prefix, task.own, task.path, task.version, task.hides) == ("acme", "orders", pkg / "tasks" / "orders",
                                                                           "1.0.0", ())
    assert [h.name for h in discovery.harnesses()] == list(discovery.harness_names()) and \
        {"codex", "claude-code", "command"} <= set(discovery.harness_names())
    assert discovery.find(discovery.HARNESS, "codex").origin == "rgym"
    assert discovery.find(discovery.TASK, "a/b/c") is None
    # the current folder comes first: its folders hide a package's name and one of rgym's, and each says what it hides
    project = tmp_path / "project"
    shutil.copytree(pkg / "envs" / "ledger", project / "worlds" / "acme" / "ledger")
    shutil.copytree(roots.first_party() / "envs" / "web", project / "envs" / "web")
    monkeypatch.chdir(project)
    ledger, web = (discovery.find(discovery.ENVIRONMENT, n) for n in ("acme/ledger", "web"))
    assert (ledger.origin, ledger.path, [h.origin for h in ledger.hides]) == (
        ".", project / "worlds" / "acme" / "ledger", ["acme-content"])
    assert (web.origin, [h.origin for h in web.hides]) == (".", ["rgym"])
    assert [p.origin for p in discovery.places(discovery.ENVIRONMENT, "acme/ledger")] == [".", "acme-content", "rgym"]
    assert [p.origin for p in discovery.places(discovery.ENVIRONMENT, "web")] == [".", "rgym"]
    listed = {f.name: f for f in discovery.environments()}
    assert listed["acme/ledger"].origin == "." and [h.origin for h in listed["acme/ledger"].hides] == ["acme-content"]
    # a folder has one name, however it is reached: a package's by its prefix, any other by the shape of its path
    named = discovery.name_of(discovery.ENVIRONMENT, pkg / "tasks" / "orders" / ".." / ".." / "envs" / "ledger")
    assert (named.name, named.origin, named.version) == ("acme/ledger", "acme-content", "1.0.0")
    assert discovery.name_of(discovery.ENVIRONMENT, project / "worlds" / "acme" / "ledger").origin == "."
    away = discovery.name_of(discovery.TASK, tmp_path / "copy" / "tasks" / "g" / "t")
    assert (away.name, away.prefix, away.origin) == ("g/t", "g", None)
    assert discovery.name_of(discovery.TASK, tmp_path / "copy" / "t").name == "t"


def test_a_folder_of_the_current_directory_that_hides_a_name_gets_one_line(site, tmp_path, monkeypatch, caplog):
    pkg = _package(site)
    project = tmp_path / "project"
    shutil.copytree(pkg / "envs" / "ledger", project / "worlds" / "acme" / "ledger")
    shutil.copytree(pkg / "tasks" / "orders", project / "tasks" / "acme" / "orders")
    doc = yaml.safe_load((project / "tasks" / "acme" / "orders" / "task.yaml").read_text())
    doc["world"]["environments"]["ledger"]["use"] = "acme/ledger"           # by name: looked up from here on
    (project / "tasks" / "acme" / "orders" / "task.yaml").write_text(yaml.safe_dump(doc, sort_keys=False))
    shutil.copytree(pkg / "datasets", project / "datasets")
    monkeypatch.chdir(project)
    with caplog.at_level(logging.WARNING, logger="rgym.manifest"):
        found = manifest.find_task("acme/orders")
        assert manifest.find_task("acme/orders") == found       # a second lookup says nothing more
    assert found == project / "tasks" / "acme" / "orders" / "task.yaml"
    assert [r.getMessage() for r in caplog.records] == [
        "task acme/orders comes from ./tasks/acme/orders, not from acme-content"]
    task = manifest.load_task(found)
    assert [str(w) for w in task.warnings] == [
        "world.environments.ledger.use: environment acme/ledger comes from ./worlds/acme/ledger, not from acme-content"]
    # from a folder with no such content the same names are the package's, and nothing is said
    monkeypatch.chdir(tmp_path / "elsewhere")
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="rgym.manifest"):
        assert manifest.find_task("acme/orders") == pkg / "tasks" / "orders" / "task.yaml"
    assert caplog.records == [] and manifest.load_task(manifest.find_task("acme/orders")).warnings == ()


def test_a_prefix_two_packages_claim_and_a_package_that_does_not_fit_are_refused(site, monkeypatch):
    _package(site)
    _package(site, dist="acme-more", module="acme_more", version="2.0.0")                 # the same prefix
    _package(site, dist="acme-probes", module="acme_probes", prefix="probes")             # a prefix of rgym's
    _package(site, dist="acme-old", module="acme_old", prefix="old", versions=">=9.0,<10")
    _package(site, dist="acme-odd", module="acme_odd", prefix="odd", versions="nine")
    _package(site, dist="acme-fits", module="acme_fits", prefix="fits", versions=">=0.1,<99")
    _dist_info(site, "acme-gone", "acme_gone", "gone")                                    # no such module
    monkeypatch.setattr(roots, "version", lambda: "0.3.0.dev0")
    roots.forget_packages()
    assert [p.prefix for p in roots.packages()] == ["fits"]
    why = {r.prefix: r.why for r in roots.refused()}
    assert sorted(why) == ["acme", "gone", "odd", "old", "probes"]
    assert "acme-content 1.0.0 and acme-more 2.0.0 both register the prefix acme" in why["acme"]
    assert "registers the prefix probes, which rgym uses itself" in why["probes"]
    assert "works with rgym >=9.0,<10 and this is rgym 0.3.0.dev0" in why["old"] and "acme-old 1.0.0" in why["old"]
    assert "RGYM_VERSIONS of its module acme_odd does not read" in why["odd"] and "does not load" in why["gone"]
    # a development version counts as the release it leads to
    assert roots.in_range("0.1.0.dev0", ">=0.1.0,<0.2.0") and not roots.in_range("0.2.0.dev0", ">=0.1.0, <0.2")
    # a name under a refused prefix says why, by whichever loader asks; no other name is in the way
    with pytest.raises(ManifestError, match="no task acme/orders: content packages acme-content 1.0.0 and "
                                            "acme-more 2.0.0 both register the prefix acme"):
        manifest.run_target("acme/orders", harness="codex")
    with pytest.raises(ManifestError, match="no task old/orders: .*works with rgym >=9.0,<10"):
        manifest.find_task("old/orders")
    # under a prefix of rgym's own the name is rgym's to give: the places it was looked for come before the package
    with pytest.raises(ManifestError, match=r"no task probes/nosuch \(looked for .*tasks/probes/nosuch/task.yaml\)"
                                            r"\. Not looked in: content package acme-probes"):
        manifest.find_task("probes/nosuch")
    assert "acme/orders" not in _names(discovery.tasks()) and "acme/ledger" not in _names(discovery.environments())
    assert manifest.load_task(manifest.find_task("fits/orders")).public_name == "fits/orders"
    assert discovery.find(discovery.ENVIRONMENT, "web").origin == "rgym"
    assert [label for label, _ in registry.files()] == ["acme-fits", "rgym"]
    # one artifact name under two digests is refused when the registries are merged, with both files
    twin = _package(site, dist="acme-twin", module="acme_twin", prefix="twin") / "datasets" / "registry.yaml"
    doc = yaml.safe_load(twin.read_text())
    twin.write_text(yaml.safe_dump([{**doc[0], "digest": "0" * 64}]))
    roots.forget_packages()
    with pytest.raises(registry.RegistryError, match=f"both register {ARTIFACT}, with different digests") as err:
        registry.merged()
    assert "acme_fits" in str(err.value) and "acme_twin" in str(err.value)


def test_an_entry_point_that_gives_a_namespace_module_of_one_folder_gives_that_folder(site, tmp_path, monkeypatch):
    # the package's own code imports its tasks folder, which has no __init__.py: the attribute `tasks` becomes the
    # namespace module of that folder, which stands for it
    pkg = _package(site)
    (pkg / "__init__.py").write_text((pkg / "__init__.py").read_text() + "import importlib\n"
                                     "importlib.import_module(__name__ + '.tasks')\n")
    # a namespace module that spans two folders is no folder, and neither is a module of any other kind
    for place in (site, tmp_path / "site2"):
        (place / "acme_split" / "tasks").mkdir(parents=True)
    monkeypatch.syspath_prepend(str(tmp_path / "site2"))
    _dist_info(site, "acme-split", "acme_split", "split", entry_points="[rgym.tasks]\n{p} = {m}\n")
    (site / "acme_plain.py").write_text("")
    _dist_info(site, "acme-plain", "acme_plain", "plain", entry_points="[rgym.tasks]\n{p} = {m}\n")
    roots.forget_packages()
    assert discovery.find(discovery.TASK, "acme/orders").path == pkg / "tasks" / "orders"
    why = {r.prefix: r.why for r in roots.refused()}
    assert "gives the namespace module acme_split, which spans 2 folders" in why["split"]
    assert "gives the module acme_plain, not the path of a folder" in why["plain"]


def test_a_package_s_code_runs_only_when_the_package_is_needed(site, tmp_path, monkeypatch):
    _package(site)
    more = _package(site, dist="acme-more", module="acme_more", prefix="more",          # no data registry
                    entry_points="[rgym.tasks]\n{p} = {m}:tasks\n[rgym.envs]\n{p} = {m}:envs\n")
    quits = _package(site, dist="acme-quits", module="acme_quits", prefix="quits")
    (quits / "__init__.py").write_text("raise SystemExit(7)\n")
    imported = lambda: sorted(m for m in sys.modules if m.startswith("acme_"))          # noqa: E731
    solo = tmp_path / "project" / "tasks" / "mine" / "solo"
    shutil.copytree(more / "tasks" / "orders", solo)
    doc = yaml.safe_load((solo / "task.yaml").read_text())
    doc["name"], doc["world"]["environments"] = "solo", {"web": {"use": "web"}}
    (solo / "task.yaml").write_text(yaml.safe_dump(doc, sort_keys=False))
    monkeypatch.chdir(tmp_path / "project")
    # rgym's own names and a task of the current folder run no package's code: the prefixes come from metadata
    assert manifest.find_environment("web") == roots.first_party() / "envs" / "web"
    assert manifest.load_task(manifest.find_task("mine/solo")).public_name == "mine/solo"
    assert manifest.world_family(roots.first_party() / "worlds" / "relivegym" / "exchanges") == "relivegym"
    with pytest.raises(ManifestError, match="no task nobody/orders"):
        manifest.find_task("nobody/orders")
    assert imported() == []
    # a data entry is looked up in every package's registry: the packages that bring one are loaded, no other
    assert manifest.load_task(EXAMPLE / "tasks" / "relivegym" / "price-check").public_name == "relivegym/price-check"
    assert imported() == ["acme_content"] and roots.why_refused("quits") is not None
    # a name loads the package of its prefix, and a folder the package it lies inside
    monkeypatch.chdir(tmp_path / "elsewhere")
    roots.forget_packages()
    del sys.modules["acme_content"]
    assert discovery.find(discovery.TASK, "acme/orders").origin == "acme-content" and imported() == ["acme_content"]
    assert manifest.world_family(more / "envs" / "ledger") == "more" and imported() == ["acme_content", "acme_more"]
    # a package that ends the process when it is imported is refused like one that raises, and stops nothing else
    with pytest.raises(ManifestError, match=r"no task quits/orders: .*does not load \(SystemExit: 7\)"):
        manifest.find_task("quits/orders")
    assert [f.name for f in discovery.tasks() if f.origin != "rgym"] == ["acme/orders", "more/orders"]
    assert [r.prefix for r in roots.refused()] == ["quits"]


def test_a_package_registers_folders_of_its_own_each_under_one_prefix(site, tmp_path):
    exchanges = roots.first_party() / "worlds" / "relivegym" / "exchanges"
    envs_only = "[rgym.envs]\n{p} = {m}:envs\n"
    far = _package(site, dist="acme-far", module="acme_far", prefix="far", entry_points=envs_only)
    (tmp_path / "far").mkdir()
    (far / "__init__.py").write_text(f"envs = {str(tmp_path / 'far')!r}\n")            # a folder outside the package
    own = _package(site, dist="acme-own", module="acme_own", prefix="shadow", entry_points=envs_only)
    (own / "__init__.py").write_text(f"envs = {str(exchanges.parent)!r}\n")            # a family of rgym's
    _package(site, dist="acme-twice", module="acme_twice", prefix="one",                # one folder, two prefixes
             entry_points="[rgym.tasks]\n{p} = {m}:tasks\ntwo = {m}:tasks\n[rgym.envs]\n{p} = {m}:envs\n")
    kept = _package(site)
    for name in ("acme_left", "acme_right"):                # two distributions of one file each, side by side
        (site / f"{name}.py").write_text(f"envs = {str(site / 'acme_twice' / 'envs')!r}\n")
        _dist_info(site, name.replace("_", "-"), name, name[5:], entry_points=envs_only)
    (site / "acme_right.py").write_text(f"envs = {str(site / 'rows')!r}\n")
    roots.forget_packages()
    why = {r.prefix: r.why for r in roots.refused()}
    assert sorted(why) == ["far", "left", "one", "shadow", "two"]
    assert [p.prefix for p in roots.packages()] == ["acme", "right"]
    assert "which is not inside the package" in why["far"] and "which is rgym's own content" in why["shadow"]
    assert "acme-twice 1.0.0 registers one folder" in why["two"] and "under the prefixes one and two" in why["two"]
    assert "acme-left 1.0.0 and acme-twice 1.0.0 register one folder" in why["left"] and \
        "under the prefixes left and one" in why["left"]
    # which prefixes are refused does not depend on the one that is asked for first
    roots.forget_packages()
    assert roots.why_refused("left") == why["left"] and roots.package("right").origin == "acme-right"
    # so a folder of rgym keeps rgym's name and tag, and a package's folder has one name
    assert discovery.name_of(discovery.ENVIRONMENT, exchanges).name == "relivegym/exchanges"
    assert manifest.env_image(exchanges, "t") == "rgym-world-relivegym-exchanges:dev"
    assert discovery.name_of(discovery.TASK, kept / "tasks" / "orders").name == "acme/orders"


def test_a_package_s_registry_is_merged_and_its_manifests_and_recipes_are_under_its_own_root(site):
    pkg = _package(site)
    assert registry.files() == [("acme-content", pkg / "datasets" / "registry.yaml"), ("rgym", registry.DEFAULT)]
    entry = registry.lookup(ARTIFACT)                   # by its bare name, from a folder that holds none of it
    assert (entry.file, entry.root) == (pkg / "datasets" / "registry.yaml", pkg)
    assert registry.manifest_path(entry) == pkg / "envs" / "ledger" / "artifacts" / f"{ARTIFACT}.rgym-artifact.json"
    assert registry.recipe_path(entry) == pkg / "envs" / "ledger" / "build" / "recipe.py"
    assert set(registry.load()) < set(registry.merged())                # rgym's own entries are still there
    # the data one task declares, for the status of one task's data
    task = manifest.load_task(manifest.find_task("acme/orders"))
    declared = artifacts.task_declared(task)
    assert [(d.env, d.name, d.artifact, d.var) for d in declared] == [
        ("ledger", "book", ARTIFACT, "RGYM_DATA_LEDGER_BOOK")]
    assert declared[0].manifest == registry.manifest_path(entry) and declared[0].spec == pkg / "tasks/orders/task.yaml"
    graded = manifest.load_task(EXAMPLE / "tasks" / "relivegym" / "price-check")    # a task with a grader's truth
    assert [(d.env, d.name, d.spec.name) for d in artifacts.task_declared(graded)] == [
        ("exchanges", "candles", "task.yaml"), ("exchanges", "traces", "task.yaml"), ("grader", "closes", "grader.yaml")]
    # a package whose registry does not read is refused, with the file's problem; the data of the others is found
    odd = _package(site, dist="acme-odd", module="acme_odd", prefix="odd") / "datasets" / "registry.yaml"
    odd.write_text(yaml.safe_dump([{**yaml.safe_load(odd.read_text())[0], "built": "2026-03-01"}]))
    roots.forget_packages()
    assert [label for label, _ in registry.files()] == ["acme-content", "rgym"]
    with pytest.raises(ManifestError, match="no task odd/orders: .*its data registry does not load: .*unknown key "
                                            "'built'"):
        manifest.find_task("odd/orders")
    assert manifest.load_task(manifest.find_task("acme/orders")).public_name == "acme/orders"
    assert manifest.load_task(EXAMPLE / "tasks" / "relivegym" / "price-check").public_name == "relivegym/price-check"


def test_a_package_s_task_is_loaded_and_run_by_name_and_opened_again_from_any_folder(site, tmp_path, monkeypatch):
    pkg = _package(site)
    monkeypatch.setattr(compose_mod, "docker_subnets", lambda: [])
    monkeypatch.setenv("RGYM_CONFIG_DIR", str(tmp_path / "user"))
    monkeypatch.setenv("OPENAI_API_KEY", "sk-1")
    entry = registry.lookup(ARTIFACT)
    monkeypatch.setenv("RGYM_DATA_ROOT", str(tmp_path / "data"))
    shutil.copytree(site / "rows", tmp_path / "data" / artifacts.dir_name(ARTIFACT, entry["digest"]))
    task = manifest.load_task(manifest.find_task("acme/orders"))
    assert (task.name, task.group, task.public_name, task.tag) == ("orders", "acme", "acme/orders", "acme.orders")
    # the environment the task reaches by a relative path is the one the package lists: one name, one image tag
    world = task.world()
    ledger = next(v for v in world.environments if v.name == "ledger")
    assert (ledger.dir, ledger.image) == (pkg / "envs" / "ledger", "rgym-world-acme-ledger:dev")
    by_path = manifest.load_task(pkg / "tasks" / "orders")
    assert (by_path.public_name, by_path.tag) == ("acme/orders", "acme.orders")
    # run by name: the effective run config says the name and the folder
    src = manifest.run_target("acme/orders", harness="codex")
    x = manifest.load_run(src, {"harness": "codex", "model": "gpt-5.6-luna"}, env=KEYS)
    assert (x.run_config["task"], x.run_config["task_path"]) == ("acme/orders", str(pkg / "tasks" / "orders"))
    assert x.world.task == "acme.orders" and x.agent.image == "rgym-agent-codex:dev"
    by_config = manifest.load_run({"schema": "rgym/run/v1", "task": "acme/orders",
                                   "agent": {"harness": "codex", "model": "gpt-5.6-luna"}}, env=KEYS)
    assert by_config.world == x.world
    # the run that was made is the run that is opened again, from a folder with content of its own under the names
    made = Episode.create(src, runs_dir=tmp_path / "runs", overrides={"episode": "kept"},
                          flags={"harness": "codex", "model": "gpt-5.6-luna"})
    created = made.experiment
    project = tmp_path / "project"
    shutil.copytree(pkg / "tasks" / "orders", project / "tasks" / "acme" / "orders")
    shutil.copytree(roots.first_party() / "envs" / "web", project / "envs" / "web")
    monkeypatch.chdir(project)
    again = Episode.open(made.dir).experiment
    assert again == created and again.world.task == "acme.orders"
    assert {v.name: v.dir for v in again.world.environments} == {
        "ledger": pkg / "envs" / "ledger", "web": roots.first_party() / "envs" / "web"}
    # a file of a package that is newer than this rgym reads names the package
    text = (pkg / "tasks" / "orders" / "task.yaml").read_text()
    (pkg / "tasks" / "orders" / "task.yaml").write_text(text.replace("rgym/task/v1", "rgym/task/v2"))
    with pytest.raises(ManifestError, match=r"The file is from acme-content 1\.0\.0"):
        manifest.load_task(pkg / "tasks" / "orders")


def test_what_a_listing_and_a_card_show(site):
    pkg = _package(site)
    (pkg / "tasks" / "orders" / "configs").mkdir()
    (pkg / "tasks" / "orders" / "configs" / "codex.yaml").write_text(
        "schema: rgym/run/v1\nagent: {harness: codex, model: gpt-5.6-luna}\n")
    card = worldinfo.describe_task(manifest.load_task(discovery.find(discovery.TASK, "acme/orders").path))
    assert (card["name"], card["origin"], card["version"], card["tag"]) == ("acme/orders", "acme-content", "1.0.0",
                                                                           "acme.orders")
    assert card["default_variant"] == "w1" and card["variants"]["w1"]["seconds"] == 2 * 86400
    assert card["configs"] == [{"name": "codex", "path": str(pkg / "tasks/orders/configs/codex.yaml"),
                                "command": "rgym run acme/orders --config codex", "harness": "codex",
                                "model": "gpt-5.6-luna", "variant": None}]
    ledger = next(e for e in card["environments"] if e["name"] == "ledger")
    assert (ledger["environment"], ledger["origin"], ledger["image"]) == ("acme/ledger", "acme-content",
                                                                          "rgym-world-acme-ledger:dev")
    assert ledger["data"] == [{"name": "book", "mount": "/data/book", "artifact": ARTIFACT, "optional": False,
                               "manifest": str(pkg / "envs/ledger/artifacts" / f"{ARTIFACT}.rgym-artifact.json")}]
    assert card["providers"][0]["name"] == "openai" and "gpt-5.6-luna" in card["providers"][0]["models"]
    folder = manifest.find_environment("acme/ledger")
    assert folder == pkg / "envs" / "ledger" == manifest.find_environment(str(pkg / "envs" / "ledger"))
    with pytest.raises(ManifestError, match="no environment acme/nosuch"):
        manifest.find_environment("acme/nosuch")
    env = worldinfo.describe_environment(discovery.name_of(discovery.ENVIRONMENT, folder))
    assert (env["name"], env["origin"], env["spec"]["hosts"]) == ("acme/ledger", "acme-content", ["ledger.example"])
    with pytest.raises(ManifestError, match="hosts"):
        (pkg / "envs" / "ledger" / "env.yaml").write_text("schema: rgym/env/v1\nname: ledger\nhosts: 5\n")
        worldinfo.describe_environment(discovery.find(discovery.ENVIRONMENT, "acme/ledger"))
    codex, command = worldinfo.describe_harness("codex"), worldinfo.describe_harness("command")
    assert codex["providers"] == {"api.openai.com": "openai"} and codex["instruction_file"] == "/workspace/AGENTS.md"
    assert "codex exec" in codex["run_command"] and codex["wakes"] and "sleep_tool" in codex["features"]
    assert (command["providers"], command["run_command"], command["wakes"]) == (None, None, False)
    with pytest.raises(ValueError, match="no harness nosuch"):
        worldinfo.describe_harness("nosuch")


def _row(listing: str, name: str) -> list[str]:
    """The columns of a listing's line for `name`: the columns are padded to the widest entry of each, rgym's own
    tasks among them, and at least three spaces apart."""
    [line] = [line for line in listing.splitlines() if line.split()[0] == name]
    return re.split(r" {3,}", line.rstrip())


def test_the_commands_list_and_show_a_package_s_content_a_hidden_name_and_a_refused_package(site, tmp_path,
                                                                                            monkeypatch, capsys):
    pkg = _package(site)
    quits = _package(site, dist="acme-quits", module="acme_quits", prefix="quits")
    (quits / "__init__.py").write_text("raise SystemExit(7)\n")
    roots.forget_packages()
    monkeypatch.setattr(cli.dotenv, "load", lambda: None)
    monkeypatch.setenv("RGYM_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setenv("RGYM_CONFIG_DIR", str(tmp_path / "user"))
    monkeypatch.delenv("RGYM_DATA_LEDGER_BOOK", raising=False)

    def run(*argv):
        capsys.readouterr()
        code = cli.main(list(argv))
        said = capsys.readouterr()
        return code, said.out, said.err

    # a package's names carry its prefix, and come from its distribution at its version; a package that is not
    # loaded has one line with the reason, in the listings of what a package can give
    code, out, err = run("tasks", "list")
    assert code == 0 and _row(out, "acme/orders") == ["acme/orders", "acme-content 1.0.0", "2 days", "data: to build"]
    assert "not listed: content package acme-quits 1.0.0 (prefix quits) is not loaded" in err and "SystemExit" in err
    code, out, err = run("envs", "list")
    listed = dict(line.split(None, 1) for line in out.splitlines())
    assert (listed["acme/ledger"], listed["web"]) == ("acme-content 1.0.0", "rgym") and "quits" not in out
    assert "not listed: content package acme-quits 1.0.0" in err
    # the harnesses are rgym's own: their listing and their cards load no package, and so has nothing to say of
    # one; nor does the card of an environment of rgym's that declares no data
    for name in [m for m in sys.modules if m.startswith("acme_")]:
        del sys.modules[name]
    roots.forget_packages()
    assert run("harnesses", "list")[2] == "" and run("harnesses", "show", "command")[0] == 0
    assert run("envs", "show", "web")[0] == 0 and not [m for m in sys.modules if m.startswith("acme_")]
    # the cards name the package, its environment by the name the package gives it, and the data with its state
    code, out, err = run("tasks", "show", "acme/orders")
    assert code == 0 and out.startswith("acme/orders   acme-content 1.0.0\n")
    assert "ledger   acme/ledger of acme-content" in out and "rgym-world-acme-ledger:dev" in out
    assert re.search(rf"data book at /data/book\s+{ARTIFACT}\s+build-only\s+missing\s+whole: 1 file", out)
    code, out, err = run("envs", "show", "acme/ledger")
    assert code == 0 and out.startswith("acme/ledger   acme-content 1.0.0\n")
    assert "rgym-world-acme-ledger:dev, built from its Dockerfile" in out and "ledger.example" in out
    # the data of the package's task by its name: one entry, which only its recipe gives, so a fetch brings none
    code, out, err = run("data", "status", "acme/orders", "--json")
    assert code == 0 and [(r["entry"], r["artifact"], r["route"]) for r in json.loads(out)] == [
        ("ledger.book", ARTIFACT, "build")]
    code, out, err = run("data", "fetch", "--task", "acme/orders", "--yes")
    assert code == 1 and f"`rgym data build {ARTIFACT}` builds it" in err and not (tmp_path / "data").exists()
    # a name under the prefix of a package that is not loaded says why; a name that is close is offered
    code, out, err = run("tasks", "show", "quits/orders")
    assert (code, out) == (2, "") and "acme-quits 1.0.0 (prefix quits) is not loaded" in err
    code, out, err = run("tasks", "show", "acme/ordrs")
    assert (code, out) == (2, "") and "did you mean acme/orders?" in err
    # a folder of the current directory that hides a package's name is listed with what it hides
    project = tmp_path / "project"
    shutil.copytree(pkg / "envs" / "ledger", project / "worlds" / "acme" / "ledger")
    monkeypatch.chdir(project)
    code, out, err = run("envs", "list")
    assert dict(line.split(None, 1) for line in out.splitlines())["acme/ledger"] == \
        "./worlds/acme/ledger (hides acme-content 1.0.0's)"
    code, out, err = run("envs", "show", "acme/ledger")
    assert out.startswith("acme/ledger   ./worlds/acme/ledger (hides acme-content 1.0.0's)\n")
    assert "environment acme/ledger comes from ./worlds/acme/ledger, not from acme-content" in err


def test_a_listing_and_a_card_speak_of_the_run_the_task_s_name_makes(site, tmp_path, monkeypatch, capsys):
    pkg = _package(site)
    orders = pkg / "tasks" / "orders"
    monkeypatch.setattr(cli.dotenv, "load", lambda: None)
    monkeypatch.setenv("RGYM_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setenv("RGYM_CONFIG_DIR", str(tmp_path / "user"))

    def run(*argv):
        capsys.readouterr()
        code = cli.main(list(argv))
        said = capsys.readouterr()
        return code, said.out, said.err

    def write(change):
        task = yaml.safe_load((orders / "task.yaml").read_text())
        change(task)
        (orders / "task.yaml").write_text(yaml.safe_dump(task, sort_keys=False))

    # what a package's module prints when it is imported is no part of a command's output
    (pkg / "__init__.py").write_text((pkg / "__init__.py").read_text() + 'print("acme says hello")\n')
    roots.forget_packages()
    code, out, err = run("tasks", "list")
    assert code == 0 and "acme says hello" in err and "acme says hello" not in out
    # the task's default config names another variant than the task's default: the length is of that run's window
    (orders / "configs").mkdir()
    (orders / "configs" / "cmd.yaml").write_text("schema: rgym/run/v1\nvariant: w7\nagent: {harness: command}\n")
    (orders / "configs" / "bad.yaml").write_text("schema: rgym/run/v1\nvariant: w9\nagent: {harness: command}\n")
    write(lambda t: (t["variants"].update(w7={"window": {"start": "2026-03-01T00:00:00Z", "end": "+7d"}}),
                     t["defaults"].update(run_config="cmd")))
    assert _row(run("tasks", "list")[1], "acme/orders")[2] == "7 days"
    # a shipped config that does not load is not offered as a command
    code, out, err = run("tasks", "show", "acme/orders")
    assert "rgym run acme/orders --config cmd\n" in out
    assert "does not load: `rgym run acme/orders --config bad --dry-run` says why" in out
    assert "data of a run (variant w7, config cmd)" in out and "`rgym data status acme/orders` says" in out
    card = json.loads(run("tasks", "show", "acme/orders", "--json")[1])
    assert {c["name"]: c["problem"] for c in card["configs"]} == {"bad": "variant: 'w9' is not one of w1, w7",
                                                                  "cmd": None}
    # a task with no default variant and no default config: `rgym run TASK` names a variant, and so do the lines
    write(lambda t: (t["defaults"].pop("variant"), t["defaults"].pop("run_config")))
    assert _row(run("tasks", "list")[1], "acme/orders")[2:] == ["-", "data: to build (variant w1)"]
    assert "`rgym data status acme/orders --variant w1` says" in run("tasks", "show", "acme/orders")[1]
    assert run("data", "status", "acme/orders")[0] == 2 and run("data", "status", "acme/orders", "--variant", "w1")[0] == 0
    # a variant whose window leaves an environment's span: refused in the words of `rgym run`, nothing fetched
    env = yaml.safe_load((pkg / "envs/ledger/env.yaml").read_text())
    env.update(modes={"sim": "replay"}, span={"start": "2026-03-01T00:00:00Z", "end": "2026-03-04T00:00:00Z"})
    (pkg / "envs/ledger/env.yaml").write_text(yaml.safe_dump(env, sort_keys=False))
    for argv in (("data", "status", "acme/orders", "--variant", "w7"),
                 ("data", "fetch", "--task", "acme/orders", "--variant", "w7", "--yes"),
                 ("run", "acme/orders", "--harness", "command", "--variant", "w7", "--dry-run")):
        code, out, err = run(*argv)
        assert (code, out) == (2, "") and "is outside the data of environment ledger (acme/ledger)" in err
    assert run("data", "status", "acme/orders", "--variant", "w1")[0] == 0
    # a flag that is wrong is the flag's problem, not one of a file that does not hold it
    code, out, err = run("run", "acme/orders", "--harness", "command", "--variant", "w9", "--dry-run")
    assert code == 2 and err == "rgym: --variant: 'w9' is not one of w1, w7\n"
    code, out, err = run("run", "acme/orders", "--config", "cmd", "--harness", "nosuch", "--variant", "w1", "--dry-run")
    assert code == 2 and err.startswith("rgym: --harness: 'nosuch' is not one of ") and "cmd.yaml" not in err


def test_a_package_s_content_is_declared_data_for_the_status_and_the_clean_up(site, tmp_path, monkeypatch, capsys):
    pkg = _package(site)
    data, runs = tmp_path / "data", tmp_path / "runs"
    monkeypatch.setattr(cli.dotenv, "load", lambda: None)
    monkeypatch.setenv("RGYM_DATA_ROOT", str(data))
    monkeypatch.delenv("RGYM_DATA_LEDGER_BOOK", raising=False)
    # the reader of declared data reads the places a name is looked for in: the package between the two trees
    assert [(p.origin, p.package) for p in artifacts.content_roots()] == [(".", False), ("acme-content", True),
                                                                         ("rgym", False)]
    found = artifacts.declared()
    assert found.refused == [] and found.not_loaded == ()
    assert [(d.env, d.name, d.spec) for d in found.entries if d.artifact == ARTIFACT] == [
        ("ledger", "book", pkg / "envs/ledger/env.yaml")]
    # the clean-up keeps the folder the package's environment names and lists one that nothing names
    kept = shutil.copytree(site / "rows", data / artifacts.dir_name(ARTIFACT, registry.lookup(ARTIFACT)["digest"]))
    orphan = shutil.copytree(site / "rows", data / ("acme-old-v0-" + "0" * 12))
    assert artifacts.gc(root=data, runs_dir=runs) == [orphan] and kept.is_dir()
    # the status names the package's file, also when the package lies inside the current folder (a project's own
    # environment), and a task of the package that does not load is a row of it
    (pkg / "tasks/orders/task.yaml").write_text(": not yaml [")
    monkeypatch.chdir(tmp_path)
    rows = artifacts.status(root=data)
    assert [(r["label"], r["file"], r["state"]) for r in rows if r["artifact"] == ARTIFACT] == [
        ("ledger.book", "envs/ledger/env.yaml of acme-content", "present")]
    assert [r["label"] for r in rows if r["state"] == "manifest error"] == ["tasks/orders/task.yaml of acme-content"]
    # a file of rgym's own content is marked too, so that a copy in the current folder that hides it reads differently
    own = [r["file"] for r in rows if r["spec"].is_relative_to(roots.first_party().resolve())]
    assert "worlds/relivegym/exchanges/env.yaml of rgym" in own and all(f.endswith(" of rgym") for f in own)
    (pkg / "tasks/orders/task.yaml").unlink()
    # a package that is installed and not loaded: what its content wants kept cannot be told, so nothing is listed
    quits = _package(site, dist="acme-quits", module="acme_quits", prefix="quits")
    (quits / "__init__.py").write_text("raise SystemExit(7)\n")
    roots.forget_packages()
    with pytest.raises(artifacts.ArtifactError, match=r"acme-quits 1\.0\.0 .* is not loaded: .* nothing is listed"):
        artifacts.gc(root=data, runs_dir=runs)
    assert cli.main(["data", "status"]) == 0
    said = capsys.readouterr()
    assert "ledger.book" in said.out and "acme-quits 1.0.0 (prefix quits) is not loaded" in said.err


def test_the_images_of_a_package_s_task_are_built_by_name_in_its_installed_folders(site, monkeypatch, capsys):
    pkg = _package(site)
    orders, ledger = pkg / "tasks" / "orders", pkg / "envs" / "ledger"
    (orders / "agent").mkdir()
    (orders / "agent" / "Dockerfile").write_text("ARG RGYM_HARNESS_IMAGE\nFROM ${RGYM_HARNESS_IMAGE}\n")
    (orders / "configs").mkdir()
    (orders / "configs" / "codex.yaml").write_text("schema: rgym/run/v1\nagent: {harness: codex}\n")
    doc = yaml.safe_load((orders / "task.yaml").read_text())
    doc["world"]["models"] = ["mine"]       # a provider of the user's own folder: no image depends on it
    (orders / "task.yaml").write_text(yaml.safe_dump(doc, sort_keys=False))
    calls, real = [], images.build
    monkeypatch.setattr(images, "build", lambda **kw: real(
        **kw, exists=lambda tag: True, run=lambda argv, cwd: calls.append(argv) or subprocess.CompletedProcess(argv, 0)))
    monkeypatch.setattr(cli.dotenv, "load", lambda: None)
    monkeypatch.setattr("rgym.driver.episode.docker_problem", lambda: None)
    assert cli.main(["build", "--task", "acme/orders"]) == 0
    # the environment under the package's prefix, and the layer of the harness the task's config names
    assert capsys.readouterr().out.split()[2:] == ["rgym-world-acme-ledger:dev", "rgym-agent-acme.orders-codex:dev"]
    env, layer = calls[2], calls[3]
    assert (env[env.index("-f") + 1], env[-1]) == (str(ledger / "Dockerfile"), str(ledger))    # the build context
    assert layer[-1] == str(orders / "agent") and "RGYM_HARNESS_IMAGE=rgym-agent-codex:dev" in layer
