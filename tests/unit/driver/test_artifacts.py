"""Data artifacts: the manifest, the create-time check and resolution order, the compose bind and variable, the
`rgym data` verbs. Small tmp_path trees; no Docker, no network."""

import json
import os
import shutil
import time
from pathlib import Path

import pytest
import yaml

from rgym import manifest
from rgym.driver import artifacts, cli, registry
from rgym.driver import compose as compose_mod
from rgym.driver.episode import Episode, EpisodeError
from rgym.manifest import ManifestError

SMOKE_ECHO = "tasks/probes/time-smoke/envs/echo"
NAME = "fam-echo-index-v1"


def _tree(root, files):
    for rel, data in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    return root


FILES = {"meta.json": b'{"segments": []}\n', ".managed.json": b"[]", "seg/0.idx": b"\x00" * 300, "seg/0.store": b"abc"}


def test_pack_then_verify_is_ok_and_the_digest_pins_the_bytes(tmp_path):
    d = _tree(tmp_path / "index", FILES)
    m = artifacts.pack(d, note="tiny")
    assert artifacts.verify(d, m) == [] and artifacts.check(d, m) == []
    assert [r["path"] for r in m["files"]] == sorted(FILES) and (m["count"], m["bytes"]) == (4, 322)
    assert m["note"] == "tiny" and m["version"] == 1
    assert artifacts.pack(d)["digest"] == m["digest"]                  # stable across packs
    artifacts.write_manifest(tmp_path / "m.json", m)
    assert artifacts.read_manifest(tmp_path / "m.json") == m
    (d / "seg" / "0.store").write_bytes(b"abd")                        # one byte, same size
    assert artifacts.pack(d)["digest"] != m["digest"]
    (d / "link").symlink_to(d / "meta.json")
    with pytest.raises(artifacts.ArtifactError, match="link"):
        artifacts.pack(d)


def test_check_and_verify_name_each_problem(tmp_path):
    d = _tree(tmp_path / "index", FILES)
    m = artifacts.pack(d)
    (d / "seg" / "0.idx").unlink()                                     # missing
    (d / "meta.json").write_bytes(b"{}")                               # size changed
    (d / "seg" / "0.store").write_bytes(b"xyz")                        # content changed, same size
    _tree(d, {"extra.bin": b"!"})                                      # not in the manifest
    problems = artifacts.check(d, m)
    assert len(problems) == 3
    for path in ("seg/0.idx", "meta.json", "extra.bin"):
        assert any(line.startswith(path + ":") for line in problems), (path, problems)
    assert not any(line.startswith("seg/0.store") for line in problems)      # no content hash at check
    assert any(line.startswith("seg/0.store:") for line in artifacts.verify(d, m))
    bad = dict(m, digest="0" * 64)
    assert any("digest" in line for line in artifacts.check(d, bad))
    assert artifacts.check(tmp_path / "nowhere", m) == [f"{tmp_path / 'nowhere'}: not a directory"]
    artifacts.write_manifest(tmp_path / "bad.json", bad)
    with pytest.raises(artifacts.ArtifactError, match="digest"):
        artifacts.read_manifest(tmp_path / "bad.json")


# An artifact with one file per stream and day, and the files every run needs of it.
DAYS = {"meta.json": b"{}", "api/coins.json": b"[]", "book/20260412.jsonl.zst": b"a" * 5,
        "book/20260413.jsonl.zst": b"b" * 6, "trades/20260412.jsonl.zst": b"c" * 7}
BASE = {"meta.json", "api/coins.json"}


def test_check_with_required_accepts_absent_files_that_are_not_required(tmp_path):
    """A folder that holds an artifact in part: the required files must be there, an absent file that is not
    required is accepted, and a file outside the manifest or at another size is refused either way."""
    m = artifacts.pack(_tree(tmp_path / "whole", DAYS))
    need = BASE | {"book/20260412.jsonl.zst"}
    part = _tree(tmp_path / "part", {k: DAYS[k] for k in need})
    assert artifacts.check(part, m, need) == [] and artifacts.verify(part, m, need) == []
    assert artifacts.check(part, m, BASE) == []                                 # more than required is fine
    assert len(artifacts.check(part, m)) == 2                                   # whole: the two absent day files
    more = artifacts.check(part, m, need | {"trades/20260412.jsonl.zst"})        # a day the run needs is absent
    assert [line.split(":")[0] for line in more] == ["trades/20260412.jsonl.zst"]
    (part / "meta.json").unlink()                                               # a base file is absent
    assert artifacts.check(part, m, need) == ["meta.json: missing"]
    _tree(part, {"meta.json": DAYS["meta.json"], "book/20260414.jsonl.zst": b"x", "book/20260413.jsonl.zst": b"short"})
    problems = artifacts.check(part, m, need)                                   # an unknown file; a wrong size, not required
    assert sorted(line.split(":")[0] for line in problems) == ["book/20260413.jsonl.zst", "book/20260414.jsonl.zst"]
    (part / "book" / "20260414.jsonl.zst").unlink()
    (part / "book" / "20260413.jsonl.zst").write_bytes(b"B" * 6)                # the right size, other bytes
    assert artifacts.check(part, m, need) == []
    assert artifacts.verify(part, m, need) == ["book/20260413.jsonl.zst: sha256 differs from the manifest"]
    assert any("nowhere.json" in line for line in artifacts.check(part, m, need | {"nowhere.json"}))


