"""Packed run records (src/rgym/recordpack.py): `rgym pack` of a collected run directory, `--unpack`, the safe extractor."""

import fcntl
import hashlib
import io
import json
import os
import stat
import subprocess
import tarfile

import pytest

from rgym import recordpack


def _git(repo, work, *args):
    env = {"PATH": os.environ["PATH"], "HOME": str(work.parent), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": "/dev/null"}
    subprocess.run(["git", f"--git-dir={repo}", f"--work-tree={work}", "-c", "user.name=t", "-c", "user.email=t@t",
                    *args], env=env, check=True, capture_output=True)


def _refs(repo):
    return subprocess.run(["git", f"--git-dir={repo}", "for-each-ref"], check=True, capture_output=True).stdout


def _run(tmp_path):
    """An artificial run directory: ledger rows naming raw bodies, a real tiny journal repository, a workspace with
    a nested folder, an empty folder, an executable file and a symlink, compose.log, exec/."""
    run = tmp_path / "run"
    a = run / "artifacts"
    led = a / "ledger"
    (led / "bodies").mkdir(parents=True)
    rows = []
    for text in (b"fake request one " * 50, b"fake response one", b"fake request two " * 50):
        sha = hashlib.sha256(text).hexdigest()
        (led / "bodies" / sha).write_bytes(text)
        rows.append({"ev": "http", "v_realtime_iso": "2000-01-01T00:10:00Z", "req_sha256": sha})
    (led / "ledger.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    (a / "clock").mkdir()
    (a / "clock" / "clock.jsonl").write_text('{"tick": 1}\n')
    (a / "compose.log").write_text("fake compose log\n")
    ws = a / "workspace"
    (ws / "src" / "deep").mkdir(parents=True)
    (ws / "src" / "deep" / "a.txt").write_text("alpha\n")
    (ws / "empty").mkdir()
    (ws / "run.sh").write_text("#!/bin/sh\necho hi\n")
    (ws / "run.sh").chmod(0o755)
    os.symlink("src/deep/a.txt", ws / "link")
    repo, work = a / "detector" / "journal" / "workspace.git", tmp_path / "jwork"
    work.mkdir()
    subprocess.run(["git", "init", "-q", "--bare", str(repo)], check=True)
    for i in range(2):
        (work / "f.txt").write_text(f"version {i}\n")
        _git(repo, work, "add", "-A")
        _git(repo, work, "commit", "-q", "-m", f"c{i}")
    (a / "detector" / "journal" / "commits.jsonl").write_text('{"c": 1}\n')
    (run / "exec").mkdir()
    (run / "exec" / "001.json").write_text('{"rc": 0}\n')
    (run / "episode.json").write_text('{"project": "fake"}\n')
    return run


def _snapshot(run, skip=("artifacts/ledger/bodies", "artifacts/detector/journal/workspace.git")):
    """{path: (kind, sha256 or target, mode)} of artifacts/ and exec/ outside `skip`; mtime for files."""
    out = {}
    for top in ("artifacts", "exec"):
        for dirpath, dirnames, filenames in os.walk(run / top):
            for name in dirnames + filenames:
                p = os.path.join(dirpath, name)
                rel = os.path.relpath(p, run)
                if any(rel == s or rel.startswith(s + "/") for s in skip):
                    continue
                st = os.lstat(p)
                if stat.S_ISLNK(st.st_mode):
                    out[rel] = ("l", os.readlink(p))
                elif stat.S_ISDIR(st.st_mode):
                    out[rel] = ("d", stat.S_IMODE(st.st_mode))
                else:
                    with open(p, "rb") as f:
                        sha = hashlib.sha256(f.read()).hexdigest()
                    out[rel] = ("f", sha, stat.S_IMODE(st.st_mode), int(st.st_mtime))
    return out


def test_pack_then_unpack_restores_files_modes_links_and_journal_refs(tmp_path):
    run = _run(tmp_path)
    repo = run / "artifacts/detector/journal/workspace.git"
    refs, want = _refs(repo), _snapshot(run)
    rec = recordpack.pack(run)
    assert rec is not None and recordpack.read_record(run) == rec
    assert recordpack.unpack(run) == rec
    assert not (run / "record.json").exists() and not (run / "parts").exists()
    assert _snapshot(run) == want and len(want) > 10
    assert _refs(repo) == refs
    assert want["artifacts/workspace/empty"][0] == "d" and want["artifacts/workspace/link"] == ("l", "src/deep/a.txt")
    assert want["artifacts/workspace/run.sh"][2] == 0o755


def test_record_matches_objects_and_only_bodies_stay(tmp_path):
    run = _run(tmp_path)
    rec = recordpack.pack(run)
    assert [p["name"] for p in rec["parts"]] == ["bodies", "journal", "workspace", "logs", "hot"]
    for p in rec["parts"]:
        if p["kind"] == "files":
            for f in p["files_list"]:
                data = (run / f["path"]).read_bytes()
                assert (len(data), hashlib.sha256(data).hexdigest()) == (f["bytes"], f["sha256"])
            assert p["files"] == len(p["files_list"]) == 2         # one pack and packs.jsonl
        else:
            data = (run / p["path"]).read_bytes()
            assert (len(data), hashlib.sha256(data).hexdigest()) == (p["bytes"], p["sha256"])
    left = {str(q.relative_to(run)) for q in (run / "artifacts").rglob("*")}
    assert left - {"artifacts/ledger", "artifacts/ledger/bodies"} == {f["path"] for f in rec["parts"][0]["files_list"]}
    assert not (run / "exec").exists() and rec["before"]["files"] > rec["after"]["files"]
    assert rec["after"]["files"] == 2 + 4


def test_a_corrupt_part_removes_nothing(tmp_path, monkeypatch):
    run = _run(tmp_path)
    recordpack.pack(run)
    recordpack.unpack(run)                     # bodies now packed, so the snapshot below covers them too
    repo = run / "artifacts/detector/journal/workspace.git"
    want, refs = _snapshot(run, skip=("artifacts/detector/journal/workspace.git",)), _refs(repo)
    real = recordpack._write_part

    def corrupt(run_, dest, members, compress):
        expected = real(run_, dest, members, compress)
        if dest.name == "workspace.tar.zst":
            # One byte of a file's content, which the read-back hashes. A flip at a fixed offset of the compressed
            # part can land on a field the read-back does not compare (a member's mtime), and then nothing fails.
            packed = dest.read_bytes()
            data = bytearray(recordpack._open_tar_stream(io.BytesIO(packed), packed[:4]).read())
            with tarfile.open(fileobj=io.BytesIO(bytes(data))) as tar:
                member = next(m for m in tar if m.isreg() and m.size)
            data[member.offset_data] ^= 0xFF
            dest.write_bytes(recordpack._compressor().compress(bytes(data)) if compress else bytes(data))
        return expected

    monkeypatch.setattr(recordpack, "_write_part", corrupt)
    with pytest.raises(recordpack.PackError):
        recordpack.pack(run)
    assert _snapshot(run, skip=("artifacts/detector/journal/workspace.git",)) == want and _refs(repo) == refs
    assert not (run / "record.json").exists() and not (run / "parts").exists()


def test_a_source_changed_while_packed_removes_nothing(tmp_path, monkeypatch):
    run = _run(tmp_path)
    real = recordpack._verify_part

    def write_meanwhile(path, expected):
        if path.name == "hot.tar.zst":
            (run / "exec/001.json").write_text('{"rc": 1}\n')            # same size, new content
            (run / "artifacts/late.txt").write_text("late\n")
        return real(path, expected)

    monkeypatch.setattr(recordpack, "_verify_part", write_meanwhile)
    with pytest.raises(recordpack.PackError):
        recordpack.pack(run)
    assert (run / "exec/001.json").read_text() == '{"rc": 1}\n' and (run / "artifacts/late.txt").exists()
    assert (run / "artifacts/workspace/run.sh").exists()
    assert not (run / "record.json").exists() and not (run / "parts").exists()


def test_refusals_leave_the_run_alone(tmp_path):
    run = _run(tmp_path)
    fd = os.open(run, os.O_RDONLY)                 # another pack of the same run holds the directory's flock
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(recordpack.PackError):
            recordpack.pack(run)
    finally:
        os.close(fd)
    (run / "parts").mkdir()                        # a top-level parts/ of the run's own
    (run / "parts/hot.tar.zst").write_text("the run's own file\n")
    with pytest.raises(recordpack.PackError):
        recordpack.pack(run)
    assert (run / "parts/hot.tar.zst").read_text() == "the run's own file\n"
    assert not (run / "record.json").exists() and (run / "exec/001.json").exists()


def test_relative_path_repacks_and_a_redirecting_repository_is_left_alone(tmp_path, monkeypatch):
    run = _run(tmp_path)
    outside = tmp_path / "outside.git"
    subprocess.run(["git", "init", "-q", "--bare", str(outside)], check=True)
    _git(outside, tmp_path / "jwork", "add", "-A")
    _git(outside, tmp_path / "jwork", "commit", "-q", "-m", "outside")
    loose = sorted(str(q) for q in (outside / "objects").rglob("*") if q.is_file())
    other = run / "artifacts/detector/journal/other.git"
    subprocess.run(["git", "init", "-q", "--bare", str(other)], check=True)
    (other / "objects/info/alternates").write_text(f"{outside}/objects\n")
    monkeypatch.chdir(tmp_path)
    rec = recordpack.pack("run")
    assert len(rec["notes"]) == 1 and "other.git" in rec["notes"][0]          # workspace.git was repacked
    assert sorted(str(q) for q in (outside / "objects").rglob("*") if q.is_file()) == loose


def test_second_pack_is_a_no_op_and_finishes_an_interrupted_removal(tmp_path, monkeypatch):
    run = _run(tmp_path)

    def crash(run_, sources):
        raise OSError("crash after record.json")

    monkeypatch.setattr(recordpack, "_delete", crash)
    with pytest.raises(OSError):
        recordpack.pack(run)
    assert (run / "record.json").exists() and (run / "exec/001.json").exists()
    monkeypatch.undo()
    part = run / "parts/workspace.tar.zst"         # damaged after record.json: the resume must not trust it
    good = part.read_bytes()
    part.write_bytes(good[:-1] + bytes([good[-1] ^ 0xFF]))
    with pytest.raises(recordpack.PackError):
        recordpack.pack(run)
    assert (run / "artifacts/workspace/run.sh").exists() and (run / "exec/001.json").exists()
    part.write_bytes(good)
    rec = recordpack.pack(run)
    assert not (run / "exec").exists() and not (run / "artifacts/workspace").exists()
    parts = sorted(os.listdir(run / "parts"))
    assert recordpack.pack(run) == rec and sorted(os.listdir(run / "parts")) == parts
    (run / "episode.json").unlink()
    with pytest.raises(recordpack.PackError):
        recordpack.pack(run)


def _tar(path, members):
    with tarfile.open(path, "w", format=tarfile.PAX_FORMAT) as t:
        for ti, data in members:
            t.addfile(ti, io.BytesIO(data) if data is not None else None)


def _ti(name, kind=tarfile.REGTYPE, data=b"", link=""):
    ti = tarfile.TarInfo(name)
    ti.type, ti.linkname, ti.size = kind, link, len(data) if kind == tarfile.REGTYPE else 0
    return ti, data if kind == tarfile.REGTYPE else None


def test_extract_refuses_escapes_and_drops_links_when_asked(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    for name in ("../x", "/abs/x", "a/../../x", "n" * 300, "nul"):
        ti, data = _ti(name, data=b"bad")
        if name == "nul":
            ti.pax_headers = {"path": "a\x00b"}
        _tar(tmp_path / "t.tar", [(ti, data)])
        with pytest.raises(recordpack.PackError):
            recordpack.extract(tmp_path / "t.tar", tmp_path / "dest", links=True)
    _tar(tmp_path / "t.tar", [_ti("a", tarfile.SYMTYPE, link=str(outside)), _ti("a/f", data=b"bad")])
    with pytest.raises(recordpack.PackError):
        recordpack.extract(tmp_path / "t.tar", tmp_path / "d2", links=True)
    _tar(tmp_path / "t.tar", [_ti("h", tarfile.LNKTYPE, link="a")])
    with pytest.raises(recordpack.PackError):
        recordpack.extract(tmp_path / "t.tar", tmp_path / "d3", links=True)
    assert list(outside.iterdir()) == [] and not (tmp_path / "x").exists()
    _tar(tmp_path / "t.tar", [_ti("a", tarfile.SYMTYPE, link=str(outside)), _ti("a/f", data=b"ok")])
    st = recordpack.extract(tmp_path / "t.tar", tmp_path / "d4", links=False)
    assert st["dropped_links"] == 1 and st["files"] == 1
    assert not (tmp_path / "d4/a").is_symlink() and (tmp_path / "d4/a/f").read_bytes() == b"ok"


def test_holder_resolves_each_part(tmp_path):
    rec = recordpack.pack(_run(tmp_path))
    name = lambda p: (recordpack.holder(rec, p) or {}).get("name")     # noqa: E731
    assert name("artifacts/ledger/bodies/packs.jsonl") == "bodies"
    assert name("artifacts/detector/journal/workspace.git/objects/pack/x.pack") == "journal"
    assert name("artifacts/detector/journal/home.git") == "journal"
    assert name("artifacts/detector/journal/commits.jsonl") == "hot"
    assert name("artifacts/workspace/src/deep/a.txt") == "workspace"
    assert name("artifacts/compose.log") == "logs"
    assert name("artifacts/clock/clock.jsonl") == "hot" and name("exec/001.json") == "hot"
    assert name("episode.json") is None and name("../artifacts/x") is None
