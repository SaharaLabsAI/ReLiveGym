"""The workspace journal: graded lines and commits.

Line tests drive ``GradedLines.read`` directly (the "read now" step); commit tests use the
host's git on tmp dirs. No inotify here: macOS has none, so the rescan is the only trigger.
"""

import hashlib
import os
import struct
import subprocess

from rgym.detector.inotify import IN_MODIFY, Inotify, parse_events
from rgym.detector.journal import _GIT_CONFIG, GradedLines, Journal, read_jsonl

T0 = 1_780_000_000 * 10**9                 # page time, ns
S = 10**9


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


def graded(tmp_path, clock, files, max_bytes=1000):
    return GradedLines(files, tmp_path / "graded.json", tmp_path / "lines.jsonl", max_bytes, clock)


def put(path, text, replace=False):
    """Write `text`; `replace` writes a new file and renames it over (a new inode)."""
    target = str(path) + ".tmp" if replace else path
    with open(target, "w") as f:
        f.write(text)
    if replace:
        os.replace(target, path)


def lines(rows):
    return [(r["ev"], r.get("n"), r.get("line"), r.get("eol", True)) for r in rows]


def test_append_and_a_rewrite_that_keeps_the_prefix(tmp_path):
    f = str(tmp_path / "trades.jsonl")
    clock = Clock()
    put(f, "a\nb\n")
    g = graded(tmp_path, clock, [f])
    rows = g.read([f])
    assert lines(rows) == [("line", 1, "a", True), ("line", 2, "b", True)]
    assert {r["after"] for r in rows} == {None} and {r["t"] for r in rows} == {T0}   # came with the seed
    clock.t += 5 * S
    put(f, "a\nb\nc\n")
    rows = g.read([f])
    assert lines(rows) == [("line", 3, "c", True)] and rows[0]["after"] == T0
    clock.t += 5 * S
    put(f, "a\nb\nc\nd\ne\n", replace=True)            # pandas-style rewrite with new rows: an append
    assert lines(g.read([f])) == [("line", 4, "d", True), ("line", 5, "e", True)]
    clock.t += 5 * S
    put(f, "a\nX\nc\n")                                # a changed line
    rows = g.read([f])
    assert rows[0]["ev"] == "rewrite" and (rows[0]["kept"], rows[0]["removed"]) == (1, 4)
    assert lines(rows[1:]) == [("line", 2, "X", True), ("line", 3, "c", True)]
    assert read_jsonl(tmp_path / "lines.jsonl")[-1] == rows[-1]


def test_a_final_line_without_newline(tmp_path):
    f = str(tmp_path / "out.txt")
    clock = Clock()
    put(f, "a\nhal")
    g = graded(tmp_path, clock, [f])
    assert lines(g.read([f])) == [("line", 1, "a", True)]                    # not a line yet
    assert lines(g.read([f], at_commit=True)) == [("line", 2, "hal", False)]  # recorded at a commit
    assert g.read([f]) == [] and g.read([f], at_commit=True) == []
    put(f, "a\nhal\nb\n")                              # its newline arrives: not a change
    assert lines(g.read([f])) == [("line", 3, "b", True)]
    put(f, "a\nhal\nb\nxy")
    assert lines(g.read([f], at_commit=True)) == [("line", 4, "xy", False)]
    put(f, "a\nhal\nb\nxyz\n")                         # it changed before its newline: a rewrite
    rows = g.read([f])
    assert (rows[0]["ev"], rows[0]["kept"], rows[0]["removed"]) == ("rewrite", 3, 1)
    assert lines(rows[1:]) == [("line", 4, "xyz", True)]


