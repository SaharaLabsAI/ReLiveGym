"""Episode: run directory and the launch sequence with holds (the numbered steps of Episode._exec),
against a fake clock and a fake `docker compose` (no Docker)."""

import io
import json
import os
import re
import signal
import stat
import subprocess
import tarfile
import threading
import time
from dataclasses import replace

import pytest

from rgym import manifest
from rgym import harness as profiles
from rgym.driver import compose as compose_mod
from rgym.driver import episode as episode_mod
from rgym.driver.clockclient import ClockError
from rgym.driver.episode import Episode, EpisodeError, ExecTimeout, InfraFailed, find_exec_process
from rgym.manifest import ManifestError

INIT = {"pid": 1, "ppid": 0, "uid": 0, "cmdline": ["/sbin/docker-init", "--", "sleep"], "starttime": 10}


@pytest.fixture(autouse=True)
def no_viewer(monkeypatch):
    """`down --purge` first stops the episode's viewer; no Docker here."""
    from rgym.driver import viewer
    monkeypatch.setattr(viewer, "stop", lambda project, **kw: None)


def _alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _listed(pidfile, cmdline, starttime, *, while_alive=True):
    """A `new_proc` for FakeClock: the /ps row of the pid written to `pidfile`,
    for as long as that process lives (`while_alive=False`: for ever, the
    stale listing the fakes had before the driver looked again after step 8)."""
    def row():
        text = pidfile.read_text().strip() if pidfile.exists() else ""
        if not text or (while_alive and not _alive(int(text))):
            return None
        return {"pid": int(text), "ppid": 0, "uid": 1000, "cmdline": list(cmdline), "starttime": starttime}
    return row


class FakeClock:
    """Holds, watches and /ps of the clock. A watch fires (adds its hold)
    when its process is gone and no hold stops the clock, as in the real clock; a hold
    added through the API drops the watch registered for its name."""

    def __init__(self):
        self.calls = []
        self.holds = ["boot"]
        self.procs = [dict(INIT)]
        self.new_proc = None            # callable -> row or None, consulted on every ps()
        self.ended = False
        self.watches = {}
        self.scans = True               # False: the exit watch never gets its turn

    def _scan(self):
        if self.scans and not self.holds:
            for pid, name in list(self.watches.items()):
                if not _alive(pid):
                    del self.watches[pid]
                    self.holds.append(name)

    def ps(self, threads=False):
        row = self.new_proc() if self.new_proc else None
        return self.procs + ([row] if row else [])

    def hold(self, name):
        self.calls.append(("hold", name))
        self.watches = {pid: n for pid, n in self.watches.items() if n != name}
        if name not in self.holds:
            self.holds.append(name)
        return {"holds": list(self.holds)}

    def release(self, name):
        self.calls.append(("release", name))
        if name in self.holds:
            self.holds.remove(name)
        return {"holds": list(self.holds)}

    def hold_on_exit(self, pid, starttime, name):
        self.calls.append(("hold_on_exit", pid, starttime, name))
        self.watches[pid] = name
        return {"watches": [{"pid": pid, "starttime": starttime, "name": name}]}

    def state(self):
        self._scan()
        return {"ended": self.ended, "holds": list(self.holds), "v_realtime_ns": 1_775_034_000_000_000_000,
                "watches": [{"pid": p, "starttime": 0, "name": n} for p, n in self.watches.items()]}

    def gate_flush(self):
        return {"seq": 0, "fsynced": True}


class FakeCompose:
    """`docker compose exec … main <argv>` runs <argv> on the host."""

    def __init__(self):
        self.runs = []
        self.states = {s: "running" for s in ("clock", "echo", "web", "mockllm", "gate", "main", "detector")}

    def argv(self, *args):
        self.last = list(args)
        return list(args[args.index("main") + 1:])

    def env(self, for_up=False):
        return dict(os.environ)

    def run(self, *args, **kw):
        self.runs.append(args)
        if "kill" in args:
            for pid in args[args.index("-9") + 1:]:
                os.kill(int(pid), signal.SIGKILL)
        return subprocess.CompletedProcess(args, 0, b"", b"")

    def ps(self):
        return [{"Service": s, "State": st} for s, st in self.states.items()]


@pytest.fixture
def ep(smoke, tmp_path, monkeypatch):
    monkeypatch.setattr(compose_mod, "docker_subnets", lambda: ["172.17.0.0/16", "10.88.0.0/28"])
    monkeypatch.setattr(episode_mod, "WATCH_S", 0.05)
    e = smoke.create(smoke("sim"), tmp_path / "runs")
    e._clock, e._compose = FakeClock(), FakeCompose()
    return e


def test_create_refuses_an_image_built_for_another_cli(smoke, tmp_path, monkeypatch):
    """The agent image's `rgym.harness` label must name the run's harness; an image without it passes."""
    monkeypatch.setattr(compose_mod, "docker_subnets", lambda: [])
    labels = {"img": b'{"rgym.harness":"opencode"}\n'}
    monkeypatch.setattr(episode_mod, "_docker", lambda *a, **kw: subprocess.CompletedProcess(
        a, 0, labels["img"] if a[:2] == ("image", "inspect") else b"", b""))
    cfg = smoke.codex("sim")
    with pytest.raises(EpisodeError, match="is built for harness opencode .* the run's harness is codex"):
        smoke.create(cfg, tmp_path / "runs")
    assert not (tmp_path / "runs" / "smoke-sim-001").exists()
    labels["img"] = b"null\n"                         # built before the label
    assert smoke.create(cfg, tmp_path / "runs").name == "smoke-sim-001"


