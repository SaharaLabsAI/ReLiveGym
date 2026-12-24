"""`rgym bash`: a shell in the agent's container of a run that is made for it and closed with it.

    task_config(ref, *, cron=False) -> the run config of a shell on a task, as a mapping
    run(config, ...)                -> the exit code: start the run, open the shell, follow the run, close it
    ShellRunner                     -> the runner of such a run (rgym.driver.run.Runner, with what differs)

Two forms (src/rgym/driver/cli.py `_cmd_bash`). `--world W` is a world with no task and no grade; its run config
is the one rgym.driver.worldshell.open_world makes. `--task T` is the run `rgym run T` would make, by hand: the
task's instruction and starting files are in place, and the run is graded when the shell exits. Both run configs
name the `command` harness with no schedule, no scheduled checkpoint and, unless `--cron`, no cron service, so
nothing is started in the agent's container but the shell.

The run is made by the code that makes any run: the command lists what the run needs and does not find, asks,
fetches and builds (rgym.driver.needs.prepare), and Runner.start creates the run and starts its containers. One
line says that the containers are starting, since that can take minutes.

The shell is a child process of this one, `docker compose exec -u agent -w /workspace main bash`, with this
process's terminal: Compose gives the command a terminal of its own in the container when it is started from
one. It is not Episode.exec, which captures a command's output and takes clock holds around it. Once it runs, its
process in the container is found in the clock's process list (rgym.driver.episode.find_exec_process), so that it
can be hung up later.

How the clock treats the shell. The shell and what it starts are ordinary processes of the agent's container, and
rgym takes no clock hold for them: not when the shell starts, not between two commands, not when it exits. The
hold the containers start under is released by the runner when it attaches, about a second after the prompt
appears.
- At its prompt the shell waits for input with no timeout, so it gives the clock nothing to jump to, and the
  clock moves at the preset's rate for programs: one second per wall second under `skip-idle` and
  `instant-model-call`, almost not at all under `frozen`.
- A command that computes moves the clock at that same rate. A command that waits with a timeout (`sleep 3d`, a
  socket timeout) is a due time: once nothing in the container is working and no request is in flight, the
  clock jumps to it, under every preset. So `sleep 3d` returns after one check of the container, and `date`
  then reads three days later.
- A due time that is not the foreground command's is jumped to in the same way while the shell sits at its
  prompt: a background job that sleeps, an environment's event that someone listens for, and cron's wait for the
  next minute. That is why a shell runs without cron unless `--cron`, takes no scheduled checkpoint (the runner
  keeps one as a deadline with the clock), and has a runner that gives the clock no deadline of its own, the
  window's end included (ShellRunner._sim_wait, ._set_stop). A run that another runner follows jumps to its window's
  end when its agent's container is idle; a shell at its prompt would look just as idle.
- Where the window ends, the clock stops. A world's shell stays open there, and a wait past that time does not
  return. A task's run is ended there, also when `rgym continue --at-end pause` asked for a pause: the shell is
  closed first, then the run is ended and graded.

The runner's loop runs in this process's main thread, where it installs its signal handlers; a second thread
waits for the shell's exit. While the shell is open the terminal is the shell's: every line of the runner, and
every message the driver logs, goes to `runner.log` in the run directory (Log). Once the shell has gone, the
same lines also go to the terminal, on a line of their own when the shell's client was ended in the middle of
one. One line before the shell and one after it name that file.

When the shell exits (`exit`, Ctrl-D at the prompt, or its client ending for any reason):
- a world: no end procedure. With `keep`, the record is collected into the run directory, which stays with an
  end.json, for `rgym status` and `rgym watch`; without it nothing stays. Either way the containers, the
  volumes and the image pins are removed (Episode.down with `purge`).
- a task: a stop request is written, and the runner ends the run as `rgym stop` does: the end procedure, the
  grade, the closing lines, the clean-up of the volumes. The run directory and the image pins stay.
- the agent's container is no longer running: a world is removed as above. A task's run cannot be ended then,
  since its end procedure needs that container, so its containers are stopped with its volumes kept and the
  clock's time saved (Episode.down): `rgym stop` brings it back, then ends and grades it. Docker still reports a
  container that was killed as running for a moment after the shell's client has returned, so a client that
  ended on a signal's status is followed by a few more looks before the container is taken to run
  (ShellRunner._agent_stopped).

When rgym ends the shell's client (the window end, `rgym stop` from another terminal, a signal), Docker may leave
the shell running in the container, as it leaves any command whose client has gone. Before the end procedure,
which waits for the agent's processes, the shell and the processes of its terminal session therefore get SIGHUP,
as when a terminal goes away (ShellRunner._hang_up). A line names the agent's processes that the end then waits
for.

Signals. Ctrl-C at the keyboard is the shell's, not rgym's: the terminal is in raw mode while the shell is open,
so the key reaches the foreground command in the container. A signal sent to rgym itself (the terminal going
away is SIGHUP; SIGTERM; SIGINT once the shell has gone) closes the shell, and the run is then closed as above.
A second SIGINT or SIGTERM stops that at once with exit code 130: a world's run is then removed at once (its
containers, volumes, image pins and directory: one Episode.down with `purge`), and a task's run is left as it
is, as `rgym run` leaves a run at a second Ctrl-C. A signal while the run's containers start (before the
runner's loop follows the run) removes the run in the same way, half-started containers included, with exit
code 130. While a run is removed after a signal, the terminal going away changes nothing, and another SIGINT or
SIGTERM stops the removal and leaves what is left, with the command that removes it. Once the terminal has gone
away (SIGHUP, or a write to it that fails), rgym's standard input, output and error point at /dev/null, so the exit
code is the one the run is closed with.

When another container than the agent's stops under the shell, the shell stays open: the runner writes the
problem to runner.log and status.json, and the terminal gets it when the shell exits. A world's shell then ends
with exit code 1 when that container is still down at the shell's exit; a task's run is ended as at any exit, if
its end procedure still can.

A world's run whose containers do not start leaves nothing but its directory, kept for up_failed.log: the
containers and volumes are removed by the failed start (Episode.up), the image pins here.
"""