def test_the_stamp_counts_until_the_folder_changes(tmp_path, monkeypatch):
    """The stamp keeps how many files and bytes the folder held and where they were fetched from; a file added by
    hand stops it counting until the folder is verified again."""
    m = artifacts.pack(_tree(tmp_path / "whole", DAYS))
    part = _tree(tmp_path / "part", {k: DAYS[k] for k in BASE})
    stamp = json.loads(artifacts.write_stamp(part, m["digest"]).read_text())
    assert (stamp["version"], stamp["files"], stamp["bytes"], stamp["remotes"]) == (2, 2, 4, [])
    assert artifacts.is_verified(part, m["digest"]) and artifacts.is_verified(part, m["digest"], whole=False)
    # a fetch moves two batches in from one remote and stamps after each: one line, the counts added
    commit = "ab" * 20
    url = f"hf://datasets/org/repo@{commit}/thing"
    for day, size in (("book/20260412.jsonl.zst", 5), ("book/20260413.jsonl.zst", 6)):
        _tree(part, {day: DAYS[day]})
        assert not artifacts.is_verified(part, m["digest"])                     # a file the stamp does not cover yet
        artifacts.write_stamp(part, m["digest"], fetched={"url": url, "commit": commit, "files": 1, "bytes": size})
    stamp = artifacts.read_stamp(part, m["digest"])
    assert (stamp["files"], stamp["bytes"]) == (4, 15) and artifacts.is_verified(part, m["digest"])
    assert [(r["url"], r["commit"], r["files"], r["bytes"]) for r in stamp["remotes"]] == [(url, commit, 2, 11)]
    # a file added by hand: the stamp is still this folder's but no longer counts; a verify makes it count again
    _tree(part, {"trades/20260412.jsonl.zst": DAYS["trades/20260412.jsonl.zst"]})
    assert not artifacts.is_verified(part, m["digest"]) and artifacts.read_stamp(part, m["digest"]) is not None
    assert artifacts.verify(part, m) == []
    artifacts.write_stamp(part, m["digest"])
    assert artifacts.is_verified(part, m["digest"]) and len(artifacts.read_stamp(part, m["digest"])["remotes"]) == 1
    assert not artifacts.is_verified(part, "0" * 64)                            # another manifest's
    # a stamp of version 1 keeps no counts: it counts for a folder used whole only; another host's stamp never does
    old = {"version": 1, **{k: stamp[k] for k in ("path", "digest", "host", "verified_wall_iso")}}
    artifacts.stamp_path(part).write_text(json.dumps(old))
    assert artifacts.is_verified(part, m["digest"]) and not artifacts.is_verified(part, m["digest"], whole=False)
    monkeypatch.setattr(artifacts.socket, "gethostname", lambda: "another-host")
    assert not artifacts.is_verified(part, m["digest"])


def _local_build(root, name, files, build_id, built, registered_digest):
    """A local build as a recipe run leaves it under the data folder: the folder under its own digest, with its
    manifest and its record beside it. (the folder, its manifest, its record)"""
    m = artifacts.pack(_tree(root / "out", files), note="local build")
    d = root / artifacts.dir_name(name, m["digest"])
    (root / "out").rename(d)
    artifacts.write_manifest(d.parent / (d.name + artifacts.MANIFEST_SUFFIX), m)
    rec = {"schema": artifacts.BUILD_SCHEMA, "artifact": name, "registered_digest": registered_digest,
           "digest": m["digest"], "bytes": m["bytes"], "files": m["count"], "build_id": build_id,
           "artifacts": {name: m["digest"]}, "window": None, "recipe": "worlds/fam/echo/build/recipe.py",
           "recipe_sha256": "0" * 64, "rgym": "0", "built_wall_iso": built, "report": {}}
    (d.parent / (d.name + artifacts.BUILD_SUFFIX)).write_text(json.dumps(rec))
    return d, m, rec


def test_locate_takes_a_registered_copy_before_a_local_build(tmp_path):
    """The one order: the override, the link, the folder of the registered digest, then the local build the
    caller names, which comes with its own manifest and its record."""
    tree = _tree(tmp_path / "index", FILES)
    m = artifacts.pack(tree)
    root = tmp_path / "data_root"
    root.mkdir()
    old_dir, old_m, old = _local_build(root, NAME, {"meta.json": b"old"}, "b-20261201-000000-aaaa",
                                       "2026-12-01T00:00:00Z", m["digest"])
    new_dir, _, new = _local_build(root, NAME, {"meta.json": b"newer"}, "b-20261202-000000-bbbb",
                                   "2026-12-02T00:00:00Z", m["digest"])
    assert [r["build_id"] for r in artifacts.local_builds(NAME, root)] == [new["build_id"], old["build_id"]]
    # no registered copy is here: a local build is found only when the caller names it, and it is the one named
    assert artifacts.locate(NAME, m, "", root) is None and artifacts.locate(NAME, m, "", root, build="b-none") is None
    found = artifacts.locate(NAME, m, "", root, build=old["build_id"])
    assert (found.path, found.how, found.manifest, found.build) == (old_dir.resolve(), "local-build", old_m, old)
    assert artifacts.check(found.path, found.manifest) == [] and artifacts.check(found.path, m) != []
    # a registered copy wins, as a folder and as a link; the override comes before both
    at = root / artifacts.dir_name(NAME, m["digest"])
    shutil.copytree(tree, at)
    found = artifacts.locate(NAME, m, "", root, build=new["build_id"])
    assert (found.path, found.how, found.manifest, found.build) == (at.resolve(), "root", m, None)
    shutil.rmtree(at)
    at.symlink_to(tree.resolve(), target_is_directory=True)
    assert artifacts.locate(NAME, m, "", root, build=new["build_id"])[:2] == (tree.resolve(), "link")
    assert artifacts.locate(NAME, m, str(new_dir), root, build=new["build_id"])[:2] == (new_dir.resolve(), "override")
    assert artifacts.locate(None, m, "", root, build=new["build_id"]) is None    # no registry name: the override only
    # a build whose own manifest is gone is named, not passed over
    at.unlink()
    (new_dir.parent / (new_dir.name + artifacts.MANIFEST_SUFFIX)).unlink()
    with pytest.raises(artifacts.ArtifactError, match=new_dir.name):
        artifacts.locate(NAME, m, "", root, build=new["build_id"])


def test_link_takes_a_folder_in_part_when_the_entry_has_a_layout(tmp_path):
    """For an entry with a layout the linked folder needs the base files; absent day files are accepted. The
    manifest is found under the registry's folder by the artifact's name."""
    m = artifacts.pack(_tree(tmp_path / "whole", DAYS))
    name = "fam-days-v1"
    reg = tmp_path / "registry.yaml"
    reg.write_text(yaml.safe_dump([{"name": name, "digest": m["digest"], "bytes": m["bytes"], "files": m["count"],
                                    "audience": "agent", "licence": "made-up rows",
                                    "layout": {"base": ["meta.json", "api/*"],
                                               "day_files": ["<stream>/<YYYYMMDD>.jsonl.zst"]}}]))
    artifacts.write_manifest(tmp_path / f"{name}.rgym-artifact.json", m)
    part = _tree(tmp_path / "part", {k: DAYS[k] for k in ("meta.json", "book/20260412.jsonl.zst")})
    with pytest.raises(artifacts.ArtifactError, match="api/coins.json: missing"):
        artifacts.link(name, part, root=tmp_path / "data_root", registry=reg)
    _tree(part, {"api/coins.json": DAYS["api/coins.json"]})
    assert artifacts.link(name, part, root=tmp_path / "data_root", registry=reg).resolve() == part.resolve()


