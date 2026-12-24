"""`rgym bash` through `main([...])` (src/rgym/driver/shell.py, src/rgym/driver/cli.py `_cmd_bash`): the run it
makes for a world and for a task, the command lines it would run and their order, what the clock is asked, where the
runner's lines go, and what each way out of the shell does.

No Docker: `docker compose` is a stand-in that keeps each call, the clock is a stand-in that keeps what it is
asked, and the shell is a stand-in whose "session" is a function of the test, run while the shell is open. The
world is the example garden; the task is made up under the test's own folder, with the garden as its environment."""

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from rgym.driver import cli, compose, episode, images, needs, shell, viewer, worldshell
from rgym.driver import grade as grade_mod
from rgym.driver import run as run_mod

GARDEN = Path(__file__).resolve().parents[3] / "examples" / "garden"
SHELL = ["exec", "-u", "agent", "-w", "/workspace", "main", "bash"]


def _until(test, what, seconds=10.0):
    end = time.monotonic() + seconds
    while not test():
        assert time.monotonic() < end, f"timed out waiting for {what}"
        time.sleep(0.01)


class Clock:
    """The clock's client: its holds, whether its window has ended, the container's processes, and every call
    that would change it."""

    def __init__(self):
        self.holds, self.ended, self.asked, self.procs = ["boot"], False, [], []

    def state(self):
        return {"holds": list(self.holds), "ended": self.ended, "v_realtime_ns": 1_772_355_600_000_000_000,
                "v_realtime_iso": "2026-03-01T09:00:00.000000Z"}

    def hold(self, name):
        self.asked.append(("hold", name))
        self.holds.append(name)

    def release(self, name):
        self.asked.append(("release", name))
        if name in self.holds:
            self.holds.remove(name)

    def call(self, method, path, body=None, *, timeout_s=None):
        self.asked.append((path, body))
        return {}

    def gate_stats(self):
        return {}

    def detector_health(self):
        return {}

    def gate_flush(self):
        return {}

    def env_health(self, name):
        return {"ok": True}

    def ps(self, threads=False):
        return [dict(p) for p in self.procs]

    def supports_restore(self):
        return False


class Child:
    """The shell's client. `session(child)` runs in a thread while the shell is open and returns its exit
    status; a terminate ends it with -15, as a signal would."""

    def __init__(self, argv, session):
        self.argv, self.returncode, self.terminated = argv, None, False
        self._done = threading.Event()

        def play():
            status = session(self)
            if self.returncode is None:
                self.returncode = status
            self._done.set()
        threading.Thread(target=play, daemon=True).start()

    def wait(self):
        self._done.wait()
        return self.returncode

    def poll(self):
        return self.returncode if self._done.is_set() else None

    def terminate(self):
        self.terminated = True
        if self.returncode is None:
            self.returncode = -15
        self._done.set()

    kill = terminate