from __future__ import annotations

import contextlib
import errno
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Iterator, Mapping

from rgym import harness, manifest
from rgym.driver import grade as grade_mod
from rgym.driver.clockclient import ClockError
from rgym.driver.episode import Episode, EpisodeError, _uid_of, find_exec_process, remove_tree
from rgym.driver.run import STOP_REQUEST, Runner, RunError, _iso, _money, _wall_iso

__all__ = ["ShellRunner", "Log", "task_config", "run", "has_terminal", "messages_to", "RUNNER_LOG", "NO_TERMINAL",
           "STOP_BY", "POLL_S"]

RUNNER_LOG = "runner.log"       # in the run directory: the runner's lines while the terminal is the shell's
USER, WORKDIR, SHELL = "agent", "/workspace", ("bash",)
POLL_S = 5.0                    # wall seconds between two looks of a shell's runner at its run
CLOSE_WAIT_S = 10.0             # how long the client of a closed shell gets to go before it is killed
FIND_S, FIND_POLL_S = 10.0, 0.1     # how long, and how often, the shell's process is looked for once it starts
HANGUP_WAIT_S = 5.0             # how long a shell that was hung up gets to go before the end procedure starts
SETTLE_S, SETTLE_POLL_S = 3.0, 0.2  # how long, and how often, Docker is asked again whether the agent's container
                                    # stopped, after a shell's client that ended on a signal's status
STOP_BY = "rgym bash"           # who asks, in the stop request of a task's shell that has exited
SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
NO_TERMINAL = ("rgym bash opens an interactive shell: standard input and standard output must be a terminal. With "
               "no terminal, `rgym debug up` starts a run's containers and `rgym debug exec RUN -- CMD` runs one "
               "command in them")


def has_terminal() -> bool:
    """Whether this process has a terminal to give to a shell: its input and its output are one."""
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


def task_config(ref: str, *, cron: bool = False) -> dict[str, Any]:
    """The run config of a shell on the task `ref` (a name, or a path that starts with ./, ../ or /), for
    rgym.manifest.load_run: the task, the `command` harness with a schedule that starts nothing, no scheduled
    checkpoint, and the cron service only with `cron`. The variant, the preset, the budget and the provider are
    flags of load_run, given with the mapping. Raises ManifestError for a task that is not found."""
    return {"schema": manifest.schema_line("run"), "task_path": str(manifest.find_task(ref).parent),
            "checkpoints": None, "agent": {"harness": harness.COMMAND, "schedule": None, "cron": bool(cron)}}


GONE = (errno.EIO, errno.ENXIO, errno.EPIPE)     # what a write to a terminal that has gone away fails with


def _lose_terminal() -> None:
    """The terminal has gone away: standard input, output and error are pointed at /dev/null, so that what is
    still written goes nowhere instead of failing. Python otherwise ends with exit code 120, not the command's
    own, when what is left in standard output or error cannot be written at exit."""
    try:
        null = os.open(os.devnull, os.O_RDWR)
    except OSError:
        return
    try:
        for fd in (0, 1, 2):
            with contextlib.suppress(OSError):
                os.dup2(null, fd)
    finally:
        os.close(null)


def _terminal(text: str) -> None:
    """Write `text` to the terminal (standard error). A terminal that has gone away ends nothing: the streams
    are then pointed at /dev/null (_lose_terminal)."""
    try:
        sys.stderr.write(text)
        sys.stderr.flush()
    except ValueError:
        pass
    except OSError as e:
        if e.errno in GONE:
            _lose_terminal()


