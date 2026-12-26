"""The fetch (src/rgym/driver/datafetch.py): a made-up artifact whose published copy is a folder of this machine,
and the Hugging Face path against the stand-in client of conftest.py (the `hub` fixture). No test here touches the
network."""

import fcntl
import hashlib
import json
import os
import re
import shutil
import sys
import threading
import types

import pytest
import yaml

from rgym import manifest
from rgym.driver import artifacts, cli, datafetch, needs, registry, remotes
from rgym.driver.datafetch import FetchError

NAME = "fam-days-v1"
COMMIT = "0123456789abcdef0123456789abcdef01234567"
BASE = {"meta.json": b"{}", "api/coins.json": b"[]", ".managed.json": b"[1]", "locks/write.lock": b""}
DAYS = {"book/20260412.jsonl.zst": b"a" * 5, "book/20260413.jsonl.zst": b"b" * 6,
        "trades/20260412.jsonl.zst": b"c" * 7, "trades/20260413.jsonl.zst": b"d" * 8,
        "trades/20260414.jsonl.zst": b"e" * 9}
FILES = {**BASE, **DAYS}
LAYOUT = {"base": ["meta.json", "api/*", ".managed.json", "locks/*"], "day_files": ["<stream>/<YYYYMMDD>.jsonl.zst"]}
RECIPE = {"recipe": "build/recipe.py", "source": "a made-up source", "time": "a moment"}


def quiet(line):
    pass


def _tree(root, files):
    for rel, data in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
    return root


def _files(folder) -> set[str]:
    return {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()}


def _publish(tmp_path, monkeypatch, files=FILES, *, name=NAME, **keys):
    """A made-up artifact: its files in a folder that stands for the published copy, and its manifest and registry
    entry under a content root that is made the registry rgym reads (an entry of the same name is replaced).
    `keys` are keys of the entry; `remotes` defaults to that folder. (the folder, the manifest)"""
    pub = _tree(tmp_path / "published" / name, files)
    m = artifacts.pack(pub)
    content = tmp_path / "content"
    (content / "datasets").mkdir(parents=True, exist_ok=True)
    artifacts.write_manifest(content / f"{name}{registry.MANIFEST_SUFFIX}", m)
    reg = content / "datasets" / "registry.yaml"
    entries = [e for e in (yaml.safe_load(reg.read_text()) if reg.exists() else []) if e["name"] != name]
    entries.append({"name": name, "digest": m["digest"], "bytes": m["bytes"], "files": m["count"], "audience": "agent",
                    "status": "public", "licence": "made-up rows", "sources": [{"name": "made up"}],
                    "remotes": [f"file://{pub}"], "availability": "Every day is published.", **keys})
    reg.write_text(yaml.safe_dump(entries))
    monkeypatch.setattr(registry, "DEFAULT", reg)
    monkeypatch.chdir(tmp_path)                 # no registry and no .env of the checkout is read
    return pub, m


def _dest(root, m, name=NAME):
    return root / artifacts.dir_name(name, m["digest"])


def _stop(*a, **kw):
    raise KeyboardInterrupt


class _OwnBytes:
    """A remote that gives every path its own bytes, which a folder cannot where its file system holds two of the
    names as one. It counts what is asked of it."""
    url = "file:///served"

    def __init__(self, data):
        self.data, self.asked = data, 0

    def label(self):
        return "the stand-in"

    def record(self):
        return {"url": self.url, "commit": None}

    def missing(self, rows):
        self.asked += 1
        return []

    def bundles(self, rows):
        return []

    def download(self, rows, staging, *, jobs):
        self.asked += 1
        for r in rows:
            (staging / "files" / r.path).parent.mkdir(parents=True, exist_ok=True)
            (staging / "files" / r.path).write_bytes(self.data[r.path])
        return staging / "files"


def _want(data, remote):
    """A Want for every file of a made-up artifact with the files `data`; its manifest is written out, since a
    folder of this machine may not hold the names side by side. (the Want, the manifest)"""
    rows = [{"path": p, "size": len(b), "sha256": hashlib.sha256(b).hexdigest()} for p, b in sorted(data.items())]
    m = {"version": 1, "files": rows, "bytes": sum(r["size"] for r in rows), "count": len(rows),
         "digest": artifacts.digest_of(rows), "note": ""}
    return datafetch.Want({"name": "fam-names-v1", "digest": m["digest"], "remotes": [remote.url]}, m, rows), m


def test_a_whole_artifact_is_fetched_from_a_folder_hashed_and_stamped(tmp_path, monkeypatch):
    pub, m = _publish(tmp_path, monkeypatch)
    root, said, progress = tmp_path / "data", [], threading.Event()
    copy = remotes.FolderRemote.download

    def slow(self, rows, staging, **kw):                # a download that lasts until a progress line was said
        out = copy(self, rows, staging, **kw)
        assert progress.wait(10)
        return out

    def say(line):
        said.append(line)
        if line.startswith("  "):
            progress.set()

    monkeypatch.setattr(remotes.FolderRemote, "download", slow)
    monkeypatch.setattr(datafetch, "PROGRESS_EVERY_S", (0.01, 0.01))
    got = datafetch.fetch_artifact(NAME, root=root, say=say)
    dest = _dest(root, m)
    assert got.path == dest and (got.files, got.bytes, got.stamped) == (m["count"], m["bytes"], True)
    # every file is there with the manifest's bytes, the dot-file and the empty file included, as copies
    assert artifacts.verify(dest, m) == [] and artifacts.is_verified(dest, m["digest"])
    assert all((dest / p).stat().st_ino != (pub / p).stat().st_ino for p in FILES)
    # the stamp says where the files came from; staging is gone
    stamp = artifacts.read_stamp(dest, m["digest"])
    assert [(r["url"], r["files"], r["bytes"]) for r in stamp["remotes"]] == [(f"file://{pub}", m["count"], m["bytes"])]
    assert not (root / ".staging" / dest.name).exists()
    # one line when it starts, one when it ends, and progress lines between them
    assert NAME in said[0] and NAME in said[-1] and all(line.startswith("  ") for line in said[1:-1])
    # a second fetch finds every file there, asks no remote and writes nothing: the data folder may be read-only
    monkeypatch.setattr(remotes.FolderRemote, "missing", lambda *a: pytest.fail("a remote was asked"))
    lines = len(said)
    shutil.rmtree(root / ".staging")
    root.chmod(0o555)
    try:
        again = datafetch.fetch_artifact(NAME, root=root, say=say)
    finally:
        root.chmod(0o755)
    assert (again.files, again.stamped) == (0, True) and len(said) == lines and not (root / ".staging").exists()
    assert artifacts.fetch(NAME, root=root) == dest                     # the older entry point is the same fetch


