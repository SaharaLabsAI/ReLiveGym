"""`rgym data status NAME`, `rgym data verify`, `rgym debug data link` and `unlink` (src/rgym/driver/datacommands.py)
on a made-up artifact kept by day, registered under tmp_path. No network."""

import json
import re
import shutil

import pytest
import yaml

from rgym.driver import artifacts, cli, registry

NAME = "fam-days-v1"
BASE = {"meta.json": b"{}", "api/coins.json": b"[]"}
DAYS = {"book/20260412.jsonl.zst": b"a" * 5, "book/20260413.jsonl.zst": b"b" * 6,
        "trades/20260412.jsonl.zst": b"c" * 7, "trades/20260414.jsonl.zst": b"d" * 8}
FILES = {**BASE, **DAYS}
LAYOUT = {"base": ["meta.json", "api/*"], "day_files": ["<stream>/<YYYYMMDD>.jsonl.zst"]}


def _tree(root, files):
    for rel, data in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
    return root


def _register(tmp_path, monkeypatch, entries):
    """`entries`: name -> (files, keys of the entry). Each artifact's manifest goes under one content root whose
    registry rgym reads; the data folder is tmp_path/data. {name: manifest}"""
    content, manifests, rows = tmp_path / "content", {}, []
    (content / "datasets").mkdir(parents=True)
    for name, (files, keys) in entries.items():
        m = artifacts.pack(_tree(tmp_path / "src" / name, files))
        artifacts.write_manifest(content / f"{name}{registry.MANIFEST_SUFFIX}", m)
        rows.append({"name": name, "digest": m["digest"], "bytes": m["bytes"], "files": m["count"],
                     "audience": "agent", "licence": "made-up rows", **keys})
        manifests[name] = m
    (content / "datasets" / "registry.yaml").write_text(yaml.safe_dump(rows))
    monkeypatch.setattr(registry, "DEFAULT", content / "datasets" / "registry.yaml")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RGYM_DATA_ROOT", str(tmp_path / "data"))
    return manifests


PUBLIC = {"status": "public", "sources": [{"name": "made up"}], "remotes": ["file:///srv/nowhere"],
          "availability": "Every day is published.", "layout": LAYOUT}


def _status(capsys, *args):
    code = cli.main(["data", "status", *args])
    return code, capsys.readouterr()


def test_status_by_name_shows_what_is_here_and_its_days(tmp_path, monkeypatch, capsys):
    m = _register(tmp_path, monkeypatch, {NAME: (FILES, PUBLIC)})[NAME]
    dest = tmp_path / "data" / artifacts.dir_name(NAME, m["digest"])
    code, out = _status(capsys, NAME)
    assert code == 0 and "missing" in out.out and f"rgym data fetch {NAME}" in out.out
    assert _status(capsys, "fam-nothing-v1")[0] == 2
    # the base files and some days: partly present, with the days each stream holds; no "mismatch"
    _tree(dest, {k: FILES[k] for k in [*BASE, "book/20260412.jsonl.zst", "book/20260413.jsonl.zst",
                                       "trades/20260412.jsonl.zst"]})
    code, out = _status(capsys, NAME)
    assert code == 0 and "partly present" in out.out and "verified" not in out.out
    assert "2026-04-12 → 2026-04-13" in out.out
    code, out = _status(capsys, NAME, "--json")
    row = json.loads(out.out)[0]
    assert (row["state"], row["present_files"], row["days"]) == (
        "partly present", 5, {"book": [["2026-04-12", "2026-04-13"]], "trades": [["2026-04-12", "2026-04-12"]]})
    # verified once rgym data verify has hashed what is there; whole once every day is in
    assert cli.main(["data", "verify", NAME]) == 0 and "ok: 5 files" in capsys.readouterr().out
    assert "partly present, verified" in _status(capsys, NAME)[1].out
    _tree(dest, {"trades/20260414.jsonl.zst": DAYS["trades/20260414.jsonl.zst"]})
    assert json.loads(_status(capsys, NAME, "--json")[1].out)[0]["state"] == "present"
    assert cli.main(["data", "verify", NAME]) == 0 and "2026-04-12, 2026-04-14" in capsys.readouterr().out
    assert json.loads(_status(capsys, NAME, "--json")[1].out)[0]["state"] == "verified"
    # a file the manifest does not list: mismatch, exit 1
    _tree(dest, {"book/20260499.tmp": b"!"})
    code, out = _status(capsys, NAME)
    assert code == 1 and "mismatch" in out.out and "book/20260499.tmp" in out.out
    assert f"remove the folder {dest} and put the artifact in place again: `rgym data fetch {NAME}`" in out.out