def test_create_renders_the_run_directory(ep, smoke, tmp_path):
    assert ep.name == "smoke-sim-001" and ep.mode == "sim" and re.fullmatch(r"p[0-9a-f]{10}", ep.project)
    assert sorted(p.name for p in ep.dir.iterdir()) == [
        "docker-compose.yaml", "episode.json", "exec", "gate.yaml", "restore", "run.yaml", "schedule.json"]
    meta = json.loads((ep.dir / "episode.json").read_text())
    assert set(meta) == {"episode", "project", "mode", "subnet_x", "clock_port", "created_wall_iso", "status",
                         "record", "overrides", "images", "collected_wall_iso", "rgym"}
    assert Episode.open(ep.dir)._record_paths == [tuple(r) for r in meta["record"]]
    assert (meta["subnet_x"], meta["status"], meta["project"]) == (1, "created", ep.project)   # X=0 is taken
    text = (ep.dir / "docker-compose.yaml").read_text()
    assert f"name: {ep.project}" in text and "10.88.1.2" in text
    # the episode id is in no Docker object name: only in the gate config's ledger tag, the environments'
    # RGYM_EPISODE, and the host path of the run directory's restore folder (a bind's source, three times)
    assert text.count(f'source: "{(ep.dir / "restore").resolve()}", target: /etc/rgym/restore, read_only: true') == 3
    assert "smoke-sim-001" not in re.sub(r'gate_yaml: .*|RGYM_EPISODE: .*|source: "[^"]*/restore"', "", text)
    assert "10.88.1.2" in (ep.dir / "gate.yaml").read_text()
    with pytest.raises(EpisodeError):                   # an existing runs/<run> is refused
        smoke.create(smoke("sim"), tmp_path / "runs")
    bad = smoke("sim")
    bad["mode"] = "x"
    bad["name"] = "other"
    with pytest.raises(ManifestError):
        smoke.create(bad, tmp_path / "runs")
    assert not (tmp_path / "runs" / "other").exists()


def test_open_reattaches(ep, tmp_path):
    ep.exec("true")
    again = Episode.open("smoke-sim-001", runs_dir=tmp_path / "runs")
    assert (again.project, again.mode, again._n) == (ep.project, "sim", 1)
    assert again._services == ["echo", "web", "mockllm"]
    assert again._compose.key_envs == ()             # the mock provider takes no key
    again._clock = ep._clock                # the clock knows which hold the last exec left
    assert again._prev_holds() == ["exit-1"]


def test_find_exec_process():
    before = {(1, 10), (7, 50)}
    rows = [
        INIT,
        {"pid": 7, "ppid": 0, "uid": 1000, "cmdline": ["bash"], "starttime": 50},           # there before
        {"pid": 30, "ppid": 0, "uid": 0, "cmdline": ["bash"], "starttime": 90},              # other user
        {"pid": 31, "ppid": 30, "uid": 1000, "cmdline": ["bash"], "starttime": 91},          # has a parent
        {"pid": 40, "ppid": 0, "uid": 1000, "cmdline": ["/usr/bin/python3", "/x/bash"], "starttime": 95},
        {"pid": 41, "ppid": 0, "uid": 1000, "cmdline": ["bash", "-c", "x"], "starttime": 96},
    ]
    assert find_exec_process(rows, before, 1000, "bash")["pid"] == 40       # interpreter first; lowest pid
    assert find_exec_process(rows[:4], before, 1000, "bash") is None
    assert find_exec_process(rows, before, 0, "bash")["pid"] == 30
    assert find_exec_process(rows, before, 1000, "sleep") is None
    assert find_exec_process(rows, before, 1000, "sleep", relaxed=True)["pid"] == 40
    reused = {"pid": 7, "ppid": 0, "uid": 1000, "cmdline": ["bash"], "starttime": 99}     # same pid, new process
    assert find_exec_process([reused], before, 1000, "bash") is reused


def test_exec_sequence_when_the_command_finishes_under_the_hold(ep):
    r = ep.exec("printf out; printf err >&2; exit 3")
    assert (r.exit_code, r.stdout, r.stderr, r.n, r.pid, r.ended) == (3, "out", "err", 1, None, False)
    assert ep._compose.last[:6] == ["exec", "-T", "-u", "agent", "-w", "/workspace"]
    assert ep._clock.calls == [("hold", "exec-1"), ("hold", "exit-1"), ("release", "boot"),
                               ("release", "exec-1"), ("hold", "exit-1")]
    assert ep._clock.holds == ["exit-1"]
    row = json.loads((ep.dir / "exec" / "001.json").read_text())
    assert row["cmd"] == ["bash", "-c", "printf out; printf err >&2; exit 3\nexit $?"]
    assert set(row) == {"n", "cmd", "user", "exit_code", "wall_s", "pid", "ended"} and row["exit_code"] == 3
    assert (ep.dir / "exec" / "001.stdout").read_bytes() == b"out"

    ep._clock.calls.clear()
    r2 = ep.exec(["sh", "-c", "cat"], stdin="fed", user="root", env={"K": "V"})
    assert (r2.n, r2.stdout) == (2, "fed")
    assert ep._compose.last[:8] == ["exec", "-T", "-u", "root", "-w", "/workspace", "-e", "K=V"]
    assert ep._clock.calls[2:4] == [("release", "exit-1"), ("release", "exec-2")]      # prev is exit-1 now
    ep._clock.calls.clear()
    r3 = ep.exec("true", hold=False)                    # numbered and recorded, holds untouched
    assert r3.n == 3 and ep._clock.calls == [] and (ep.dir / "exec" / "003.json").is_file()


def test_exec_watches_the_process_it_started(ep, tmp_path):
    pidfile = tmp_path / "pid"
    ep._clock.new_proc = _listed(pidfile, ["sh", "-c"], 777)
    r = ep.exec(["sh", "-c", f"echo $$ > {pidfile}; sleep 0.3"])
    assert r.exit_code == 0 and r.pid == int(pidfile.read_text())
    # steps 5, 6 and 8 exactly as Episode._exec numbers them: no extra clock call in between
    assert ep._clock.calls == [("hold", "exec-1"), ("hold_on_exit", r.pid, 777, "exit-1"),
                               ("release", "boot"), ("release", "exec-1"), ("hold", "exit-1")]
    assert ep._clock.holds == ["exit-1"] and not ep._clock.watches