def _echo_with_index(tmp_path, root, artifact=None):
    """The smoke echo environment copied under tmp_path with one data artifact, packed from a small tree;
    `artifact` adds the registry name to the entry."""
    env_dir = tmp_path / "envs" / "echo"
    shutil.copytree(root / SMOKE_ECHO, env_dir, ignore=shutil.ignore_patterns("__pycache__"))
    tree = _tree(tmp_path / "index", FILES)
    m = artifacts.pack(tree)
    artifacts.write_manifest(env_dir / "index.rgym-artifact.json", m)
    with open(env_dir / "env.yaml", "a") as f:
        f.write("data:\n  - {name: index, mount: /data/index, manifest: index.rgym-artifact.json"
                + (f", artifact: {artifact}" if artifact else "") + "}\n")
    return env_dir, tree, m


def _registry(tmp_path, monkeypatch, m, name=NAME):
    """A registry with one entry for the packed tree, and the registry file pointed at it."""
    p = tmp_path / "registry.yaml"
    p.write_text(yaml.safe_dump([{"name": name, "family": registry.family_of(name), "digest": m["digest"],
                                  "bytes": m["bytes"], "files": m["count"], "audience": "agent",
                                  "licence": "check"}]))
    monkeypatch.setattr(registry, "DEFAULT", p)
    return p


def test_a_world_with_data_binds_it_and_create_records_the_host_path(smoke, load, root, tmp_path, monkeypatch):
    env_dir, tree, m = _echo_with_index(tmp_path, root)
    smoke.world["environments"]["echo"]["use"] = str(env_dir)
    exp = smoke("sim")
    e = load(exp)
    entry = {"name": "index", "mount": "/data/index", "manifest": "index.rgym-artifact.json"}
    echo = e.world.environments[0]
    assert echo.data == (entry,) and echo.spec["data"] == [entry]
    assert e.data_vars == (("RGYM_DATA_ECHO_INDEX", "echo", entry),)
    # a missing manifest and a bad mount are named
    (env_dir / "env.yaml").write_text((env_dir / "env.yaml").read_text().replace(
        "{name: index, mount: /data/index, manifest: index.rgym-artifact.json}",
        "{name: index, mount: /srv/index, manifest: gone.json}"))
    with pytest.raises(ManifestError) as err:
        load(exp)
    assert any("data[0].mount" in x for x in err.value.errors)
    assert any("data[0].manifest" in x and "gone.json" in x for x in err.value.errors)
    (env_dir / "env.yaml").write_text((env_dir / "env.yaml").read_text().replace(
        "{name: index, mount: /srv/index, manifest: gone.json}",
        "{name: index, mount: /data/index, manifest: index.rgym-artifact.json}"))

    # the compose document: a read-only bind at the mount, the mount in RGYM_DATA_<NAME>
    doc = yaml.safe_load(compose_mod.render(e, 3, "pabc", data_paths={"echo.index": str(tree)}))
    svc = doc["services"]["echo"]
    assert svc["volumes"][1] == {"type": "bind", "source": str(tree), "target": "/data/index", "read_only": True}
    assert svc["environment"]["RGYM_DATA_INDEX"] == "/data/index"
    with pytest.raises(ValueError, match="echo.index"):
        compose_mod.render(e, 3, "pabc")

    # create: the variable, the check, the record
    monkeypatch.setattr(compose_mod, "docker_subnets", lambda: [])
    monkeypatch.delenv("RGYM_DATA_ECHO_INDEX", raising=False)
    runs = tmp_path / "runs"
    with pytest.raises(EpisodeError, match="RGYM_DATA_ECHO_INDEX"):
        smoke.create(exp, runs)
    assert not runs.exists()
    other = shutil.copytree(tree, tmp_path / "other")
    _tree(other, {"extra.bin": b"!"})
    monkeypatch.setenv("RGYM_DATA_ECHO_INDEX", str(other))
    with pytest.raises(EpisodeError, match="extra.bin"):
        smoke.create(exp, runs)
    monkeypatch.setenv("RGYM_DATA_ECHO_INDEX", str(tree))
    ep = smoke.create(exp, runs)
    meta = json.loads((ep.dir / "episode.json").read_text())
    whole = {"whole": True, "parts": {}, "files": m["count"], "bytes": m["bytes"], "digest": m["digest"]}
    assert meta["data"] == {"echo.index": {
        "path": str(tree.resolve()), "artifact": None, "digest": m["digest"], "resolved": "override",
        "origin": "unregistered", "verified": False, "remotes": [], "selection": whole, "build": None,
        "layout": None}}
    assert "data_local_build" not in meta and "data_consent" not in meta
    text = (ep.dir / "docker-compose.yaml").read_text()
    assert str(tree.resolve()) in text and "RGYM_DATA_ECHO_INDEX" not in text
    # a tree `rgym data verify` stamped at this digest is recorded verified; at another digest it is not
    artifacts.write_stamp(tree, m["digest"])
    ep2 = smoke.create(exp, runs, overrides={"episode": exp["name"] + "-v"})
    assert ep2.data["echo.index"]["verified"] is True
    artifacts.write_stamp(tree, "0" * 64)
    assert smoke.create(exp, runs, overrides={"episode": exp["name"] + "-w"}).data["echo.index"]["verified"] is False
    # reopened (rgym resume), with and without a re-render, the recorded path is what the stack binds
    monkeypatch.delenv("RGYM_DATA_ECHO_INDEX")
    again = Episode.open(ep.dir)
    assert again.data == ep.data
    again._render(4)
    doc = yaml.safe_load((ep.dir / "docker-compose.yaml").read_text())
    assert doc["services"]["echo"]["volumes"][1]["source"] == str(tree.resolve())
    (ep.dir / "docker-compose.yaml").write_text(text)
    assert Episode.open(ep.dir).data == ep.data
    # an artifact the world declares after create has no recorded path: a re-render is refused by name
    artifacts.write_manifest(env_dir / "second.rgym-artifact.json", m)
    with open(env_dir / "env.yaml", "a") as f:
        f.write("  - {name: second, mount: /data/second, manifest: second.rgym-artifact.json}\n")
    with pytest.raises(EpisodeError, match="echo.second .RGYM_DATA_ECHO_SECOND"):
        Episode.open(ep.dir)._render(5)