@pytest.fixture
def stack(tmp_path, monkeypatch, fake_images):
    """A machine whose Docker answers and has every image, as stand-ins. `calls` keeps, in order, each
    `docker compose` call, the start of the shell (`shell`, with its command line) and what a test's stand-in
    adds; `session` is what happens while the shell is open, and gives the shell's exit status (default: the
    shell exits at once); `followed(name)` waits until the runner has written a status of the run `name`, by
    which time its loop runs and its signal handlers are in place. A test that runs for more than a minute fails:
    a run that is never closed would otherwise keep it waiting for ever."""
    s = SimpleNamespace(calls=[], clock=Clock(), states={"main": "running", "gate": "running", "clock": "running",
                                                         "detector": "running", "garden": "running"},
                        runs=tmp_path / "runs", children=[], docker=fake_images, on_down=None, on_up=None,
                        on_exec=None, ps_fail=0, prepared=[], lost=[])

    def compose_run(self, *args, **kw):
        s.calls.append(args)
        out = b""
        if args[0] == "up" and s.on_up:
            return s.on_up(*args) or subprocess.CompletedProcess(args, 0, b"", b"")
        if args[0] == "port":
            out = b"127.0.0.1:41234\n"
        elif args[0] == "ps" and s.ps_fail:
            s.ps_fail -= 1
            return subprocess.CompletedProcess(args, 1, b"", b"cannot connect")
        elif args[0] == "ps":
            out = "\n".join(json.dumps({"Service": k, "State": v}) for k, v in s.states.items()).encode()
        elif args[0] == "down" and s.on_down:
            s.on_down()
        elif args[0] == "exec" and s.on_exec:
            s.on_exec(args)
        return subprocess.CompletedProcess(args, 0, out, b"")

    def spawn(argv, env):
        s.calls.append(("shell", *argv[argv.index("exec"):]))
        s.children.append(Child(argv, s.session))
        return s.children[-1]

    def prepare(exp, **kw):
        s.prepared.append(kw)
        return real_prepare(exp, **kw)
    s.followed = lambda name: _until(lambda: (s.runs / name / "status.json").is_file(), f"a status of {name}")
    s.session = lambda child: 0
    real_prepare = needs.prepare
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RGYM_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setenv("RGYM_CONFIG_DIR", str(tmp_path / "user"))
    monkeypatch.setattr(cli.dotenv, "load", lambda: None)
    monkeypatch.setattr(compose.Compose, "run", compose_run)
    monkeypatch.setattr(compose, "docker_subnets", lambda: [])
    monkeypatch.setattr(episode, "ClockClient", lambda url: s.clock)
    monkeypatch.setattr(episode, "docker_problem", lambda: None)
    monkeypatch.setattr(episode, "image_exists", lambda tag: True)
    monkeypatch.setattr(images, "image_exists", lambda tag: True)
    monkeypatch.setattr(viewer, "stop", lambda project, **kw: None)
    monkeypatch.setattr(run_mod, "host_info", lambda: {})
    monkeypatch.setattr(needs, "prepare", prepare)
    monkeypatch.setattr(shell, "has_terminal", lambda: True)
    monkeypatch.setattr(shell, "_tty_state", lambda: None)
    monkeypatch.setattr(shell, "_spawn", spawn)
    monkeypatch.setattr(shell, "_lose_terminal", lambda: s.lost.append(1))     # never pytest's own streams
    monkeypatch.setattr(shell, "POLL_S", 0.02)
    s.bash = lambda *argv: cli.main(["--runs-dir", str(s.runs), "bash", *argv])

    def timed_out(signum, frame):
        raise AssertionError("the test ran for more than a minute: a run that is never closed?")
    old = signal.signal(signal.SIGALRM, timed_out)
    signal.setitimer(signal.ITIMER_REAL, 60)
    yield s
    signal.setitimer(signal.ITIMER_REAL, 0)
    signal.signal(signal.SIGALRM, old)


@pytest.fixture
def task(tmp_path, monkeypatch, stack):
    """The task demo/hand under <tmp_path>/tasks: the garden as its environment, an instruction, a grader, a
    window of one day, daily checkpoints and a pause at the window end by default. The end procedure and the
    grade are stand-ins that add `end` (with its stop request) and `grade` to the stack's calls."""
    d = tmp_path / "tasks" / "demo" / "hand"
    (d / "grader").mkdir(parents=True)
    (d / "grader" / "Dockerfile").write_text("FROM scratch\n")
    (d / "grader" / "grader.yaml").write_text("schema: rgym/grader/v1\n")
    (d / "instruction.md").write_text("Keep the bean alive.\n")
    (d / "task.yaml").write_text(yaml.safe_dump({
        "schema": "rgym/task/v1", "name": "hand", "summary": "Tend one garden bed.",
        "world": {"environments": {"garden": {"use": str(GARDEN / "envs" / "garden")}, "web": {"use": "web"}},
                  "models": []},
        "assets": {"instruction": "instruction.md"}, "grader": {"path": "grader"},
        "variants": {"d1": {"window": {"start": "2026-03-02T00:00:00Z", "end": "+1d"}}},
        "defaults": {"variant": "d1", "checkpoints": {"every": "1d", "at": "00:00Z"},
                     "clock": {"at_end": "pause"}}}, sort_keys=False))

    def end(self, *, grace_s=600.0, wait=False, stop=None, **kw):
        stack.calls.append(("end", grace_s, stop))
        rec = {"checkpoint": "ck-final", "artifacts": str(self.dir / "artifacts")}
        (self.dir / "end.json").write_text(json.dumps({**rec, **({"stop_request": stop} if stop else {})}))
        return rec

    def grade(ep, checkpoint, **kw):
        stack.calls.append(("grade", checkpoint))
        return {"score": 0.5}
    monkeypatch.setattr(episode.Episode, "end", end)
    monkeypatch.setattr(grade_mod, "grade", grade)
    return d