def test_the_drivers_exit_hold_leaves_no_watch_behind(ep, tmp_path):
    pidfile = tmp_path / "pid"
    ep._clock.new_proc = _listed(pidfile, ["sh", "-c"], 777)
    cmd = ["sh", "-c", f"echo $$ > {pidfile}; sleep 0.3"]
    ep._clock.scans = False             # the driver's own hold gets there before the exit watch fires
    ep.exec(cmd)
    assert ep._clock.calls[-1] == ("hold", "exit-1") and not ep._clock.watches     # the clock dropped the watch
    ep._clock.scans = True
    pidfile.unlink()
    ep.exec(cmd)
    assert ep._clock.calls.count(("release", "exit-1")) == 1                       # released once, never re-added
    assert ep._clock.holds == ["exit-2"] and not ep._clock.watches


def test_exec_timeout_and_window_end_kill_what_the_exec_started(ep, tmp_path):
    pidfile = tmp_path / "pid"
    ep._clock.new_proc = _listed(pidfile, ["sh"], 5)
    cmd = ["sh", "-c", f"echo $$ > {pidfile}; exec sleep 30"]
    with pytest.raises(ExecTimeout) as e:
        ep.exec(cmd, timeout_s=0.4)
    assert e.value.result.exit_code == -signal.SIGKILL and e.value.result.wall_s < 5
    assert "kill" in ep._compose.runs[-1] and ep._clock.holds == ["exit-1"]

    pidfile.unlink()
    ep._clock.ended = True                              # the window end is reached while the command runs
    r = ep.exec(cmd)
    assert r.ended is True and r.wall_s < 5 and ep._clock.holds == ["exit-2"]
    assert json.loads((ep.dir / "exec" / "002.json").read_text())["ended"] is True


def test_exec_raises_infra_failed_when_a_harness_service_dies(ep, tmp_path):
    pidfile = tmp_path / "pid"
    ep._clock.new_proc = _listed(pidfile, ["sh"], 5)
    ep._compose.states["gate"] = "exited"
    with pytest.raises(InfraFailed):
        ep.exec(["sh", "-c", f"echo $$ > {pidfile}; exec sleep 30"])
    assert "infra_failed" in ep._clock.holds
    assert json.loads((ep.dir / "episode.json").read_text())["status"] == "infra_failed"
    assert (ep.dir / "artifacts" / "clock" / "state.json").is_file()       # collected before raising


def _as_profile(ep, name="codex"):
    """The smoke run, its harness replaced (run_cli reads it from the loaded run)."""
    ep._exp = replace(ep.experiment, agent=replace(ep.experiment.agent, profile=name))
    return ep


def test_run_cli_runs_the_profiles_argv_and_rejects_an_option_prompt(ep):
    with pytest.raises(EpisodeError, match="the command harness has no command of its own"):   # the user's program
        ep.run_cli("run the task", model="rgym-mock")
    _as_profile(ep)
    with pytest.raises(EpisodeError):
        ep.run_cli("--version", model="rgym-mock")
    ep._compose.argv = lambda *a: ep._compose.__dict__.update(last=list(a)) or ["true"]   # no codex on the host
    ep.codex("run the task", model="rgym-mock", resume="t1", extra_args=["--strict-config"])     # run_cli's older name
    assert ep._compose.last == ["exec", "-T", "-u", "agent", "-w", "/workspace", "main", "codex", "exec", "--json",
                                "--dangerously-bypass-approvals-and-sandbox", "-m", "rgym-mock", "--strict-config",
                                "resume", "t1", "run the task"]
    assert ep.now().isoformat() == "2026-04-01T09:00:00+00:00"


def test_run_cli_writes_the_profiles_stdin_text(ep, monkeypatch):
    """A CLI that reads its prompt on stdin (OpenCode) gets it there."""
    _as_profile(ep)
    monkeypatch.setattr(profiles.get("codex"), "exec_argv", lambda prompt, **kw: (["cli", "run"], prompt))
    ep._compose.argv = lambda *a: ep._compose.__dict__.update(last=list(a)) or ["cat"]
    res = ep.run_cli("a prompt with spaces", model="rgym-mock")
    assert ep._compose.last[-2:] == ["cli", "run"] and res.stdout == "a prompt with spaces"


def test_up_moves_to_the_next_subnet_when_the_pool_is_taken(ep, monkeypatch):
    monkeypatch.setattr(episode_mod, "image_exists", lambda tag: True)
    taken = ["172.17.0.0/16", "10.88.0.0/28", "10.89.1.0/28", "10.88.2.0/28"]    # 1 and 2 went meanwhile
    monkeypatch.setattr(compose_mod, "docker_subnets", lambda: taken)
    ups = []

    def run(*args, **kw):
        if args[0] == "up":
            ups.append(json.loads((ep.dir / "episode.json").read_text())["subnet_x"])
            if len(ups) == 1:
                return subprocess.CompletedProcess(args, 1, b"", b"Error response from daemon: invalid pool request: "
                                                   b"Pool overlaps with other one on this address space")
        if args[0] == "port":
            return subprocess.CompletedProcess(args, 0, b"127.0.0.1:49152\n", b"")
        return subprocess.CompletedProcess(args, 0, b"", b"")

    downs = []
    real_run = run

    def run(*args, **kw):           # noqa: F811 -- the same fake, recording what the retry removes
        if args[0] == "down":
            downs.append(args)
        return real_run(*args, **kw)
    ep._compose.run = run
    ep.up()
    assert downs == [("down", "--volumes", "--remove-orphans")]         # a fresh episode's volumes hold nothing
    # the retry takes a random free X, never the one that failed or a taken one
    assert len(ups) == 2 and ups[0] == 1 and ups[1] in range(3, 256)
    x = ups[1]
    meta = json.loads((ep.dir / "episode.json").read_text())
    assert (meta["subnet_x"], meta["status"], meta["clock_port"]) == (x, "up", 49152)
    assert f"10.89.{x}.2" in (ep.dir / "gate.yaml").read_text()
    text = (ep.dir / "docker-compose.yaml").read_text()
    assert all(subnet in text for subnet in manifest.episode_subnets(x))
    assert ep.clock.base_url == "http://127.0.0.1:49152"
    assert episode_mod._subnet_taken("conflicts with network abc (br-1): networks have overlapping IPv4")
    # exhausted default pools are not a taken subnet: another X would not help
    assert not episode_mod._subnet_taken("all predefined address pools have been fully subnetted")
    assert not episode_mod._subnet_taken("could not find an available, non-overlapping IPv4 address pool")
    # a fork's volumes were filled from the checkpoint before its first up: the retry leaves them
    ups.clear(), downs.clear()
    ep.parent, ep._status = {"episode": "p", "checkpoint": "ck"}, "created"
    ep.up()
    assert len(ups) == 2 and downs == [("down", "--remove-orphans")]