def test_an_environment_may_not_mount_a_graders_truth(smoke, load, root, tmp_path, monkeypatch):
    env_dir, _, m = _echo_with_index(tmp_path, root, artifact=NAME)
    reg = _registry(tmp_path, monkeypatch, m)
    reg.write_text(reg.read_text().replace("audience: agent", "audience: grader"))
    smoke.world["environments"]["echo"]["use"] = str(env_dir)
    with pytest.raises(ManifestError) as err:
        load(smoke("sim"))
    assert any("audience" in x for x in err.value.errors), err.value.errors


def test_cli_data_pack_and_verify(tmp_path, capsys):
    tree = _tree(tmp_path / "index", FILES)
    mf = tmp_path / "index.rgym-artifact.json"
    assert cli.main(["data", "pack", str(tree), "--out", str(mf), "--note", "n"]) == 0
    m = json.loads(mf.read_text())
    assert m["note"] == "n" and m["digest"] in capsys.readouterr().out
    assert cli.main(["data", "verify", str(tree), str(mf)]) == 0
    assert artifacts.is_verified(tree, m["digest"]) and artifacts.stamp_path(tree) == tmp_path / "index.rgym-verified.json"
    (tree / "seg" / "0.store").write_bytes(b"abd")
    assert cli.main(["data", "verify", str(tree), str(mf)]) == 1
    assert "seg/0.store" in capsys.readouterr().err and not artifacts.is_verified(tree, m["digest"])
    assert cli.main(["data", "verify", str(tree), str(tmp_path / "missing.json")]) == 1
    (tree / "link").symlink_to(tree / "meta.json")
    assert cli.main(["data", "pack", str(tree), "--out", str(mf)]) == 1
    assert json.loads(mf.read_text()) == m                              # a failed pack leaves the manifest


def test_create_resolves_override_then_root_then_link_and_names_the_fix(smoke, load, root, tmp_path, monkeypatch):
    """The override variable, else $RGYM_DATA_ROOT/<name>-<digest12> (a directory or a link, followed),
    else a refusal naming what the entry's routes allow (here none: the link and the variable); episode.json says
    which one found the bytes."""
    env_dir, tree, m = _echo_with_index(tmp_path, root, artifact=NAME)
    _registry(tmp_path, monkeypatch, m)
    smoke.world["environments"]["echo"]["use"] = str(env_dir)
    exp = smoke("sim")
    assert load(exp).world.environments[0].data[0]["artifact"] == NAME
    monkeypatch.setattr(compose_mod, "docker_subnets", lambda: [])
    monkeypatch.delenv("RGYM_DATA_ECHO_INDEX", raising=False)
    data_root = tmp_path / "data_root"
    monkeypatch.setenv("RGYM_DATA_ROOT", str(data_root))
    runs = tmp_path / "runs"
    create = lambda ep: smoke.create(exp, runs, overrides={"episode": ep})     # noqa: E731
    with pytest.raises(EpisodeError, match=f"rgym debug data link {NAME}") as err:
        create("e-none")
    assert "RGYM_DATA_ECHO_INDEX" in str(err.value) and "rgym data fetch" not in str(err.value)
    at = data_root / artifacts.dir_name(NAME, m["digest"])
    shutil.copytree(tree, at)
    def recorded(ep):                   # what the record says of where the bytes are
        rec = create(ep).data["echo.index"]
        return {k: rec[k] for k in ("path", "digest", "verified", "artifact", "resolved", "origin")}
    assert recorded("e-root") == {"path": str(at.resolve()), "digest": m["digest"], "verified": False,
                                  "artifact": NAME, "resolved": "root", "origin": "registered"}
    shutil.rmtree(at)
    at.symlink_to(tree.resolve(), target_is_directory=True)        # `rgym debug data link`: the target is what is recorded
    artifacts.write_stamp(tree, m["digest"])                        # a stamp beside the target says nothing for a link
    assert recorded("e-link") == {"path": str(tree.resolve()), "digest": m["digest"], "verified": False,
                                  "artifact": NAME, "resolved": "link", "origin": "registered"}
    other = shutil.copytree(tree, tmp_path / "other")
    monkeypatch.setenv("RGYM_DATA_ECHO_INDEX", str(other))
    rec = create("e-over").data["echo.index"]
    assert (rec["path"], rec["resolved"], rec["verified"]) == (str(other.resolve()), "override", False)
    monkeypatch.delenv("RGYM_DATA_ECHO_INDEX")
    at.unlink()
    at.symlink_to(tmp_path / "gone")                                 # dangling: nowhere
    with pytest.raises(EpisodeError, match="rgym debug data link"):
        create("e-dangling")
    at.unlink()
    at.symlink_to(tree.resolve(), target_is_directory=True)
    (tree / "inner").symlink_to(tree / "meta.json")                  # the top-level link is followed, none inside
    with pytest.raises(EpisodeError, match="inner"):
        create("e-inner")


def test_link_checks_the_directory_and_fetch_names_what_works(root, tmp_path, monkeypatch, capsys):
    env_dir, tree, m = _echo_with_index(tmp_path, root, artifact=NAME)
    _registry(tmp_path, monkeypatch, m)
    data_root, manifest = tmp_path / "data_root", env_dir / "index.rgym-artifact.json"
    # link: the directory must match the registered manifest; the link lands at <root>/<name>-<digest12>, once
    bad = shutil.copytree(tree, tmp_path / "bad")
    _tree(bad, {"extra.bin": b"!"})
    with pytest.raises(artifacts.ArtifactError, match="extra.bin"):
        artifacts.link(NAME, bad, root=data_root, manifest=manifest)
    at = artifacts.link(NAME, tree, root=data_root, manifest=manifest)
    assert at == data_root / artifacts.dir_name(NAME, m["digest"]) and at.is_symlink() and at.resolve() == tree.resolve()
    with pytest.raises(artifacts.ArtifactError, match="exists"):
        artifacts.link(NAME, tree, root=data_root, manifest=manifest)
    at.unlink()
    with pytest.raises(artifacts.ArtifactError, match="fam-none-v1"):             # not registered
        artifacts.link("fam-none-v1", tree, root=data_root, manifest=manifest)
    # fetch: the entry names no place to fetch from, so the refusal names the link; an unknown name is named
    with pytest.raises(artifacts.ArtifactError, match=f"rgym debug data link {NAME}"):
        artifacts.fetch(NAME, root=data_root, manifest=manifest)
    monkeypatch.setenv("RGYM_DATA_ROOT", str(data_root))
    assert cli.main(["data", "fetch", NAME, "--manifest", str(manifest)]) == 1
    assert NAME in capsys.readouterr().err and not at.exists()
    assert cli.main(["data", "fetch", "fam-none-v1", "--manifest", str(manifest)]) == 2     # a name nothing registers
    assert "fam-none-v1" in capsys.readouterr().err
    assert cli.main(["debug", "data", "link", NAME, str(tree), "--manifest", str(manifest)]) == 0 and at.is_symlink()
    # the hint follows the entry's routes: fetched with a remote, built with a recipe, else what can be had
    entry = dict(registry.lookup(NAME), remotes=["file:///srv/copies/echo"], build={"recipe": "build/recipe.py"})
    for routes, said, unsaid in (({}, ["rgym data fetch", "rgym data build"], []),
                                 ({"availability": "Only April."}, ["rgym data fetch", "folder. Only April."], []),
                                 ({"remotes": []}, ["rgym data build"], ["rgym data fetch"]),
                                 ({"remotes": [], "build": None, "availability": "Not in this version."},
                                  ["Not in this version."], ["rgym data fetch", "rgym data build"])):
        hint = artifacts.fix_hint(dict(entry, **routes), "RGYM_DATA_ECHO_INDEX")
        assert all(x in hint for x in [*said, f"rgym debug data link {NAME}", "RGYM_DATA_ECHO_INDEX"]), hint
        assert not any(x in hint for x in unsaid), hint
    assert "RGYM_DATA_ECHO_INDEX" in artifacts.fix_hint(None, "RGYM_DATA_ECHO_INDEX")