def _names(calls):
    return [c[0] for c in calls]


def test_a_shell_in_the_garden_is_a_run_made_for_it_and_removed_with_it(stack, capsys):
    seen = {}

    def session(child):
        run = stack.runs / "g1"
        stack.followed("g1")
        seen.update(config=yaml.safe_load((run / "run.yaml").read_text()), log=(run / "runner.log").read_text(),
                    status=json.loads((run / "status.json").read_text()), err=capsys.readouterr().err)
        return 3                        # the status of the last command the person ran: not the command's
    stack.session = session
    assert stack.bash("--world", "examples/garden", "--name", "g1") == 0
    # the run: the world, the command harness with nothing to start, no cron, no scheduled checkpoint
    config = seen["config"]
    assert config["world_file"] == str(GARDEN / "world.yaml") and config["checkpoints"] is None
    agent = config["agent"]
    assert (agent["harness"], agent["cron"], agent["schedule"]) == ("command", False, None)
    assert config["window"] == {"start": "2026-03-01T09:00:00Z", "end": None}
    assert config["clock"]["preset"] == "skip-idle"
    assert stack.prepared == [{"grade": False, "yes": False, "image_needs": [], "again": stack.prepared[0]["again"]}]
    # the command lines, in order: the containers, the clock's port, the shell as the agent, and at its exit the
    # containers and the volumes; nothing is run in the container besides (no end procedure, no collect)
    assert stack.calls[0][:3] == ("up", "-d", "--wait") and stack.calls[1] == ("port", "clock", "7000")
    assert stack.calls[2] == ("shell", *SHELL) and stack.calls[-1] == ("down", "--remove-orphans", "--volumes")
    assert not {"exec", "cp", "kill"} & set(_names(stack.calls))
    # the clock: the hold of the start is released, and nothing else is asked of it: no hold, no deadline
    assert stack.clock.asked == [("release", "boot")]
    # the terminal has the three lines before the shell and none of the runner's, which are in its log
    assert seen["err"].splitlines() == [
        "rgym: starting the run's containers (up to 180 s)",
        "rgym: core image ready · environment garden ready · clock 2026-03-01T09:00:00Z (sim, skip-idle)",
        f"rgym: run g1 · runner log {stack.runs / 'g1' / 'runner.log'} · `exit` closes the shell and removes the run"]
    assert "created g1" in seen["log"] and "attached" in seen["log"]
    assert (seen["status"]["phase"], seen["status"]["episode"]) == ("running", "g1")
    # after the shell: nothing stays, the image pins included, and one line says so
    assert not (stack.runs / "g1").exists()
    assert [c[:2] for c in stack.docker if c[:2] == ("image", "rm")] == [("image", "rm")]
    assert "the shell has exited: the run's containers and volumes and its directory" in capsys.readouterr().err


def test_a_shell_builds_the_images_its_run_lacks_after_the_yes(stack, capsys, monkeypatch):
    here, built = {images.CORE_IMAGE}, []

    def docker(argv, cwd=None):         # a stand-in for docker build, which makes the tag it is given
        built.append(argv[argv.index("-t") + 1])
        here.add(built[-1])
        return subprocess.CompletedProcess(argv, 0)
    monkeypatch.setattr(images, "image_exists", lambda tag: tag in here)
    monkeypatch.setattr(needs, "_build", docker)
    assert stack.bash("--world", "examples/garden", "--name", "g0", "--yes") == 0
    assert built == [images.AGENT_BASE_IMAGE] and stack.calls[0][:3] == ("up", "-d", "--wait")
    assert "rgym: building rgym-agent-base" in capsys.readouterr().err