def _spawn(argv: list[str], env: Mapping[str, str]) -> subprocess.Popen:
    """Start the shell's client with this process's terminal: its input, its output and its process group."""
    return subprocess.Popen(argv, env=dict(env))


def _tty_state() -> Any:
    """The terminal's settings as they are before the shell's client changes them, or None with no terminal."""
    try:
        import termios
        return termios.tcgetattr(sys.stdin.fileno())
    except Exception:           # noqa: BLE001 -- no terminal, or a platform without termios: nothing to put back
        return None


def _tty_restore(state: Any) -> None:
    """Put the terminal's settings back: a client that was stopped by a signal may leave it in raw mode."""
    if state is None:
        return
    try:
        import termios
        termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, state)
    except Exception:           # noqa: BLE001 -- the terminal has gone
        pass


class _Interrupted(BaseException):
    """A signal while the run's containers start, before the runner's loop follows the run: the run is removed."""


class _StopAtOnce(BaseException):
    """Another SIGINT or SIGTERM while a run is removed after a signal: the removal stops, and what is left
    stays."""


@contextlib.contextmanager
def _handlers(handler) -> Iterator[None]:
    """`handler` for SIGINT, SIGTERM and SIGHUP while the block runs; the handlers before it afterwards."""
    old = {s: signal.signal(s, handler) for s in SIGNALS}
    try:
        yield
    finally:
        for s, h in old.items():
            signal.signal(s, h)


def _at_once(signum, _frame) -> None:
    """The handler while a run is removed after a signal: the terminal going away changes nothing but where the
    output goes; another SIGINT or SIGTERM stops the removal."""
    if signum == signal.SIGHUP:
        _lose_terminal()
    else:
        raise _StopAtOnce()


class _Start:
    """What a signal before the runner's loop needs to know (run): the runner, once Runner.start has made the
    run, and whether the shell has been opened. A signal that comes before the run exists is kept, and the run
    is removed as soon as it does (ShellRunner.__init__): Episode.create is let finish, so that it leaves no
    half-made run directory."""

    def __init__(self):
        self.runner: ShellRunner | None = None
        self.signals: list[int] = []
        self.open = False

    def on_signal(self, signum, frame) -> None:
        if self.open:                   # the shell is open: as the runner's own handler, which replaces this one
            self.runner._on_signal(signum, frame)
            return
        if signum == signal.SIGHUP:
            _lose_terminal()
        self.signals.append(signum)
        if self.runner is not None:
            raise _Interrupted()


