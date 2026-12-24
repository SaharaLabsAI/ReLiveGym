"""Environments of the worlds/ tree in a task: an environment found by its name (`<family>/<name>`) or by a path
(`../`), the `rgym-world-<family>-<name>:dev` tag, and `artifact:` in a data entry against the registry. Small
tmp_path trees; no Docker."""

import shutil

import pytest
import yaml

from rgym import manifest
from rgym.driver import artifacts, images, registry
from rgym.manifest import ManifestError

SMOKE = "tasks/probes/time-smoke"
SMOKE_ECHO = f"{SMOKE}/envs/echo"
FILES = {"meta.json": b"{}", "seg/0.idx": b"\x00" * 10}
KEYS = {"OPENAI_API_KEY": "sk-1"}


def _tree(root, files):
    for rel, data in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
    return root


def _env(d, root_env, name, artifact=None, image=True, manifest_at="artifacts"):
    """The smoke echo environment copied to `d` as the environment `name`, with a Dockerfile and one data entry
    whose manifest is packed from a tiny tree; `artifact` names the entry's registry name."""
    shutil.copytree(root_env, d, ignore=shutil.ignore_patterns("__pycache__"))
    spec = yaml.safe_load((d / "env.yaml").read_text())
    spec.update(name=name, hosts=[f"{name}.example"])
    if image:
        (d / "Dockerfile").write_text("FROM rgym-core:dev\n")
        spec["image"] = "Dockerfile"
    m = artifacts.pack(_tree(d.parent / f"{name}-tree", FILES))
    (d / manifest_at).mkdir(exist_ok=True)
    artifacts.write_manifest(d / manifest_at / f"{name}.rgym-artifact.json", m)
    entry = {"name": "index", "mount": "/data/index", "manifest": f"{manifest_at}/{name}.rgym-artifact.json"}
    if artifact:
        entry["artifact"] = artifact
    spec["data"] = [entry]
    (d / "env.yaml").write_text(yaml.safe_dump(spec, sort_keys=False))
    return d, m


def _world_env(tmp_path, family, name, root_env, artifact=None, image=True):
    """`<tmp>/worlds/<family>/<name>` (_env)."""
    return _env(tmp_path / "worlds" / family / name, root_env, name, artifact, image)


def _task(tmp_path, root, task, **envs):
    """`<tmp>/tasks/<task>/task.yaml`: a copy of the smoke task with the extra environments `envs` {name: use}."""
    d = tmp_path / "tasks" / task
    shutil.copytree(root / SMOKE, d, ignore=shutil.ignore_patterns("__pycache__"))
    doc = yaml.safe_load((d / "task.yaml").read_text())
    doc["name"] = task
    for name, ref in envs.items():
        doc["world"]["environments"][name] = {"use": ref}
    (d / "task.yaml").write_text(yaml.safe_dump(doc, sort_keys=False))
    return d / "task.yaml"


def _world(task_yaml):
    """The task's world, as the build reads it."""
    return images._world(task_yaml)


def _registry(tmp_path, monkeypatch, name, m):
    p = tmp_path / "registry.yaml"
    p.write_text(yaml.safe_dump([{"name": name, "family": registry.family_of(name), "digest": m["digest"],
                                  "bytes": m["bytes"], "files": m["count"], "audience": "agent",
                                  "licence": "check"}]))
    monkeypatch.setattr(registry, "DEFAULT", p)
    return p


def test_a_sibling_reference_keeps_the_task_tag_and_the_data_variable(root, tmp_path):
    """`use: ../<task>/envs/<name>` from another task: the sibling's folder, the referencing task's tag, the
    environment-name-keyed data variable."""
    home, m = _env(tmp_path / "tasks" / "home" / "envs" / "wire", root / SMOKE_ECHO, "wire", manifest_at=".")
    task = _task(tmp_path, root, "other", wire="../home/envs/wire")
    e = manifest.load_run({"schema": "rgym/run/v1", "task_path": str(task.parent),
                           "agent": {"harness": "command", "model": "rgym-mock"}}, env=KEYS)
    wire = next(x for x in e.world.environments if x.name == "wire")
    assert wire.dir == home.resolve() and wire.image == "rgym-env-other-wire:dev"
    assert wire.dockerfile == home.resolve() / "Dockerfile"
    assert [(b.tag, b.context) for b in images.env_builds(task)] == [("rgym-env-other-wire:dev", str(home.resolve()))]
    assert e.data_vars == (("RGYM_DATA_WIRE_INDEX", "wire", wire.data[0]),)
    assert manifest.data_var("wire", "index") == "RGYM_DATA_WIRE_INDEX"