def test_push_packs_checks_the_name_and_prints_the_entry(tmp_path, monkeypatch, capsys):
    tree = _tree(tmp_path / "index", FILES)
    taken = _registry(tmp_path, monkeypatch, {"digest": "0" * 64, "bytes": 1, "count": 1}, name="fam-taken-v1")
    out = tmp_path / "new.rgym-artifact.json"
    # a new name: the manifest written, the entry printed as YAML that the registry accepts
    assert cli.main(["data", "push", str(tree), "--name", "fam-echo-index-v2", "--out", str(out), "--note", "n"]) == 0
    m = artifacts.read_manifest(out)
    assert m["note"] == "n" and artifacts.verify(tree, m) == []
    text = capsys.readouterr().out
    printed = text[text.index("- name:"):]
    (tmp_path / "pasted.yaml").write_text(printed)
    entry = registry.load(tmp_path / "pasted.yaml")["fam-echo-index-v2"]
    assert (entry["digest"], entry["bytes"], entry["files"], entry["audience"], entry["status"],
            entry["licence"], entry["note"]) == (m["digest"], m["bytes"], m["count"], "agent", None, "check", "n")
    # a registered name under other bytes is refused before --out is touched; a bad name too
    assert cli.main(["data", "push", str(tree), "--name", "fam-taken-v1", "--out", str(out)]) == 1
    assert "other bytes" in capsys.readouterr().err and artifacts.read_manifest(out) == m
    assert cli.main(["data", "push", str(tree), "--name", "NoDash", "--out", str(out)]) == 2    # wrong input
    # a registered name with these bytes is accepted, and the entry keeps the registered audience
    taken.write_text(taken.read_text().replace("0" * 64, m["digest"]).replace("bytes: 1", f"bytes: {m['bytes']}")
                     .replace("files: 1", f"files: {m['count']}").replace("audience: agent", "audience: grader"))
    _, entry = artifacts.push(tree, "fam-taken-v1", out=out, registry=taken)
    assert entry["audience"] == "grader" and entry["digest"] == m["digest"]


ENV = {"schema": "rgym/env/v1", "modes": {"sim": "replay"}}     # an env.yaml's keys beside its name and data


def test_status_and_gc_over_the_checkout(tmp_path, monkeypatch, capsys):
    """A checkout under tmp_path: a world entry with a registry artifact and a task entry without one."""
    checkout, data_root = tmp_path / "checkout", tmp_path / "data_root"
    wire = _tree(tmp_path / "wire-tree", FILES)
    blob = _tree(tmp_path / "blob-tree", {"a.bin": b"1234"})
    wm, bm = artifacts.pack(wire), artifacts.pack(blob)
    wd, td = checkout / "worlds" / "fam" / "wire", checkout / "tasks" / "t" / "envs" / "x"
    for d in (wd / "artifacts", td, checkout / "tasks" / "t" / "__pycache__"):
        d.mkdir(parents=True)
    artifacts.write_manifest(wd / "artifacts" / "fam-wire-v1.rgym-artifact.json", wm)
    artifacts.write_manifest(td / "blob.rgym-artifact.json", bm)
    (wd / "env.yaml").write_text(yaml.safe_dump({**ENV, "name": "wire", "data": [
        {"name": "index", "mount": "/data/index", "manifest": "artifacts/fam-wire-v1.rgym-artifact.json", "artifact": "fam-wire-v1"}]}))
    (td / "env.yaml").write_text(yaml.safe_dump({**ENV, "name": "x", "data": [
        {"name": "blob", "mount": "/data/blob", "manifest": "blob.rgym-artifact.json"}]}))
    (checkout / "tasks" / "t" / "__pycache__" / "env.yaml").write_text("name: ignored\ndata: [{name: z, manifest: z}]\n")
    _registry(tmp_path, monkeypatch, wm, name="fam-wire-v1")
    monkeypatch.setattr(artifacts, "content_roots", lambda: [checkout])
    monkeypatch.setenv("RGYM_DATA_ROOT", str(data_root))
    monkeypatch.delenv("RGYM_DATA_X_BLOB", raising=False)
    assert [(d.env, d.name, d.artifact, d.var) for d in artifacts.declared().entries] == [      # worlds/, then tasks/
        ("wire", "index", "fam-wire-v1", "RGYM_DATA_WIRE_INDEX"), ("x", "blob", None, "RGYM_DATA_X_BLOB")]
    assert registry.manifest_path(registry.lookup("fam-wire-v1")) == wd / "artifacts" / "fam-wire-v1.rgym-artifact.json"
    # status: both missing, the registered one's bytes to fetch; then present and verified by their own routes
    rows = artifacts.status(root=data_root)
    assert [(r["name"], r["state"], r["bytes"]) for r in rows] == [("index", "not available", wm["bytes"]),
                                                                    ("blob", "missing", 4)]
    assert cli.main(["data", "status"]) == 0
    out = capsys.readouterr().out
    assert "rgym debug data link fam-wire-v1" in out and "RGYM_DATA_X_BLOB" in out
    monkeypatch.setenv("RGYM_DATA_X_BLOB", str(blob))
    artifacts.link("fam-wire-v1", wire, root=data_root)
    artifacts.write_stamp(wire, wm["digest"])
    rows = artifacts.status(root=data_root)
    assert [(r["name"], r["state"], r["resolved"]) for r in rows] == [("index", "present", "link"), ("blob", "present", "override")]
    (blob / "a.bin").write_bytes(b"12345")
    assert artifacts.status(root=data_root)[1]["state"] == "mismatch" and cli.main(["data", "status"]) == 1
    (blob / "a.bin").write_bytes(b"1234")
    assert cli.main(["data", "status"]) == 0
    # gc: the orphan directory (and its stamp), never the referenced link, a plain file or a directory that is not
    # <name>-<digest12> shaped (the root set one level too high)
    orphan = shutil.copytree(blob, data_root / ("fam-old-v0-" + "0" * 12))
    artifacts.write_stamp(orphan, "0" * 64)
    (data_root / "notes.txt").write_text("keep")
    (data_root / "artifacts").mkdir()
    runs = ["--runs-dir", str(tmp_path / "runs")]
    assert artifacts.gc(root=data_root, runs_dir=tmp_path / "runs") == [orphan]
    assert cli.main([*runs, "debug", "data", "gc", "--dry-run"]) == 0 and orphan.is_dir() and "would remove" in capsys.readouterr().out
    assert cli.main([*runs, "debug", "data", "gc", "--yes"]) == 0 and not orphan.exists() and not artifacts.stamp_path(orphan).exists()
    assert sorted(p.name for p in data_root.iterdir()) == ["artifacts", artifacts.dir_name("fam-wire-v1", wm["digest"]),
                                                           "notes.txt"]
    (wd / "env.yaml").write_text(yaml.safe_dump({**ENV, "name": "wire"}))   # no longer referenced: the link goes
    link = data_root / artifacts.dir_name("fam-wire-v1", wm["digest"])
    assert artifacts.gc(root=data_root, runs_dir=tmp_path / "runs") == [link]
    artifacts.remove([link])
    assert not link.is_symlink() and artifacts.verify(wire, wm) == [] and artifacts.is_verified(wire, wm["digest"])


