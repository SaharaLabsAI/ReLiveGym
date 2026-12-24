"""Archived runs (src/rgym/runarchive.py): archive and restore of a finished run directory."""

import fcntl
import hashlib
import json
import os
import stat
import subprocess
import tarfile

import pytest

from rgym import runarchive
from rgym.driver.checkpoint import checkout

GIT_ENV = {"PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}


def _git(repo, *args, work=None):
    wt = [f"--work-tree={work}"] if work else []
    return subprocess.run(["git", f"--git-dir={repo}", *wt, "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          env={**GIT_ENV, "HOME": str(repo.parent)}, check=True, capture_output=True).stdout


def _run(tmp_path):
    """A finished run: a home journal repository with three checkpoints (bundles made as checkpoint.py makes
    them, one tmp_obj_ garbage file), a growing state tar per checkpoint, a symlink, top-level files."""
    run = tmp_path / "run"
    jd = run / "artifacts" / "detector" / "journal"
    repo, work = jd / "home.git", tmp_path / "work"
    jd.mkdir(parents=True)
    work.mkdir()
    subprocess.run(["git", "init", "-q", "--bare", str(repo)], check=True)
    rows, prev, log = [], None, b""
    for i in range(3):
        ck = f"ck-2026040{i + 1}T0000Z"
        (work / "notes.txt").write_text(f"day {i}\n" * (i + 1))
        _git(repo, "add", "-A", work=work)
        _git(repo, "commit", "-q", "-m", f"checkpoint {ck}", work=work)
        commit = _git(repo, "rev-parse", "HEAD").decode().strip()
        _git(repo, "update-ref", f"refs/checkpoints/{ck}", commit)
        d = run / "checkpoints" / ck
        (d / "journal").mkdir(parents=True)
        (d / "state").mkdir()
        _git(repo, "bundle", "create", str(d / "journal" / "home.bundle"), f"refs/checkpoints/{ck}",
             *([f"^{prev}"] if prev else []))
        log += f'{{"day": {i}, "path": "/submissions/{i}.json"}}\n'.encode() * 200
        (tmp_path / "requests.jsonl").write_bytes(log)
        with tarfile.open(d / "state" / "edgar.tar", "w") as t:
            t.add(tmp_path / "requests.jsonl", "state/a0/requests.jsonl")
        rows.append({"id": ck, "journal": {"home": {"commit": commit, "changed": True,
                                                    "bundle": "journal/home.bundle"}}})
        prev = commit
    (repo / "objects" / "ab").mkdir(exist_ok=True)
    (repo / "objects" / "ab" / "tmp_obj_x1").write_bytes(b"half an object")
    ws = run / "artifacts" / "workspace"
    ws.mkdir()
    (ws / "run.sh").write_text("#!/bin/sh\n")
    (ws / "run.sh").chmod(0o755)
    os.symlink("run.sh", ws / "link")
    (run / "checkpoints.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    (run / "episode.json").write_text('{"project": "fake"}\n')
    (run / "scores.jsonl").write_text('{"reward": 0.5}\n')
    return run


def _tree(run, skip=("artifacts/detector/journal/home.git",)):
    out = {}
    for dirpath, dirnames, filenames in os.walk(run):
        for name in dirnames + filenames:
            p = os.path.join(dirpath, name)
            rel = os.path.relpath(p, run)
            if any(rel == s or rel.startswith(s + "/") for s in skip) or rel.endswith(".bundle"):
                continue
            st = os.lstat(p)
            if stat.S_ISLNK(st.st_mode):
                out[rel] = ("l", os.readlink(p))
            elif stat.S_ISDIR(st.st_mode):
                out[rel] = ("d", stat.S_IMODE(st.st_mode))
            else:
                out[rel] = ("f", hashlib.sha256(open(p, "rb").read()).hexdigest(), stat.S_IMODE(st.st_mode),
                            int(st.st_mtime))
    return out


def test_archive_then_restore_gives_the_run_back(tmp_path):
    run = _run(tmp_path)
    before = _tree(run)
    objects = _git(run / "artifacts/detector/journal/home.git", "cat-file", "--batch-all-objects",
                   "--batch-check=%(objectname)")
    idx = runarchive.archive(run)
    assert sorted(os.listdir(run)) == sorted(["episode.json", "scores.jsonl", "checkpoints.jsonl", runarchive.ARCHIVE,
                                              runarchive.INDEX, runarchive.NOTE])
    assert len(idx["bundles_left_out"]) == 3
    assert idx["repositories"][0]["garbage_dropped"]["files"] == 1
    runarchive.restore(run)
    assert _tree(run) == before
    repo = run / "artifacts/detector/journal/home.git"
    assert _git(repo, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)") == objects
    want = _git(repo, "rev-parse", "refs/checkpoints/ck-20260403T0000Z").decode().strip()
    assert checkout(run, "ck-20260403T0000Z", "home", tmp_path / "co") == want   # from the bundles made again
    assert (tmp_path / "co" / "notes.txt").read_text() == "day 2\n" * 3


def test_a_bundle_that_does_not_come_back_the_same_is_stored(tmp_path):
    run = _run(tmp_path)
    b = run / "checkpoints/ck-20260402T0000Z/journal/home.bundle"
    _git(run / "artifacts/detector/journal/home.git", "bundle", "create", str(b), "refs/checkpoints/ck-20260402T0000Z")
    sha = hashlib.sha256(b.read_bytes()).hexdigest()        # a full bundle, not the one since the checkpoint before
    idx = runarchive.archive(run)
    assert [x["path"] for x in idx["bundles_left_out"]] == ["checkpoints/ck-20260401T0000Z/journal/home.bundle",
                                                            "checkpoints/ck-20260403T0000Z/journal/home.bundle"]
    runarchive.restore(run)
    assert hashlib.sha256(b.read_bytes()).hexdigest() == sha


def test_refusals_and_a_corrupt_archive_remove_nothing(tmp_path):
    run = _run(tmp_path)
    (run / "run.lock").write_text("123\n")
    fd = os.open(run / "run.lock", os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    before = _tree(run, skip=())
    with pytest.raises(Exception, match="runner holds run.lock"):
        runarchive.archive(run)
    os.close(fd)
    assert _tree(run, skip=()) == before
    runarchive.archive(run)
    arc = run / runarchive.ARCHIVE
    data = bytearray(arc.read_bytes())
    data[len(data) // 2] ^= 0xFF
    arc.write_bytes(bytes(data))
    with pytest.raises(runarchive.ArchiveError, match="not the one"):
        runarchive.restore(run)
    assert (run / runarchive.INDEX).is_file() and not (run / "artifacts").exists()


def test_a_view_is_the_record_and_leaves_the_run_directory_alone(tmp_path):
    run = _run(tmp_path)
    (run / "exec").mkdir()
    (run / "exec" / "001.json").write_text('{"n": 1}\n')
    repo_rel = "artifacts/detector/journal/home.git"
    objects = _git(run / repo_rel, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)")
    record = {k: v for k, v in _tree(run).items() if k.split("/")[0] in ("artifacts", "exec")}
    assert runarchive.state(run) == "directory"
    runarchive.archive(run)
    assert runarchive.state(run) == "archived"
    archived = _tree(run, skip=())
    info = runarchive.open_view(run, tmp_path / "view")
    view = tmp_path / "view"
    assert info["folders"] == ["artifacts", "exec"] and not (view / "checkpoints").exists()
    assert {k: v for k, v in _tree(view).items() if k.split("/")[0] in ("artifacts", "exec")} == record
    assert (view / "episode.json").read_text() == '{"project": "fake"}\n' and not (view / runarchive.ARCHIVE).exists()
    assert _git(view / repo_rel, "cat-file", "--batch-all-objects", "--batch-check=%(objectname)") == objects
    assert _tree(run, skip=()) == archived


def test_views_are_shared_then_removed_and_stale_ones_swept(tmp_path):
    run = _run(tmp_path)
    runarchive.archive(run)
    root = tmp_path / "views"
    (root / "crashed-000000000000").mkdir(parents=True)        # a view that never became whole
    with runarchive.view(run, root) as a:
        assert not (root / "crashed-000000000000").exists()
        with runarchive.view(run, root) as b:
            assert a == b
        assert (a / "artifacts").is_dir()                      # the other user still holds it
    assert not a.exists()


def test_a_broken_or_busy_archive_gives_no_view(tmp_path):
    run = _run(tmp_path)
    (run / f".{runarchive.ARCHIVE}.tmp").write_bytes(b"half")
    assert runarchive.state(run) == "incomplete"
    os.unlink(run / f".{runarchive.ARCHIVE}.tmp")
    runarchive.archive(run)
    fd = os.open(run, os.O_RDONLY)
    fcntl.flock(fd, fcntl.LOCK_EX)                             # as archive and restore hold it
    with pytest.raises(runarchive.ArchiveError, match="under way"):
        runarchive.open_view(run, tmp_path / "view")
    os.close(fd)
    arc = run / runarchive.ARCHIVE
    data = bytearray(arc.read_bytes())
    data[len(data) // 2] ^= 0xFF
    arc.write_bytes(bytes(data))
    with pytest.raises(runarchive.ArchiveError, match="not the one"):
        runarchive.open_view(run, tmp_path / "view")
    assert not (tmp_path / "view").exists()
