"""The restore helper: an environment's snapshot
extracted with ``state/`` stripped and a marker, a member that escapes refused, and a whole plan run by the
command."""

import io
import json
import os
import tarfile

import pytest

from rgym import volsnap
from rgym.restore import RestoreError, extract_env
from rgym.restore.__main__ import main

RESTORED = {"parent": "ep-1", "checkpoint": "ck-1", "t_ns": 1_780_272_000_000_000_000}


def snapshot_tar(path, state_dir):
    """What an environment's /rgym/snapshot returns (src/rgym/env/runtime.py): the state directory as `state`."""
    with tarfile.open(path, "w") as tar:
        tar.add(state_dir, arcname="state")


def evil_tar(path, name, **kw):
    with tarfile.open(path, "w") as tar:
        top = tarfile.TarInfo("state")
        top.type = tarfile.DIRTYPE
        tar.addfile(top)
        m = tarfile.TarInfo(name)
        for k, v in kw.items():
            setattr(m, k, v)
        data = b"x" if m.isreg() else b""
        m.size = len(data)
        tar.addfile(m, io.BytesIO(data) if data else None)


def test_an_environment_snapshot_is_extracted_with_state_stripped(tmp_path):
    state = tmp_path / "env-state"
    (state / "journals").mkdir(parents=True)
    (state / "journals" / "a.jsonl").write_text('{"ev": "order"}\n')
    os.chmod(state / "journals" / "a.jsonl", 0o640)
    (state / "account.json").write_text("{}")
    (state / ".rgym-restored.done.json").write_text('{"old": true}')        # brought from an earlier fork
    os.utime(state / "account.json", (1_700_000_000, 1_700_000_000))
    os.utime(state / "journals", (1_700_000_100, 1_700_000_100))
    tar = tmp_path / "market.tar"
    snapshot_tar(tar, state)
    dest = tmp_path / "vol" / "market"
    counts = extract_env(tar, dest, RESTORED)
    assert counts["files"] == 3 and counts["dirs"] == 1
    assert (dest / "journals" / "a.jsonl").read_text() == '{"ev": "order"}\n'
    assert (dest / "journals" / "a.jsonl").stat().st_mode & 0o777 == 0o640
    assert int((dest / "account.json").stat().st_mtime) == 1_700_000_000
    assert int((dest / "journals").stat().st_mtime) == 1_700_000_100
    assert not (dest / "state").exists() and not (dest / ".rgym-restored.done.json").exists()
    assert json.loads((dest / ".rgym-restored.json").read_text()) == RESTORED


@pytest.mark.parametrize("name,kw", [
    ("state/../../outside", {}),
    ("/state/abs", {}),
    ("other/top", {}),
    ("state/hl", {"type": tarfile.LNKTYPE, "linkname": "../etc/passwd"}),
])
def test_a_member_that_escapes_is_refused(tmp_path, name, kw):
    tar = tmp_path / "evil.tar"
    evil_tar(tar, name, **kw)
    with pytest.raises(RestoreError):
        extract_env(tar, tmp_path / "dest", RESTORED)
    assert not (tmp_path / "outside").exists()


def test_a_write_through_a_symlink_is_refused(tmp_path):
    tar = tmp_path / "evil.tar"
    with tarfile.open(tar, "w") as t:
        link = tarfile.TarInfo("state/esc")
        link.type, link.linkname = tarfile.SYMTYPE, str(tmp_path)
        t.addfile(link)
        f = tarfile.TarInfo("state/esc/planted")
        f.size = 1
        t.addfile(f, io.BytesIO(b"x"))
    with pytest.raises(RestoreError):
        extract_env(tar, tmp_path / "dest", RESTORED)
    assert not (tmp_path / "planted").exists()


def test_the_command_runs_a_whole_plan(tmp_path, capsys):
    src = tmp_path / "src"
    (src / "sub").mkdir(parents=True)
    (src / "sub" / "f.txt").write_text("hello\n")
    ts = volsnap.TreeScan({"workspace": src})
    entries = list(ts.entries())
    ck = tmp_path / "parent" / "checkpoints"
    manifest = ck / "ck-1" / "volumes" / "manifest.jsonl.zst"
    body = [{"v": 1, "id": "ck-1", "t": 1, "roots": {"workspace": str(src)}}, *entries, ts.end_line()]
    volsnap.save_manifest([("".join(volsnap.dumps(x) + "\n" for x in body)).encode()], manifest)
    store = volsnap.BlobStore([ck])
    with store.open_writer(ck / "ck-1") as w:
        for h in store.missing(manifest):
            w.add(h, b"".join(volsnap.read_source(ts.sources[h])))
    state = tmp_path / "env-state"
    state.mkdir()
    (state / "x.json").write_text("1")
    snapshot_tar(ck / "ck-1" / "market.tar", state)
    plan = {"version": 1, "manifest": str(manifest), "stores": [str(tmp_path / "fork" / "checkpoints"), str(ck)],
            "roots": {"workspace": str(tmp_path / "vol" / "workspace")},
            "envs": [{"name": "market", "tar": str(ck / "ck-1" / "market.tar"), "dest": str(tmp_path / "vol" / "env")}],
            "seed_marker": str(tmp_path / "vol" / "seed" / "done"),
            "index_out": str(tmp_path / "restore" / "detector" / "index.jsonl"), "restored": RESTORED}
    (tmp_path / "plan.json").write_text(json.dumps(plan))
    assert main([str(tmp_path / "plan.json")]) == 0
    counts = json.loads(capsys.readouterr().out)
    assert counts["volumes"]["files"] == 1 and counts["envs"]["market"]["files"] == 1
    assert (tmp_path / "vol" / "workspace" / "sub" / "f.txt").read_text() == "hello\n"
    assert (tmp_path / "vol" / "seed" / "done").read_bytes() == b""
    assert list(volsnap.load_index(tmp_path / "restore" / "detector" / "index.jsonl")) == [("workspace", "sub/f.txt")]
    assert main([str(tmp_path / "plan.json")]) == 1                # the destinations are no longer empty
    assert "not empty" in capsys.readouterr().err


def test_files_are_copied_with_their_mode_and_never_over_an_existing_one(tmp_path):
    """The plan's `files` step (a fork's gate gets its parent's certificate authority this way)."""
    from rgym import restore
    src = tmp_path / "ca.key"
    src.write_bytes(b"KEY")
    dest = tmp_path / "vol" / "ca.key"
    assert restore.copy_file(src, dest, 0o600) == 3
    assert dest.read_bytes() == b"KEY" and dest.stat().st_mode & 0o777 == 0o600
    with pytest.raises(restore.RestoreError, match="exists"):
        restore.copy_file(src, dest)
    with pytest.raises(restore.RestoreError, match="regular file"):
        restore.copy_file(tmp_path / "nope", tmp_path / "vol" / "x")
    with pytest.raises(restore.RestoreError, match="files"):
        restore._plan({"version": 1, "manifest": "m", "stores": [], "roots": {}, "files": [{"src": 1}]})