def _task(checkout, name="t", envs=("wire",)):
    """A task in rgym's layout under `checkout`: its world uses the environments of worlds/fam/, the first the
    default, and its grader's grader.yaml names the truth fam-truth-v1 with its manifest by default."""
    t = checkout / "tasks" / "fam" / name
    (t / "grader").mkdir(parents=True)
    (t / "grader" / "Dockerfile").write_text("FROM scratch\n")
    (t / "grader" / "grader.yaml").write_text("schema: rgym/grader/v1\ndata:\n  - {name: truth, artifact: fam-truth-v1}\n")
    (t / "task.yaml").write_text(yaml.safe_dump({
        "schema": "rgym/task/v1", "name": name, "summary": "a task",
        "world": {"environments": {e: {"use": f"../../../worlds/fam/{e}"} for e in envs}},
        "variants": {"v": {"window": {"start": "2026-03-01T00:00:00Z", "end": "2026-03-02T00:00:00Z"}}}}))
    return t


def test_gc_keeps_the_graders_truth_and_an_episodes_bind_and_refuses_a_broken_manifest(tmp_path, monkeypatch, capsys):
    """A task's truth artifact (grader/grader.yaml, its manifest by default beside it) is declared like an env.yaml
    entry (env `grader`, the variable `rgym grade` reads); a directory an unfinished episode under runs/ recorded is
    kept, a finished episode's is not; a declared manifest that cannot be read, and a content file that does not
    load, stop gc instead of orphaning a directory."""
    checkout, data_root, runs = tmp_path / "checkout", tmp_path / "data_root", tmp_path / "runs"
    wire, truth = _tree(tmp_path / "wire-tree", FILES), _tree(tmp_path / "truth-tree", {"labels.csv": b"a,1\n"})
    wm, tm = artifacts.pack(wire), artifacts.pack(truth)
    wd = checkout / "worlds" / "fam" / "wire"
    (wd / "artifacts").mkdir(parents=True)
    artifacts.write_manifest(wd / "artifacts" / "fam-wire-v1.rgym-artifact.json", wm)
    (wd / "env.yaml").write_text(yaml.safe_dump({**ENV, "name": "wire", "default": True, "data": [
        {"name": "index", "mount": "/data/index", "artifact": "fam-wire-v1"}]}))
    grader = _task(checkout) / "grader"
    artifacts.write_manifest(grader / "fam-truth-v1.rgym-artifact.json", tm)
    reg = _registry(tmp_path, monkeypatch, wm, name="fam-wire-v1")
    reg.write_text(reg.read_text() + yaml.safe_dump([{"name": "fam-truth-v1", "family": "fam", "digest": tm["digest"],
                                                      "bytes": tm["bytes"], "files": tm["count"], "audience": "grader",
                                                      "licence": "check"}]))
    monkeypatch.setattr(artifacts, "content_roots", lambda: [checkout])
    monkeypatch.setenv("RGYM_DATA_ROOT", str(data_root))
    monkeypatch.delenv("RGYM_DATA_GRADER_TRUTH", raising=False)
    found = artifacts.declared()
    assert found.refused == [] and [(d.env, d.name, d.artifact, d.var, d.truth) for d in found.entries] == [
        ("wire", "index", "fam-wire-v1", "RGYM_DATA_WIRE_INDEX", False),
        ("grader", "truth", "fam-truth-v1", "RGYM_DATA_GRADER_TRUTH", True)]
    assert found.entries[1].manifest == grader / "fam-truth-v1.rgym-artifact.json"
    # the root: the two declared ones (a directory, a link), an orphan, and two directories episodes recorded
    shutil.copytree(wire, data_root / artifacts.dir_name("fam-wire-v1", wm["digest"]))
    artifacts.link("fam-truth-v1", truth, root=data_root)
    orphan = shutil.copytree(truth, data_root / ("fam-old-v0-" + "0" * 12))
    live = shutil.copytree(truth, data_root / ("fam-live-v1-" + "a" * 12))
    done = shutil.copytree(truth, data_root / ("fam-done-v1-" + "b" * 12))
    for name, path, finished in (("e-live", live, False), ("e-done", done, True)):
        d = runs / name
        d.mkdir(parents=True)
        meta = {"episode": name, "status": "down", "data": {"x.index": {"path": str(path), "digest": "0" * 64}}}
        if finished:
            meta["collected_wall_iso"] = "2026-10-15T00:00:00.000000Z"
            (d / "end.json").write_text("{}")
        (d / "episode.json").write_text(json.dumps(meta))
    (runs / "junk").mkdir()
    (runs / "junk" / "episode.json").write_text("{")
    assert [r["label"] + ":" + r["state"] for r in artifacts.status(root=data_root)] == \
        ["wire.index:present", "grader.truth:present"]
    assert artifacts.gc(root=data_root, runs_dir=runs) == [done, orphan]
    assert artifacts.gc(root=data_root, runs_dir=tmp_path / "no-runs") == [done, live, orphan]
    # a local build (its record beside it) that a finished episode recorded is kept; one no episode recorded goes,
    # together with its manifest and record
    (data_root / (done.name + artifacts.BUILD_SUFFIX)).write_text("{}")
    assert artifacts.gc(root=data_root, runs_dir=runs) == [orphan]
    for suffix in (artifacts.BUILD_SUFFIX, artifacts.MANIFEST_SUFFIX):
        (data_root / (orphan.name + suffix)).write_text("{}")
    assert cli.main(["--runs-dir", str(runs), "debug", "data", "gc", "--yes"]) == 0
    assert not [p for p in data_root.iterdir() if p.name.startswith(orphan.name)]
    orphan = shutil.copytree(truth, orphan)
    # a declared manifest that cannot be read: gc names it and lists nothing; status shows the row as a manifest error
    (grader / "fam-truth-v1.rgym-artifact.json").write_text(json.dumps(dict(tm, count=99)))
    with pytest.raises(artifacts.ArtifactError, match="fam-truth-v1"):
        artifacts.gc(root=data_root, runs_dir=runs)
    assert cli.main(["--runs-dir", str(runs), "debug", "data", "gc", "--yes"]) == 1
    assert "fam-truth-v1" in capsys.readouterr().err
    assert orphan.is_dir() and artifacts.status(root=data_root)[1]["state"] == "manifest error"
    artifacts.write_manifest(grader / "fam-truth-v1.rgym-artifact.json", tm)
    # a content file that does not load: gc names the file and lists nothing; status has a row for it
    broken = checkout / "tasks" / "fam" / "u" / "task.yaml"
    broken.parent.mkdir()
    broken.write_text(": not yaml [")
    assert artifacts.declared().refused[0].spec == broken
    with pytest.raises(artifacts.ArtifactError, match="does not load"):
        artifacts.gc(root=data_root, runs_dir=runs)
    assert cli.main(["--runs-dir", str(runs), "debug", "data", "gc", "--yes"]) == 1 and orphan.is_dir()
    rows = artifacts.status(root=data_root)
    assert (rows[-1]["label"], rows[-1]["state"]) == ("tasks/fam/u/task.yaml", "manifest error")
    assert cli.main(["data", "status"]) == 1