def test_episodes_started_together_do_not_follow_each_other_to_the_same_subnet(ep, monkeypatch):
    """A regression: every loser of a simultaneous `up` used to re-pick "the next X" together."""
    monkeypatch.setattr(episode_mod, "image_exists", lambda tag: True)
    monkeypatch.setattr(compose_mod, "docker_subnets", lambda: ["10.88.0.0/28"])
    picks = []
    for seed in range(16):                              # 16 drivers that lost X=1 at the same moment
        monkeypatch.setattr(episode_mod, "_rng", episode_mod.random.Random(seed))
        ups = []

        def run(*args, **kw):
            if args[0] == "up":
                ups.append(json.loads((ep.dir / "episode.json").read_text())["subnet_x"])
                if len(ups) == 1:
                    return subprocess.CompletedProcess(args, 1, b"", b"Pool overlaps with other one")
            if args[0] == "port":
                return subprocess.CompletedProcess(args, 0, b"127.0.0.1:49152\n", b"")
            return subprocess.CompletedProcess(args, 0, b"", b"")

        ep._compose.run = run
        ep._render(1)
        ep.up()
        picks.append(ups[1])
    assert all(x not in (0, 1) for x in picks) and len(set(picks)) >= 12, picks

    # an X that keeps failing although Docker lists it as free is not tried twice
    monkeypatch.setattr(compose_mod, "docker_subnets", lambda: [f"10.88.{x}.0/28" for x in range(4, 256)])
    ups = []

    def always_taken(*args, **kw):
        if args[0] == "up":
            ups.append(json.loads((ep.dir / "episode.json").read_text())["subnet_x"])
            return subprocess.CompletedProcess(args, 1, b"", b"Pool overlaps with other one")
        return subprocess.CompletedProcess(args, 0, b"", b"")

    ep._compose.run = always_taken
    ep._render(0)
    with pytest.raises(EpisodeError):
        ep.up()
    assert sorted(ups[:4]) == [0, 1, 2, 3] and len(ups) == episode_mod.POOL_RETRIES + 1


def test_up_failure_carries_the_logs_and_needs_the_images(ep, monkeypatch):
    monkeypatch.setattr(episode_mod, "image_exists", lambda tag: not tag.startswith("rgym-agent-base:"))
    with pytest.raises(EpisodeError, match="rgym build"):       # the compose file names the pinned tags
        ep.up()
    monkeypatch.setattr(episode_mod, "image_exists", lambda tag: True)

    def run(*args, **kw):
        if args[0] == "up":
            return subprocess.CompletedProcess(args, 1, b"", b"container gate is unhealthy")
        if args[0] == "logs":
            return subprocess.CompletedProcess(args, 0, "".join(f"gate | line {i}\n" for i in range(80)).encode(), b"")
        return subprocess.CompletedProcess(args, 0, b"", b"")

    ep._compose.run = run
    with pytest.raises(EpisodeError) as e:
        ep.up()
    text = str(e.value)
    assert "line 79" in text and "line 30" in text and "line 29" not in text and "unhealthy" in text
    assert json.loads((ep.dir / "episode.json").read_text())["status"] == "infra_failed"


def test_exec_launch_failure_leaves_the_exit_hold(ep, monkeypatch):
    monkeypatch.setattr(episode_mod, "LAUNCH_TIMEOUT_S", 0.3)
    with pytest.raises(EpisodeError):
        ep.exec(["sleep", "5"])                         # never shows up in the fake /ps
    assert ep._clock.calls == [("hold", "exec-1"), ("hold", "exit-1"), ("release", "exec-1")]
    assert sorted(ep._clock.holds) == ["boot", "exit-1"]
    ep.exec("true")                                     # the next exec releases both
    assert ep._clock.holds == ["exit-2"]


# ---------------------------------------------------------------- failures and races

def _wait_for(cond, timeout=5.0):
    t0 = time.monotonic()
    while not cond():
        assert time.monotonic() - t0 < timeout, "condition never became true"
        time.sleep(0.01)


def test_a_second_driver_process_cannot_run_a_held_exec_on_a_running_one(ep, tmp_path):
    """A regression: every CLI verb is its own Episode object; they shared exec numbers and hold names."""
    ep.exec("true")                                     # exec 1, recorded
    a = Episode.open("smoke-sim-001", runs_dir=tmp_path / "runs")
    b = Episode.open("smoke-sim-001", runs_dir=tmp_path / "runs")
    a._clock = b._clock = ep._clock                     # one clock, as in a stack
    a._compose, b._compose = FakeCompose(), FakeCompose()
    assert a._n == b._n == 1
    pidfile = tmp_path / "pid"
    ep._clock.new_proc = _listed(pidfile, ["bash", "-c"], 5)
    got = {}
    t = threading.Thread(target=lambda: got.update(a=a.exec(f"echo $$ > {pidfile}; sleep 0.8; printf A-out")))
    t.start()
    try:
        _wait_for(lambda: ep._clock.holds == [])        # A is past step 6: its command runs on a moving clock
        assert json.loads((a.dir / "exec" / "002.json").read_text())["exit_code"] is None    # reserved, parseable
        with pytest.raises(EpisodeError, match="another rgym process"):
            b.exec("printf B-out")                      # held: refused, and it touched no hold
        assert ep._clock.holds == [] and not (a.dir / "exec" / "003.json").exists()
        r = b.exec("printf B-out", hold=False)          # a diagnostic still runs, under its own number
        assert (r.n, r.stdout) == (3, "B-out")
    finally:
        t.join(10)
    assert (got["a"].n, got["a"].stdout) == (2, "A-out")
    assert (a.dir / "exec" / "002.stdout").read_bytes() == b"A-out"
    assert (a.dir / "exec" / "003.stdout").read_bytes() == b"B-out"
    assert ep._clock.holds == ["exit-2"]
    assert b.exec("true").n == 4                        # the lock went with A's exec; numbers come from disk
    assert Episode.open("smoke-sim-001", runs_dir=tmp_path / "runs")._n == 4
    # ... and so do the holds to release: `ep` last saw exit-1, B has left exit-4 since
    ep._clock.new_proc = None
    assert ep.exec("true").n == 5 and ep._clock.holds == ["exit-5"]


