"""`rgym run` and `rgym resume`: the supervisor's core.

One foreground process per episode that calls the driver's lifecycle
procedures on the run's schedule:

    create and up (`rgym run`), or re-attach, resuming a stopped stack (`rgym resume`)
    the first run, once                        `Episode.first_run`
    scheduled checkpoints                      `Episode.checkpoint`
    the window end at clock.end                `Episode.end`
    the grade of ck-final (a task with a grader)   `--no-grade` skips it
    the clean-up after the end and the grade   the run's volumes go, its image pins stay (`Episode.down`
                                               with `volumes`); `--keep-volumes` leaves the volumes
    status.json, infra.jsonl, host.json        status.json's `push`: the clock's and the gate's
                                               counts of push failures (`push_failures`)

For a service that launches runs:
`main`'s limits as a create override, the rgym commit in host.json, status.json's `grading` phase and
the grade's outcome, and `rgym resume <run>` grading a run that ended without a grade of ck-final.

What it prints (`say`, `tell`): one line when it has attached (the harness, the run, the window, the budgets), a
line for each step it takes and, at most once per poll, a progress line when something changed (the run's
time, the spend of each provider against its budget, the checkpoints taken); at the end the outcome, the
score, the spend and the wall time, and the command that opens the viewer. Every line starts with `rgym: `.

A signal detaches it: the step in progress finishes, the stack keeps
running and cron keeps firing; `rgym resume <run>` re-attaches. A second
signal aborts (exit 130); an abort or a crash still drops the runner's kept
checkpoint deadline on the way out (`_abandon`), so the episode runs on.
A stop request (`stop.request` in the run directory, written by `rgym stop`)
ends the episode early: the next pass of the loop drops the kept deadline
and runs the window-end procedure at the current time, as at the window
end, with the request in end.json (`stop_request`). A runner that attaches to a run with a stop request
(`rgym stop` attaches one when none is) starts nothing for it: no restart run, no late checkpoint, and a
stack that was just brought back stays held at the time it stopped until the end procedure has stopped cron.
The runner records service failures and never restarts anything.

Pausing and continuing:
- **A paused episode** (`pause.json`, written by `Episode.pause`, here or in another `rgym` process): the loop
  takes no checkpoint and ends nothing, and keeps writing status.json, phase `paused`, until the pause is gone
  (`rgym continue`) or a stop request ends the episode.
- **A pause at a set time** (`pause.request`, written by `rgym pause --at`): its time is a kept clock deadline
  with the hold `pause`, as a checkpoint's is with `ckpt`, so the clock lands on it exactly; the pause is then
  made under that hold.
- **`clock.at_end: pause`:** at the window end the loop pauses the episode instead of ending it.
- **A continue** (`continue.request`, written by `rgym continue` while a runner is attached) is carried out
  here, because only the runner knows the next stop: it moves the window end when asked, works its schedule out
  again, gives the clock its next stop as a kept deadline, and only then lets time go. Released by another
  process, a sim clock would run for hours of its own time before the runner's next look.
- **The next stop is with the clock before time moves**, always: at the attach (before `boot` is released), before
  a checkpoint lets its hold go, and before a continue. Between two stops the clock is never without the
  runner's deadline.
- **A moved window end** made directly (`Episode.cont` with no runner in between): the overrides are read again
  on each pass and the schedule follows.
- **The restart run:** after a resume and at a fork's start the agent's computer has been started again;
  the attach fires the run's restart wake once, before time moves.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import platform
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Mapping, TextIO

from rgym import runfile
from rgym.driver import checkpoint as checkpoint_mod
from rgym.driver import compose as compose_mod
from rgym.driver import grade as grade_mod
from rgym.driver import rundata
from rgym.driver.clockclient import ClockError
from rgym.driver.episode import NO_DOCKER, PAUSE_HOLD, BadOverride, Episode, EpisodeError, rgym_commit
from rgym.manifest import ManifestError, parse_duration, parse_time

__all__ = ["Runner", "RunError", "declares_run", "STOP_REQUEST", "stop_request", "PAUSE_REQUEST", "pause_request",
           "CONTINUE_REQUEST", "CONTINUE_RESULT", "continue_request", "status_report", "status_json", "runner_pid",
           "NameTaken", "check_name"]

log = logging.getLogger("rgym.driver.run")

# The window end is the clock's `ended`, in both modes. The clock reaches it
# at the stated end plus its slack (RGYM_END_SLACK_S, 5 s), so a cron slot at the end minute, which Debian
# cron forks at :01, has started its firing before cron is stopped. The runner never ends early: two
# earlier runs had scheduled their close-out at the stated end and lost it to the earlier 2 s lead.
SIM_WAIT_MAX_S = 3600.0         # the clock's limit on one wait_until
ABANDON_TIMEOUT_S = 5.0         # each clock call on the abort path: the operator asked to stop now
WATCHED = ("main", "detector", "clock", "gate")
FINAL_REWARD = Path("grades") / "ck-final" / "verifier" / "reward.json"     # grade.grade's, for ck-final
STOP_REQUEST = "stop.request"   # in the run directory: `rgym stop` asks the runner to end the episode now
PAUSE_REQUEST = "pause.request"  # in the run directory: `rgym pause --at` asks the runner to pause at a set time
CONTINUE_REQUEST = "continue.request"   # `rgym continue` asks the attached runner to let a paused episode go on
CONTINUE_RESULT = "continue.result"     # the runner's answer: {ok, request, …Episode.cont's result | error}
PAUSED_POLL_S = 2.0             # a paused episode: how often the loop looks for the continue (wall)
KEEP_TIMEOUT_S = 0.05           # registering a kept deadline: the call need not wait for it
# in the closing line and in `rgym status`, for a run whose data holds a local build (rundata.local_build)
LOCAL_BUILD = rundata.NOT_BENCHMARK
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


class RunError(RuntimeError):
    """`code` is the exit code of a command that ends on the error: 1, it could not be done; a subclass whose
    input was wrong says 2."""
    code = 1


class NameTaken(RunError):
    """A name given to a new run that a run directory already has."""
    code = 2


def check_name(runs_dir: Path, name: str | None) -> None:
    """Refuse `name` as the name of a new run when `runs_dir` holds it already (NameTaken); a run with no name
    yet gets one when it is created."""
    if name and (Path(runs_dir) / name).exists():
        raise NameTaken(f"{Path(runs_dir) / name} exists: a run's name is used once; `rgym resume {name}` "
                        "comes back to that run")


def declares_run(target: str | Mapping) -> bool:
    """Whether `target` declares a run to make: a run config as a mapping, or a name that ends in `.yaml` or
    `.yml` (a run config's file), whether or not the file exists: a missing one is the loader's to report, never
    a run's name. Anything else names a run that exists."""
    if isinstance(target, Mapping):
        return True
    return Path(target).suffix in (".yaml", ".yml")


def starts_at_begin(exp) -> bool:
    """Whether the run's schedule starts something when the run begins: a first-run wake, or a start command of
    its own (Episode.first_run starts both)."""
    return bool(exp.session.first_run) or bool(exp.session.start)


def stop_request(run_dir: Path) -> dict | None:
    """The episode's stop request (`rgym stop`), or None: the JSON object in `<run dir>/stop.request`; an
    unreadable or malformed file is a request all the same (an empty one)."""
    p = Path(run_dir) / STOP_REQUEST
    if not p.is_file():
        return None
    try:
        req = json.loads(p.read_text())
    except (OSError, ValueError):
        return {}
    return req if isinstance(req, dict) else {}


def pause_request(run_dir: Path) -> dict | None:
    """The episode's request for a pause at a set time (`rgym pause --at`), or None: the JSON object in
    `<run dir>/pause.request`, `{at_iso, by, checkpoint}`. An unreadable file is no request."""
    p = Path(run_dir) / PAUSE_REQUEST
    if not p.is_file():
        return None
    try:
        req = json.loads(p.read_text())
    except (OSError, ValueError):
        return None
    return req if isinstance(req, dict) else None


def continue_request(run_dir: Path) -> dict | None:
    """The episode's request to go on (`rgym continue` with a runner attached), or None: the JSON object in
    `<run dir>/continue.request`, `{end_iso, at_end, by, requested_wall_iso}`. An unreadable file is an empty
    request (a plain continue)."""
    p = Path(run_dir) / CONTINUE_REQUEST
    if not p.is_file():
        return None
    try:
        req = json.loads(p.read_text())
    except (OSError, ValueError):
        return {}
    return req if isinstance(req, dict) else {}


def _wall_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso(t: datetime | None) -> str | None:
    return None if t is None else t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _from_ns(ns: int) -> datetime:
    return _EPOCH + timedelta(microseconds=ns // 1000)


def _to_ns(t: datetime) -> int:
    return (t - _EPOCH) // timedelta(microseconds=1) * 1000


def _wire_iso(t: datetime) -> str:
    """The clock's RFC 3339 spelling (microseconds, `Z`), as ClockClient writes it."""
    t = t.astimezone(timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond:06d}Z"


def _short(t: datetime | str | None) -> str | None:
    """A time to the minute, as a line for the terminal says it (`2026-03-01T18:02Z`): a datetime, or a time
    as the clock writes it."""
    if t is None:
        return None
    if not isinstance(t, datetime):
        try:
            t = parse_time(t)
        except (ValueError, TypeError):
            return str(t)
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")


def _money(v) -> str:
    return f"${float(v):.2f}" if isinstance(v, (int, float)) and not isinstance(v, bool) else "$?"


def _wall_span(seconds: float) -> str:
    """A length of wall time in words: `6 min 10 s`."""
    n = int(max(0.0, seconds))
    h, m, sec = n // 3600, n % 3600 // 60, n % 60
    return f"{h} h {m} min" if h else f"{m} min {sec} s" if m else f"{sec} s"


def spend_text(spend: Mapping | None, budgets: Mapping | None = None) -> str:
    """status.json's `spend` in words: each provider's spend, against its budget when `budgets` (provider ->
    total budget) has one; a metered environment only once it has spent."""
    parts = []
    for name, m in (spend or {}).items():
        usd = m.get("usd") if isinstance(m, Mapping) else None
        total = (budgets or {}).get(name)
        if total is not None:
            parts.append(f"{name} {_money(usd)} of {_money(total)}")
        elif usd or (isinstance(m, Mapping) and "usd_day" in m):
            parts.append(f"{name} {_money(usd)}")
    return ", ".join(parts)


def host_info() -> dict:
    """`host.json`: where this attach runs (the host is recorded, not a setting of the run)."""
    def out(*cmd: str) -> str | None:
        try:
            r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20)
            return r.stdout.decode("utf-8", "replace").strip() or None if r.returncode == 0 else None
        except (OSError, subprocess.TimeoutExpired):
            return None
    return {"wall_iso": _wall_iso(), "hostname": platform.node(), "os": platform.platform(),
            "kernel": platform.release(), "arch": platform.machine(),
            "docker_version": out("docker", "version", "-f", "{{.Server.Version}}"),
            "compose_version": out("docker", "compose", "version", "--short"),
            "label": os.environ.get("RGYM_HOST_LABEL"), "rgym_commit": rgym_commit()}     # the checkout's commit


class Runner:
    """The supervisor loop (`_loop`) for one episode. `start` creates or opens it; `run` loops until the window end
    (exit 0) or a signal (detach, exit 0; a second signal: 130, after `_abandon`)."""

    def __init__(self, ep: Episode, *, grace_s: float = 600.0, poll_s: float = 30.0, out: TextIO = sys.stderr,
                 wall: Callable[[], float] = time.time, no_grade: bool = False):
        self.ep = ep
        self.grace_s, self.poll_s = grace_s, poll_s
        self.out = out
        self.wall = wall
        self.no_grade = no_grade
        self._said: str | None = None           # the last progress line, and when it was printed (wall)
        self._said_at = 0.0
        self.exp = ep.experiment
        self._stop = threading.Event()
        self._signals = 0
        self._lock_fd: int | None = None
        self.phase = "starting"
        self.problems: list[str] = []
        self.services: dict[str, str] = {}
        self._started_at: dict[str, str] = {}
        self.last_checkpoint: dict | None = None
        self.attached = _wall_iso()
        cp = self.exp.checkpoints
        self.every = parse_duration(cp["every"]) if cp and cp.get("every") else None
        self.at = cp.get("at") if cp else None
        self.end = self.exp.clock.end
        self.start_t = self._episode_start()
        # a fork's schedule keeps the run's times (anchored at the root's start); those up to the fork's own
        # time are its parent's, never "missed" here
        parent = getattr(ep, "parent", None) or {}
        try:
            self.fork_t: datetime | None = parse_time(parent["t_iso"]) if parent.get("t_iso") else None
        except (ValueError, TypeError):
            self.fork_t = None
        self.next_ck: datetime | None = None
        self._kept: datetime | None = None      # a kept deadline the clock may hold for us: a checkpoint's,
        self._kept_hold: str = checkpoint_mod.HOLD   # or a requested pause's (the hold it lands with)
        self._resched = False                   # the window end moved: work the next checkpoint out again
        self.stays_at_end = False               # the run is not ended where its clock stops (a shell on a world,
                                                # src/rgym/driver/shell.py): the loop goes on following it
        self.pauses_at_end = True               # `clock.at_end: pause` pauses the run at its window end (a
                                                # task's shell is ended there all the same)

    # ------------------------------------------------------------ start
    @classmethod
    def start(cls, target: str | Mapping, *, runs_dir: Path = Path("runs"), episode: str | None = None,
              limits: Mapping | None = None, timeout_s: float = 180,
              at_end: str | None = None, wake: str | None = None, flags: Mapping | None = None,
              keep_volumes: bool = False, data_consent: bool = False, **kw) -> "Runner | None":
        """A run config (a file, or a mapping: `rgym run`): create (with `limits` on `main`), up, the first run.
        `episode` is the run's name; without it the run is named when it is created (Episode.create). `flags` are
        the command line's flags over the run config (Episode.create). `keep_volumes` is kept with the run, so
        that whichever runner ends it leaves its volumes (`_clean_up`). `data_consent` is recorded with a new run:
        the list that was agreed to before it held truth that is fetched at the grade (Episode.data_consent). A
        run that exists (`rgym resume`, `rgym stop`): open, resume when stopped; None when it has ended
        (`end.json`), after grading ck-final and removing the run's volumes (as `_clean_up` at the end) when the
        task has a grader, it has no grade yet and `no_grade` is not given. A run that no longer loads is not
        graded: a warning, still None. `at_end` (a create override) replaces the run's `clock.at_end`; `wake`
        replaces its restart wake when a stopped stack is resumed here, or on a running one while its restart run
        is still owed (a fork made with `--hold`). A wake the run does not declare, and one that nothing would fire
        (a running stack whose restart run is done, an ended run), is refused with BadOverride before anything is
        changed."""
        if declares_run(target):
            ov = {"episode": episode, "limits": limits, "at_end": at_end}
            if keep_volumes:
                ov["keep_volumes"] = True
            check_name(Path(runs_dir), episode)     # a run without a name gets one when its folder is made
            ep = Episode.create(target, runs_dir=Path(runs_dir), overrides=ov,
                                **({"data_consent": True} if data_consent else {}),
                                **({"flags": flags} if flags else {}))
            ep.infra("create", episode=ep.name, overrides=ep.overrides)
            r = cls(ep, **kw)
            r._lock()
            r.say(f"created {ep.name} ({ep.dir})")
            ep.up(timeout_s=timeout_s)
            ep.infra("up", clock_port=ep._clock_port)
            if starts_at_begin(r.exp):
                rec = ep.first_run()            # under the `boot` hold in sim: its process exists before time runs
                r.say(f"first run: {rec['state']}" + (f" (pid {rec['pid']})" if rec.get("pid") else ""))
            # (Measured: with `boot` released first, the clock jumped 6-7 cron minutes before the first run's
            # codex was visible.) `boot` is released by the attach, once the runner's
            # first stop is with the clock.
            return r
        ep = Episode.open(target, runs_dir=Path(runs_dir))
        if (ep.dir / "end.json").exists():
            if wake is not None:
                raise BadOverride(f"{ep.name} has ended, so no restart wake is fired: `rgym fork {ep.name} --wake "
                                  f"{wake}` starts a new run from one of its checkpoints with it")
            if not kw.get("no_grade") and not (ep.dir / FINAL_REWARD).is_file():
                try:
                    r = cls(ep, **kw)           # loads the run, to ask whether the task has a grader
                except ManifestError as e:      # a key unset, a moved world: it has ended all the same
                    print(f"rgym: {ep.name} has ended; its final checkpoint is not graded, because the run's file "
                          f"does not load: {'; '.join(e.errors)}", file=kw.get("out", sys.stderr), flush=True)
                    return None
                r._grade_ended()
            return None
        if wake is not None:                    # refused before anything is said of the containers, or started
            ep.check_wake()
            ep.check_overrides(f"--wake {wake}", restart_wake=wake)
        r = cls(ep, **kw)
        running = r._stack_running()
        if wake is not None and running and (ep.restart_record() or {}).get("state") != "pending":
            raise BadOverride(f"{ep.name}: its containers are running and its restart run is done, so --wake {wake} "
                              "would fire nothing; it goes with a run whose containers are stopped, or with a fork "
                              "made with --hold")
        r._lock()
        if wake is not None and running:        # the restart run is still owed: it fires the wake given
            ep.set_overrides(restart_wake=wake)
            ep._write_schedule()
            r.exp = ep.experiment
        if not running:
            ep.resume(timeout_s=timeout_s, wake=wake,
                      on_start=lambda: r.say("the run's containers are not running: starting them again"))
            r.exp = ep.experiment
        if starts_at_begin(r.exp) and not (ep.dir / "first_run.json").exists():
            ep._write_json("first_run.json", {"state": "skipped",
                                              "reason": "the runner stopped before the first run",
                                              "wall_iso": _wall_iso()})
            ep.infra("first_run", state="skipped")
        return r

    def _lock(self) -> None:
        """One runner per episode, by an exclusive flock on run.lock that holds our pid."""
        fd = os.open(self.ep.dir / "run.lock", os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            holder = os.read(fd, 64).decode("ascii", "replace").strip() or "?"
            os.close(fd)
            raise RunError(f"{self.ep.name}: attached by pid {holder}") from None
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        self._lock_fd = fd

    def _stack_running(self) -> bool:
        if self.ep.status != "up":
            return False
        try:
            rows = self.ep._compose.ps()
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired):
            return False
        # a paused episode's `main` is frozen, not gone: the stack runs
        return any(r.get("Service") == "main" and r.get("State") in ("running", "paused") for r in rows)

    def _episode_start(self) -> datetime:
        if self.exp.mode == "sim" and self.exp.clock.start is not None:
            return self.exp.clock.start
        try:
            return parse_time(self.ep._created)
        except (ValueError, TypeError):
            return datetime.now(timezone.utc)

    # ------------------------------------------------------------- loop
    def say(self, text: str) -> None:
        """A step the runner takes, or a problem it met: one line with the wall time (UTC) it was printed at."""
        at = datetime.fromtimestamp(self.wall(), timezone.utc)
        print(f"rgym:   {at:%H:%M}  {text}", file=self.out, flush=True)

    def tell(self, text: str) -> None:
        """A line about the run as a whole: the one at the attach, the closing lines, how to come back."""
        print(f"rgym: {text}", file=self.out, flush=True)

    def _line(self, make: Callable[[], str | None], say: bool = False) -> None:
        """Print a line that only informs. It is made from the run as loaded and from status.json, and either
        may lack a value (a clock that did not answer): a line that cannot be made is left out, and never
        ends the run."""
        try:
            text = make()
        except (AttributeError, KeyError, TypeError, ValueError):
            return
        if text:
            (self.say if say else self.tell)(text)

    def _budgets(self) -> dict[str, float | int | None]:
        """Provider -> its total budget, for each provider the run keeps."""
        return {r.id: r.llm.budget_usd for r in self.exp.world.routes}

    def _headline(self) -> str:
        """The line at the attach: the harness, the run, its window, mode and preset, each provider's budget."""
        exp = self.exp
        harness = exp.agent.profile
        budgets = ", ".join(f"{name} {_money(usd)}" for name, usd in self._budgets().items() if usd is not None)
        return (f"harness {harness} ready · run {self.ep.name} · window {_short(self.start_t)} → "
                f"{_short(self.end) or 'no end'} ({exp.mode}, {exp.clock.preset})"
                + (f" · budget {budgets}" if budgets else ""))

    def _progress(self, status: Mapping) -> str | None:
        """The progress line for `status` (what `_status` just wrote): the run's time, each provider's spend
        against its budget, the checkpoints taken. None while the run is not running, when nothing changed
        since the last one, and when the last one is less than a poll old."""
        if status.get("phase") != "running" or not status.get("page_iso"):
            return None
        text = " · ".join(x for x in (_short(status["page_iso"]), spend_text(status.get("spend"), self._budgets()),
                                      f"checkpoints {len(checkpoint_mod.records(self.ep.dir))}") if x)
        now = self.wall()
        if text == self._said or now - self._said_at < self.poll_s:
            return None
        self._said, self._said_at = text, now
        return text

    def _closing(self, how: str, graded: Mapping | None, status: Mapping) -> str:
        """The closing line: how the run ended, the grade's outcome, the spend, the wall time since the run was
        created, and, for a run whose data holds a local build, that its score is not a benchmark score."""
        if graded is None:
            grade = "not graded"
        elif not graded.get("ok"):
            grade = "grade failed"
        else:
            grade = f"graded: score {graded.get('score')}"
        try:
            wall = _wall_span((datetime.now(timezone.utc) - parse_time(self.ep._created)).total_seconds())
        except (ValueError, TypeError):
            wall = ""
        return " · ".join(x for x in (how, grade, spend_text(status.get("spend")), wall,
                                      LOCAL_BUILD if rundata.local_build(getattr(self.ep, "data", None)) else "")
                          if x)

    def _on_signal(self, signum, _frame) -> None:
        self._signals += 1
        if self._signals > 1:
            raise SystemExit(130)
        self.say(f"signal {signum}: detaching after the current step (again to abort)")
        self._stop.set()

    def run(self) -> int:
        old = {s: signal.signal(s, self._on_signal) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
        try:
            if self._lock_fd is None:
                self._lock()
            self._attach()
            return self._loop()
        finally:
            if self._kept is not None:          # an abort, a crash, or a detach the clock did not answer
                self._abandon()
            for s, h in old.items():
                signal.signal(s, h)
            if self._lock_fd is not None:
                os.close(self._lock_fd)
                self._lock_fd = None

    def _attach(self) -> None:
        p = self.ep.dir / "host.json"
        try:
            hist = json.loads(p.read_text()) if p.is_file() else []
        except ValueError:
            hist = []
        hist.append(host_info())
        p.write_text(json.dumps(hist, indent=2) + "\n")
        self.ep.infra("attach", runner_pid=os.getpid())
        self._line(self._headline)
        if stop_request(self.ep.dir) is not None:
            # The run is about to be ended (`rgym stop`): nothing is started for it. No restart run, which would
            # be a paid run of the harness; no late checkpoint, since the final one follows; and a stack that
            # was just brought back keeps `boot`, so that cron fires nothing before the end procedure stops it.
            self.phase = "running"
            self.say("a stop is requested: nothing is started for the run")
            return
        self._restart_run()                     # before time moves: its process registers its waits first
        self.phase = "running"
        self.next_ck = self._catch_up()
        if self.exp.mode == "sim":
            if self.ep.pause_record() is None:
                self._set_stop(*self._next_stop())   # the first stop is with the clock before `boot` lets time go
            self._release_boot()
        self.say(f"attached; next checkpoint {_iso(self.next_ck) or 'none'}, end {_iso(self.end) or 'none'}")

    def _restart_run(self) -> None:
        """The restart run owed after a resume or at a fork's start (Episode.restart_run): one
        firing of the run's restart wake, when it declares one. A failure is a problem, never the end of the
        attach: cron goes on by itself."""
        try:
            rec = self.ep.restart_run()
        except (EpisodeError, ClockError, ManifestError) as e:
            self._problem(f"restart run: {e}")
            return
        if rec is not None:
            self.say(f"restart run ({rec.get('reason')}): {rec['state']}"
                     + (f", wake {rec['wake']}" if rec.get("wake") else "")
                     + (f" (pid {rec['pid']})" if rec.get("pid") else ""))

    def _release_boot(self) -> None:
        """Sim: `up` leaves time held by `boot` at clock.start until the driver's first held exec; under
        the runner no such exec follows, so the episode starts here, after the first run (if any) has been
        started and found: a hold stops virtual time, not processes, so the firing's codex boots at
        clock.start and registers its own waits before the first jump. A no-op once `boot` is released."""
        try:
            if "boot" in self.ep.clock.state().get("holds", []):
                self.ep.clock.release("boot")
                self.ep.infra("start", released="boot")
        except (ClockError, EpisodeError) as e:
            self._problem(f"clock_unreachable: {e}")

    def _catch_up(self) -> datetime | None:
        """Scheduled times that passed while no runner was attached. The latest is taken now,
        marked late; the earlier ones are recorded as missed. Returns the next time to wait for."""
        if self.every is None:
            return None
        recs = checkpoint_mod.records(self.ep.dir)
        done = {r.get("sched_iso") for r in recs if r.get("kind") == "scheduled"}
        # A pause's or a manual checkpoint covers the scheduled times before it: a time that only became one of
        # the schedule's when the window end moved past it (it lay in the old end's last minute, where the
        # final checkpoint stands in) is not "missed" behind the pause taken at that end.
        covered = None
        for r in recs:
            if r.get("kind") in ("pause", "manual") and r.get("t_iso"):
                try:
                    t = parse_time(r["t_iso"])
                except (ValueError, TypeError):
                    continue
                covered = t if covered is None or t > covered else covered
        now = self._page_now()
        if now is None:
            now = datetime.now(timezone.utc)
        missed = []
        for t in checkpoint_mod.times(self.start_t, self.end, self.every, self.at):
            if t > now:
                break
            if (self.fork_t is not None and t <= self.fork_t) or (covered is not None and t <= covered):
                continue
            if _iso(t) not in done:
                missed.append(t)
        for t in missed[:-1]:
            self.ep.infra("checkpoint_missed", sched_iso=_iso(t))
        past_end = self.end is not None and now >= self.end        # ck-final covers it from here on
        if missed and not past_end:
            self._checkpoint(missed[-1], late=True)
        return self._next_after(now)

    def _next_after(self, now: datetime) -> datetime | None:
        if self.every is None:
            return None
        return next((t for t in checkpoint_mod.times(self.start_t, self.end, self.every, self.at) if t > now), None)

    def _page_now(self) -> datetime | None:
        try:
            return _from_ns(self.ep.clock.state()["v_realtime_ns"])
        except (ClockError, EpisodeError, KeyError):
            return None

    def _loop(self) -> int:
        sim = self.exp.mode == "sim"
        while True:
            if self._stop.is_set():
                return self._detach()
            request = stop_request(self.ep.dir)
            if request is not None:
                return self._end(stop=request)
            self._reload()
            go_on = continue_request(self.ep.dir)
            if go_on is not None:
                self._continue(go_on)
                continue
            st = self._state()
            now = _from_ns(st["v_realtime_ns"]) if st else None
            if self.ep.pause_record() is not None:      # paused (here, or by `rgym pause` in another process)
                if self.phase != "paused":
                    self.phase = "paused"
                    self.say(f"paused; `rgym continue {self.ep.name}` lets it go on")
                self._services()
                self._status(st)
                self._stop.wait(min(self.poll_s, PAUSED_POLL_S))
                continue
            if self.phase == "paused":
                self.phase = "running"
                self._resched = True
                self.say("continued")
            if now is not None:
                if self._resched:
                    self._resched = False
                    self.next_ck = self._next_after(now)
                if st.get("ended") and not self.stays_at_end:
                    if self.exp.clock.at_end == "pause" and self.pauses_at_end:
                        if self._pause(at_end=True):
                            continue
                        self._services()
                        self._status(st)
                        self._stop.wait(self.poll_s)        # the pause failed (a problem is set): try again
                        continue
                    return self._end()
                if self.next_ck is not None and now >= self.next_ck:
                    due = self.next_ck
                    if sim:                     # the stop after this one, before the checkpoint lets time go
                        if self._kept == due and self._kept_hold == checkpoint_mod.HOLD:
                            self._kept = None   # reached while no poll was in flight: the clock has removed it
                        self._set_stop(*self._next_stop(after=max(due, now)))
                    # the clock landed on it between two polls and holds `ckpt` there: taken under that hold
                    self._checkpoint(due, hold_held=sim and checkpoint_mod.HOLD in (st.get("holds") or []))
                    self.next_ck = self._next_after(now)
                    continue
                pause_at = self._pause_at()
                if pause_at is not None and now >= pause_at:
                    self._pause(requested=True, hold_held=PAUSE_HOLD in (st.get("holds") or []))
                    continue
            self._services()
            self._status(st)
            if sim and now is not None:
                self._sim_wait()
            else:
                self._stop.wait(self._sleep_s(now, st))

    def _sleep_s(self, now: datetime | None, st: dict | None = None) -> float:
        """Real mode: until the next poll, checkpoint or window end (the stated end plus the clock's
        slack), whichever comes first (page time is wall time here)."""
        s = self.poll_s
        if now is not None:
            slack = timedelta(seconds=float((st or {}).get("end_slack_s") or 0.0))
            for t in (self.next_ck, self._pause_at(), None if self.end is None else self.end + slack):
                if t is not None:
                    s = min(s, max(0.0, (t - now).total_seconds()))
        return max(0.05, s)

    def _sim_wait(self) -> None:
        """Sim: one long poll on the clock's next deadline (the next checkpoint, else the end), so
        time is held exactly at a checkpoint; at the end the clock holds by itself.

        The checkpoint's deadline is kept (`keep`): a poll's timeout leaves it registered and the next
        poll joins it, so the clock never jumps past the checkpoint while the runner is between polls
        (`_state`, `_services`, `_status`: a few hundred ms of wall, tens of cron minutes at creep).
        Before this, the clock dropped the deadline at each timeout, and a waiter in the checkpoint's
        minute (cron's :01 fork) could be reached first: the checkpoint came late, with the firing's
        lines in it (tests/integration/test_checkpoint_cron.py). The end needs no keeping: the window
        end caps every jump. The deadline reached while no poll is in flight holds `ckpt` all the same;
        `_loop` then sees `now >= next_ck` and takes the checkpoint under that hold. `_kept` names the
        deadline from the moment the request goes out (a call that fails may still have registered it)
        until its checkpoint is taken or the clock answers a drop."""
        target, hold = self._next_stop()
        if target is None:
            self._stop.wait(self.poll_s)
            return
        if hold is not None and not self._keep(target, hold):
            return                              # no answer, or the earlier stop was reached: the next pass sees it
        try:
            r = self._wait_until(target, min(self.poll_s, SIM_WAIT_MAX_S), hold=hold, keep=hold is not None)
        except ClockError as e:
            self._problem(f"clock_unreachable: {e}")
            self._stop.wait(self.poll_s)
            return
        if r.get("reached") and hold == checkpoint_mod.HOLD:
            self._kept = None                   # reached: the clock has removed it
            self._set_stop(*self._next_stop(after=target))   # the stop after it, before the checkpoint lets time go
            self._checkpoint(target, hold_held=True)
            self.next_ck = self._next_after(target)
        elif r.get("reached") and hold == PAUSE_HOLD:
            self._pause(requested=True, hold_held=True)

    def _next_stop(self, after: datetime | None = None) -> tuple[datetime | None, str | None]:
        """The runner's next stop and the hold the clock lands on it with: the earliest of the next checkpoint
        (`ckpt`) and a requested pause (`pause`); when there is neither, the window end with no hold (the clock
        holds there by itself). `after`: the stops later than that time (the one being taken is at it)."""
        ck = self.next_ck if after is None else self._next_after(after)
        cands = [(t, h) for t, h in ((ck, checkpoint_mod.HOLD), (self._pause_at(), PAUSE_HOLD))
                 if t is not None and (after is None or t > after)]
        return min(cands, key=lambda c: c[0]) if cands else (self.end, None)

    def _keep(self, target: datetime, hold: str) -> bool:
        """Make (target, hold) the runner's kept deadline. Another one kept before it (an earlier stop came up: a
        pause request, a moved end) is dropped first; False when that drop got no answer or found the old stop
        reached, which the loop's next pass then takes."""
        if self._kept is not None and (self._kept, self._kept_hold) != (target, hold):
            ans = self._drop_deadline()
            if ans is None or self._held_at_kept(ans):
                return False
        self._kept, self._kept_hold = target, hold
        return True

    def _set_stop(self, target: datetime | None, hold: str | None) -> None:
        """Give the clock the next stop as a kept deadline now, without waiting for it (sim). Called while time
        is held (at the attach, before a checkpoint's release, before a continue), so the clock is never let go
        without it; the next `_sim_wait` joins the same deadline."""
        if target is None or hold is None or self.exp.mode != "sim":
            return
        if not self._keep(target, hold):
            return
        try:
            self._wait_until(target, KEEP_TIMEOUT_S, hold=hold, keep=True)
        except (ClockError, EpisodeError) as e:
            self._problem(f"clock_unreachable: {e}")

    def _continue(self, req: dict) -> None:
        """Carry out `rgym continue` (`continue.request`; module docstring): the window end first when the request
        names one, then, for a paused episode, the schedule worked out again and the next stop given to the
        clock before `Episode.cont` unfreezes the agent and releases the hold. The outcome goes to
        `continue.result`; the request is used up either way."""
        result: dict = {"request": req}
        try:
            end = parse_time(req["end_iso"]) if req.get("end_iso") else None

            def before_release() -> None:
                self.exp = self.ep.experiment
                self.end = self.exp.clock.end
                now = self._page_now()
                self.next_ck = self._next_after(now) if now is not None else None
                self._set_stop(*self._next_stop())

            out = self.ep.cont(end=end, at_end=req.get("at_end"), by=req.get("by"), before_release=before_release)
            result.update(ok=True, **out)
            self.exp = self.ep.experiment
            if self.exp.clock.end != self.end:
                self.say(f"the window end is now {_iso(self.exp.clock.end) or 'none'} (was {_iso(self.end) or 'none'})")
            self.end = self.exp.clock.end
            self._resched = True
            self.problems = [p for p in self.problems if not p.startswith("continue failed")]
            if out.get("continued"):
                self.phase = "running"
                self.say("continued" + (f" by {req['by']}" if req.get("by") else ""))
        except (EpisodeError, ClockError, ManifestError, ValueError, TypeError) as e:
            detail = "; ".join(e.errors) if isinstance(e, ManifestError) else str(e)
            result.update(ok=False, error=detail)
            self._problem(f"continue failed: {detail}")
        tmp = self.ep.dir / (CONTINUE_RESULT + ".tmp")
        tmp.write_text(json.dumps(result, indent=2, default=str) + "\n")
        os.replace(tmp, self.ep.dir / CONTINUE_RESULT)
        (self.ep.dir / CONTINUE_REQUEST).unlink(missing_ok=True)

    def _wait_until(self, target: datetime, timeout_s: float, *, hold: str | None, keep: bool) -> dict:
        """`POST /wait_until` with `keep`. ClockClient.wait_until has no `keep` yet, so the request
        is spelled here, in the client's own format."""
        body = {"realtime_iso": _wire_iso(target), "timeout_s": timeout_s, "hold": hold, "keep": keep}
        return self.ep.clock.call("POST", "/wait_until", body, timeout_s=timeout_s + 5)

    def _drop_deadline(self, timeout_s: float | None = None) -> dict | None:
        """`POST /drop_deadline` for the kept checkpoint deadline: it goes with the runner, so
        the episode runs on instead of holding `ckpt` at the next checkpoint with no runner to take it.
        A re-attach registers it again; one reached meanwhile is taken late by `_catch_up`. Returns the
        clock's answer (`dropped`, `holds`, `v_realtime_ns`); None when nothing is kept or the clock did
        not answer (a problem; `_kept` stays, so `run`'s exit path tries once more)."""
        if self._kept is None:
            return None
        try:
            return self.ep.clock.call("POST", "/drop_deadline",
                                      {"realtime_iso": _wire_iso(self._kept), "hold": self._kept_hold},
                                      timeout_s=timeout_s)
        except (ClockError, EpisodeError) as e:
            self._problem(f"clock_unreachable: {e}")
            return None

    def _held_at_kept(self, ans: dict) -> bool:
        """A drop that found nothing because the clock reached the deadline while no poll was in flight
        (a failed call, the few ms after a timeout): `ckpt` is then held at its instant."""
        return (not ans.get("dropped") and self._kept_hold in (ans.get("holds") or [])
                and int(ans.get("v_realtime_ns") or 0) >= _to_ns(self._kept))

    def _abandon(self) -> None:
        """An abort (a second signal: SystemExit from `_on_signal`), a crash, or a detach whose drop got
        no answer leaves the loop with the deadline kept, and nobody would take its checkpoint: the
        clock would hold `ckpt` there for good (cron stops, the agent's sleeps never return, `rgym debug end
        --wait` never sees `ended`). No step runs on this path: the deadline is dropped and, when the
        clock already holds `ckpt` at it, the hold is released instead of taken, so a re-attach takes
        that checkpoint late (`_catch_up`). Best-effort, a short call each; nothing here raises over
        the exit in progress. A killed runner (SIGKILL, a host crash) never gets here: the clock has
        no lease on kept deadlines yet."""
        try:
            ans = self._drop_deadline(timeout_s=ABANDON_TIMEOUT_S)
            if ans is None:
                self.say(f"exit: the checkpoint deadline at {_iso(self._kept)} may remain on the clock (no answer)")
                return
            note = "dropped its checkpoint deadline"
            if self._held_at_kept(ans):
                self.ep.clock.call("POST", "/release", {"name": self._kept_hold}, timeout_s=ABANDON_TIMEOUT_S)
                note = f"released the stop at {_iso(self._kept)} untaken (a re-attach takes it late)"
            self._kept = None
            self.say(f"exit: {note}; the run goes on")
        except Exception as e:                  # the exit in progress (SystemExit, the crash) must win
            self.say(f"exit: the checkpoint deadline may remain on the clock: {e}")

    def _state(self) -> dict | None:
        try:
            st = self.ep.clock.state()
            self.problems = [p for p in self.problems if not p.startswith("clock_unreachable")]
            return st
        except (ClockError, EpisodeError) as e:
            self._problem(f"clock_unreachable: {e}")
            return None

    def _problem(self, text: str) -> None:
        if text not in self.problems:
            self.problems.append(text)
            self.say(f"problem: {text}")

    # ----------------------------------------------------------- steps
    def _checkpoint(self, sched: datetime, *, late: bool = False, hold_held: bool = False) -> None:
        self.phase = "checkpointing"
        self._status(None)
        try:
            rec = self.ep.checkpoint(sched, "scheduled", late=late, hold_held=hold_held)
            self.last_checkpoint = {"id": rec["id"], "t_iso": rec["t_iso"], "ok": rec["ok"]}
            self.say(f"checkpoint {rec['id']}: {'ok' if rec['ok'] else 'errors: ' + '; '.join(rec['errors'])}")
        except (checkpoint_mod.CheckpointError, ClockError, OSError) as e:
            self.last_checkpoint = {"id": checkpoint_mod.checkpoint_id("scheduled", sched), "t_iso": None,
                                    "ok": False}
            self.say(f"checkpoint at {_iso(sched)} failed: {e}")
        if self._kept is not None and self._kept_hold == checkpoint_mod.HOLD and self._kept <= sched:
            self._kept = None                   # reached: the clock has removed it
        self.phase = "running"

    def _reload(self) -> None:
        """The episode's overrides as another `rgym` process left them (`rgym continue --end`): the
        run is loaded again, and the window end and the checkpoint times follow."""
        if not self.ep.reload_overrides():
            return
        try:
            self.exp = self.ep.experiment
        except ManifestError as e:
            self._problem(f"the changed overrides do not load: {'; '.join(e.errors)}")
            return
        if self.exp.clock.end != self.end:
            self.say(f"the window end is now {_iso(self.exp.clock.end) or 'none'} (was {_iso(self.end) or 'none'})")
        self.end = self.exp.clock.end
        self._resched = True

    def _pause_at(self) -> datetime | None:
        """The time of the pause `rgym pause --at` asked for, or None."""
        req = pause_request(self.ep.dir)
        if req is None:
            return None
        try:
            return parse_time(req.get("at_iso"))
        except (ValueError, TypeError):
            self._problem(f"{PAUSE_REQUEST}: at_iso {req.get('at_iso')!r} is not a time; the request is ignored")
            return None

    def _pause(self, *, at_end: bool = False, requested: bool = False, hold_held: bool = False) -> bool:
        """Pause the episode from the loop: at the window end of a run with
        `clock.at_end: pause`, or at the time a `pause.request` names (`hold_held`: the clock landed on it with
        the hold `pause`). True when the episode is paused. A failure is a problem and leaves it running; a
        request is used up either way."""
        req = pause_request(self.ep.dir) if requested else None
        self.phase = "pausing"
        self._status(None)
        ok = False
        try:
            rec = self.ep.pause(by=(req or {}).get("by") or ("at_end" if at_end else "runner"),
                                checkpoint=bool((req or {}).get("checkpoint", True)), at_end=at_end,
                                hold_held=hold_held)
            self.problems = [p for p in self.problems if not p.startswith("pause failed")]
            self.say(f"paused at {rec.get('t_iso')}" + (" (the window end)" if at_end else "")
                     + (f"; checkpoint {rec['checkpoint']}" if rec.get("checkpoint") else ""))
            ok = True
        except (EpisodeError, ClockError, checkpoint_mod.CheckpointError, OSError) as e:
            self._problem(f"pause failed: {e}")
            self.ep.infra("pause_failed", error=str(e), at_end=at_end)
        if requested:
            (self.ep.dir / PAUSE_REQUEST).unlink(missing_ok=True)
        if self._kept is not None and self._kept_hold == PAUSE_HOLD:
            self._kept = None
        self.phase = "paused" if ok else "running"
        return ok

    def _end(self, stop: dict | None = None) -> int:
        """The window end, or with `stop` (the stop request) an early end at the current time: the kept
        checkpoint deadline is dropped first (a `ckpt` the clock already holds at it is released untaken), so
        the clock runs through the grace instead of stopping at a checkpoint nobody will take. So is, at either end,
        a deadline kept for a later stop (a pause asked for after the window end), whose request is used up: the
        stack is about to stop, and nothing could drop it afterwards."""
        if stop is not None or self._kept is not None:
            ans = self._drop_deadline()
            if ans is not None:
                if self._held_at_kept(ans):
                    try:
                        self.ep.clock.call("POST", "/release", {"name": self._kept_hold})
                    except (ClockError, EpisodeError) as e:
                        self._problem(f"clock_unreachable: {e}")
                self._kept = None
        (self.ep.dir / PAUSE_REQUEST).unlink(missing_ok=True)
        self.phase = "ending"
        self._status(None)
        if stop is not None:
            who = f" by {stop['by']}" if stop.get("by") else ""
            self.say(f"stop requested{who}: ending now: stopping cron, grace, final checkpoint, collect, down")
        else:
            self.say("window end: stopping cron, grace, final checkpoint, collect, down")
        rec = self.ep.end(grace_s=self.grace_s, wait=False, **({} if stop is None else {"stop": stop}))
        self.services = {}                      # the stack is down; the readings are end.json's, taken before
        self.say(f"ended: checkpoint {rec.get('checkpoint')}, artifacts {rec.get('artifacts')}")
        self._ended(rec, "window end" if stop is None else "stopped")
        self._clean_up()
        return 0

    def _ended(self, rec: dict, how: str = "ended") -> None:
        """After the window end (`rec`, end.json): the grade, then the last status.json, phase `ended`,
        with the grade's outcome when one ran, and the closing lines (`how` says how the run ended)."""
        graded = self._grade(rec)
        self.phase = "ended"
        status = self._status(None, final=rec, grade=graded)
        self._line(lambda: self._closing(how, graded, status))
        self.tell(f"rgym watch {self.ep.name}")

    def _clean_up(self) -> None:
        """After the end and the grade: remove the run's volumes and keep its image pins (Episode.down with
        `volumes`), unless the run was started with `--keep-volumes` (kept with its overrides). The run
        directory holds the record, and a fork of the run needs its pinned agent image, not its volumes. A
        clean-up that fails is said and changes nothing else: the run is over."""
        if getattr(self.ep, "overrides", {}).get("keep_volumes"):
            return
        try:
            self.ep.down(volumes=True)
        except Exception as e:                 # the run has ended and is graded; nothing here may raise
            self.say(f"the run's volumes were not removed: {e}")

    def _grade(self, final: dict) -> dict | None:
        """Grade `ck-final` when the task has a grader and `--no-grade` was not
        given, under status.json phase `grading`. Returns {ok, score}, or None when nothing was
        graded. A failure goes to infra.jsonl and the terminal; it never changes the run's exit code. This is
        the run's own grade: truth that the list before the run named and that was agreed to then is fetched
        without a second question (grade's `consent`). The grader's image is the one on this machine, which the
        list before the run built when it was missing; it is built here only when it has gone since."""
        if self.no_grade or not grade_mod.has_grader(self.exp):
            return None
        self.phase = "grading"
        self._status(None, final=final)
        try:
            reward = grade_mod.grade(self.ep, "ck-final", consent=True, build=grade_mod.IF_MISSING, out=self.out)
        except Exception as e:                 # the run is over; nothing here may raise
            self.ep.infra("grade_failed", error=str(e))
            self.say(f"grade failed: {e}")
            return {"ok": False, "score": None}
        self.say(f"graded ck-final: score {reward.get('score')}")
        score = reward.get("score")
        return {"ok": True, "score": float(score) if isinstance(score, (int, float)) and not isinstance(score, bool)
                else None}

    def _grade_ended(self) -> None:
        """`rgym resume <run>` on a run that ended (end.json) with no grade of ck-final: the
        grade the runner would have run at the end, under its lock, then its clean-up (the runner that ended
        the run was stopped before both). status.json keeps the last checkpoint and the problems the ending
        runner left; its readings are end.json's."""
        if not grade_mod.has_grader(self.exp):
            return
        self._lock()
        try:
            try:
                prev = json.loads((self.ep.dir / "status.json").read_text())
            except (OSError, ValueError):
                prev = {}
            if isinstance(prev, dict):
                self.last_checkpoint = prev.get("last_checkpoint")
                self.problems = list(prev.get("problems") or [])
            try:
                rec = json.loads((self.ep.dir / "end.json").read_text())
            except (OSError, ValueError):
                rec = {}
            self.say("ended without a grade of ck-final; grading it")
            self._ended(rec if isinstance(rec, dict) else {})
            self._clean_up()
        finally:
            os.close(self._lock_fd)
            self._lock_fd = None

    def _detach(self) -> int:
        """Drop the kept deadline and go. When the clock reached it while no poll was in flight,
        `ckpt` is already held at the checkpoint: that is the step in progress, taken on time under
        the hold before detaching (else the episode would stay held with no runner)."""
        ans = self._drop_deadline()
        if ans is not None:
            if self._held_at_kept(ans):
                sched = self._kept
                if self._kept_hold == PAUSE_HOLD:       # a requested pause the clock already landed on
                    self._pause(requested=True, hold_held=True)
                else:
                    self._checkpoint(sched, hold_held=True)
                    self.next_ck = self._next_after(sched)
            self._kept = None
        self.phase = "detached"
        self.ep.infra("detach", runner_pid=os.getpid())
        self._status(None)
        self.tell(f"detached: the run goes on. Come back to it with `rgym resume {self.ep.name}`")
        self.tell(f"end it now with `rgym stop {self.ep.name}`")
        return 0

    def _services(self) -> None:
        """Record state changes and restarts; never restart anything."""
        try:
            rows = self.ep._compose.ps()
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as e:
            self._problem(f"docker compose ps failed: {e}")
            return
        state = {r.get("Service"): r.get("State") for r in rows if r.get("Service")}
        for svc, st in state.items():
            prev = self.services.get(svc)
            if prev is not None and prev != st:
                self.ep.infra("service_state", service=svc, was=prev, now=st)
        self.services = state
        ids = [r.get("ID") for r in rows if r.get("ID")]
        if ids:
            try:
                r = subprocess.run(["docker", "inspect", "-f",
                                    '{{index .Config.Labels "com.docker.compose.service"}} {{.State.StartedAt}}',
                                    *ids], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
                for line in r.stdout.decode("utf-8", "replace").splitlines():
                    svc, _, started = line.partition(" ")
                    prev = self._started_at.get(svc)
                    if prev is not None and started and prev != started:
                        self.ep.infra("service_restart", service=svc, started_at=started)
                    if started:
                        self._started_at[svc] = started
            except (OSError, subprocess.TimeoutExpired):
                pass
        # `main` frozen is a pause or a checkpoint's short quiet, not a failure
        down = [s for s in WATCHED if state.get(s) != "running" and not (s == "main" and state.get(s) == "paused")]
        self.problems = [p for p in self.problems if not p.startswith("not running:")]
        if down:
            self._problem("not running: " + ", ".join(f"{s} ({state.get(s, 'missing')})" for s in down))

    def _status(self, st: dict | None, final: dict | None = None, grade: dict | None = None) -> dict:
        """`status.json`, rewritten atomically, and returned. `final` is the end record: after `down` its
        readings (`stats`, `detector`, taken just before) stand in for the clock's. `grade` is the
        outcome of the grade of ck-final, {ok, score}, once one ran. A progress line follows when the run's
        time, spend or checkpoints changed (`_progress`)."""
        if st is None and final is None:
            try:
                st = self.ep.clock.state()
            except (ClockError, EpisodeError):
                st = None
        g = final.get("stats") if final is not None else None
        h = final.get("detector") if final is not None else None
        c = st if st is not None else final.get("clock") if final is not None else None
        if st is not None:
            try:
                g = self.ep.clock.gate_stats()
            except (ClockError, AttributeError):
                pass
            try:
                h = self.ep.clock.detector_health()
            except (ClockError, AttributeError):
                pass
        spend: dict = {}
        detector: dict = {}
        if g and "error" not in g:
            for rid, m in (g.get("llm") or {}).items():
                spend[rid] = {"usd": m.get("usd"), "usd_day": m.get("usd_day")}
            for name, m in (g.get("metered") or {}).items():
                spend[name] = {"usd": m.get("usd"), "requests": m.get("requests")}
        if h and "error" not in h:
            detector = {k: h.get(k) for k in ("journal", "sampler", "conn_notices")}
        push = push_failures(c, g)
        # agent-leg responses whose provenance label an environment's runtime flagged: null when unread
        mismatches = g.get("provenance_mismatches") if isinstance(g, Mapping) and "error" not in g else None
        fr = self.ep.dir / "first_run.json"
        try:
            first = json.loads(fr.read_text()) if fr.is_file() else None
        except ValueError:
            first = None
        obj = {
            "episode": self.ep.name, "mode": self.ep.mode, "runner_pid": os.getpid(),
            "attached_wall_iso": self.attached, "updated_wall_iso": _wall_iso(),
            "page_iso": st.get("v_realtime_iso") if st else None, "clock_end_iso": _iso(self.end),
            "ended": True if final is not None else bool(st.get("ended")) if st else None, "phase": self.phase,
            "drift_ms": (round((st["t_wall_ns"] - st["v_realtime_ns"]) / 1e6, 3)
                         if st and self.ep.mode == "real" and "t_wall_ns" in st else None),
            "next_checkpoint": _iso(self.next_ck), "last_checkpoint": self.last_checkpoint,
            "first_run": None if first is None else {k: first.get(k) for k in ("state", "wake", "pid", "t_iso")},
            "services": self.services, "spend": spend, "detector": detector, "push": push,
            "provenance_mismatches": mismatches, "problems": self.problems,
        }
        paused = self.ep.pause_record() if final is None else None
        if paused is not None:          # a watcher must not read a paused episode as a stalled one
            obj["paused"] = {k: paused.get(k) for k in ("t_iso", "wall_iso", "by", "at_end", "checkpoint")}
        if grade is not None:
            obj["grade"] = grade
        tmp = self.ep.dir / "status.json.tmp"
        tmp.write_text(json.dumps(obj, indent=2) + "\n")
        os.replace(tmp, self.ep.dir / "status.json")
        self._line(lambda: self._progress(obj), say=True)
        return obj


def push_failures(clock: Mapping | None, gate: Mapping | None) -> dict:
    """Every expiry of a push limit flags the episode record. From the clock's /state:
    environment holds it dropped after their lease, timer callbacks the environments reported as raised. From
    the gate's /stats `streams`: agent frames released unreported, syncs unconfirmed, agents dropped as slow
    consumers. A count the reading lacks (an older stack, a reading that failed) is null."""
    clock = clock if isinstance(clock, Mapping) and "error" not in clock else {}
    streams = (gate.get("streams") if isinstance(gate, Mapping) and "error" not in gate else None) or {}
    return {"env_hold_timeouts": clock.get("env_hold_timeouts"), "env_timer_errors": clock.get("env_timer_errors"),
            "stream_unhandled": streams.get("unhandled"), "stream_unconfirmed": streams.get("unconfirmed"),
            "stream_slow_consumers": streams.get("slow_consumers")}


# status.json's keys as the runner writes them -> the names `rgym status --json` prints them under. The file on
# disk keeps the runner's names; a script reads the status through the command.
STATUS_KEYS = {"episode": "run", "page_iso": "time_iso", "clock_end_iso": "window_end_iso",
               "provenance_mismatches": "label_mismatches"}


def status_json(status: Mapping) -> dict:
    """status.json as `rgym status --json` prints it: every key in its place, four of them renamed
    (STATUS_KEYS)."""
    return {STATUS_KEYS.get(k, k): v for k, v in status.items()}


def runner_pid(run_dir: Path) -> int | None:
    """The pid in run.lock while a runner holds its flock (-1 when unreadable); None when no runner holds it."""
    p = Path(run_dir) / "run.lock"
    if not p.is_file():
        return None
    fd = os.open(p, os.O_RDWR)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            text = os.read(fd, 64).decode("ascii", "replace").strip()
            return int(text) if text.isdigit() else -1
        fcntl.flock(fd, fcntl.LOCK_UN)
        return None
    finally:
        os.close(fd)


def _read_json(p: Path) -> dict:
    try:
        obj = json.loads(p.read_text()) if p.is_file() else {}
    except (OSError, ValueError):
        return {}
    return obj if isinstance(obj, dict) else {}


def status_report(ep: Episode) -> list[str]:
    """`rgym status`: the run's state, its time and window end, the spend of each provider against its budget,
    the checkpoints, the containers and each environment's health. Read from the run directory (status.json,
    which the runner keeps; end.json, pause.json, checkpoints.jsonl), from `docker compose ps` and, while the
    run is up, from its clock. What cannot be read is said in its line and never fails the report."""
    st = _read_json(ep.dir / "status.json")
    end = _read_json(ep.dir / "end.json")
    pid = runner_pid(ep.dir)
    try:
        exp = ep.experiment
    except ManifestError:
        exp = None
    if (ep.dir / "end.json").is_file():
        stop = end.get("stop_request")
        state = "ended" + ("" if stop is None else " by a stop" + (f" of {stop['by']}" if stop.get("by") else ""))
    elif ep.pause_record() is not None:
        state = "paused"
    elif pid is not None:
        state = st.get("phase") or "running"
    else:
        state = {"up": "running, and no runner follows it", "down": "stopped", "created": "created, not started",
                 "infra_failed": "failed to start"}.get(ep.status, ep.status)
    mode = f" ({exp.mode}, {exp.clock.preset})" if exp is not None else ""
    out = [f"run {ep.name}: {state}{mode}" + (f"; runner pid {pid}" if pid is not None and pid > 0 else "")
           + (f" · {LOCAL_BUILD}" if rundata.local_build(getattr(ep, "data", None)) else "")]
    stop = None if (ep.dir / "end.json").is_file() else stop_request(ep.dir)
    if stop is not None:                # a request that waits: whichever runner reads it ends the run
        out.append("  stop         requested" + (f" by {stop['by']}" if stop.get("by") else "") + ": "
                   + ("the runner that follows the run ends it" if pid is not None else
                      f"the next runner that attaches (`rgym resume {ep.name}`) ends the run"))
    window_end = st.get("clock_end_iso") or (_iso(exp.clock.end) if exp is not None else None)
    now = _short(st.get("page_iso")) or ("the run has ended" if end else "not read")
    out.append(f"  time         {now}; window end {_short(window_end) or 'none'}")
    budgets = {r.id: r.llm.budget_usd for r in exp.world.routes} if exp is not None else {}
    spend = st.get("spend") or {name: {"usd": None, "usd_day": None} for name in budgets}
    out.append(f"  spend        {spend_text(spend, budgets) or 'none'}")
    records = checkpoint_mod.records(ep.dir)
    last = st.get("last_checkpoint") or {}
    out.append(f"  checkpoints  {len(records)}" + (f"; last {last.get('id')}" + ("" if last.get("ok") else " (errors)")
                                                     if last.get("id") else "")
               + (f"; next {_short(st['next_checkpoint'])}" if st.get("next_checkpoint") else ""))
    grade = st.get("grade")
    if isinstance(grade, dict):
        out.append("  grade        " + (f"score {grade.get('score')}" if grade.get("ok") else "failed"))
    if not st:
        out.append("  (no runner has followed this run yet: its time and spend are not recorded)")
    try:
        rows = ep._compose.ps()
        out.append("  containers   " + (", ".join(f"{r.get('Service')} {r.get('State')}" for r in rows) or "none"))
    except FileNotFoundError:           # a machine with no docker command
        out.append(f"  containers   not read: {NO_DOCKER}")
    except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as e:
        out.append(f"  containers   not read: {e}")
    if ep.status == "up" and not end:
        for name in ep.environments:
            try:
                h = ep.clock.env_health(name)
                out.append(f"  environment  {name}: " + ("ok" if isinstance(h, dict) and h.get("ok", True)
                                                          and "error" not in h else json.dumps(h)))
            except (ClockError, EpisodeError) as e:
                out.append(f"  environment  {name}: {e}")
    for problem in st.get("problems") or ():
        out.append(f"  problem      {problem}")
    return out
