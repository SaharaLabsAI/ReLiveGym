"""The record layout: collect copies what it copied before
src/rgym/record.py."""

import subprocess

from rgym import harness as profiles, record
from rgym.driver import episode as episode_mod
from rgym.driver import viewer as viewer_mod
from rgym.driver.episode import Episode

# collect's copies before src/rgym/record.py: (service, source, artifact path, optional)
TODAY = {
    ("clock", "/var/lib/rgym/clock/.", "clock", False),
    ("gate", "/var/lib/rgym/ledger/.", "ledger", False),
    ("main", "/workspace/.", "workspace", False),
    ("main", "/home/agent/.codex/sessions/.", "codex/sessions", True),
    ("main", "/home/agent/cron-logs/.", "cron-logs", True),
    ("main", "/var/spool/cron/crontabs/agent", "crontab", True),
    ("detector", "/var/lib/rgym/detector/.", "detector", True),
    ("exchange", "/state/.", "services/exchange", False),
}


class _Compose:
    def run(self, *args, **kw):
        return subprocess.CompletedProcess(args, 0, b"[]", b"")


def _episode(tmp_path, profile):
    (tmp_path / "run.yaml").write_text(f"schema: rgym/run/v1\nagent: {{id: a0, harness: {profile}}}\n")
    ep = Episode(name="ep", dir=tmp_path, project="p0123456789", mode="real", x=0, services=["exchange"],
                 key_envs=[], images=[], exp=None, created_wall_iso="", record=profiles.record_paths(profile))
    ep._compose = _Compose()
    return ep


def test_collect_copies_the_record_streams_as_before(tmp_path, monkeypatch):
    ep = _episode(tmp_path, "codex")
    copies = []
    monkeypatch.setattr(ep, "_cp", lambda svc, src, dest, errors, optional=False:
                        copies.append((svc, src, dest.relative_to(tmp_path / "artifacts").as_posix(), optional)))
    ep.collect()
    assert set(copies) == TODAY and len(copies) == len(TODAY)
    assert {(s.service, s.artifact) for s in record.streams("codex")} <= {(c[0], c[2]) for c in copies}


def test_volumes_and_mount_table():
    assert record.volume_of("/home/agent/.codex/sessions") == ("home", ".codex/sessions")
    assert record.volume_of("/var/lib/rgym/ledger", "gate") == ("ledger", ".")
    assert record.volume_of("/etc/cron.d/x") == (None, "/etc/cron.d/x")
    vols = {s.volume for s in record.streams("codex")}
    assert vols <= set(record.VIEWER_VOLUMES) and "home" in vols
    assert [s.name for s in record.streams(None)] == ["workspace", "crontab", "detector", "ledger", "clock"]


def test_purge_stops_the_viewer_first_and_a_failure_is_only_logged(tmp_path, monkeypatch, caplog):
    ep = _episode(tmp_path, "codex")
    calls = []
    ep._compose.run = lambda *a, **kw: calls.append(a[0]) or subprocess.CompletedProcess(a, 0, b"", b"")
    monkeypatch.setattr(episode_mod, "_unpin", lambda pins: None)
    monkeypatch.setattr(viewer_mod, "stop", lambda project: calls.append(("stop", project)))
    ep.down(purge=True, force=True)
    assert calls[:2] == [("stop", "p0123456789"), "down"]
    monkeypatch.setattr(viewer_mod, "stop", lambda project: 1 / 0)
    ep.down(purge=True, force=True)
    assert calls[-1] == "down" and any(r.levelname == "WARNING" for r in caplog.records)