TREE = Path(__file__).resolve().parents[3]
EXAMPLE = TREE / "tests" / "unit" / "driver" / "fixtures" / "example"


def _raw_pairs(tree):
    """(artifact, manifest) of every data entry that a plain YAML scan of worlds/ and tasks/ finds, without the
    loaders: each env.yaml's entries (a manifest by default under artifacts/) and each task's grader/grader.yaml's
    (a manifest by default beside it)."""
    def pairs(entries, folder, default):
        for x in entries if isinstance(entries, list) else []:
            m = x.get("manifest") or (x.get("artifact") and f"{default}{x['artifact']}.rgym-artifact.json")
            if m:
                yield x.get("artifact"), (folder / m).resolve()
    out = set()
    for sub in ("worlds", "tasks"):
        for p in sorted((tree / sub).rglob("*.yaml")):
            raw = yaml.safe_load(p.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                continue
            if p.name == "env.yaml":
                out |= set(pairs(raw.get("data"), p.parent, "artifacts/"))
            elif p.name == "grader.yaml" and p.parent.name == "grader" and (p.parent.parent / "task.yaml").is_file():
                out |= set(pairs(raw.get("data"), p.parent, ""))
    return out


def test_the_reader_finds_every_entry_the_plain_scan_found_and_the_example_tasks_truth(monkeypatch):
    found = artifacts.declared([TREE, EXAMPLE])
    got = {(d.artifact, d.manifest) for d in found.entries}
    old = _raw_pairs(TREE)
    assert found.refused == [] and len(old) >= 16 and old <= got
    truth = EXAMPLE / "tasks/relivegym/price-check/grader/relivegym-crypto-truth-v2.rgym-artifact.json"
    assert ("relivegym-crypto-truth-v2", truth) in got - old                  # the example is not in the tree


def test_status_lists_an_artifact_two_environments_declare_once(tmp_path, monkeypatch, capsys):
    checkout = tmp_path / "checkout"
    tree = _tree(tmp_path / "bytes", FILES)
    m = artifacts.pack(tree)
    for env in ("one", "two"):
        d = checkout / "worlds" / "fam" / env
        (d / "artifacts").mkdir(parents=True)
        artifacts.write_manifest(d / "artifacts" / f"{NAME}.rgym-artifact.json", m)
        (d / "env.yaml").write_text(yaml.safe_dump({**ENV, "name": env, "data": [
            {"name": "index", "mount": "/data/index", "artifact": NAME}]}))
    _registry(tmp_path, monkeypatch, m)
    monkeypatch.setattr(artifacts, "content_roots", lambda: [checkout])
    monkeypatch.delenv("RGYM_DATA_ONE_INDEX", raising=False)
    monkeypatch.delenv("RGYM_DATA_TWO_INDEX", raising=False)
    monkeypatch.setenv("RGYM_DATA_ROOT", str(tmp_path / "data"))
    assert len(artifacts.declared().entries) == 2
    rows = artifacts.status(root=tmp_path / "data")
    assert [(r["label"], r["also"], r["artifact"]) for r in rows] == [("one.index", [
        {"label": "two.index", "file": "worlds/fam/two/env.yaml", "var": "RGYM_DATA_TWO_INDEX"}], NAME)]
    cli.main(["data", "status"])
    assert "RGYM_DATA_TWO_INDEX for two.index" in capsys.readouterr().out    # the hint names each entry's variable
    monkeypatch.setenv("RGYM_DATA_TWO_INDEX", str(tree))       # a variable stands in for its own entry alone
    assert [(r["label"], r["state"]) for r in artifacts.status(root=tmp_path / "data")] == \
        [("one.index", "not available"), ("two.index", "present")]


def test_a_re_render_keeps_the_pins_across_an_image_rename(smoke, tmp_path, monkeypatch):
    """The run's image pins on a re-render (a subnet retry, a resume): an image the world now names under a tag the
    run did not record is rendered as the recorded pin while it is the recorded image id (a retag), else
    refused."""
    from rgym.driver import episode as episode_mod
    monkeypatch.setattr(compose_mod, "docker_subnets", lambda: [])
    ep = smoke.create(smoke("sim"), tmp_path / "runs")
    meta = json.loads((ep.dir / "episode.json").read_text())
    agent = meta["images"].pop("rgym-agent-base:dev")                 # recorded under the tag the world used to name
    meta["images"]["rgym-agent-old:dev"] = agent
    (ep.dir / "episode.json").write_text(json.dumps(meta))
    again = Episode.open(ep.dir)
    again._render(4)                                                # the fake docker: rgym-agent-base:dev still has agent's id
    doc = yaml.safe_load((ep.dir / "docker-compose.yaml").read_text())
    assert doc["services"]["main"]["image"] == agent["pin"] and "rgym-agent-base:dev" not in (ep.dir / "docker-compose.yaml").read_text()
    monkeypatch.setattr(episode_mod, "_image_id", lambda tag: "sha256:" + "f" * 64)     # rebuilt: another id
    with pytest.raises(EpisodeError, match="rgym-agent-base:dev"):
        Episode.open(ep.dir)._render(5)


def _empty_registry(tmp_path, monkeypatch):
    reg = tmp_path / "registry.yaml"
    reg.write_text("[]\n")
    monkeypatch.setattr(registry, "DEFAULT", reg)
    return reg


def test_a_push_by_its_packed_manifest_hashes_only_what_changed_since(tmp_path, monkeypatch):
    """`rgym data push --manifest`: the manifest `rgym data pack` wrote is used, not a second hash of the tree;
    a file changed (same size) after the pack is caught by its ctime, its mtime set back or not; a missing or extra
    file by check()."""
    _empty_registry(tmp_path, monkeypatch)
    v1 = _tree(tmp_path / "v1", FILES)
    mf = tmp_path / "v1.rgym-artifact.json"
    artifacts.write_manifest(mf, artifacts.pack(v1, note="packed"))
    late = time.time_ns() + 60 * 10**9                               # a pack well after the build (a coarse clock
    os.utime(mf, ns=(late, late))                                    # could give the files the manifest's own time)
    hashed = []
    real = artifacts._sha256
    monkeypatch.setattr(artifacts, "_sha256", lambda p: hashed.append(p) or real(p))
    m, e = artifacts.push(v1, "fam-echo-index-v1", out=tmp_path / "out.json", manifest=mf)
    assert hashed == [] and m == artifacts.read_manifest(mf) and e["note"] == "packed"
    assert artifacts.read_manifest(tmp_path / "out.json") == m
    seg = v1 / "seg" / "0.store"
    before = seg.stat()
    os.utime(mf, ns=(before.st_ctime_ns, before.st_ctime_ns))         # from here, the change comes after the manifest
    seg.write_bytes(b"abd")                                          # the same size, after the pack
    with pytest.raises(artifacts.ArtifactError, match="changed after its manifest"):
        artifacts.push(v1, "fam-echo-index-v1", out=tmp_path / "out.json", manifest=mf)
    old = before.st_mtime_ns - 3600 * 10**9                          # its mtime set back (cp -p, rsync -t, touch -r)
    os.utime(seg, ns=(old, old))
    with pytest.raises(artifacts.ArtifactError, match="changed after its manifest"):
        artifacts.push(v1, "fam-echo-index-v1", out=tmp_path / "out.json", manifest=mf)
    (v1 / "seg" / "0.store").write_bytes(b"abc")
    (v1 / "extra.bin").write_bytes(b"x")
    with pytest.raises(artifacts.ArtifactError, match="not in the manifest"):
        artifacts.push(v1, "fam-echo-index-v1", out=tmp_path / "out.json", manifest=mf)


def test_pack_to_catches_a_file_changed_while_the_pack_ran(tmp_path, monkeypatch):
    """`rgym data pack` (pack_to) sets its manifest's mtime to the pack's start: a file changed after its own hash but
    before the manifest was written is hashed again by `push --manifest` and refused, not taken at the old hash."""
    _empty_registry(tmp_path, monkeypatch)
    v1 = _tree(tmp_path / "v1", FILES)
    seg, real = v1 / "seg" / "0.store", artifacts._sha256

    def hash_then_change(p):
        h = real(p)
        if Path(p) == seg and seg.read_bytes() == b"abc":
            seg.write_bytes(b"abd")                                  # the same size, while the pack runs
        return h
    monkeypatch.setattr(artifacts, "_sha256", hash_then_change)
    mf = tmp_path / "v1.rgym-artifact.json"
    m = artifacts.pack_to(v1, mf, note="packed")
    monkeypatch.setattr(artifacts, "_sha256", real)
    assert mf.stat().st_mtime_ns < seg.stat().st_ctime_ns and artifacts.read_manifest(mf) == m
    with pytest.raises(artifacts.ArtifactError, match="changed after its manifest"):
        artifacts.push(v1, "fam-echo-index-v1", out=tmp_path / "out.json", manifest=mf)


def test_only_the_files_the_layout_names_are_read(tmp_path):
    """A file named like a content file inside a task's assets/ or tests/ is the agent's or a fixture, not content:
    it is not read, so it neither declares data nor stops gc. A world.yaml under examples/ is read."""
    root = shutil.copytree(EXAMPLE, tmp_path / "root")
    want = artifacts.declared([root])
    task = root / "tasks" / "relivegym" / "price-check"
    conda = task / "assets" / "common" / "workspace" / "project" / "env.yaml"
    example = root / "examples" / "x"
    for p in (conda, task / "tests" / "world.yaml", example / "world.yaml", example / "assets" / "task.yaml"):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(": not yaml [")
    conda.write_text("name: analysis\nchannels: [conda-forge]\ndependencies: [numpy]\n")
    assert want.refused == [] and want.entries and artifacts.declared([root]).entries == want.entries
    assert [r.spec for r in artifacts.declared([root]).refused] == [(root / "examples" / "x" / "world.yaml").resolve()]