def test_a_second_fetch_into_the_same_folder_waits_for_the_first(tmp_path, monkeypatch):
    pub, m = _publish(tmp_path, monkeypatch)
    root = tmp_path / "data"
    dest = _dest(root, m)
    lock = root / ".staging" / f"{dest.name}.lock"
    lock.parent.mkdir(parents=True)
    said, spoke = [], threading.Event()

    def say(line):
        said.append(line)
        spoke.set()

    with open(lock, "a+") as held:                      # another process holds the artifact's lock
        fcntl.flock(held, fcntl.LOCK_EX)
        held.write("4242\n")
        held.flush()
        second = threading.Thread(target=lambda: datafetch.fetch_artifact(NAME, root=root, say=say))
        second.start()
        assert spoke.wait(10) and "4242" in said[0]     # it says once whom it waits for
        assert not dest.exists() and len(said) == 1     # and fetches nothing meanwhile
    second.join(10)
    assert not second.is_alive() and artifacts.verify(dest, m) == []
    assert lock.read_text().strip() == str(os.getpid())                 # the holder's process id is in the lock


def test_days_of_an_artifact_with_a_layout_and_a_later_fetch_that_adds_days(tmp_path, monkeypatch, capsys):
    pub, m = _publish(tmp_path, monkeypatch, layout=LAYOUT)
    _publish(tmp_path, monkeypatch, {"a.bin": b"1"}, name="fam-whole-v1")           # no layout: whole or wrong
    root = tmp_path / "data"
    monkeypatch.setenv("RGYM_DATA_ROOT", str(root))
    dest = _dest(root, m)
    one_day = ["data", "fetch", NAME, "--days", "2026-04-12", "2026-04-12"]
    assert cli.main(one_day) == 2 and not dest.exists()                 # not a terminal and no --yes: nothing moves
    assert cli.main(one_day + ["--yes"]) == 0
    assert capsys.readouterr().out.strip() == str(dest)                 # the folder is what the command prints
    first = set(BASE) | {"book/20260412.jsonl.zst", "trades/20260412.jsonl.zst"}
    assert _files(dest) == first
    # the folder holds a part: right for those days, never the whole artifact; its stamp counts what is there
    assert artifacts.check(dest, m, first) == [] and len(artifacts.check(dest, m)) == 3
    assert artifacts.is_verified(dest, m["digest"], whole=False)
    # a later fetch of other days brings only what is missing, and leaves the first files as they are
    inodes = {p: (dest / p).stat().st_ino for p in first}
    hashed = []
    monkeypatch.setattr(datafetch, "_sha256", lambda p, real=datafetch._sha256: hashed.append(p.name) or real(p))
    assert cli.main(["data", "fetch", NAME, "--days", "2026-04-13", "2026-04-14", "--yes"]) == 0
    assert sorted(hashed) == ["20260413.jsonl.zst", "20260413.jsonl.zst", "20260414.jsonl.zst"]
    assert all((dest / p).stat().st_ino == ino for p, ino in inodes.items())
    assert artifacts.verify(dest, m) == [] and artifacts.is_verified(dest, m["digest"])
    assert artifacts.read_stamp(dest, m["digest"])["remotes"][0]["files"] == m["count"]
    assert cli.main(["data", "fetch", NAME, "--yes"]) == 0              # whole, and already there
    # what is asked for is wrong: a name nothing registers, days of an artifact that has none, a day that is no
    # date, a range in which the artifact holds no day
    for argv in (["fam-none-v1"], ["fam-whole-v1", "--days", "2026-04-12", "2026-04-12"],
                 [NAME, "--days", "2026-04-12", "soon"], [NAME, "--days", "2027-01-01", "2027-01-02"]):
        assert cli.main(["data", "fetch", *argv, "--yes"]) == 2, argv


def test_a_file_with_other_bytes_is_refused_and_nothing_of_it_stays(tmp_path, monkeypatch):
    pub, m = _publish(tmp_path, monkeypatch)
    root = tmp_path / "data"
    dest, bad = _dest(root, m), "book/20260413.jsonl.zst"
    (pub / bad).write_bytes(b"X" * len(DAYS[bad]))      # the manifest's size, other bytes: only the hash tells
    asked = []
    copy = remotes.FolderRemote.download
    monkeypatch.setattr(remotes.FolderRemote, "download",
                        lambda self, rows, staging, **kw: asked.append(len(rows)) or copy(self, rows, staging, **kw))
    with pytest.raises(FetchError) as err:
        datafetch.fetch_artifact(NAME, root=root, say=quiet)
    assert err.value.kind == "wrong-bytes" and err.value.code == 1 and bad in err.value.lines[0]
    assert not any("later" in line for line in err.value.lines)         # a copy that differs will differ later too
    assert asked == [len(FILES), 1]                     # the one file was fetched once more before it was refused
    # nothing of it stays, in the folder or in staging; the other files are in place, hashed and stamped
    assert _files(dest) == set(FILES) - {bad} and not list((root / ".staging").rglob("20260413*"))
    assert artifacts.is_verified(dest, m["digest"], whole=False)
    assert artifacts.check(dest, m) == [f"{bad}: missing"]              # and the folder is not the whole artifact
    # once the published copy is right again, the same fetch brings the one file
    (pub / bad).write_bytes(DAYS[bad])
    assert datafetch.fetch_artifact(NAME, root=root, say=quiet).files == 1
    assert artifacts.verify(dest, m) == [] and artifacts.is_verified(dest, m["digest"])