def test_a_world_s_shell_stays_where_its_clock_stops_and_keep_leaves_a_record(stack, capsys):
    def session(child):
        status = stack.runs / "g2" / "status.json"
        stack.clock.ended = True        # the clock reached the end of the window
        _until(lambda: status.is_file() and json.loads(status.read_text())["ended"], "a status at the end")
        time.sleep(0.1)                 # a few more passes of the runner: the shell is still open
        assert not child.terminated and not (stack.runs / "g2" / "end.json").exists()
        return 0
    stack.session = session
    assert stack.bash("--world", str(GARDEN), "--end", "+1d", "--preset", "frozen", "--keep", "--name", "g2") == 0
    err = capsys.readouterr().err
    assert ("clock 2026-03-01T09:00:00Z (sim, frozen) · data until 2026-03-02T09:00:00Z" in err
            and "`exit` closes the shell and keeps the run's record" in err)
    assert stack.clock.asked == [("release", "boot")]       # no deadline at the window's end: nothing to jump to
    # at the exit the record is collected before the containers go; no end procedure ran in the container
    names = _names(stack.calls)
    assert "exec" not in names and names.index("cp") < names.index("down") == len(names) - 1
    run = stack.runs / "g2"
    assert {"end.json", "runner.log", "artifacts", "run.yaml", "status.json"} <= {p.name for p in run.iterdir()}
    assert json.loads((run / "status.json").read_text())["phase"] == "ended"
    assert f"its record is kept in {run}" in err and "rgym: rgym watch g2" in err
    assert cli.main(["--runs-dir", str(stack.runs), "status", "g2"]) == 0
    assert "run g2: ended (sim, frozen)" in capsys.readouterr().out


def test_a_task_s_shell_ends_and_grades_its_run_at_exit_and_is_closed_at_the_window_end(stack, task, capsys):
    stack.session = lambda child: stack.followed("t1") or 0
    assert stack.bash("--task", "demo/hand", "--name", "t1") == 0
    run, err = stack.runs / "t1", capsys.readouterr().err
    config = yaml.safe_load((run / "run.yaml").read_text())
    # the task's run, by hand: nothing to start, no cron, and no scheduled checkpoint although the task has one
    assert (config["task"], config["variant"], config["checkpoints"]) == ("demo/hand", "d1", None)
    agent = config["agent"]
    assert (agent["harness"], agent["cron"], agent["schedule"]) == ("command", False, None)
    assert stack.prepared[0]["grade"] is True and stack.clock.asked == [("release", "boot")]
    assert ("clock 2026-03-02T00:00:00Z (sim, skip-idle) · window end 2026-03-03T00:00:00Z" in err
            and "the instruction is /workspace/AGENTS.md · `exit` ends the run and grades it" in err)
    # at the exit: a stop request, then the end, the grade and the clean-up of the volumes, as `rgym stop` gives
    stop = json.loads((run / "stop.request").read_text())
    assert stop["by"] == "rgym bash"
    names = _names(stack.calls)
    assert names[:3] == ["up", "port", "shell"] and [n for n in names if n not in ("ps", "up", "port", "shell")] == [
        "end", "grade", "down"]
    assert stack.calls[names.index("end")] == ("end", 600.0, stop) and stack.calls[-1][-1] == "--volumes"
    # once the shell has gone the runner's lines are on the terminal too; all of them are in its log
    assert "rgym: the shell has exited: ending the run and grading it" in err
    assert "rgym: stopped · graded: score 0.5" in err and "rgym: rgym watch t1" in err and "created t1" not in err
    log = (run / "runner.log").read_text()
    assert "created t1" in log and "stopped · graded: score 0.5" in log
    assert (run / "end.json").is_file() and json.loads((run / "status.json").read_text())["grade"]["ok"]

    # the window's end comes first: the shell is closed before the end procedure, and no stop is requested; the
    # run is ended there although the task asks for a pause at its end. Docker leaves the shell and its
    # foreground command running in the container when their client goes: they are hung up before the end
    shell_procs = [{"pid": 40, "ppid": 0, "uid": 1000, "cmdline": ["bash"], "comm": "bash", "starttime": 7,
                    "sid": 40, "state": "S"},
                   {"pid": 41, "ppid": 40, "uid": 1000, "cmdline": ["sleep", "3d"], "comm": "sleep", "starttime": 8,
                    "sid": 40, "state": "S"}]

    def session(child):
        stack.clock.procs = shell_procs
        stack.clock.ended = True
        _until(lambda: child.terminated, "the shell to be closed")
    stack.calls.clear()
    stack.session = session
    stack.on_exec = lambda args: "-HUP" in args and stack.clock.procs.clear()
    assert stack.bash("--task", "demo/hand", "--name", "t2", "--no-grade", "--grace", "5") == 0
    err = capsys.readouterr().err
    assert "the run's window ended at 2026-03-03T00:00:00Z: the shell is closed, and the run is ended (" in err
    assert err.splitlines()[3] == ""     # the client was ended mid-line: rgym's lines start on a line of their own
    hup = ("exec", "-T", "-u", "root", "main", "kill", "-HUP", "40", "41")
    assert stack.calls.index(hup) < stack.calls.index(("end", 5.0, None)) and "grade" not in _names(stack.calls)
    assert not (stack.runs / "t2" / "stop.request").exists() and not (stack.runs / "t2" / "pause.json").exists()
    stack.on_exec = None

    # `rgym stop` from another terminal: the runner of the shell carries it out, and closes the shell first
    def session(child):
        stack.followed("t3")
        assert cli.main(["--runs-dir", str(stack.runs), "stop", "t3", "--by", "a neighbour"]) == 0
        _until(lambda: child.terminated, "the shell to be closed")
    stack.calls.clear()
    stack.session, stack.clock.ended = session, False
    assert stack.bash("--task", "demo/hand", "--name", "t3") == 0
    assert "a stop was requested by a neighbour: the shell is closed, and the run is ended and graded" in \
        capsys.readouterr().err
    assert [c[2]["by"] for c in stack.calls if c[0] == "end"] == ["a neighbour"] and "grade" in _names(stack.calls)