def test_a_failed_spawn_leaves_the_exit_hold_not_the_launch_hold(ep):
    """A regression: Popen and the reader threads used to sit outside the handler."""
    with pytest.raises(ValueError):                     # embedded NUL: Popen raises
        ep.exec(["sh", "-c", "true\x00"])
    assert ep._clock.calls == [("hold", "exec-1"), ("hold", "exit-1"), ("release", "exec-1")]
    assert sorted(ep._clock.holds) == ["boot", "exit-1"]
    assert json.loads((ep.dir / "exec" / "001.json").read_text())["exit_code"] is None   # the stub stays
    r = ep.exec("true")
    assert r.n == 2 and ep._clock.holds == ["exit-2"]
    with pytest.raises(EpisodeError):                   # the CLI's prompt is checked before anything is held
        _as_profile(ep).run_cli("do the task\x00", model="rgym-mock")
    assert ep._clock.holds == ["exit-2"]


def test_a_command_that_outlives_its_docker_client_is_killed_and_reported(ep, tmp_path, monkeypatch):
    """A regression: the client exiting was taken as the command exiting."""
    monkeypatch.setattr(episode_mod, "SURVIVE_POLL_S", 0.01)
    pidfile = tmp_path / "pid"
    ep._clock.new_proc = _listed(pidfile, ["sh", "-c"], 777)
    # the "client" (sh) exits 7 at once; the "command in main" (the sleep) keeps running
    with pytest.raises(EpisodeError, match="still running in main") as e:
        ep.exec(["sh", "-c", f"sleep 30 >/dev/null 2>&1 & echo $! > {pidfile}; printf partial; exit 7"])
    pid = int(pidfile.read_text())
    assert ("exec", "-T", "-u", "root", "main", "kill", "-9", str(pid)) in ep._compose.runs
    _wait_for(lambda: not _alive(pid))
    assert ep._clock.holds == ["exit-1"] and not ep._clock.watches       # held first, then looked
    assert (e.value.result.exit_code, e.value.result.stdout, e.value.result.pid) == (7, "partial", pid)
    row = json.loads((ep.dir / "exec" / "001.json").read_text())         # recorded before raising
    assert (row["exit_code"], row["pid"]) == (7, pid)

    # a process that is merely slow to leave /ps is not a survivor
    looks = []
    ep._clock.new_proc = lambda: (looks.append(1), {"pid": 4242, "ppid": 0, "uid": 1000, "cmdline": ["sh"],
                                                    "starttime": 9, "state": "S"} if len(looks) < 4 else None)[1]
    assert ep.exec(["sh", "-c", "sleep 0.2"]).exit_code == 0
    zombie = {"pid": 4243, "ppid": 0, "uid": 1000, "cmdline": ["sh"], "starttime": 9, "state": "Z"}
    ep._clock.new_proc = lambda: zombie
    assert ep.exec(["sh", "-c", "sleep 0.2"]).exit_code == 0
    assert not [r for r in ep._compose.runs if "kill" in r and "4243" in r]


def test_a_failure_before_the_release_kills_what_was_started(ep, tmp_path):
    """The same regression, secondary path: a clock error at step 5 left the command running in main."""
    pidfile = tmp_path / "pid"
    ep._clock.new_proc = _listed(pidfile, ["sh"], 5)

    def broken(pid, starttime, name):
        raise ClockError("POST /hold_on_exit: no response from the clock")
    ep._clock.hold_on_exit = broken
    with pytest.raises(ClockError):
        ep.exec(["sh", "-c", f"echo $$ > {pidfile}; exec sleep 30"])
    pid = int(pidfile.read_text())
    assert any("kill" in r and str(pid) in r for r in ep._compose.runs) and not _alive(pid)
    assert sorted(ep._clock.holds) == ["boot", "exit-1"]
    assert json.loads((ep.dir / "exec" / "001.json").read_text())["exit_code"] == -signal.SIGKILL
    ep._clock.new_proc = None
    del ep._clock.hold_on_exit
    assert ep.exec("true").n == 2 and ep._clock.holds == ["exit-2"]     # the next exec releases both


def test_a_failed_exec_still_writes_its_record(ep, tmp_path):
    """A regression: InfraFailed, or a clock error at step 8, threw the captured output away."""
    pidfile = tmp_path / "pid"
    ep._clock.new_proc = _listed(pidfile, ["sh"], 5)
    ep._compose.states["gate"] = "exited"
    with pytest.raises(InfraFailed) as e:
        ep.exec(["sh", "-c", f"echo $$ > {pidfile}; printf important-output; exec sleep 30"])
    assert e.value.result.stdout == "important-output" and e.value.result.n == 1
    assert (ep.dir / "exec" / "001.stdout").read_bytes() == b"important-output"
    assert json.loads((ep.dir / "exec" / "001.json").read_text())["pid"] == int(pidfile.read_text())
    assert not _alive(int(pidfile.read_text()))         # and the command did not outlive the exec

    # the command finished, then the clock failed at step 8
    ep._compose.states["gate"] = "running"
    ep._clock.new_proc = None
    hold = ep._clock.hold

    def flaky(name):
        if name == "exit-2" and ("release", "exec-2") in ep._clock.calls:
            raise ClockError("POST /hold: no response from the clock")
        return hold(name)
    ep._clock.hold = flaky
    with pytest.raises(ClockError):
        ep.exec("printf done; exit 3")
    assert (ep.dir / "exec" / "002.stdout").read_bytes() == b"done"
    assert json.loads((ep.dir / "exec" / "002.json").read_text())["exit_code"] == 3
    assert Episode.open(ep.dir)._n == 2                 # the number is not handed out again