def test_no_path_leaves_the_staging_folder_or_the_data_folder(tmp_path, monkeypatch):
    root, outside = tmp_path / "data", tmp_path / "outside"
    day, under = "book/20260412.jsonl.zst", "api/coins.json"
    # a file whose size is the length of the path a link to it holds, so that the link's own size tells nothing
    files = {**FILES, day: b"z" * len(os.fsencode(outside / "right.bin"))}
    pub, m = _publish(tmp_path, monkeypatch, files)
    dest = _dest(root, m)
    _tree(outside, {"right.bin": files[day], under: files[under]})
    # a manifest path that climbs out of the folder is refused before any remote is asked
    row = {"path": "../escape.bin", "size": 1, "sha256": hashlib.sha256(b"!").hexdigest()}
    forged = {"version": 1, "files": [row], "bytes": 1, "count": 1, "digest": artifacts.digest_of([row]), "note": ""}
    (pub.parent / "escape.bin").write_bytes(b"!")       # where the folder remote would read it
    with pytest.raises(FetchError):
        datafetch.fetch(datafetch.Want({"name": "fam-forged-v1", "digest": forged["digest"],
                                        "remotes": [f"file://{pub}"]}, forged, [row]), root=root, say=quiet)
    assert not list(root.rglob("escape.bin"))
    # a remote that leaves links in staging, one in place of a file and one in place of the folder above a file:
    # both files are refused although the bytes behind the links are right, and what the links point to is not
    # touched; what a listing names beyond the paths asked is ignored
    copy, listing = remotes.FolderRemote.download, remotes.FolderRemote.missing

    def linking(self, rows, staging, **kw):
        out = copy(self, [r for r in rows if r.path not in (day, under)], staging, **kw)
        if any(r.path == day for r in rows):
            (out / day).parent.mkdir(parents=True, exist_ok=True)
            (out / day).symlink_to(outside / "right.bin")
        if not (out / "api").is_symlink():
            (out / "api").symlink_to(outside / "api", target_is_directory=True)
        return out

    monkeypatch.setattr(remotes.FolderRemote, "download", linking)
    monkeypatch.setattr(remotes.FolderRemote, "missing", lambda self, rows: ["../../etc/hosts", "/etc/hosts"])
    with pytest.raises(FetchError) as err:
        datafetch.fetch_artifact(NAME, root=root, say=quiet)
    assert err.value.kind == "wrong-bytes" and under in err.value.lines[0]
    assert _files(dest) == set(files) - {day, under} and not (dest / day).is_symlink()
    assert _files(outside) == {"right.bin", under}
    monkeypatch.setattr(remotes.FolderRemote, "download", copy)
    monkeypatch.setattr(remotes.FolderRemote, "missing", listing)
    # a link inside the artifact's folder is not written through: nothing lands where it points
    (dest / "book" / "20260413.jsonl.zst").unlink()
    (dest / "book").rmdir()
    (dest / "book").symlink_to(outside, target_is_directory=True)
    with pytest.raises(FetchError) as err:
        datafetch.fetch_artifact(NAME, root=root, say=quiet)
    assert err.value.kind == "path" and _files(outside) == {"right.bin", under}


def test_a_fetch_that_was_stopped_keeps_what_it_hashed_and_resumes(tmp_path, monkeypatch):
    pub, m = _publish(tmp_path, monkeypatch)
    root = tmp_path / "data"
    dest = _dest(root, m)
    staging = root / ".staging" / dest.name
    monkeypatch.setattr(datafetch, "BATCH", 4)
    copy, calls, stops = remotes.FolderRemote.download, [], [True]

    def stopping(self, rows, staging, **kw):
        calls.append([r.path for r in rows])
        if len(calls) == 2 and stops and stops.pop():   # Ctrl-C in the second batch, after one file of it arrived
            copy(self, rows[:1], staging, **kw)
            raise KeyboardInterrupt
        return copy(self, rows, staging, **kw)

    monkeypatch.setattr(remotes.FolderRemote, "download", stopping)
    monkeypatch.setenv("RGYM_DATA_ROOT", str(root))
    assert cli.main(["data", "fetch", NAME, "--yes"]) == 130            # the command ends as a stopped one does
    # the first batch is in place under a stamp that counts; staging is kept, with the file that had arrived
    in_place = _files(dest)
    assert in_place == set(calls[0]) and artifacts.is_verified(dest, m["digest"], whole=False)
    assert len(_files(staging / "files")) == 1
    # the same call goes on: what is in place is not fetched again, and staging goes when every file arrived
    calls.clear()
    got = datafetch.fetch_artifact(NAME, root=root, say=quiet)
    assert got.files == 5 and sorted(sum(calls, [])) == sorted(set(FILES) - in_place)
    assert not staging.exists() and artifacts.verify(dest, m) == [] and artifacts.is_verified(dest, m["digest"])
    # Ctrl-C between two moves of a batch: the two files that had moved are stamped, and counted for the remote
    other, rename, renamed = _dest(tmp_path / "data2", m), os.replace, []

    def stopping_move(src, dst):
        rename(src, dst)
        renamed.append(dst)
        if len(renamed) == 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(os, "replace", stopping_move)
    with pytest.raises(KeyboardInterrupt):
        datafetch.fetch_artifact(NAME, root=tmp_path / "data2", say=quiet)
    assert len(_files(other)) == 2 and artifacts.is_verified(other, m["digest"], whole=False)
    assert artifacts.read_stamp(other, m["digest"])["remotes"][0]["files"] == 2