def test_what_a_shell_is_refused_for_before_anything_starts(stack, task, capsys, monkeypatch):
    def refused(code, said, *argv):
        assert stack.bash(*argv) == code
        assert said in capsys.readouterr().err, argv
        assert stack.calls == [] and not stack.runs.exists()
    refused(2, "--at, --keep go with --world, not with --task", "--task", "demo/hand", "--keep", "--at",
            "2026-03-02T00:00:00Z")
    refused(2, "--variant goes with --task, not with --world", "--world", "examples/garden", "--variant", "d1")
    refused(2, "--at 'noon'", "--world", "examples/garden", "--at", "noon")
    refused(2, "outside the data of environment garden", "--world", "examples/garden", "--at", "2026-02-01T00:00:00Z")
    refused(2, "no world examples/nowhere", "--world", "examples/nowhere")
    # a world whose data is fetched by day needs an end
    with monkeypatch.context() as m:
        m.setattr(worldshell, "fetched_by_day", lambda envs: ["market.world"])
        refused(2, "world examples/garden fetches market.world by day; say how long the shell may run: --end TIME",
                "--world", "examples/garden")
    # no terminal: said before anything is read
    with monkeypatch.context() as m:
        m.setattr(shell, "has_terminal", lambda: False)
        refused(2, "rgym bash opens an interactive shell", "--world", "examples/nowhere")
    # Docker does not answer; an image is missing: the list has it, and the shell asks before it builds it
    with monkeypatch.context() as m:
        m.setattr(episode, "docker_problem", lambda: "Docker is not reachable: stopped")
        refused(1, "Docker is not reachable: stopped", "--world", "examples/garden")
    with monkeypatch.context() as m:
        m.setattr(images, "image_exists", lambda tag: not tag.startswith("rgym-agent-base"))
        m.setattr(needs, "_ask", lambda question: False)
        refused(1, "image   rgym-agent-base    the agent base image    built here (a few minutes)", "--world",
                "examples/garden")
    # a name that a run has
    (stack.runs / "g1").mkdir(parents=True)
    assert stack.bash("--world", "examples/garden", "--name", "g1") == 2 and stack.calls == []
    assert "a run's name is used once" in capsys.readouterr().err