class Log:
    """Where a shell's runner writes: `runner.log` in the run directory, line by line; and the terminal as
    well once `echo` is set, which is when the shell has gone and the terminal is rgym's again."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.echo = False
        self._file = open(self.path, "a", encoding="utf-8", buffering=1)

    def write(self, text: str) -> int:
        try:
            self._file.write(text)
        except (OSError, ValueError, RuntimeError):     # closed, its folder has gone, or a signal's line came
            pass                                        # in the middle of another: the terminal still gets it
        if self.echo:
            _terminal(text)
        return len(text)

    def flush(self) -> None:
        try:
            self._file.flush()
        except (OSError, ValueError):
            pass

    def close(self) -> None:
        try:
            self._file.close()
        except OSError:
            pass

    def __enter__(self) -> "Log":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


class _ToLog(logging.Handler):
    """What the driver logs, as lines of a Log, each after `rgym: `."""

    def __init__(self, log: Log):
        super().__init__(level=logging.WARNING)
        self.log = log

    def emit(self, record: logging.LogRecord) -> None:
        try:
            for line in record.getMessage().splitlines() or [""]:
                print(line if line.startswith("  ") else f"rgym: {line}", file=self.log, flush=True)
        except Exception:               # noqa: BLE001 -- a line that cannot be written never ends the command
            self.handleError(record)


@contextlib.contextmanager
def messages_to(log: Log) -> Iterator[None]:
    """While the shell has the terminal: what the driver and the loader log (the logger `rgym`) goes to `log`
    in place of the handlers the command line installed, which write to the terminal. Afterwards the logger has
    exactly the handlers it had before: one that another command in this process added meanwhile (which finds
    the command line's own handler gone) is dropped, so that no line is printed twice."""
    logger = logging.getLogger("rgym")
    before = list(logger.handlers)
    for h in before:
        logger.removeHandler(h)
    logger.addHandler(_ToLog(log))
    try:
        yield
    finally:
        for h in list(logger.handlers):
            logger.removeHandler(h)
        for h in before:
            logger.addHandler(h)


def _live(p: Mapping) -> bool:
    return p.get("state") not in ("Z", "X")


class ShellRunner(Runner):
    """The runner of a run that a person drives from a shell (the module docstring). `task`: the run is a
    task's, ended and graded when the shell exits; else a world's, removed then, or with `keep` kept as a
    record. `start` is run()'s, told of the runner as soon as it exists."""

    def __init__(self, ep: Episode, *, task: bool, keep: bool = False, start: _Start | None = None, **kw):
        self.log = Log(ep.dir / RUNNER_LOG)
        super().__init__(ep, out=self.log, **kw)
        self.task, self.keep = task, keep
        self.stays_at_end = not task            # a world's shell stays open where its clock stops
        self.pauses_at_end = False              # a task's shell is ended at its window end, never paused there
        self.shell: subprocess.Popen | None = None
        self.shell_status: int | None = None    # the exit status of the shell's client
        self.shell_error: str | None = None     # why the shell could not be started
        self.shell_proc: dict | None = None     # the shell's process in the container: {pid, starttime}
        self.agent_gone = False                 # the agent's container was not running when the shell exited
        self.seen_problems: list[str] = []      # the runner's problems as they stood when the shell exited
        self._tty: Any = None
        self._before: set | None = None         # the container's processes before the shell: (pid, starttime)
        self._wake = threading.Event()          # the shell has gone: the loop's wait is over
        self._gone = threading.Event()
        self._ending = False                    # the run is closed by rgym with the shell still open
        self._closed = False                    # rgym ended the shell's client
        if start is not None:                   # last: a signal that came before is carried out on this run
            start.runner = self
            if start.signals:
                raise _Interrupted()

    # ------------------------------------------------------------ the shell
    def opening(self) -> list[str]:
        """The two lines before the shell, once the containers are up: what is ready and where the clock starts
        and stops; the run's name, the runner's log and what leaving the shell does."""
        exp = self.exp
        envs = [e.name for e in exp.world.environments if not e.default] or [e.name for e in exp.world.environments]
        budgets = ", ".join(f"{name} {_money(usd)}" for name, usd in self._budgets().items() if usd is not None)
        first = (f"core image ready · environment{'' if len(envs) == 1 else 's'} {', '.join(envs)} ready · clock "
                 f"{manifest.format_time(self.start_t)} ({exp.mode}, {exp.clock.preset})")
        if self.end is not None:
            first += f" · {'window end' if self.task else 'data until'} {manifest.format_time(self.end)}"
        if budgets:
            first += f" · budget {budgets}"
        if self.task:
            leave = "`exit` ends the run" + (" and grades it" if self._graded() else "")
            if exp.instruction is not None:
                leave = f"the instruction is {manifest.instruction_file(exp.agent.profile)} · {leave}"
        else:
            leave = "`exit` closes the shell and " + ("keeps the run's record" if self.keep else "removes the run")
        return [first, f"run {self.ep.name} · runner log {self.log.path} · {leave}"]

    def _graded(self) -> bool:
        return not self.no_grade and grade_mod.has_grader(self.exp)

    def open_shell(self) -> None:
        """Start the shell in the agent's container and the thread that waits for its exit. No clock hold is
        taken (the module docstring)."""
        argv = self.ep._compose.argv("exec", "-u", USER, "-w", WORKDIR, "main", *SHELL)
        self._tty = _tty_state()
        try:                                    # what runs before the shell, to tell its process from them
            self._before = {(p["pid"], p["starttime"]) for p in self.ep.clock.ps()}
        except (ClockError, EpisodeError, KeyError, TypeError):
            self._before = None
        self.ep.infra("shell", user=USER, workdir=WORKDIR, command=list(SHELL))
        try:
            self.shell = _spawn(argv, self.ep._compose.env())
        except OSError as e:
            self.shell_error = str(e)
        threading.Thread(target=self._watch, name="rgym-shell", daemon=True).start()

    def close_shell(self) -> None:
        """End the shell's client, if it is running. The watching thread does what follows from the exit; the
        shell itself, which Docker may leave running in the container, is hung up before an end (_hang_up)."""
        p = self.shell
        if p is not None and p.poll() is None:
            self._closed = True
            try:
                p.terminate()
            except OSError:
                pass

    def _kill_client(self) -> None:
        """End the shell's client at once, and put the terminal back."""
        if self.shell is not None and self.shell.poll() is None:
            self._closed = True
            try:
                self.shell.kill()
            except OSError:
                pass
            _tty_restore(self._tty)

    def _agent_running(self) -> bool:
        """Whether the agent's container runs; True when Docker does not say."""
        try:
            rows = self.ep._compose.ps()
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired):
            return True
        return any(r.get("Service") == "main" and r.get("State") in ("running", "paused") for r in rows)

    def _agent_stopped(self, status: int | None) -> bool:
        """Whether the agent's container stopped under the shell, whose client ended with `status`. When the
        container is killed, the shell in it is killed with it, and its client returns with a signal's status
        (137) while Docker still reports the container as running for a moment (about 0.1 s). So a client that
        rgym did not end, and that ended with a status above 128, a negative one or none, is followed by more
        looks, every SETTLE_POLL_S for up to SETTLE_S, until Docker says the container stopped. A shell that
        exits by itself gives its own status, 128 or less, and one look is enough."""
        if not self._agent_running():
            return True
        if self._closed or (status is not None and 0 <= status <= 128):
            return False
        deadline = time.monotonic() + SETTLE_S
        while time.monotonic() < deadline:
            time.sleep(SETTLE_POLL_S)
            if not self._agent_running():
                return True
        return False

    def _find_shell(self) -> None:
        """The shell's process in the agent's container (`shell_proc`): the new process of the user `agent`
        named bash that `docker compose exec` started, as the clock's process list shows it. Looked for while
        the client runs, for up to FIND_S; not found, the shell is not hung up later."""
        if self._before is None or self.shell is None:
            return
        t0 = time.monotonic()
        while True:
            done = self.shell.poll() is not None
            try:
                found = find_exec_process(self.ep.clock.ps(), self._before, _uid_of(USER), SHELL[0])
            except (ClockError, EpisodeError, KeyError, TypeError):
                found = None
            if found is not None:
                self.shell_proc = {"pid": found["pid"], "starttime": found["starttime"]}
                return
            if done or time.monotonic() - t0 >= FIND_S:
                return
            time.sleep(FIND_POLL_S)

    def _watch(self) -> None:
        """The watching thread: wait for the shell's client, then hand the run to the loop. A task's run whose
        agent container still runs gets a stop request, which the loop carries out as `rgym stop`'s; every
        other run is closed by the loop (`_detach`). A run that is being closed with its shell open (`_end`,
        `left`, `remove`) needs neither. Whatever fails here, the loop is told that the shell has gone."""
        handed = False                          # the stop request is written: the loop ends the run
        try:
            self._find_shell()
            status = None
            if self.shell is not None:
                try:
                    status = self.shell.wait()
                except OSError:
                    pass
            _tty_restore(self._tty)
            self.shell_status = status
            if not self._ending:
                self.agent_gone = self._agent_stopped(status)
            self.seen_problems = list(self.problems)
            if self.shell is not None and (self._closed or status is None or status < 0 or self.agent_gone):
                _terminal("\n")                 # its client was ended mid-line: rgym's lines start on a new one
            self.log.echo = True                # the terminal is rgym's again
            if self.shell_error:
                _terminal(f"rgym: the shell could not be started: {self.shell_error}\n")
            for problem in self.seen_problems:  # runner.log has them already
                _terminal(f"rgym: while the shell was open: {problem}\n")
            try:
                self.ep.infra("shell_exit", status=status, **({"error": self.shell_error} if self.shell_error else {}))
            except OSError:
                pass
            self._gone.set()                    # before the run is handed over: `_end` asks whether the shell is open
            if not self._ending and self.task and not self.agent_gone:
                self.tell("the shell has exited: ending the run" + (" and grading it" if self._graded() else "")
                          + f" (the runner's lines so far: {self.log.path})")
                req = {"requested_wall_iso": _wall_iso(), "by": STOP_BY}
                tmp = self.ep.dir / (STOP_REQUEST + ".tmp")
                try:
                    tmp.write_text(json.dumps(req) + "\n")
                    os.replace(tmp, self.ep.dir / STOP_REQUEST)
                    handed = True
                except OSError as e:            # the loop is told all the same: it stops the run's containers
                    self.tell(f"the stop request could not be written: {e}")
        except Exception as e:                  # noqa: BLE001 -- the loop must still learn that the shell has gone
            _terminal(f"rgym: the shell's exit could not be handled: {e}\n")
        finally:
            self.log.echo = True
            self._gone.set()
            if not self._ending and not handed:
                self._stop.set()
            self._wake.set()

    def _wait_gone(self) -> None:
        """After close_shell: wait for the client to go, and kill one that does not."""
        if not self._gone.wait(CLOSE_WAIT_S) and self.shell is not None and self.shell.poll() is None:
            try:
                self.shell.kill()
            except OSError:
                pass
            self._gone.wait(CLOSE_WAIT_S)

    def _hang_up(self) -> None:
        """Before the end procedure, which waits up to the grace for the agent's processes. When the shell's
        client was ended, Docker may have left the shell running in the container: it and the processes of its
        terminal session (its session id is the shell's pid) then get SIGHUP, as when a terminal goes away, and
        a few seconds to go. A line names the agent's processes that the end procedure will wait for."""
        try:
            procs = self.ep.clock.ps()
        except (ClockError, EpisodeError):
            return
        found = self.shell_proc
        if found is not None and any((p.get("pid"), p.get("starttime")) == (found["pid"], found["starttime"])
                                     and _live(p) for p in procs):
            root = found["pid"]
            pids = sorted({root} | {p["pid"] for p in procs if p.get("sid") == root and _live(p)
                                    and (p.get("pid"), p.get("starttime")) not in (self._before or set())})
            try:
                self.ep._compose.run("exec", "-T", "-u", "root", "main", "kill", "-HUP", *map(str, pids), timeout=30)
            except (OSError, subprocess.TimeoutExpired) as e:
                self.say(f"the shell still runs in the agent's container, and could not be hung up: {e}")
            else:
                self.say(f"the shell still ran in the agent's container after its client had gone: hung up "
                         f"(pid {', '.join(map(str, pids))})")
                deadline = time.monotonic() + HANGUP_WAIT_S
                while time.monotonic() < deadline:
                    time.sleep(0.2)
                    try:
                        procs = self.ep.clock.ps()
                    except (ClockError, EpisodeError):
                        return
                    if not any(p.get("pid") in pids and _live(p) for p in procs):
                        break
        left = sorted({str(p.get("comm") or (p.get("cmdline") or ["?"])[0]) for p in procs
                       if p.get("uid") == _uid_of(USER) and _live(p)})
        if left:
            self.say(f"the end waits up to {self.grace_s:.0f} s for the agent's processes that still run: "
                     + ", ".join(left))

    # ------------------------------------------------------------ what differs in the loop
    def _sim_wait(self) -> None:
        """Between two passes a shell's runner only waits, for its poll or until the shell has gone. It gives
        the clock no deadline: the clock jumps to a deadline when the agent's container is idle, and a shell at
        its prompt is."""
        self._wake.wait(self.poll_s)
        self._wake.clear()

    def _set_stop(self, target, hold) -> None:
        """No deadline is kept with the clock either (`_sim_wait`)."""

    def _on_signal(self, signum, _frame) -> None:
        """A signal to rgym closes the shell; the run is then closed as at any exit of the shell. A second
        SIGINT or SIGTERM stops that at once (exit 130, run()): a world's run is removed at once, a task's is
        left as it is. SIGHUP is not counted: a terminal that goes away may send it more than once. It points
        the streams at /dev/null (_lose_terminal), so the exit code is the one the run is closed with."""
        if signum == signal.SIGHUP:
            _lose_terminal()
        else:
            self._signals += 1
            if self._signals > 1:
                raise SystemExit(130)
        again = ("again to remove the run at once" if not self.task else
                 "again to stop at once and leave the run as it is")
        self.say(f"signal {signum}: " + ("closing the shell" if not self._gone.is_set() else
                                         "the run is being closed")
                 + ("" if signum == signal.SIGHUP else f" ({again})"))
        self.close_shell()

    def _end(self, stop: dict | None = None) -> int:
        """The end of the run, as any run's. When the shell is still open (the window's end came first, or a
        stop was asked for from another terminal), it is closed first: the end procedure waits for the agent's
        processes, the shell is one of them, and the containers stop under it. A shell left running in the
        container is hung up (_hang_up)."""
        if not self._gone.is_set():
            self._ending = True
            self.close_shell()
            self._wait_gone()
            self.log.echo = True
            why = (f"the run's window ended at {_iso(self.end)}" if stop is None else
                   "a stop was requested" + (f" by {stop['by']}" if stop.get("by") else ""))
            self.tell(f"{why}: the shell is closed, and the run is ended"
                      + (" and graded" if self._graded() else "") + f" (the runner's lines so far: {self.log.path})")
        self._hang_up()
        code = super()._end(stop)
        return 1 if self.shell_error else code

    def _detach(self) -> int:
        """A shell's runner never leaves a run that goes on. The loop comes here when the shell has gone and no
        stop request ends the run: a world's run is removed, or kept as a record; a task's run whose agent
        container has stopped, or whose stop request could not be written, has its containers stopped with its
        volumes kept, so that `rgym stop` can end and grade it."""
        ep = self.ep
        gone = (f"the agent's container stopped under the shell (the shell ended with status {self.shell_status})"
                if self.agent_gone else None)
        if self.task:
            return self._stop_stack(gone)
        if gone:
            self.tell(gone)
        rec: dict[str, Any] = {"started_wall_iso": _wall_iso(), "shell_status": self.shell_status,
                               "checkpoint": None}
        self.phase = "ending"
        self._status(None)
        try:
            if self.keep:
                rec["artifacts"] = str(ep.collect())
            ep.down(purge=True, force=True)
        except (EpisodeError, ClockError, OSError, subprocess.TimeoutExpired) as e:
            self.tell(f"the shell has exited, and the run's containers were not removed: {e}")
            self.tell(f"`rgym debug down {ep.name} --purge --force` removes them and their volumes; the run "
                      f"directory is {ep.dir}")
            return 1
        self.services = {}
        if self.keep:
            rec["ended_wall_iso"] = _wall_iso()
            (ep.dir / "end.json").write_text(json.dumps(rec, indent=2) + "\n")
            self.phase = "ended"
            self._status(None, final=rec)
            self.tell(f"the shell has exited: the run's containers and volumes are removed, and its record is kept "
                      f"in {ep.dir} (the runner's lines: {self.log.path})")
            self.tell(f"rgym watch {ep.name}")
        else:
            self.log.close()                    # nothing more is written into a folder that is about to go
            remove_tree(ep.dir, ignore_errors=True)
            self.tell(f"the shell has exited: the run's containers and volumes and its directory {ep.dir}, "
                      f"{RUNNER_LOG} included, are removed (--keep keeps the record)")
        down = [p for p in self.seen_problems if p.startswith("not running:")]   # a container down at the exit
        return 1 if self.agent_gone or self.shell_error or down else 0

    def _stop_stack(self, gone: str | None) -> int:
        """A task's run that cannot be ended now: its containers are stopped, its volumes kept and the clock's
        time saved (Episode.down), so that nothing runs on with no runner and `rgym stop` can bring the run
        back, end it and grade it. Exit code 1."""
        ep, name = self.ep, self.ep.name
        self.phase = "detached"
        ep.infra("detach", runner_pid=os.getpid())
        why = f"{gone}: the run is not ended or graded, because its end needs that container" if gone else \
            "the run is not ended or graded"
        try:
            ep.down()
        except (EpisodeError, ClockError, OSError, subprocess.TimeoutExpired) as e:
            self._status(None)
            self.tell(f"{why}, and its containers could not be stopped: {e}. `rgym debug down {name} --purge "
                      f"--force` removes them and their volumes; {self.log.path} has the runner's lines")
            return 1
        self.services = {}
        self._status(None)
        if ep.mode != "sim" or (ep.restore_dir / "clock" / "state.json").is_file():
            self.tell(f"{why}. Its containers are stopped, and its volumes and the clock's time are kept: `rgym stop "
                      f"{name}` brings it back and ends it" + (" and grades it" if self._graded() else "")
                      + f"; `rgym debug down {name} --purge --force` removes it. {self.log.path} has the runner's "
                        "lines")
        else:
            self.tell(f"{why}. Its containers are stopped and its volumes kept, but the clock's time could not be "
                      f"saved, so it cannot be brought back: `rgym debug down {name} --purge --force` removes it. "
                      f"{self.log.path} has the runner's lines")
        return 1

    # ------------------------------------------------------------ when the run is not closed as above
    def _unlock(self) -> None:
        if self._lock_fd is not None:
            os.close(self._lock_fd)
            self._lock_fd = None

    def _mark_detached(self) -> None:
        """status.json says that no runner follows the run any more (phase `detached`); best effort."""
        p = self.ep.dir / "status.json"
        try:
            obj = json.loads(p.read_text())
            obj.update(phase="detached", updated_wall_iso=_wall_iso())
            tmp = p.with_name(p.name + ".tmp")
            tmp.write_text(json.dumps(obj, indent=2) + "\n")
            os.replace(tmp, p)
        except (OSError, ValueError, AttributeError):
            pass

    def left(self, why: str) -> None:
        """The loop is over and the run is not closed (a task's run stopped at once, a removal that was stopped,
        or an error that the command line then prints): end the shell's client, and say what is left and how to
        close it."""
        self._ending = True                     # the watching thread asks for no stop of a run nobody follows
        self._kill_client()
        self.log.echo = True
        self._mark_detached()
        name = self.ep.name
        if self.task:
            self.tell(f"{why}: run {name} is left as it is. `rgym stop {name}` ends it"
                      + (" and grades it" if self._graded() else "")
                      + f"; `rgym debug down {name} --purge --force` removes its containers and volumes")
        else:
            self.tell(f"{why}: run {name} is left as it is. `rgym debug down {name} --purge --force` removes its "
                      f"containers, volumes and image pins; its directory {self.ep.dir} can then be deleted")

    def remove(self, why: str) -> int:
        """Remove the run at once after a signal (a signal while its containers start; a second signal to a
        world's shell): the shell's client, the containers, the volumes, the image pins and the run directory.
        Another SIGINT or SIGTERM stops the removal and leaves what is left (`left`). Returns the exit code:
        130, or 1 when the containers could not be removed."""
        self._ending = True
        self._kill_client()
        self.log.echo = True
        ep = self.ep
        with _handlers(_at_once):
            try:
                if ep.dir.is_dir():             # else the run was removed already, its containers first
                    ep.down(purge=True, force=True)
            except _StopAtOnce:
                self.left("stopped at once")
                return 130
            except (EpisodeError, ClockError, OSError, subprocess.TimeoutExpired) as e:
                self.tell(f"{why}, and the run's containers were not removed: {e}")
                self.tell(f"`rgym debug down {ep.name} --purge --force` removes them, their volumes and the image "
                          f"pins; the run directory is {ep.dir}")
                return 1
            self._unlock()
            self.log.close()
            remove_tree(ep.dir, ignore_errors=True)
        self.tell(f"{why}: the run's containers, volumes, image pins and directory {ep.dir} are removed")
        return 130

    def failed_start(self) -> None:
        """A world's run whose containers did not start: what stands of it is removed (containers, volumes,
        image pins); its directory is kept when it holds the log of the failed start, else removed."""
        self.log.echo = True
        ep = self.ep
        kept = (ep.dir / "up_failed.log").is_file()
        with _handlers(_at_once):
            try:
                ep.down(purge=True, force=True)
            except _StopAtOnce:
                self.left("stopped at once")
                return
            except (EpisodeError, ClockError, OSError, subprocess.TimeoutExpired) as e:
                self.tell(f"the run's containers were not removed: {e}. `rgym debug down {ep.name} --purge "
                          f"--force` removes them, their volumes and the image pins; the run directory is {ep.dir}")
                return
            self._unlock()
            if kept:
                ep._set_status("infra_failed")
            else:
                self.log.close()
                remove_tree(ep.dir, ignore_errors=True)
        if kept:
            self.tell(f"the run's containers, volumes and image pins are removed; only its directory {ep.dir} "
                      "stays, for up_failed.log: delete it when you have read it")
        else:
            self.tell(f"the run's containers, volumes, image pins and directory {ep.dir} are removed")