def test_a_folder_that_only_lacks_files_is_partly_present_and_keeps_its_stamp(tmp_path, monkeypatch, capsys):
    whole = {k: v for k, v in PUBLIC.items() if k != "layout"}          # an artifact that is fetched whole
    m = _register(tmp_path, monkeypatch, {NAME: (FILES, whole)})[NAME]
    dest = tmp_path / "data" / artifacts.dir_name(NAME, m["digest"])
    # what a fetch leaves when it is stopped: some of the files, hashed, under a stamp that counts
    _tree(dest, {k: FILES[k] for k in [*BASE, "book/20260412.jsonl.zst"]})
    artifacts.write_stamp(dest, m["digest"])
    code, out = _status(capsys, NAME)
    assert code == 0 and "partly present, verified" in out.out and "mismatch" not in out.out
    assert "3 files are missing (the first: book/20260413.jsonl.zst)" in out.out
    assert f"`rgym data fetch {NAME}`" in out.out
    # verify lists the absent files and exits 1, and the stamp over the files that are there stays
    assert cli.main(["data", "verify", NAME]) == 1
    assert "trades/20260414.jsonl.zst: missing" in capsys.readouterr().err
    assert artifacts.is_verified(dest, m["digest"], whole=False)
    # a file with other bytes is what removes the stamp; the state stays that of a folder with nothing foreign in it
    (dest / "meta.json").write_bytes(b"[]")
    assert cli.main(["data", "verify", NAME]) == 1 and not artifacts.stamp_path(dest).exists()
    row = json.loads(_status(capsys, NAME, "--json")[1].out)[0]
    assert (row["state"], row["verified"], len(row["problems"])) == ("partly present", False, 3)


def test_status_shows_a_local_build_and_an_artifact_that_cannot_be_had(tmp_path, monkeypatch, capsys):
    ms = _register(tmp_path, monkeypatch, {NAME: (FILES, PUBLIC),
                                           "fam-gone-v1": ({"a.bin": b"1"}, {"availability": "Ask its owner."})})
    code, out = _status(capsys, "fam-gone-v1")
    assert code == 0 and "not available" in out.out and "Ask its owner." in out.out
    assert "rgym debug data link fam-gone-v1 DIR" in out.out
    # a local build: its own folder, manifest and record beside it, standing for the registered name
    root = tmp_path / "data"
    built = artifacts.pack(_tree(tmp_path / "built", {"meta.json": b"[]"}))
    d = root / artifacts.dir_name(NAME, built["digest"])
    shutil.copytree(tmp_path / "built", d)
    artifacts.write_manifest(d.parent / (d.name + artifacts.MANIFEST_SUFFIX), built)
    (d.parent / (d.name + artifacts.BUILD_SUFFIX)).write_text(json.dumps({
        "schema": artifacts.BUILD_SCHEMA, "artifact": NAME, "registered_digest": ms[NAME]["digest"],
        "digest": built["digest"], "build_id": "b-20261212-091403-3f9a", "built_wall_iso": "2026-12-12T09:14:03Z",
        "window": {"start": "2026-04-12T00:00:00Z", "end": "2026-04-13T00:00:00Z"}}))
    code, out = _status(capsys, NAME)
    assert code == 0 and "local build" in out.out and "b-20261212-091403-3f9a" in out.out
    assert "2026-04-12T00:00:00Z → 2026-04-13T00:00:00Z" in out.out