def test_a_start_that_is_interrupted_or_fails_leaves_nothing_running(stack, capsys, monkeypatch):
    def gone(name):
        return not (stack.runs / name).exists() and ("image", "rm") in [c[:2] for c in stack.docker]

    # Ctrl-C while the containers start: the run is removed, the half-started containers included (exit 130)
    def interrupted(*args):
        os.kill(os.getpid(), signal.SIGINT)
        time.sleep(5)                   # the handler ends the wait
    stack.on_up = interrupted
    assert stack.bash("--world", "examples/garden", "--name", "g1") == 130
    assert stack.calls[-1] == ("down", "--remove-orphans", "--volumes") and "shell" not in _names(stack.calls)
    assert gone("g1") and "interrupted before the shell opened" in capsys.readouterr().err

    # a signal while the run is made: it is made whole, then removed before its containers start
    make_dir = episode._make_run_dir

    def made(*a, **kw):
        os.kill(os.getpid(), signal.SIGTERM)
        return make_dir(*a, **kw)
    stack.calls.clear(), stack.docker.clear()
    with monkeypatch.context() as m:
        m.setattr(episode, "_make_run_dir", made)
        assert stack.bash("--world", "examples/garden", "--name", "g2") == 130
    assert "up" not in _names(stack.calls) and gone("g2")

    # the containers do not start: what stands is removed, and only the directory stays, for up_failed.log
    stack.calls.clear(), stack.docker.clear()
    stack.on_up = lambda *args: subprocess.CompletedProcess(args, 1, b"", b"container main exited (1)")
    assert stack.bash("--world", "examples/garden", "--name", "g3") == 1
    assert (stack.runs / "g3" / "up_failed.log").is_file() and ("image", "rm") in [c[:2] for c in stack.docker]
    assert "docker compose up exited 1" in capsys.readouterr().err


def test_signals_and_a_container_that_stops_under_the_shell(stack, task, capsys, monkeypatch):
    # the terminal goes away (SIGHUP): the shell is closed, and the world's run is removed as at any exit
    def hangup(child):
        stack.followed("g1")
        os.kill(os.getpid(), signal.SIGHUP)
        os.kill(os.getpid(), signal.SIGHUP)     # a terminal may say it twice
        _until(lambda: child.terminated, "the shell to be closed")
    stack.session = hangup
    assert stack.bash("--world", "examples/garden", "--name", "g1") == 0
    assert stack.calls[-1] == ("down", "--remove-orphans", "--volumes") and not (stack.runs / "g1").exists()
    assert stack.lost                   # the streams went to /dev/null: the exit code is the run's, not 120

    # a second interrupt to a world's shell stops the close at once and removes the run at once
    def interrupt(child):
        stack.followed("g2")
        os.kill(os.getpid(), signal.SIGINT)
        _until(lambda: child.terminated, "the shell to be closed")
    downs = []
    stack.session = interrupt
    stack.on_down = lambda: downs.append(1) or (len(downs) == 1 and (os.kill(os.getpid(), signal.SIGINT),
                                                                     time.sleep(0.2)))
    assert stack.bash("--world", "examples/garden", "--name", "g2") == 130
    assert "stopped at once: the run's containers, volumes, image pins and directory" in capsys.readouterr().err
    assert len(downs) == 2 and not (stack.runs / "g2").exists()

    # the agent's container stops under a task's shell: the run cannot be ended, so its containers are stopped
    # with its volumes and the clock's time kept, for `rgym stop` to end it later (exit 1)
    def killed(child):
        stack.followed("t1")
        stack.states["main"] = "exited"
        return 137

    def saved(ep):
        (ep.restore_dir / "clock").mkdir(parents=True, exist_ok=True)
        (ep.restore_dir / "clock" / "state.json").write_text("{}")
        return {}
    monkeypatch.setattr(episode.Episode, "_save_time_state", saved)
    stack.calls.clear()
    stack.session, stack.on_down = killed, None
    assert stack.bash("--task", "demo/hand", "--name", "t1") == 1
    err = capsys.readouterr().err
    assert ("\nrgym: the agent's container stopped under the shell (the shell ended with status 137): the run is not "
            "ended or graded") in err and "`rgym stop t1` brings it back and ends it and grades it" in err
    assert not {"end", "grade"} & set(_names(stack.calls)) and not (stack.runs / "t1" / "stop.request").exists()
    assert stack.calls[-1] == ("down", "--remove-orphans")
    assert json.loads((stack.runs / "t1" / "status.json").read_text())["phase"] == "detached"
    assert cli.main(["--runs-dir", str(stack.runs), "status", "t1"]) == 0
    assert "run t1: stopped" in capsys.readouterr().out
    stack.states["main"] = "running"

    # a problem that has cleared by the exit (one `docker compose ps` that failed) leaves the exit code at 0
    def flaky(child):
        stack.followed("g4")
        stack.ps_fail = 1
        _until(lambda: "docker compose ps failed" in (stack.runs / "g4" / "runner.log").read_text(), "a problem")
        return 0
    stack.session = flaky
    assert stack.bash("--world", "examples/garden", "--name", "g4") == 0

    # the thread that waits for the shell fails: the run is closed all the same
    with monkeypatch.context() as m:
        m.setattr(shell, "_tty_restore", lambda state: 1 / 0)
        stack.session = lambda child: 0
        assert stack.bash("--world", "examples/garden", "--name", "g5") == 0
    assert "the shell's exit could not be handled" in capsys.readouterr().err and not (stack.runs / "g5").exists()
    stack.states["main"] = "exited"
    # under a world's shell the run is removed all the same, and the exit code says that something stopped
    stack.session = lambda child: stack.followed("g3") or 137
    assert stack.bash("--world", "examples/garden", "--name", "g3") == 1
    assert "the agent's container stopped under the shell" in capsys.readouterr().err
    assert not (stack.runs / "g3").exists()