def test_a_fetch_killed_before_its_stamp_is_finished_from_the_journal(tmp_path, monkeypatch):
    pub, m = _publish(tmp_path, monkeypatch)
    root = tmp_path / "data"
    dest = _dest(root, m)
    monkeypatch.setattr(datafetch, "BATCH", 4)
    stamp = artifacts.write_stamp

    def killed(*a, **kw):                               # the process dies after the moves, before the stamp
        raise SystemExit("killed")

    def kill_one_fetch(folder):
        monkeypatch.setattr(artifacts, "write_stamp", killed)
        with pytest.raises(SystemExit):
            datafetch.fetch_artifact(NAME, root=folder, say=quiet)
        monkeypatch.setattr(artifacts, "write_stamp", stamp)

    kill_one_fetch(root)
    assert len(_files(dest)) == 4 and not artifacts.is_verified(dest, m["digest"], whole=False)
    # the next fetch records the four files from the journal, with no second hash of them, and brings the rest
    hashed = []
    monkeypatch.setattr(datafetch, "_sha256", lambda p, real=datafetch._sha256: hashed.append(p) or real(p))
    datafetch.fetch_artifact(NAME, root=root, say=quiet)
    assert len(hashed) == 5 and artifacts.verify(dest, m) == [] and artifacts.is_verified(dest, m["digest"])
    assert artifacts.read_stamp(dest, m["digest"])["remotes"][0]["files"] == m["count"]
    # the same kill, and then a file laid into the folder by hand: nothing vouches for it, so the folder gets no
    # stamp from the journal or from the fetch that follows, although every file the fetch brings is hashed
    other = tmp_path / "data2"
    kill_one_fetch(other)
    by_hand = "trades/20260414.jsonl.zst"
    _tree(_dest(other, m), {by_hand: b"?" * len(DAYS[by_hand])})
    assert datafetch.fetch_artifact(NAME, root=other, say=quiet).stamped is False
    assert not artifacts.is_verified(_dest(other, m), m["digest"], whole=False)
    assert artifacts.verify(_dest(other, m), m) == [f"{by_hand}: sha256 differs from the manifest"]


