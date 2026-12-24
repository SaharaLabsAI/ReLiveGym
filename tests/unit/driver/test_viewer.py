"""`rgym watch` and its container; docker itself is faked."""

import functools
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from rgym import record
from rgym.driver import cli, viewer

P = "p0123456789"


def _docker(calls, present=(), ids=lambda: ""):
    """A fake subprocess.run for docker: volumes in `present` exist; `docker ps` lists ids()."""
    def run(argv, **kw):
        calls.append(argv)
        rc, out = 0, ""
        if argv[1:3] == ["volume", "inspect"]:
            rc = 0 if argv[-1] in present else 1
        elif argv[1] == "ps":
            out = ids()
        return subprocess.CompletedProcess(argv, rc, out, "")
    return run


def _mounts(cmd):
    return [dict(kv.partition("=")[::2] for kv in cmd[i + 1].split(",")) for i, a in enumerate(cmd) if a == "--mount"]


def test_argv_is_read_only_and_isolated(tmp_path):
    run = tmp_path / "runs/ep1"
    cmd = viewer.argv(P, run, 7171, ["ledger", "workspace", "home"])
    assert cmd == ("docker run --rm --init --name rgym-viewer-p0123456789 --label rgym.viewer=p0123456789 "
                   "--read-only --tmpfs /tmp --cap-drop ALL --cap-add DAC_READ_SEARCH "
                   "--security-opt no-new-privileges --cpus 1 --memory 1g --network bridge -p 127.0.0.1:7171:7070 "
                   "-e HOME=/tmp -e GIT_OPTIONAL_LOCKS=0").split() + [
        "--mount", f"type=bind,src={run.resolve()},dst=/rec/run,readonly",
        "--mount", "type=volume,src=p0123456789_workspace,dst=/rec/vol/workspace,readonly,volume-nocopy=true",
        "--mount", "type=volume,src=p0123456789_home,dst=/rec/vol/home,readonly,volume-nocopy=true",
        "--mount", "type=volume,src=p0123456789_ledger,dst=/rec/vol/ledger,readonly,volume-nocopy=true",
    ] + "rgym-core:dev python -m rgym.viewer serve --run /rec/run --volumes /rec/vol --bind 0.0.0.0 --port 7070".split()
    full = viewer.argv(P, run, 7070, list(record.VIEWER_VOLUMES), follow=False)
    assert full[-1] == "--no-follow"
    mounts = _mounts(full)
    assert all("readonly" in m for m in mounts)
    assert [m["src"] for m in mounts if m["type"] == "volume"] == [f"{P}_{k}" for k in record.VIEWER_VOLUMES]
    assert all(m["volume-nocopy"] == "true" for m in mounts if m["type"] == "volume")
    assert not {"--pid", "--ipc", "--uts", "--userns", "--privileged", "--volumes-from", "-v", "--volume"} & set(full)
    text = " ".join(full)
    for bad in ("container:", "com.docker.compose", "vtime", "trust", "cakey", "seedstate", "docker.sock"):
        assert bad not in text, bad
    for key in ("vtime", "trust", "cakey", "seedstate", "search_state", "state"):
        with pytest.raises(ValueError):
            viewer.argv(P, run, 7070, ["workspace", key])


def test_existing_volumes_inspects_and_never_creates():
    calls = []
    keys = viewer.existing_volumes(P, run=_docker(calls, present={f"{P}_workspace", f"{P}_ledger", "x_home"}))
    assert keys == ["workspace", "ledger"]
    assert calls == [["docker", "volume", "inspect", "--format", "{{.Name}}", f"{P}_{k}"]
                     for k in record.VIEWER_VOLUMES]

    def no_docker(argv, **kw):
        raise FileNotFoundError("docker")
    assert viewer.existing_volumes(P, run=no_docker) == []