def run(config: Mapping[str, Any], *, flags: Mapping[str, Any] | None = None, runs_dir: Path = Path("runs"),
        name: str | None = None, task: bool, keep: bool = False, keep_volumes: bool = False,
        no_grade: bool = False, grace_s: float = 600.0, timeout_s: float = 180.0, poll_s: float | None = None,
        data_consent: bool = False) -> int:
    """Make the run of the run config `config` (with `flags`, as rgym.manifest.load_run takes them), open a
    shell in its agent's container, follow the run from this thread until the shell has gone, and close the
    run (the module docstring says how). `name` is the run's whole name. `task`: the run is a task's, with
    `keep_volumes`, `no_grade` and `grace_s` as `rgym run` takes them; else a world's, with `keep`. `poll_s` is the
    wall time between two looks of the runner (default POLL_S). The data and
    the images the run needs are in place: the caller has seen to that (rgym.driver.needs.prepare), and
    `data_consent` is what it was told. Returns the command's exit code: 0, the shell was opened and the run
    closed after it; 1, the containers did not start, one stopped under the shell, or the run could not be
    closed; 2, the name is taken; 130, a signal while the containers started (the run is removed), or a second
    signal."""
    st = _Start()
    with _handlers(st.on_signal):           # until the runner's loop installs its own
        try:
            _terminal(f"rgym: starting the run's containers (up to {timeout_s:.0f} s)\n")
            r = ShellRunner.start(config, runs_dir=Path(runs_dir), episode=name, timeout_s=timeout_s,
                                  flags=flags or {}, keep_volumes=keep_volumes, data_consent=data_consent,
                                  grace_s=grace_s, poll_s=POLL_S if poll_s is None else poll_s,
                                  no_grade=no_grade or not task, task=task, keep=keep, start=st)
            with messages_to(r.log):
                for line in r.opening():
                    _terminal(f"rgym: {line}\n")
                r.open_shell()
                st.open = True
                return r.run()
        except _Interrupted:
            if signal.SIGINT in st.signals:     # after the terminal's `^C`
                _terminal("\n")
            return st.runner.remove("interrupted before the shell opened")
        except SystemExit as e:
            if e.code != 130 or not st.open:
                raise
            if task:                            # as `rgym run` leaves a run at a second Ctrl-C
                st.runner.left("stopped at once")
                return 130
            return st.runner.remove("stopped at once")
        except BaseException as e:
            r = st.runner
            if r is None:                       # nothing was made: a name that is taken, a run that is refused
                if isinstance(e, RunError):
                    _terminal(f"rgym: {e}\n")
                    return e.code
                raise
            if st.open:                         # the command line prints the error; the terminal is not left
                r.left("the run could not be followed, for the reason below")      # with the shell of such a run
                raise
            if task or not isinstance(e, Exception):    # a task's run that did not start stays, as `rgym run`'s
                raise
            if isinstance(e, (RunError, EpisodeError, ClockError)):     # a world's: why, then what is removed
                _terminal(f"rgym: {e}\n")
                r.failed_start()
                return getattr(e, "code", 1)
            r.failed_start()
            raise
        finally:
            if st.runner is not None:
                st.runner.log.close()