def test_restart_gap_delete_and_too_large(tmp_path):
    f = str(tmp_path / "out.txt")
    clock = Clock()
    put(f, "a\n")
    graded(tmp_path, clock, [f]).read([f])
    clock.t = T0 + 3600 * S                            # the detector was down for an hour
    put(f, "a\nb\n")
    g = graded(tmp_path, clock, [f])
    assert g.load()
    rows = g.read([f])
    assert lines(rows) == [("line", 2, "b", True)] and rows[0]["after"] == T0 and rows[0]["t"] == clock.t
    os.remove(f)
    assert g.changed(f)
    assert [r["ev"] for r in g.read([f])] == ["delete"]
    put(f, "a\nb\nc\n")                                # compared with the last known content
    assert lines(g.read([f])) == [("line", 3, "c", True)]
    put(f, "x" * 2000)
    assert [(r["ev"], r["bytes"]) for r in g.read([f])] == [("too_large", 2000)]
    assert g.read([f]) == []                           # said once; hashed only by the commits
    assert not g.changed(f)


def git(repo, *args):
    return subprocess.run(["git", f"--git-dir={repo}", *args], capture_output=True, text=True, check=True).stdout


async def test_commits_hash_large_files_only_and_keep_an_unchanged_root(tmp_path):
    ws, home = tmp_path / "ws", tmp_path / "home"
    (ws / "sub").mkdir(parents=True)
    home.mkdir()
    put(ws / "a.txt", "one\n")
    put(ws / ".gitignore", "a.txt\n")                  # the agent's ignore rules do not apply
    put(ws / "sub" / "big.bin", "x" * 2000)
    put(home / "notes", "n\n")
    clock = Clock()
    j = Journal(tmp_path / "det", {"workspace": str(ws), "home": str(home)}, [], max_file_bytes=1000, now=clock)
    await j.start()
    start = read_jsonl(tmp_path / "det/journal/commits.jsonl")[-1]
    assert start["reason"] == "start" and start["t"] == T0
    assert all(r["changed"] for r in start["roots"].values())
    repo = tmp_path / "det/journal/workspace.git"
    assert git(repo, "ls-tree", "-r", "--name-only", "HEAD").split() == [".gitignore", "a.txt"]
    assert start["roots"]["workspace"]["large"] == [
        {"path": "sub/big.bin", "bytes": 2000, "sha256": hashlib.sha256(b"x" * 2000).hexdigest()}]
    assert git(repo, "log", "-1", "--format=%ct %s").split() == [str(T0 // S), "start"]

    clock.t += 90 * S
    put(ws / "a.txt", "two\n")
    out = await j.commit("checkpoint", "ck-20260101T0000Z")
    assert out["t"] == clock.t and set(out) == {"t", "roots"}
    assert out["roots"]["workspace"]["changed"] and not out["roots"]["home"]["changed"]
    assert out["roots"]["home"]["commit"] == start["roots"]["home"]["commit"]
    assert git(repo, "log", "-1", "--format=%ct %s").split() == [str(clock.t // S), "checkpoint",
                                                                   "ck-20260101T0000Z"]
    assert j.status()["roots"]["home"] == {"commit": start["roots"]["home"]["commit"], "t": T0}


async def test_a_firing_end_is_committed_at_most_once_per_60_s(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    clock = Clock()
    j = Journal(tmp_path / "det", {"workspace": str(ws)}, [], max_file_bytes=1000, now=clock)
    await j.start()
    clock.t += 10 * S
    j.request_firing_end("f-1")
    await j.tick()
    assert j.pending == ["f-1"] and j.due() == T0 + 60 * S
    clock.t = T0 + 60 * S
    j.request_firing_end("f-2")
    await j.tick()
    row = read_jsonl(tmp_path / "det/journal/commits.jsonl")[-1]
    assert (row["reason"], row["id"], row["firings"], row["t"]) == ("firing_end", "f-2", ["f-1", "f-2"], clock.t)
    assert not row["roots"]["workspace"]["changed"] and j.pending == []


async def test_skip_directories_stay_out_even_in_an_older_repository(tmp_path):
    home = tmp_path / "home"
    (home / ".cli" / "sessions").mkdir(parents=True)
    (home / "logs").mkdir()
    put(home / ".cli" / "config.toml", "model = 1\n")
    put(home / ".cli" / "state.db", "db\n")
    put(home / ".cli" / "state.db-wal", "wal\n")
    put(home / ".cli" / "sessions" / "s1.jsonl", "{}\n")
    put(home / "logs" / "run.log", "one\n")
    put(home / "notes", "n\n")
    clock = Clock()
    old = Journal(tmp_path / "det", {"home": str(home)}, [], max_file_bytes=1000, now=clock)
    await old.start()                                  # a repository from before the skip list
    repo = tmp_path / "det/journal/home.git"
    assert "logs/run.log" in git(repo, "ls-tree", "-r", "--name-only", "HEAD").split()
    old.close()

    clock.t += 90 * S
    skip = [str(home / ".cli" / "sessions"), str(home / "logs"), str(home / ".cli" / "*.db-wal"), "/elsewhere/x",
            str(home)]
    j = Journal(tmp_path / "det", {"home": str(home)}, [], max_file_bytes=1000, now=clock, skip=skip)
    assert j.skip == {"home": [".cli/*.db-wal", ".cli/sessions", "logs"]}
    await j.start()
    put(home / "logs" / "run.log", "one\ntwo\n")
    put(home / ".cli" / "sessions" / "s2.jsonl", "{}\n")
    put(home / ".cli" / "state.db-wal", "wal 2\n")
    clock.t += 90 * S
    out = await j.commit("checkpoint", "ck-1")
    assert git(repo, "ls-tree", "-r", "--name-only", out["roots"]["home"]["commit"]).split() == [
        ".cli/config.toml", ".cli/state.db", "notes"]
    rows = read_jsonl(tmp_path / "det/journal/commits.jsonl")
    assert rows[-2]["skip"] == {"home": [".cli/*.db-wal", ".cli/sessions", "logs"]}
    assert rows[-1]["roots"]["home"]["files"] == 3
    assert not rows[-1]["roots"]["home"]["changed"]    # changes under a skip path are no change


async def test_no_git_call_repacks_by_itself_and_upkeep_packs_in_the_background(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    clock = Clock()
    j = Journal(tmp_path / "det", {"workspace": str(ws)}, [], max_file_bytes=1000, now=clock, repack_loose=8)
    await j.start()
    repo = tmp_path / "det/journal/workspace.git"
    for i in range(4):                                 # each commit: a blob, a tree, a commit
        clock.t += 90 * S
        put(ws / "log.txt", "line\n" * (i + 1))
        await j.commit("checkpoint", f"ck-{i}")
    await j.upkeep_done()
    loose, packs = j._objects(repo)
    assert packs == 1 and loose < 8
    assert git(repo, "cat-file", "-p", "HEAD:log.txt") == "line\n" * 4
    assert "gc.auto=0" in _GIT_CONFIG


def test_the_skip_list_comes_from_the_environment():
    from rgym.detector.service import load_config
    base = {"RGYM_JOURNAL_ROOTS": '{"home": "/home/agent"}'}
    cfg = load_config({**base, "RGYM_JOURNAL_SKIP": '["/home/agent/.codex/sessions"]'})
    assert cfg.skip == ["/home/agent/.codex/sessions"] and cfg.journal_off is None
    assert load_config(base).skip == []
    assert "RGYM_JOURNAL_SKIP" in load_config({**base, "RGYM_JOURNAL_SKIP": '["relative"]'}).journal_off


def test_inotify_events_parse():
    name = b"out.txt\0\0\0\0\0\0\0\0\0"
    buf = struct.pack("iIII", 3, IN_MODIFY, 0, len(name)) + name + struct.pack("iIII", 4, IN_MODIFY, 0, 0)
    assert parse_events(buf) == [(3, IN_MODIFY, "out.txt"), (4, IN_MODIFY, "")]
    ino = Inotify.open()                                # None on macOS: the rescan alone
    if ino is not None:
        ino.close()
    assert parse_events(b"") == []
