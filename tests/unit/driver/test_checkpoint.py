"""Checkpoints: the schedule, and a take/checkout round trip with
the host's git standing in for the detector's (no Docker)."""

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from rgym.driver import checkpoint as ck
from rgym.driver.clockclient import ClockError
from rgym.driver.episode import EpisodeError

UTC = timezone.utc


def _t(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def test_schedule_anchor_every_and_at():
    start = _t("2026-10-06T14:20:00Z")
    daily = list(ck.times(start, _t("2026-10-09T14:20:00Z"), timedelta(days=1), "00:00Z"))
    assert daily == [_t("2026-10-07T00:00:00Z"), _t("2026-10-08T00:00:00Z"), _t("2026-10-09T00:00:00Z")]
    hourly = list(ck.times(start, start + timedelta(hours=2), timedelta(hours=1)))
    assert hourly == [_t("2026-10-06T15:20:00Z")]           # 16:20 is the end: the final checkpoint covers it
    assert list(ck.times(start, start + timedelta(hours=1, seconds=30), timedelta(hours=1))) == []   # < 60 s
    later = ck.times(_t("2026-10-06T23:59:00Z"), None, timedelta(hours=6), "18:00Z")
    assert [next(later), next(later)] == [_t("2026-10-07T00:00:00Z"), _t("2026-10-07T06:00:00Z")]


def test_ids():
    assert ck.checkpoint_id("scheduled", _t("2026-10-07T00:00:00Z")) == "ck-20261007T0000Z"
    assert ck.checkpoint_id("final") == "ck-final"
    assert ck.checkpoint_id("manual", _t("2026-10-07T00:00:05Z")) == "ck-manual-20261007T000005Z"


def _git(repo, *args, work=None):
    cmd = ["git", "-c", "user.name=t", "-c", "user.email=t@t", f"--git-dir={repo}"]
    if work is not None:
        cmd.append(f"--work-tree={work}")
    return subprocess.run(cmd + list(args), check=True, stdout=subprocess.PIPE).stdout.decode().strip()


class _Compose:
    """`docker compose exec -T … detector git … --git-dir=/var/lib/rgym/detector/journal/<root>.git …` runs the
    host's git on `journal/<root>.git` under `base`."""

    def __init__(self, base):
        self.base = base

    def argv(self, *args):
        args = list(args)
        git = args[args.index("detector") + 1:]
        return [a.replace(ck.DETECTOR_JOURNAL, str(self.base)) for a in git]

    def env(self):
        import os
        return dict(os.environ)


# runs the command after it only when its stdin is /dev/null; exit 9 otherwise
_STDIN_IS_NULL = ("import os, stat, sys\n"
                  "s, n = os.fstat(0), os.stat(os.devnull)\n"
                  "if not (stat.S_ISCHR(s.st_mode) and s.st_rdev == n.st_rdev): sys.exit(9)\n"
                  "os.execvp(sys.argv[1], sys.argv[1:])\n")


class _NoStdinCompose(_Compose):
    def argv(self, *args):
        return [sys.executable, "-c", _STDIN_IS_NULL, *super().argv(*args)]


def test_the_journal_export_gives_its_exec_calls_no_stdin(tmp_path):
    """`docker compose exec` forwards its stdin: a run in a background process group that handed it the terminal
    would stop (SIGTTIN) at its first checkpoint. Here rgym's own stdin is a pipe, and each git call must still see
    /dev/null."""
    base, wt = tmp_path / "journal", tmp_path / "wt"
    base.mkdir()
    wt.mkdir()
    repo = base / "workspace.git"
    subprocess.run(["git", "init", "-q", "--bare", str(repo)], check=True)
    (wt / "a.txt").write_text("a\n")
    _git(repo, "add", "-A", work=wt)
    _git(repo, "commit", "-qm", "a", work=wt)
    ep = SimpleNamespace(_compose=_NoStdinCompose(base), _harness_cat=lambda service, path: b"")
    errors: list = []
    r, w = os.pipe()
    saved = os.dup(0)
    os.dup2(r, 0)
    try:
        out = ck._export_journal(ep, tmp_path / "ck", "ck-x", {"workspace": {"commit": _git(repo, "rev-parse", "HEAD")}},
                                 {}, errors)
    finally:
        os.dup2(saved, 0)
        for fd in (saved, r, w):
            os.close(fd)
    assert errors == [] and out["workspace"]["bundle"] == "journal/workspace.bundle"


def test_take_exports_incremental_bundles_and_checkout_rebuilds(tmp_path):
    base, wt = tmp_path / "journal", tmp_path / "wt"
    base.mkdir()
    wt.mkdir()
    repo = base / "workspace.git"
    subprocess.run(["git", "init", "-q", "--bare", str(repo)], check=True)
    (wt / "trades.csv").write_text("time_utc,coin\n")
    _git(repo, "add", "-A", work=wt)
    _git(repo, "commit", "-qm", "start", work=wt)
    commit = {"c": _git(repo, "rev-parse", "HEAD")}
    snapshots_fail = {"search"}

    def download(path, dest):
        name = path.split("/")[2]
        if name in snapshots_fail:
            raise ClockError("GET snapshot: HTTP 502 peer_unreachable")
        Path(dest).write_bytes(b"tar of " + name.encode())
        return "sha", 6

    clock = SimpleNamespace(
        state=lambda: {"v_realtime_ns": 1_791_331_200_000_000_000, "log_seq": 5},
        gate_flush=lambda: {"seq": 9},
        journal_commit=lambda reason, id: {"roots": {"workspace": {"commit": commit["c"], "changed": True}}},
        download=download, hold=lambda n: None, release=lambda n: None,
        supports_restore=lambda: False)         # a stack of an earlier build: the procedure of before, `restore: null`

    def cat(service, path):
        raise EpisodeError(f"{service}:{path}: No such file or directory")
    run = tmp_path / "run"
    run.mkdir()
    ep = SimpleNamespace(dir=run, mode="real", clock=clock, _compose=_Compose(base), _harness_cat=cat,
                         environments=["exchange", "search"])

    r1 = ck.take(ep, _t("2026-10-07T00:00:00Z"))
    assert r1["id"] == "ck-20261007T0000Z" and not r1["ok"]                  # one snapshot failed ...
    assert r1["envs"]["exchange"]["file"] == "state/exchange.tar"            # ... the others went on
    assert (r1["ledger_seq"], r1["clock_log_seq"]) == (9, 5)
    assert r1["journal"]["workspace"]["bundle"] == "journal/workspace.bundle"

    snapshots_fail.clear()
    (wt / "trades.csv").write_text("time_utc,coin\n2026-10-07T01:00:00Z,BTC\n")
    _git(repo, "add", "-A", work=wt)
    _git(repo, "commit", "-qm", "firing", work=wt)
    commit["c"] = _git(repo, "rev-parse", "HEAD")
    r2 = ck.take(ep, _t("2026-10-08T00:00:00Z"))
    assert r2["ok"] and r2["journal"]["workspace"]["changed"]
    r3 = ck.take(ep, _t("2026-10-09T00:00:00Z"))                            # nothing new: no bundle
    assert r3["journal"]["workspace"] == {"commit": commit["c"], "changed": False, "bundle": None}
    assert [r["id"] for r in ck.records(run)] == ["ck-20261007T0000Z", "ck-20261008T0000Z", "ck-20261009T0000Z"]

    out = tmp_path / "out"
    assert ck.checkout(run, "ck-20261009T0000Z", "workspace", out) == commit["c"]
    assert (out / "trades.csv").read_text().endswith("BTC\n")
    with pytest.raises(ck.CheckpointError):
        ck.checkout(run, "ck-nope", "workspace", tmp_path / "out2")
    assert json.loads((run / "checkpoints" / "ck-20261008T0000Z" / "checkpoint.json").read_text())["ok"]