def test_stop_removes_only_labelled_containers(tmp_path, monkeypatch, capsys):
    calls = []
    viewer.stop(P, run=_docker(calls, ids=lambda: "c1\nc2\n"))
    assert calls == [["docker", "ps", "-aq", "--filter", f"label=rgym.viewer={P}"], ["docker", "rm", "-f", "c1", "c2"]]
    calls.clear()
    viewer.stop(P, run=_docker(calls))                      # none running: not an error, nothing removed
    assert [c[1] for c in calls] == ["ps"]
    # rgym watch --stop <episode>: the project comes from episode.json
    d = tmp_path / "runs/ep1"
    d.mkdir(parents=True)
    (d / "episode.json").write_text(json.dumps({"episode": "ep1", "project": P}))
    calls.clear()
    fake = _docker(calls, ids=lambda: "c1\n")
    for name in ("containers", "stop"):
        monkeypatch.setattr(viewer, name, functools.partial(getattr(viewer, name), run=fake))
    assert cli.main(["--runs-dir", str(tmp_path / "runs"), "watch", "--stop", "ep1"]) == 0
    assert ["docker", "rm", "-f", "c1"] in calls and all(c[1] in ("ps", "rm") for c in calls)
    assert capsys.readouterr().out.strip() == f"rgym-viewer-{P}: removed"


def test_watch_picks_host_or_container_mode(tmp_path, monkeypatch, capsys):
    d = tmp_path / "runs/ep1"
    (d / "artifacts").mkdir(parents=True)
    (d / "episode.json").write_text(json.dumps({"episode": "ep1", "project": P}))
    (d / "end.json").write_text("{}")
    calls, served, started = [], [], []
    fake = _docker(calls, present={f"{P}_workspace", f"{P}_ledger"}, ids=lambda: "c1\n" if started else "")
    for name in ("existing_volumes", "containers", "stop", "has_viewer"):
        monkeypatch.setattr(viewer, name, functools.partial(getattr(viewer, name), run=fake))
    monkeypatch.setitem(sys.modules, "rgym.viewer.server",
                        SimpleNamespace(serve=lambda run, **kw: served.append((run, kw))))

    # ended: host mode, in process, no docker at all
    assert cli.main(["watch", str(d), "--port", "7171"]) == 0
    assert served == [(d, {"bind": "127.0.0.1", "port": 7171, "follow": False})] and calls == []
    assert capsys.readouterr().out == "http://127.0.0.1:7171/\n"

    # volumes and no end.json: container mode in the foreground; Ctrl-C removes the container
    class Popen:
        def __init__(self, argv):
            started.append((argv, capsys.readouterr().out))
            self.rc = None

        def wait(self, timeout=None):
            if len(started) == 1 and self.rc is None:
                self.rc = -2
                raise KeyboardInterrupt
            return self.rc

        def poll(self):
            return self.rc
    monkeypatch.setattr(subprocess, "Popen", Popen)
    (d / "end.json").unlink()
    assert cli.main(["--runs-dir", str(tmp_path / "runs"), "watch", "ep1", "--no-follow"]) == 0
    assert started == [(viewer.argv(P, d, 7070, ["workspace", "ledger"], follow=False), "http://127.0.0.1:7070/\n")]
    assert calls[-1] == ["docker", "rm", "-f", "c1"]
    assert not [c for c in calls if c[1:3] == ["volume", "create"]]

    # no viewer in the harness image: says how to build it, runs nothing
    started.clear()
    monkeypatch.setattr(viewer, "has_viewer", lambda image: False)
    assert cli.main(["--runs-dir", str(tmp_path / "runs"), "watch", "ep1"]) == 1
    assert "rgym build --only core" in capsys.readouterr().err and started == []

    # neither artifacts nor volumes: no record
    monkeypatch.setattr(viewer, "existing_volumes", lambda project: [])
    (d / "artifacts").rmdir()
    assert cli.main(["--runs-dir", str(tmp_path / "runs"), "watch", "ep1"]) == 1
    assert "no record" in capsys.readouterr().err and len(served) == 1