def test_verify_by_name_and_by_folder(tmp_path, monkeypatch, capsys):
    m = _register(tmp_path, monkeypatch, {NAME: (FILES, PUBLIC)})[NAME]
    dest = tmp_path / "data" / artifacts.dir_name(NAME, m["digest"])
    assert cli.main(["data", "verify", "fam-nothing-v1"]) == 2
    assert cli.main(["data", "verify", NAME]) == 1 and "not on this machine" in capsys.readouterr().err
    # a day file with other bytes of the same size: listed, and the stamp goes
    _tree(dest, {**BASE, "book/20260412.jsonl.zst": b"a" * 5})
    assert cli.main(["data", "verify", NAME]) == 0 and artifacts.is_verified(dest, m["digest"], whole=False)
    (dest / "book" / "20260412.jsonl.zst").write_bytes(b"z" * 5)
    assert cli.main(["data", "verify", NAME]) == 1
    assert "book/20260412.jsonl.zst" in capsys.readouterr().err and not artifacts.stamp_path(dest).exists()
    # a base file absent: refused; absent day files are not
    (dest / "book" / "20260412.jsonl.zst").write_bytes(b"a" * 5)
    (dest / "meta.json").unlink()
    assert cli.main(["data", "verify", NAME]) == 1 and "meta.json" in capsys.readouterr().err
    # DIR MANIFEST: a manifest a registry holds is checked by its layout, so the partial folder passes
    _tree(dest, {"meta.json": BASE["meta.json"]})
    manifest = tmp_path / "content" / f"{NAME}{registry.MANIFEST_SUFFIX}"
    assert cli.main(["data", "verify", str(dest), str(manifest)]) == 0
    assert capsys.readouterr().out.startswith("ok: 3 files")
    # with a local build here and no registered copy, the message names the command that verifies it
    shutil.rmtree(dest)
    built = artifacts.pack(_tree(tmp_path / "built", {"meta.json": b"[]"}))
    d = tmp_path / "data" / artifacts.dir_name(NAME, built["digest"])
    shutil.copytree(tmp_path / "built", d)
    artifacts.write_manifest(d.parent / (d.name + artifacts.MANIFEST_SUFFIX), built)
    (d.parent / (d.name + artifacts.BUILD_SUFFIX)).write_text(json.dumps({
        "schema": artifacts.BUILD_SCHEMA, "artifact": NAME, "digest": built["digest"], "build_id": "b-1"}))
    assert cli.main(["data", "verify", NAME]) == 1
    command = re.search(r"rgym data verify \S+ \S+", capsys.readouterr().err).group(0)
    assert cli.main(command.split()[1:]) == 0


def test_a_linked_folder_is_never_stamped_and_unlink_takes_the_link_away(tmp_path, monkeypatch, capsys):
    m = _register(tmp_path, monkeypatch, {NAME: (FILES, PUBLIC)})[NAME]
    held = _tree(tmp_path / "held", {**BASE, "book/20260412.jsonl.zst": b"a" * 5})
    at = tmp_path / "data" / artifacts.dir_name(NAME, m["digest"])
    assert cli.main(["debug", "data", "link", NAME, str(held)]) == 0 and at.is_symlink()
    assert cli.main(["debug", "data", "link", NAME, str(held)]) == 1
    assert f"rgym debug data unlink {NAME}" in capsys.readouterr().err
    # verify hashes it and stamps nothing; a stamp laid beside the folder by hand still makes it no more than present
    assert cli.main(["data", "verify", NAME]) == 0 and "not stamped" in capsys.readouterr().err
    assert not artifacts.stamp_path(held).exists() and not artifacts.is_verified(at, m["digest"])
    artifacts.write_stamp(held, m["digest"])
    with pytest.raises(artifacts.ArtifactError, match="link"):
        artifacts.write_stamp(at, m["digest"])
    row = json.loads(_status(capsys, NAME, "--json")[1].out)[0]
    assert (row["state"], row["verified"], row["resolved"]) == ("partly present", False, "link")
    # unlink: the link goes and the folder stays; a second unlink, a folder rgym owns and an unknown name are refused
    assert cli.main(["debug", "data", "unlink", NAME]) == 0 and not at.exists() and (held / "meta.json").exists()
    assert cli.main(["debug", "data", "unlink", NAME]) == 1
    shutil.copytree(held, at)
    assert cli.main(["debug", "data", "unlink", NAME]) == 1 and at.is_dir()
    assert cli.main(["debug", "data", "unlink", "fam-nothing-v1"]) == 2
    # the alias under `rgym data` is gone
    with pytest.raises(SystemExit):
        cli.main(["data", "link", NAME, str(held)])