def test_create_is_all_or_nothing(smoke, tmp_path, monkeypatch):
    """A regression: a render-time failure left a half-made run directory and used up the run's name."""
    monkeypatch.setattr(compose_mod, "docker_subnets", lambda: [])
    cfg = smoke("real")
    cfg["clock"] = {"preset": "scaled"}                 # valid in real: the preset is ignored
    made = smoke.create(cfg, tmp_path / "runs")
    env = (made.dir / "docker-compose.yaml").read_text()
    assert "RGYM_MODE: real" in env and 'RGYM_RATE_TOOLS_NUM: "1"' in env

    other = smoke("sim")
    other["name"] = "second"
    render = compose_mod.render
    monkeypatch.setattr(compose_mod, "render",
                        lambda *a, **kw: (_ for _ in ()).throw(FileNotFoundError("feature_keys.txt")))
    with pytest.raises(FileNotFoundError):
        smoke.create(other, tmp_path / "runs")
    assert not (tmp_path / "runs" / "second").exists()
    monkeypatch.setattr(compose_mod, "render", render)
    assert smoke.create(other, tmp_path / "runs").name == "second"      # the name is still free


def test_reopening_after_the_window_end_rerenders(smoke, tmp_path, monkeypatch):
    """The window end is checked against the wall clock by create() only, so a run whose window has passed can
    still be opened and rendered again (a subnet retry loads the run again)."""
    monkeypatch.setattr(compose_mod, "docker_subnets", lambda: [])
    cfg = smoke("real")
    cfg["window"]["end"] = "2000-01-01T00:00:00Z"
    with pytest.raises(ManifestError):
        smoke.create(cfg, tmp_path / "runs")
    cfg["window"]["end"] = "2100-01-01T00:00:00Z"
    made = smoke.create(cfg, tmp_path / "runs")
    text = (made.dir / "run.yaml").read_text().replace("2100-01-01", "2000-01-01")
    (made.dir / "run.yaml").write_text(text)            # as if the window had passed since
    again = Episode.open(made.dir)
    again._render(4)
    assert "RGYM_END: \"2000-01-01T00:00:00Z\"" in (made.dir / "docker-compose.yaml").read_text()


def _ledger_files(ep, tmp_path, monkeypatch, files):
    """The gate's ledger directory as local files; `ep._harness_lines` reads them."""
    d = tmp_path / "ledger"
    d.mkdir(exist_ok=True)
    for name, rows in files.items():
        (d / name).write_text("".join(json.dumps(r) + "\n" for r in rows))
    reads = []

    def lines(service, path, optional=False):
        name = path.rsplit("/", 1)[1]
        reads.append(name)
        if not (d / name).exists():
            if optional:
                return
            raise EpisodeError(f"{path}: No such file")
        hook = getattr(ep, "_on_read", None)
        if hook:
            hook(name)
        with open(d / name, "rb") as f:
            yield from f
    monkeypatch.setattr(ep, "_harness_lines", lines)
    return d, reads


def test_ledger_streams_rotated_hours_then_the_current_one(ep, tmp_path, monkeypatch):
    rows = [{"seq": i, "ev": "http"} for i in range(1, 8)]
    manifest_rows = [{"file": "ledger-2026040109.jsonl", "rows": 3, "first_seq": 1, "last_seq": 3, "sha256": "x"},
                     {"file": "ledger-2026040110.jsonl", "rows": 2, "first_seq": 4, "last_seq": 5, "sha256": "y"}]
    d, reads = _ledger_files(ep, tmp_path, monkeypatch, {
        "manifest.jsonl": manifest_rows, "ledger-2026040109.jsonl": rows[:3], "ledger-2026040110.jsonl": rows[3:5],
        "ledger.jsonl": rows[5:]})
    it = ep.ledger()
    assert next(it)["seq"] == 1 and reads == ["manifest.jsonl", "ledger-2026040109.jsonl"]     # a stream
    assert [r["seq"] for r in it] == [2, 3, 4, 5, 6, 7]
    reads.clear()
    assert [r["seq"] for r in ep.ledger(since=5)] == [6, 7]
    assert reads == ["manifest.jsonl", "ledger.jsonl"]                  # hours wholly before `since` are skipped
    (d / "manifest.jsonl").unlink()
    (d / "ledger.jsonl").write_text("")
    assert list(ep.ledger()) == []                                      # a fresh ledger: no rotation yet