def test_a_container_killed_under_the_shell_is_seen_while_docker_still_says_it_runs(stack, task, capsys, monkeypatch):
    # Docker reports a killed container as running for a moment after the shell's client has returned with 137
    monkeypatch.setattr(shell, "SETTLE_POLL_S", 0.01)
    monkeypatch.setattr(episode.Episode, "_save_time_state", lambda ep: {})

    def killed(name):
        def session(child):
            stack.followed(name)
            threading.Timer(0.2, stack.states.update, kwargs={"main": "exited"}).start()
            return 137
        return session
    stack.session = killed("g1")
    assert stack.bash("--world", "examples/garden", "--name", "g1") == 1
    assert "the agent's container stopped under the shell (the shell ended with status 137)" in \
        capsys.readouterr().err
    stack.states["main"] = "running"
    stack.calls.clear()
    stack.session = killed("t1")
    assert stack.bash("--task", "demo/hand", "--name", "t1") == 1
    assert "the run is not ended or graded" in capsys.readouterr().err
    assert not {"end", "grade"} & set(_names(stack.calls)) and not (stack.runs / "t1" / "stop.request").exists()


@pytest.mark.parametrize("gone_by", ["hangup", "write"])
def test_a_terminal_that_goes_away_leaves_the_exit_code_to_the_command(gone_by, tmp_path):
    # a real terminal that is closed under the process: the process ends with its own code, not Python's 120
    import pty
    child = ("import os, signal, sys\n"
             "from rgym.driver import shell\n"
             "os.read(int(sys.argv[1]), 1)\n"
             + ("shell._Start().on_signal(signal.SIGHUP, None)\n" if gone_by == "hangup" else
                "shell._terminal('rgym: the shell has exited\\n')\n")
             + "print('rgym: a closing line', file=sys.stderr)\n"
             "sys.stdout.write('left for the exit to flush')\n")
    main, sub = pty.openpty()
    r, w = os.pipe()
    p = subprocess.Popen([sys.executable, "-c", child, str(r)], stdin=sub, stdout=sub, stderr=sub, pass_fds=(r,),
                         cwd=tmp_path)
    os.close(sub), os.close(r), os.close(main)          # the terminal goes away, then the child writes to it
    os.write(w, b"x")
    assert p.wait(timeout=30) == 0