def test_a_fetch_stopped_at_its_last_stamp_is_finished_by_the_next_command(tmp_path, monkeypatch, capsys):
    pub, m = _publish(tmp_path, monkeypatch)
    root = tmp_path / "data"
    dest = _dest(root, m)
    staging = root / ".staging" / dest.name
    monkeypatch.setenv("RGYM_DATA_ROOT", str(root))
    monkeypatch.setattr(datafetch, "BATCH", 4)
    fetch, stamp, stamps = ["data", "fetch", NAME, "--yes"], artifacts.write_stamp, []

    def stopped_at_the_last(directory, digest, **kw):   # Ctrl-C while the stamp of the third and last batch is written
        stamps.append(directory)
        if len(stamps) == 3:
            raise KeyboardInterrupt
        return stamp(directory, digest, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(artifacts, "write_stamp", stopped_at_the_last)
        assert cli.main(fetch) == 130
    # every file is in the folder, hashed, and the stamp counts the first two batches only
    assert _files(dest) == set(FILES) and not artifacts.is_verified(dest, m["digest"])
    # the next command is stopped as well, while it closes that gap: the journal stays for the one after it
    with monkeypatch.context() as patch:
        patch.setattr(artifacts, "counts", _stop)
        assert cli.main(fetch) == 130 and (staging / datafetch.JOURNAL).read_text()
    # that one has nothing to download, and still records the last batch from the journal, with no second hash
    monkeypatch.setattr(datafetch, "_sha256", lambda p: pytest.fail("a file was hashed again"))
    assert cli.main(fetch) == 0 and "nothing to fetch" in capsys.readouterr().err
    assert artifacts.is_verified(dest, m["digest"]) and not staging.exists()
    assert artifacts.read_stamp(dest, m["digest"])["remotes"][0]["files"] == m["count"]


def test_ctrl_c_before_the_size_line_and_files_that_no_stamp_answers_for(tmp_path, monkeypatch, capsys):
    pub, m = _publish(tmp_path, monkeypatch)
    root = tmp_path / "data"
    monkeypatch.setenv("RGYM_DATA_ROOT", str(root))
    fetch = ["data", "fetch", NAME, "--yes"]
    # Ctrl-C while the command still works out what is missing ends it as a stopped command, not with a traceback
    for early in ("want", "need"):
        with monkeypatch.context() as patch:
            patch.setattr(datafetch, early, _stop)
            assert cli.main(fetch) == 130 and "run the same command again to resume" in capsys.readouterr().err
    # files laid into the folder by hand: nothing is fetched, and the command says that no stamp answers for them
    # and which command hashes them
    shutil.copytree(pub, _dest(root, m))
    assert cli.main(fetch) == 0
    command = re.search(r"`(rgym data verify [^`]*)`", capsys.readouterr().err).group(1)
    assert cli.main(command.split()[1:]) == 0 and artifacts.is_verified(_dest(root, m), m["digest"])
    assert cli.main(fetch) == 0 and "rgym data verify" not in capsys.readouterr().err


def test_two_names_that_a_file_system_may_hold_as_one_never_put_wrong_bytes_under_a_stamp(tmp_path, monkeypatch):
    root = tmp_path / "data"
    # names that differ in letter case, in the case of a folder, in the Unicode form of a letter; a file and a
    # folder of one name: refused on every machine, before the remote is asked and before a byte moves
    for one, other in (("A.json", "a.json"), ("Days/x.bin", "days/y.bin"), ("caf\u00e9.txt", "cafe\u0301.txt"),
                       ("a", "a/b.bin")):
        remote = _OwnBytes({one: b"AAAAA", other: b"aaaaa", "z.txt": b"z"})
        w, m = _want(remote.data, remote)
        assert artifacts.manifest_problems(m) == []
        for ask in (lambda: datafetch.fetch(w, root=root, say=quiet, remote=remote), lambda: datafetch.choose(w)):
            with pytest.raises(FetchError) as err:
                ask()
            assert err.value.kind == "path" and one in err.value.lines[0] and other in err.value.lines[0]
        assert remote.asked == 0 and not datafetch.folder(w, root).exists()
    # a file system may fold names in a way that check does not foresee. Then the move finds that a name is not a
    # file of its own, and the folder is left without a stamp: whatever this disk does with the two names, bytes
    # that are not a path's own never lie under a stamp that counts
    (tmp_path / "Probe").write_text("")
    folds = (tmp_path / "probe").exists()
    monkeypatch.setattr(datafetch, "_folded", lambda part: part)
    remote = _OwnBytes({"A.json": b"AAAAA", "a.json": b"aaaaa", "z.txt": b"z"})
    w, m = _want(remote.data, remote)
    dest = datafetch.folder(w, root)
    try:
        datafetch.fetch(w, root=root, say=quiet, remote=remote)
        refused = None
    except FetchError as e:
        refused = e.kind
    assert refused == ("path" if folds else None)
    assert artifacts.is_verified(dest, m["digest"], whole=False) is not folds
    assert artifacts.verify(dest, m) == [] or not artifacts.is_verified(dest, m["digest"], whole=False)


def test_a_hard_link_enters_as_a_copy_and_a_stamp_left_behind_is_not_carried_on(tmp_path, monkeypatch):
    pub, m = _publish(tmp_path, monkeypatch)
    root = tmp_path / "data"
    dest = _dest(root, m)

    def linking(self, rows, staging, **kw):             # a remote that leaves hard links to files of its own
        for r in rows:
            (staging / "files" / r.path).parent.mkdir(parents=True, exist_ok=True)
            if not (staging / "files" / r.path).exists():
                os.link(pub / r.path, staging / "files" / r.path)
        return staging / "files"

    monkeypatch.setattr(remotes.FolderRemote, "download", linking)
    assert datafetch.fetch_artifact(NAME, root=root, say=quiet).stamped and artifacts.verify(dest, m) == []
    # no file of the folder is a file of the published copy: a write there cannot change what was hashed here
    assert all((dest / p).stat().st_nlink == 1 and (dest / p).stat().st_ino != (pub / p).stat().st_ino for p in FILES)
    # the folder is removed by hand and its stamp stays beside it: the next fetch does not carry on what that stamp
    # said had come from the remote
    shutil.rmtree(dest)
    assert datafetch.fetch_artifact(NAME, root=root, say=quiet).stamped
    assert artifacts.read_stamp(dest, m["digest"])["remotes"][0]["files"] == m["count"]


def test_the_first_remote_that_holds_every_file_is_taken(tmp_path, monkeypatch):
    in_part = _tree(tmp_path / "mirror", {k: v for k, v in FILES.items() if not k.startswith("trades/")})
    gone, pub = tmp_path / "gone", tmp_path / "published" / NAME
    # nothing here reads the first, the second is not there, the third lacks the trades: the fourth serves
    urls = ["s3://bucket/copies", f"file://{gone}", f"file://{in_part}", f"file://{pub}"]
    _, m = _publish(tmp_path, monkeypatch, layout=LAYOUT, remotes=urls)
    root, said = tmp_path / "data", []
    got = datafetch.fetch_artifact(NAME, root=root, say=said.append)
    assert got.remote["url"] == urls[3] and artifacts.verify(_dest(root, m), m) == []
    passed = [line for line in said if "next remote" in line]
    assert len(passed) == 3 and "s3://" in passed[0] and str(gone) in passed[1] and str(in_part) in passed[2]
    # when none serves, the error is what the first remote that could be asked said: the files it lacks as days
    # by stream, what the entry says can be had, and the other route; nothing was downloaded
    _publish(tmp_path, monkeypatch, layout=LAYOUT, remotes=[urls[0], urls[2], urls[1]], build=RECIPE)
    other = tmp_path / "data2"
    said.clear()
    with pytest.raises(FetchError) as err:
        datafetch.fetch_artifact(NAME, root=other, say=said.append)
    e = err.value
    assert (e.kind, e.code) == ("not-published", 1) and str(in_part) in e.lines[0]
    # each remote had its line before that, the last one too
    passed = [line for line in said if "remote" in line]
    assert len(passed) == 3 and str(gone) in passed[2] and "the last of its 3 remotes" in passed[2]
    assert any("trades" in line and "2026-04-12 → 2026-04-14" in line for line in e.lines)
    assert "Every day is published." in e.lines and f"rgym data build {NAME}" in e.lines[-1]
    assert not _dest(other, m).exists() and not [p for p in other.rglob("*") if p.is_file() and p.suffix != ".lock"]
    # with no remote that code here reads, the reason is the remote's own
    _publish(tmp_path, monkeypatch, remotes=[urls[0]])
    with pytest.raises(FetchError) as err:
        datafetch.fetch_artifact(NAME, root=other, say=quiet)
    assert err.value.kind == "no-handler" and "s3://" in err.value.lines[0]


def test_a_linked_folder_and_a_full_disk_are_refused_before_a_byte_moves(tmp_path, monkeypatch):
    pub, m = _publish(tmp_path, monkeypatch, layout=LAYOUT)
    monkeypatch.setattr(remotes.FolderRemote, "download", lambda *a, **kw: pytest.fail("a download started"))
    # a folder laid by `rgym debug data link` is someone else's: a fetch adds nothing to it, and says what it lacks
    root = tmp_path / "data"
    held = _tree(tmp_path / "held", BASE)
    at = artifacts.link(NAME, held, root=root)
    with pytest.raises(FetchError) as err:
        datafetch.fetch_artifact(NAME, root=root, say=quiet)
    assert err.value.kind == "link" and str(at) in err.value.lines[0]
    assert "2026-04-12 → 2026-04-14" in err.value.lines[0] and _files(held) == set(BASE)
    # an artifact with no published copy is refused with what works in its place, unless its files are there
    built, bm = _publish(tmp_path, monkeypatch, {"a.bin": b"1"}, name="fam-built-v1", status="build-only",
                         remotes=[], build=RECIPE)
    with pytest.raises(FetchError) as err:
        datafetch.fetch_artifact("fam-built-v1", root=root, say=quiet)
    assert err.value.kind == "no-route" and "rgym data build fam-built-v1" in err.value.lines[0]
    shutil.copytree(built, _dest(root, bm, "fam-built-v1"))
    assert datafetch.fetch_artifact("fam-built-v1", root=root, say=quiet).files == 0
    # too little free space on the data folder's disk
    monkeypatch.setattr(shutil, "disk_usage", lambda path: types.SimpleNamespace(free=10))
    with pytest.raises(FetchError) as err:
        datafetch.fetch_artifact(NAME, root=tmp_path / "data2", say=quiet)
    assert err.value.kind == "space" and not _dest(tmp_path / "data2", m).exists()


def test_the_hugging_face_path_and_a_token_that_is_never_shown(tmp_path, monkeypatch, hub, capsys, caplog):
    url = f"hf://datasets/example-org/demo-data@{COMMIT}/market"
    _, m = _publish(tmp_path, monkeypatch, remotes=[url], status="gated", build=RECIPE,
                    availability="Accept the terms on the dataset's page.")
    root = tmp_path / "data"
    dest = _dest(root, m)
    token = "tok-never-shown-0123"
    monkeypatch.setenv("HF_TOKEN", token)
    monkeypatch.setattr(datafetch, "BATCH", 4)
    said, raised = [], []

    def refused(kind):
        with pytest.raises(FetchError) as err:
            datafetch.fetch_artifact(NAME, root=root, say=said.append)
        assert err.value.kind == kind
        raised.extend(err.value.lines)
        return err.value.lines

    # without the client nothing reads the remote, and the line that installs it is said
    sys.modules["huggingface_hub"] = None
    try:
        assert 'pip install "huggingface_hub>=1.2"' in refused("no-handler")[0]
    finally:
        del sys.modules["huggingface_hub"]
    remotes.open_remote(url)
    client = hub()
    client.REPO.update({f"market/{p}": d for p, d in FILES.items()})
    client.REPO["README.md"] = b"outside the artifact's folder"
    # access refused: the message says whether a token went with the request, then what the entry says can be had
    # and the other route
    client.RAISE["list_repo_tree"] = client.errors.GatedRepoError(f"403 for a request that carried {token}", 403)
    lines = refused("auth")
    assert "The token in HF_TOKEN was sent" in lines[0]
    assert lines[1:] == ["Accept the terms on the dataset's page.",
                         f"or build it from its source: rgym data build {NAME}"]
    monkeypatch.delenv("HF_TOKEN")
    assert "No token was sent" in refused("auth")[0]
    monkeypatch.setenv("RGYM_UPSTREAM_HF_TOKEN", token)                 # a token for rgym alone is named as such
    assert "The token in RGYM_UPSTREAM_HF_TOKEN was sent" in refused("auth")[0]
    monkeypatch.delenv("RGYM_UPSTREAM_HF_TOKEN")
    monkeypatch.setenv("HF_TOKEN", token)
    # the host answers, with an error of its own: the machine is online, and the advice is not to go online
    client.RAISE["list_repo_tree"] = client.errors.HfHubHTTPError(f"500 Server Error for a request with {token}", 500)
    assert refused("network")[0].endswith("run the same command again later")
    client.RAISE.clear()
    # a download that fails with the token in the client's own words is tried again after each wait, then
    # reported without the token
    waits = []
    monkeypatch.setattr(datafetch, "_wait", waits.append)
    client.RAISE["snapshot_download"] = RuntimeError(f"request failed, it carried {token}")
    assert datafetch.HIDDEN in refused("stopped")[0] and waits == list(datafetch.RETRY_AFTER_S)
    assert not dest.exists()                            # no file was hashed, so the artifact has no folder yet
    # the fetch: its first download fails too and the second try goes through; the journal of each batch names
    # the remote, and the token goes to the client's calls only
    monkeypatch.setattr(datafetch, "_wait", lambda seconds: client.RAISE.clear())
    journals, stamp = [], artifacts.write_stamp

    def stamping(directory, digest, **kw):
        journals.append((root / ".staging" / dest.name / datafetch.JOURNAL).read_text())
        return stamp(directory, digest, **kw)

    monkeypatch.setattr(artifacts, "write_stamp", stamping)
    client.CALLS.clear()
    got = datafetch.fetch_artifact(NAME, root=root, say=said.append)
    assert got.remote == {"url": url, "commit": COMMIT} and got.stamped
    assert artifacts.verify(dest, m) == []              # the rows and nothing else: none of the client's own files
    assert len(journals) == 3 and all(url in text for text in journals)
    assert {kw["token"] for call, kw in client.CALLS if call in ("list_repo_tree", "snapshot_download")} == {token}
    assert artifacts.read_stamp(dest, m["digest"])["remotes"][0]["commit"] == COMMIT
    # nothing that was said, raised, logged, printed or written holds the token
    shown = "\n".join(said + raised + journals) + caplog.text + "".join(capsys.readouterr())
    assert shown and token not in shown
    assert not [p for p in root.rglob("*") if p.is_file() and token.encode() in p.read_bytes()]


def test_bundles_are_fetched_once_each_and_counted_in_the_sizes(tmp_path, monkeypatch, hub, bundled):
    url = f"hf://datasets/example-org/demo-data@{COMMIT}/market"
    days = {f"{s}/2026-0{month}-01.parquet": s.encode() * 100 for month in (4, 5) for s in ("book", "mids", "trades")}
    _, m = _publish(tmp_path, monkeypatch, {"store.json": b"{}", **days}, remotes=[url])
    april, may = ({p: d for p, d in days.items() if f"-0{month}-" in p} for month in (4, 5))
    remotes.open_remote(url)
    client = hub()
    tars = bundled({"bundles/2026-04.tar": april, "bundles/2026-05.tar": may})
    client.REPO.update({f"market/{p}": d for p, d in {"store.json": b"{}", **tars}.items()})
    monkeypatch.setattr(datafetch, "BATCH", 2)              # fewer rows than a bundle holds
    root, said = tmp_path / "data", []
    dest, size = _dest(root, m), len(tars["bundles/2026-04.tar"])

    def downloaded():
        names = [kw["filename"] for call, kw in client.CALLS if call == "hf_hub_download"]
        client.CALLS.clear()
        return names

    # the free space has to hold a bundle beside the files, one byte less is refused; what a killed download left of
    # a file does not count as fetched, and a file that lies whole in staging does
    free = int((m["bytes"] + size) * 1.1) - 1
    monkeypatch.setattr(shutil, "disk_usage", lambda path: types.SimpleNamespace(free=free))
    staging = root / ".staging" / dest.name / "hf"
    _tree(staging / ".cache" / "bundles", {".cache/huggingface/download/x.incomplete": b"x" * size})
    with pytest.raises(FetchError) as err:
        datafetch.fetch_artifact(NAME, root=root, say=quiet)
    assert err.value.kind == "space" and downloaded() == ["market/bundles.json"]
    assert f"with {datafetch.size_text(size)} for a bundle" in err.value.lines[0]
    _tree(staging / "market", {"book/2026-04-01.parquet": april["book/2026-04-01.parquet"]})
    # stopped while the second bundle comes: the plain file and the first bundle's files are in place and stamped
    one_file = client.hf_hub_download
    monkeypatch.setattr(client, "hf_hub_download",
                        lambda repo, name, **kw: _stop() if name.endswith("05.tar") else one_file(repo, name, **kw))
    with pytest.raises(KeyboardInterrupt):
        datafetch.fetch_artifact(NAME, root=root, say=said.append)
    assert _files(dest) == {"store.json", *april} and artifacts.is_verified(dest, m["digest"], whole=False)
    assert downloaded() == ["market/bundles.json", "market/bundles/2026-04.tar"]
    # the first line says what is kept and what is downloaded
    assert f"in 2 bundles: {datafetch.size_text(2 + 2 * size)} to download" in said[0]
    # the same call goes on with the second bundle only
    monkeypatch.setattr(client, "hf_hub_download", one_file)
    assert datafetch.fetch_artifact(NAME, root=root, say=quiet).files == 3
    assert downloaded() == ["market/bundles.json", "market/bundles/2026-05.tar"]
    assert artifacts.verify(dest, m) == [] and artifacts.is_verified(dest, m["digest"])
    assert not (root / ".staging" / dest.name).exists()
    # a published bundle that is no .tar: one more download, and no advice to run the same command again
    client.REPO["market/bundles/2026-05.tar"] = b"x" * len(tars["bundles/2026-05.tar"])
    monkeypatch.setattr(shutil, "disk_usage", lambda path: types.SimpleNamespace(free=10 * free))
    monkeypatch.setattr(datafetch, "_wait", lambda seconds: pytest.fail("a faulty bundle was waited for"))
    with pytest.raises(FetchError) as err:
        datafetch.fetch_artifact(NAME, root=tmp_path / "data2", say=quiet)
    assert err.value.kind == "wrong-bytes" and "bundles/2026-05.tar" in err.value.lines[0]
    assert "faulty" in err.value.lines[0] and "to resume" not in err.value.lines[0]
    assert downloaded()[1:] == ["market/bundles/2026-04.tar"] + 2 * ["market/bundles/2026-05.tar"]


# ---------------------------------------------- the data one run of a task is given: `status TASK`, `fetch --task`

EXTRA, TRUTH = "fam-extra-v1", "fam-truth-v1"


def _watch(tmp_path, monkeypatch):
    """<tmp_path>/tasks/demo/watch, found by name from tmp_path. Its environment `market` mounts NAME as `world`,
    fetched by day in two parts (`core`: the book of the window's days; `tape`: the trades from the day before
    to the end day, off by default), and EXTRA as the optional `extra`, whole; its grader's truth is TRUTH. Each
    artifact's published copy is a folder of this machine. Three variants of one day each, the third of a day the
    artifact does not hold; the config `lean` runs the first, leaves `extra` out and switches `tape` on.
    (the task's folder, {artifact: its manifest})"""
    manifests = {NAME: _publish(tmp_path, monkeypatch, layout=LAYOUT)[1],
                 EXTRA: _publish(tmp_path, monkeypatch, {"extra.json": b"{}"}, name=EXTRA)[1],
                 TRUTH: _publish(tmp_path, monkeypatch, {"closes.json": b"[1]"}, name=TRUTH, audience="grader")[1]}
    task = tmp_path / "tasks" / "demo" / "watch"
    market, grader = task / "envs" / "market", task / "grader"
    for folder in (market / "artifacts", grader, task / "configs"):
        folder.mkdir(parents=True)
    for name in (NAME, EXTRA):
        artifacts.write_manifest(market / "artifacts" / f"{name}{registry.MANIFEST_SUFFIX}", manifests[name])
    artifacts.write_manifest(grader / f"{TRUTH}{registry.MANIFEST_SUFFIX}", manifests[TRUTH])
    (market / "env.yaml").write_text(yaml.safe_dump({
        "schema": "rgym/env/v1", "name": "market", "hosts": ["market.example"], "modes": {"sim": "replay"},
        "data": [{"name": "world", "mount": "/data/world", "artifact": NAME},
                 {"name": "extra", "mount": "/data/extra", "artifact": EXTRA, "optional": True}],
        "fetch": {"world": {"core": {"streams": ["book"], "from": "start day", "to": "last day"},
                            "tape": {"streams": ["trades"], "from": "start day - 1", "to": "end day",
                                     "default": False}}}}, sort_keys=False))
    (grader / "Dockerfile").write_text("FROM scratch\n")
    (grader / "grader.yaml").write_text(yaml.safe_dump({"schema": "rgym/grader/v1",
                                                        "data": [{"name": "closes", "artifact": TRUTH}]}))
    day = lambda d: {"window": {"start": f"2026-04-{d}T00:00:00Z", "end": "+1d"}}      # noqa: E731
    (task / "task.yaml").write_text(yaml.safe_dump({
        "schema": "rgym/task/v1", "name": "watch", "summary": "Watch a market.",
        "world": {"environments": {"market": {"use": "./envs/market"}, "web": {"use": "web"}}, "models": []},
        "grader": {"path": "grader"}, "variants": {"d12": day(12), "d13": day(13), "d20": day(20)},
        "defaults": {"variant": "d13"}}, sort_keys=False))
    (task / "configs" / "lean.yaml").write_text(yaml.safe_dump({
        "schema": "rgym/run/v1", "variant": "d12", "agent": {"harness": "command"},
        "environments": {"market": {"data": {"extra": False, "world": {"parts": {"tape": True}}}}}}))
    monkeypatch.setenv("RGYM_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setenv("RGYM_CONFIG_DIR", str(tmp_path / "user"))
    monkeypatch.setattr(cli.dotenv, "load", lambda: None)
    for var in ("RGYM_DATA_MARKET_WORLD", "RGYM_DATA_MARKET_EXTRA", "RGYM_DATA_GRADER_CLOSES"):
        monkeypatch.delenv(var, raising=False)
    return task, manifests


def test_the_data_of_a_task_s_run_is_shown_and_fetched_by_entry_and_by_day(tmp_path, monkeypatch, capsys):
    _, manifests = _watch(tmp_path, monkeypatch)
    root = tmp_path / "data"
    world, truth = _dest(root, manifests[NAME]), _dest(root, manifests[TRUTH], TRUTH)

    def status(*args):
        code = cli.main(["data", "status", "demo/watch", *args])
        return code, capsys.readouterr()

    # the task's own run, its default variant: the base files and the book of the window's one day; the part that
    # is off by default is not asked for; the optional entry and the grader's truth are rows too
    code, out = status("--json")
    rows = {r["entry"]: r for r in json.loads(out.out)}
    assert code == 0 and list(rows) == ["market.world", "market.extra", "grader.closes"]
    assert rows["market.world"]["given"] == {"whole": False, "files": 5, "bytes": len(b"{}[][1]") + 6,
                                             "parts": {"core": {"first": "2026-04-13", "last": "2026-04-13"}}}
    assert (rows["market.world"]["route"], rows["market.world"]["missing"]["files"]) == ("fetch", 5)
    assert (rows["market.extra"]["optional"], rows["market.extra"]["given"]["whole"]) == (True, True)
    assert (rows["grader.closes"]["truth"], rows["grader.closes"]["state"]) == (True, "missing")
    # the fetch brings exactly that, and not the truth unless it is asked for
    assert cli.main(["data", "fetch", "--task", "demo/watch", "--yes"]) == 0
    said = capsys.readouterr()
    assert _files(world) == {*BASE, "book/20260413.jsonl.zst"} and not truth.exists()
    assert _dest(root, manifests[EXTRA], EXTRA).is_dir() and "add --truth" in said.err
    assert "market.world" in said.err and "core 2026-04-13" in said.err and "5 files" in said.err
    code, out = status()
    assert code == 0 and "variant d13: 2026-04-13T00:00:00Z → 2026-04-14T00:00:00Z" in out.out
    assert re.search(r"core\s+2026-04-13\n", out.out) and re.search(r"tape\s+none \(off by default\)", out.out)
    assert "this run is given core 2026-04-13: 5 files, 13 bytes, all on this machine" in out.out
    assert "`rgym data fetch --task demo/watch --truth` fetches it" in out.out      # the truth is still missing
    # a config's run: its own variant, the entry it leaves out, the part it switches on, cut to the days held
    code, out = status("--config", "lean", "--json")
    rows = {r["entry"]: r for r in json.loads(out.out)}
    assert list(rows) == ["market.world", "grader.closes"]
    assert rows["market.world"]["given"]["parts"] == {"core": {"first": "2026-04-12", "last": "2026-04-12"},
                                                      "tape": {"first": "2026-04-12", "last": "2026-04-13"}}
    assert rows["market.world"]["missing"]["files"] == 3
    assert cli.main(["data", "fetch", "--task", "demo/watch", "--config", "lean", "--truth", "--yes"]) == 0
    assert "leaves out market.extra" in capsys.readouterr().err
    assert _files(world) == set(FILES) - {"trades/20260414.jsonl.zst"} and _files(truth) == {"closes.json"}
    code, out = status("--config", "lean")
    assert code == 0 and "config lean" in out.out and "leaves it out): market.extra" in out.out
    assert json.loads(status("--config", "lean", "--json")[1].out)[0]["route"] == "here"
    # a window of which the artifact holds no day: the status says so, and nothing is fetched for such a run
    code, out = status("--variant", "d20")
    assert code == 0 and "this run cannot be given it: part core: no day of it lies in the range" in out.out
    assert cli.main(["data", "fetch", "--task", "demo/watch", "--variant", "d20", "--yes"]) == 2
    assert "market.world" in capsys.readouterr().err
    # what goes with a task goes with a task, and a name that is neither is said to be neither
    assert cli.main(["data", "status", NAME, "--variant", "d13"]) == 2
    assert cli.main(["data", "fetch", NAME, "--truth"]) == 2 and cli.main(["data", "fetch"]) == 2
    assert cli.main(["data", "fetch", NAME, "--task", "demo/watch"]) == 2
    capsys.readouterr()
    assert cli.main(["data", "status", "fam-nothing-v1"]) == 2
    assert "is neither a registered artifact nor a task" in capsys.readouterr().err
    assert cli.main(["data", "status", "demo/watch", "--variant", "nosuch"]) == 2
    assert "has no variant nosuch" in capsys.readouterr().err


def test_a_listing_never_calls_data_ready_that_the_run_s_own_list_asks_for(tmp_path, monkeypatch, capsys):
    """`rgym data status TASK`, `rgym data fetch --task` and `rgym tasks list` read the plan that `rgym run`
    makes its list from and starts on (rundata): the two sides agree before a fetch, with the days of another
    window on the machine, and after the fetch of the run's own days."""
    _, manifests = _watch(tmp_path, monkeypatch)
    world = _dest(tmp_path / "data", manifests[NAME])

    def run_lacks():                    # the rows of the list of `rgym run demo/watch --harness command`
        exp = manifest.load_run(manifest.run_target("demo/watch", harness="command"), {"harness": "command"},
                                keys_required=False)
        return {n.what: n for n in needs.missing(exp, exists=lambda tag: True)}

    def status():
        capsys.readouterr()
        assert cli.main(["data", "status", "demo/watch", "--json"]) == 0
        return {r["entry"]: r for r in json.loads(capsys.readouterr().out)}

    def listed():
        capsys.readouterr()
        assert cli.main(["tasks", "list"]) == 0
        return capsys.readouterr().out

    assert "to fetch" in listed() and list(run_lacks()) == ["market.world", "market.extra", "closes"]
    # the days of another window are here: both sides still ask for the one day of this run's window, and no more
    assert cli.main(["data", "fetch", NAME, "--days", "2026-04-12", "2026-04-12", "--yes"]) == 0
    row, need = status()["market.world"], run_lacks()["market.world"]
    assert (row["given"]["whole"], row["route"], row["missing"]["files"]) == (False, "fetch", 1)
    assert (need.given, need.amount.split()[0]) == ("core 2026-04-13", "1") and "to fetch" in listed()
    # the fetch for the task's run brings that day and nothing else, and then both say that nothing is lacking
    assert cli.main(["data", "fetch", "--task", "demo/watch", "--truth", "--yes"]) == 0
    assert _files(world) == {*BASE, "book/20260412.jsonl.zst", "trades/20260412.jsonl.zst", "book/20260413.jsonl.zst"}
    assert {r["route"] for r in status().values()} == {"here"}
    assert "data: ready" in listed() and run_lacks() == {}