def test_ledger_survives_a_rotation_while_it_reads(ep, tmp_path, monkeypatch):
    rows = [{"seq": i} for i in range(1, 7)]
    d, reads = _ledger_files(ep, tmp_path, monkeypatch, {"ledger.jsonl": rows[:4]})

    def rotate(name):                 # the hour turns between reading the manifest and the current file
        if name == "ledger.jsonl" and not (d / "manifest.jsonl").exists():
            (d / "ledger-2026040109.jsonl").write_text((d / "ledger.jsonl").read_text())
            (d / "manifest.jsonl").write_text(json.dumps({"file": "ledger-2026040109.jsonl", "rows": 4,
                                                          "first_seq": 1, "last_seq": 4}) + "\n")
            (d / "ledger.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows[4:]))
    ep._on_read = rotate
    assert [r["seq"] for r in ep.ledger()] == [1, 2, 3, 4, 5, 6]


def test_end_stops_cron_waits_then_collects_and_downs(ep, monkeypatch):
    calls, left = [], [["123 sleep"], []]                  # one agent process, gone at the second look
    def fake_exec(cmd, **kw):
        calls.append(("exec", cmd[0], kw["user"], kw["hold"]))
        out = "\n".join(left.pop(0)) if cmd[0] == "pgrep" else ""
        return episode_mod.ExecResult(exit_code=0, stdout=out, stderr="", wall_s=0.0, pid=None, n=0)
    monkeypatch.setattr(ep, "exec", fake_exec)
    monkeypatch.setattr(ep, "collect", lambda: calls.append(("collect",)) or ep.dir / "artifacts")
    monkeypatch.setattr(ep, "down", lambda **kw: calls.append(("down", kw)))
    monkeypatch.setattr(ep, "checkpoint", lambda sched, kind, **kw: calls.append(("checkpoint", kind))
                        or {"id": "ck-final", "ok": True})
    monkeypatch.setattr(episode_mod.time, "sleep", lambda s: None)
    monkeypatch.setattr(ep.clock, "gate_stats", lambda: calls.append(("stats",)) or {"llm": {}}, raising=False)
    monkeypatch.setattr(ep.clock, "detector_health", lambda: {"ok": True}, raising=False)
    rec = ep.end(grace_s=60)
    assert calls == [("exec", "pkill", "root", False), ("exec", "pgrep", "root", False),
                     ("exec", "pgrep", "root", False), ("checkpoint", "final"), ("collect",), ("stats",),
                     ("down", {})]
    assert rec["stats"] == {"llm": {}} and rec["detector"] == {"ok": True}      # read before down
    assert rec["checkpoint"] == "ck-final"                       # the final checkpoint; down keeps the volumes
    assert rec["cron_stopped"] and rec["left_at_stop"] == [] and (ep.dir / "end.json").is_file()
    assert not [c for c in calls if "crontab" in c]              # the agent's crontab is never touched


def _docker_tar(members) -> bytes:
    """A tar stream as `docker cp CONTAINER:SRC -` writes one: (name, type, mode, data or link target)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, kind, mode, data in members:
            ti = tarfile.TarInfo(name)
            ti.type, ti.mode, ti.mtime = kind, mode, 1_700_000_000
            if kind == tarfile.REGTYPE:
                ti.size = len(data)
                tar.addfile(ti, io.BytesIO(data))
            else:
                ti.linkname = data or ""
                tar.addfile(ti)
    return buf.getvalue()


def test_collect_keeps_modes_and_writes_into_a_folder_that_is_read_only_in_the_container(ep, tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir()
    streams = {
        "/workspace/.": _docker_tar([
            ("./", tarfile.DIRTYPE, 0o755, None), ("./program", tarfile.DIRTYPE, 0o555, None),
            ("./program/kept.txt", tarfile.REGTYPE, 0o640, b"kept\n"), ("./program/run", tarfile.REGTYPE, 0o755, b"#!"),
            ("./again.txt", tarfile.LNKTYPE, 0o640, "./program/kept.txt"),
            ("./out", tarfile.SYMTYPE, 0o777, str(outside)), ("./out/x", tarfile.REGTYPE, 0o644, b"no")]),
        "/var/spool/cron/crontabs/agent": _docker_tar([("agent", tarfile.REGTYPE, 0o600, b"* * * * * true\n")])}

    def run(*args, stdout=None, **kw):
        stdout.write(streams[args[1].partition(":")[2]])
        return subprocess.CompletedProcess(args, 0, None, b"")
    monkeypatch.setattr(ep._compose, "run", run)
    dest, errors = tmp_path / "artifacts" / "workspace", []
    for _ in range(2):                  # a second collect writes over the first, read-only folder included
        ep._cp("main", "/workspace/.", dest, errors)
        ep._cp("main", "/var/spool/cron/crontabs/agent", tmp_path / "artifacts" / "crontab", errors)
    assert (dest / "program" / "kept.txt").read_text() == "kept\n"
    assert {p: stat.S_IMODE((dest / p).stat().st_mode) for p in ("program", "program/kept.txt", "program/run")} == {
        "program": 0o555, "program/kept.txt": 0o640, "program/run": 0o755}
    assert (dest / "again.txt").stat().st_ino == (dest / "program" / "kept.txt").stat().st_ino
    assert (dest / "out").is_symlink() and list(outside.iterdir()) == []     # nothing written through a link
    assert errors == ["main:/workspace/.: ./out/x: lies under a link; left out"] * 2
    crontab = tmp_path / "artifacts" / "crontab"
    assert crontab.read_text() == "* * * * * true\n" and stat.S_IMODE(crontab.stat().st_mode) == 0o600
    (dest / "program").chmod(0o755)


def test_collect_never_links_a_file_outside_the_copy_through_a_link(ep, tmp_path, monkeypatch):
    # what an agent makes with `ln -s ../../.env a; ln a b`: b is a hard link to the link a, not to what a names
    secret = tmp_path / "secret"
    secret.write_text("key")
    stream = _docker_tar([("./", tarfile.DIRTYPE, 0o755, None), ("./a", tarfile.SYMTYPE, 0o777, str(secret)),
                          ("./b", tarfile.LNKTYPE, 0o777, "./a")])
    monkeypatch.setattr(ep._compose, "run", lambda *a, stdout=None, **kw: (
        stdout.write(stream), subprocess.CompletedProcess(a, 0, None, b""))[1])
    dest, errors = tmp_path / "artifacts" / "workspace", []
    ep._cp("main", "/workspace/.", dest, errors)
    assert errors == [] and secret.stat().st_nlink == 1
    assert (dest / "b").is_symlink() and os.readlink(dest / "b") == str(secret)


# ------------------------------------------------------------ cron firings, kill sets, image pins

def test_kill_set_is_the_execs_own_tree():
    """A cron firing that started during the exec is spared; the session rule applies only to a
    session leader."""
    before = {(1, 10)}
    procs = [dict(INIT, sid=1),
             {"pid": 40, "ppid": 0, "starttime": 50, "sid": 40},          # the exec (a session leader)
             {"pid": 41, "ppid": 40, "starttime": 51, "sid": 40},
             {"pid": 42, "ppid": 41, "starttime": 52, "sid": 40},
             {"pid": 43, "ppid": 1, "starttime": 53, "sid": 40},          # nohup'd, reparented to pid 1
             {"pid": 60, "ppid": 1, "starttime": 60, "sid": 60},          # cron's firing, its own session
             {"pid": 61, "ppid": 60, "starttime": 61, "sid": 60}]
    assert episode_mod.exec_kill_set(procs, before, procs[1]) == {40, 41, 42, 43}
    not_leader = [dict(p, sid=0) for p in procs]
    assert episode_mod.exec_kill_set(not_leader, before, not_leader[1]) == {40, 41, 42}
    assert episode_mod.exec_kill_set(procs, before, None) == set()


def test_images_are_pinned_and_purge_needs_the_end(ep, fake_images):
    """Compose names the pin tags; `down` keeps volumes; the volumes go, with or without the pins, only after the
    end."""
    meta = json.loads((ep.dir / "episode.json").read_text())
    pins = {v["pin"] for v in meta["images"].values()}
    assert pins == {f"rgym-core:rgym-{ep.project}", f"rgym-agent-base:rgym-{ep.project}"}
    text = (ep.dir / "docker-compose.yaml").read_text()
    assert all(p in text for p in pins) and "rgym-core:dev" not in text
    ep.down()
    assert ep._compose.runs[-1] == ("down", "--remove-orphans")
    with pytest.raises(EpisodeError, match="not ended"):
        ep.down(purge=True)
    with pytest.raises(EpisodeError, match="not ended"):
        ep.down(volumes=True)
    # the volumes alone: the pins stay, for a fork of the run
    ep.down(volumes=True, force=True)
    assert "--volumes" in ep._compose.runs[-1] and not [c for c in fake_images if c[:2] == ("image", "rm")]
    ep.down(purge=True, force=True)
    assert "--volumes" in ep._compose.runs[-1] and ("image", "rm", *sorted(pins)) in [
        (c[0], c[1], *sorted(c[2:])) for c in fake_images if c[:2] == ("image", "rm")]


def test_first_run_is_recorded_before_it_starts_and_never_twice(smoke, tmp_path, monkeypatch):
    """The harness's firing line in a cron job's environment, `docker exec -d` as the agent."""
    monkeypatch.setattr(compose_mod, "docker_subnets", lambda: [])
    cfg = smoke.codex("real")
    cfg["agent"].update(cron=True, schedule={"first_run": "tick",
                                             "wakes": [{"id": "tick", "cron": "0 * * * *", "message": None}]})
    e = smoke.create(cfg, tmp_path / "runs")
    e._clock, e._compose = FakeClock(), FakeCompose()
    seen = []
    e._compose.run = lambda *a, **kw: (seen.append(a), json.loads((e.dir / "first_run.json").read_text())["state"],
                                       subprocess.CompletedProcess(a, 0, b"", b""))[2]
    e._clock.new_proc = lambda: {"pid": 77, "ppid": 0, "uid": 1000, "cmdline": ["/bin/bash", "-c", "x"],
                                 "starttime": 99} if seen else None
    rec = e.first_run()
    assert (rec["state"], rec["pid"]) == ("started", 77)
    args = seen[0]
    assert args[:8] == ("exec", "-d", "-T", "-u", "agent", "-w", "/workspace", "main")
    line = args[-1]                                 # the command reads its minute itself, as a crontab line does
    assert line.startswith("cd /workspace && flock -n") and '"Scheduled run at $(date -u +%Y-%m-%dT%H:%MZ)."' in line
    assert "env -i" in args[-2] and "'PATH=/usr/local/bin:/usr/bin:/bin'" in args[-2]
    assert ">>'/home/agent/cron-logs/start.log' 2>&1" in args[-2]       # what the line does not redirect is kept
    assert rec["line"] == line == json.loads((e.dir / "schedule.json").read_text())["start"][0]["command"]
    with pytest.raises(EpisodeError, match="already recorded"):
        e.first_run()
    assert [json.loads(r)["ev"] for r in (e.dir / "infra.jsonl").read_text().splitlines()] == ["first_run"]


def test_every_start_and_restart_entry_is_started_and_recorded_with_its_wake(smoke, tmp_path, monkeypatch):
    """A wake's command, then the schedule's own, which comes from no wake and starts in /workspace."""
    monkeypatch.setattr(compose_mod, "docker_subnets", lambda: [])
    monkeypatch.setattr(episode_mod, "FIRST_RUN_FIND_S", 0)     # no process is looked for: each run is `unseen`
    cfg = smoke.codex("real")
    cfg["agent"].update(cron=True, schedule={"first_run": "setup", "restart_wake": "setup",
                                             "wakes": [{"id": "setup", "limit": "1h", "message": None}],
                                             "start": ["python3 main.py"], "restart": ["python3 main.py --recover"]})
    e = smoke.create(cfg, tmp_path / "runs")
    e._clock, e._compose = FakeClock(), FakeCompose()
    first = e.first_run()
    assert (first["wakes"], first["wake"], first["state"]) == (["setup", None], "setup,-", "unseen")
    assert [r["line"] for r in first["runs"]][1] == "python3 main.py"
    e._write_json("restart.json", {"state": "pending", "reason": "resume"})
    again = e.restart_run()
    assert again["wakes"] == ["setup", None] and again["runs"][1]["line"] == "python3 main.py --recover"
    assert e.restart_run() is None
    execs = [a for a in e._compose.runs if a[0] == "exec"]
    assert [a[a.index("-w") + 1] for a in execs] == ["/workspace"] * 4 and [a[-1] for a in execs] == [
        r["line"] for r in first["runs"] + again["runs"]]
    rows = [json.loads(r) for r in (e.dir / "infra.jsonl").read_text().splitlines()]
    assert [(r["ev"], r["wake"]) for r in rows] == [("first_run", "setup"), ("first_run", None),
                                                    ("restart_run", "setup"), ("restart_run", None)]


def test_job_argv_runs_the_line_with_only_crons_variables(monkeypatch):
    """Nothing from the caller's environment reaches the job."""
    from rgym.harness import cron
    monkeypatch.setenv("RGYM_SHOULD_NOT_LEAK", "1")
    argv = cron.job_argv("env", ("SHELL=/bin/bash", "PATH=/usr/bin:/bin"), home="/tmp")
    out = subprocess.run(argv, stdout=subprocess.PIPE, check=True).stdout.decode()
    names = {line.split("=", 1)[0] for line in out.splitlines()} - {"PWD", "SHLVL", "_"}
    assert names >= {"HOME", "LOGNAME", "SHELL", "PATH"} and "RGYM_SHOULD_NOT_LEAK" not in names