def test_a_world_directory_is_tagged_by_family_whatever_the_task(root, tmp_path, monkeypatch):
    """`<family>/<name>` (found in the current folder's worlds/) and `../../worlds/<family>/<name>` (a path) both
    reach the environment and tag it rgym-world-<family>-<name>:dev; two tasks share the one image."""
    d, m = _world_env(tmp_path, "fam", "wire", root / SMOKE_ECHO)
    monkeypatch.chdir(tmp_path)
    by_name = _world(_task(tmp_path, root, "t1", wire="fam/wire"))
    by_path = _world(_task(tmp_path, root, "t2", wire="../../worlds/fam/wire"))
    for w in (by_name, by_path):
        wire = next(x for x in w.environments if x.name == "wire")
        assert wire.dir == d.resolve() and wire.image == "rgym-world-fam-wire:dev"
        assert wire.data == ({"name": "index", "mount": "/data/index", "manifest": "artifacts/wire.rgym-artifact.json"},)
    assert by_name.task == "t1" and by_path.task == "t2"
    assert manifest.env_image(d, "t1") == "rgym-world-fam-wire:dev"
    assert manifest.env_image(tmp_path / "tasks" / "t1" / "envs" / "wire", "t1") == "rgym-env-t1-wire:dev"
    with pytest.raises(ManifestError) as err:
        _world(_task(tmp_path, root, "t3", wire="fam/gone"))
    assert any("no environment fam/gone" in x for x in err.value.errors), err.value.errors
    with pytest.raises(ManifestError) as err:
        _world(_task(tmp_path, root, "t4", wire="../../worlds/fam/gone"))
    assert any("env.yaml does not exist" in x for x in err.value.errors), err.value.errors


def test_artifact_must_be_registered_with_the_manifests_digest(root, tmp_path, monkeypatch):
    d, m = _world_env(tmp_path, "fam", "wire", root / SMOKE_ECHO, artifact="fam-wire-v1")
    world = _task(tmp_path, root, "t1", wire="../../worlds/fam/wire")
    p = _registry(tmp_path, monkeypatch, "fam-wire-v1", m)
    wire = next(x for x in _world(world).environments if x.name == "wire")
    assert wire.data[0]["artifact"] == "fam-wire-v1"
    # another digest under the name, an unknown name, a registry that does not load: one error each, at the key
    p.write_text(p.read_text().replace(m["digest"], "f" * 64))
    with pytest.raises(ManifestError) as err:
        _world(world)
    assert [x.split(":")[0] for x in err.value.errors] == ["data[0].artifact"]
    assert err.value.errors[0].file.endswith("worlds/fam/wire/env.yaml")
    assert "digest" in err.value.errors[0]
    p.write_text(p.read_text().replace("fam-wire-v1", "fam-other-v1"))
    with pytest.raises(ManifestError) as err:
        _world(world)
    assert len(err.value.errors) == 1 and "fam-wire-v1" in err.value.errors[0]
    for empty in ("[]\n", "# every entry removed\n"):                 # an empty registry registers nothing: still an error
        p.write_text(empty)
        with pytest.raises(ManifestError) as err:
            _world(world)
        assert len(err.value.errors) == 1 and "fam-wire-v1" in err.value.errors[0] and "data[0].artifact" in err.value.errors[0]
    p.unlink()
    with pytest.raises(ManifestError) as err:
        _world(world)
    assert len(err.value.errors) == 1 and "registry" in err.value.errors[0]


def test_the_checked_out_task_loads_from_the_worlds_tree(root):
    """relivegym/breakout-news uses relivegym/newswire, found in worlds/relivegym/newswire: the world's tag and the
    registered artifact."""
    x = manifest.load_run(manifest.task_config(root / "tasks" / "relivegym" / "breakout-news", "quickstart"),
                          env={"OPENAI_API_KEY": "sk-1"})
    wire = next(e for e in x.world.environments if e.name == "newswire")
    assert wire.dir == (root / "worlds" / "relivegym" / "newswire").resolve()
    assert wire.image == "rgym-world-relivegym-newswire:dev"
    assert wire.data[0]["artifact"] == "relivegym-newswire-ccnews-v3"
    assert (wire.dir / wire.data[0]["manifest"]).is_file()
