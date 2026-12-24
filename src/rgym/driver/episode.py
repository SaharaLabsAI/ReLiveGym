"""Episode API: one episode = one Compose project.

    ep = Episode.create("tasks/probes/time-smoke/tests/configs/sim.yaml")
    ep.up()
    r = ep.exec("date -u +%s; sleep 3600; date -u +%s")
    ep.collect(); ep.down(purge=True, force=True)

Also: images pinned at create, create-time overrides, `resume` and a
`down` that keeps volumes, the exec's own kill set, the first run,
checkpoints and the window end with the final checkpoint. `rgym run`
(src/rgym/driver/run.py) calls these on the run's schedule.

For a service that launches runs:
the run seed tree with the task's `assets.run_file`, `main`'s limits as a create override
and the rgym checkout and the run's content digest in episode.json.

The driver runs on the host and talks to the clock only (through the
published loopback port); everything else is `docker compose …`.
"""

from __future__ import annotations

import fcntl
import io
import json
import logging
import os
import random
import re
import secrets
import shutil
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import Iterator, Mapping, Sequence

import yaml

from rgym import bodypack, manifest, harness as profiles, record, runfile
from rgym.config import providers
from rgym.driver import artifacts, dotenv, images, needs, rundata
from rgym.driver import checkpoint as checkpoint_mod
from rgym.driver import compose as compose_mod
from rgym.driver import seccomp as seccomp_mod
from rgym.driver import worldinfo
from rgym.driver.clockclient import ClockClient, ClockError
from rgym.driver.compose import Compose
from rgym.driver.images import image_exists
from rgym.manifest import Experiment, ManifestError
from rgym.harness import cron as cron_mod

__all__ = ["Episode", "ExecResult", "EpisodeError", "ExecTimeout", "InfraFailed", "NoRun", "SpanError", "NoWakes",
           "BadOverride",
           "DataError", "check_spans", "check_window", "check_end", "exec_kill_set", "pin_tag", "rgym_commit",
           "rgym_provenance", "PAUSE_HOLD",
           "PAUSE_FILE", "RESTART_FILE", "RESTORE_DIRNAME", "SCHEDULE_FILE", "docker_problem", "NO_DOCKER",
           "image_id", "pin_missing", "remove_tree"]

log = logging.getLogger("rgym.driver")

POLL_S = 0.005                  # step 4 poll of clock.ps() (the command runs untimed until step 6)
LAUNCH_TIMEOUT_S = 30.0         # step 4: process never appeared
RELAXED_AFTER_S = 1.0           # step 4: accept a candidate whose cmdline does not match
WATCH_S = 2.0                   # infra / window-end checks while an exec runs
SURVIVE_POLLS = 5               # after the docker client exited: looks at the process it started ...
SURVIVE_POLL_S = 0.1            # ... this far apart (a normal exit is gone at the first look)
POOL_RETRIES = 10
LEDGER_DIR = compose_mod.LEDGER_DIR    # in the gate: ledger.jsonl (current hour), ledger-<YYYYMMDDHH>.jsonl, manifest.jsonl
AGENT_CRONTAB = record.AGENT_CRONTAB
STATUSES = ("created", "up", "infra_failed", "down")
FIRST_RUN_FIND_S = 10.0         # the first run's process is looked for this long
DETECTOR_DIR = compose_mod.DETECTOR_DIR
SEED_CLI_DIR = "seed-cli"       # the run's seed tree of the CLI features (compose.cli_seed_files)
SEED_RUN_DIR = "seed-run"       # the run's seed tree of the world's agent.run_file (run_file_payload)
SEED_FILES_DIR = "seed-files"   # the run's copies of the world's seed folders, <n>/ for agent.seed[n]
GIT_TIMEOUT_S = 5.0             # each git call of the provenance; a slower one records null
SECCOMP_FILE = "seccomp.json"   # main's seccomp profile, for a CLI profile with SECCOMP_ENOSYS
CLI_LABEL = "rgym.harness"            # the CLI profile an agent image was built for (its LABEL)
DOCKER_ANSWER_S = 20.0          # how long Docker gets to say that it is there (docker_problem)
NO_DOCKER = images.NO_DOCKER      # a machine with no docker command, as every command says it
_RE_EXIT_HOLD = re.compile(r"^exit-\d+$")
# Pausing, continuing and forking
PAUSE_HOLD = "pause"            # the clock hold of a paused episode (sim; logged and without effect in real mode)
DOWN_HOLD = "down"              # held while `down` saves the clock's time state, so the table does not move under it
RESTORE_DIRNAME = "restore"     # runs/<episode>/restore/: what the clock, the gate and the detector start from
PAUSE_FILE = "pause.json"       # the pause in force; moved into PAUSES_FILE when the episode goes on
PAUSES_FILE = "pauses.jsonl"
RESTART_FILE = "restart.json"   # the agent's computer was started again (resume, fork): the runner's restart run
SCHEDULE_FILE = "schedule.json"  # the resolved schedule: the crontab as installed and every command the runner starts
QUIET_DRAIN_S = 900.0           # a quiet waits this long (wall) for model calls under way, then goes on undrained
QUIET_SETTLE_S = 5.0            # after the freeze: this long for the gate's agent-side work to come to rest
QUIET_POLL_S = 0.2
RESTORED_WAIT_S = 1800.0        # a fork waits this long for each environment's check of its restored state
# A fresh cron takes the minute it starts in as done, and Debian cron starts a minute's jobs at :01. So a sim clock
# that is started again (a resume, a fork) at a time in the first second of a minute, as at every scheduled
# checkpoint on a cadence's minute, would lose that minute's slot, which the stopped cron had not yet run. Such a
# clock comes back RESTART_LEAD_NS before the minute instead, and lands on the saved time once the agent's
# container has booted (Episode._land): cron, started in the minute before, runs the slot as the stopped one would
# have. The price: a file stamped while the stopped clock was held at the saved instant (between a checkpoint's hold
# and the freeze of the agent's container) reads the lead's start, RESTART_LEAD_NS before the minute, instead of
# the saved instant (a table record never maps past the start of the next: src/rgym/clock/page.py real_to_virtual). Every
# stamp taken before that hold keeps its value. At any other saved time a fresh cron is where the stopped one was,
# and the clock starts at the saved time itself. So it does when the stopped cron had itself started inside that
# minute (a pause in the first second of an episode, whose first run the runner fires): that cron had taken the
# minute as done, and the new one must too. A saved state says when its stack booted (`boot_ns`, Episode.boot_ns).
RESTART_LEAD_NS = 100_000_000
CRON_FORK_NS = 1_000_000_000
MINUTE_NS = 60_000_000_000
LAND_HOLD = "land"
LAND_TIMEOUT_S = 120.0
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_rng = random.Random()          # the X of a subnet retry (seeded from the OS, so two drivers differ)


class EpisodeError(RuntimeError):
    """`.result` is the `ExecResult` of the exec that failed, when a command
    was started: what was captured is also in `exec/<NNN>.*`. `code` is the exit code of a command that ends
    on the error: 1, it could not be done; a subclass whose input was wrong says 2."""
    code = 1

    def __init__(self, message: str, result: "ExecResult | None" = None):
        super().__init__(message)
        self.result = result


class NoRun(EpisodeError):
    """A name or a folder that is no run directory."""
    code = 2


def run_dir(run: str | Path, runs_dir: Path = Path("runs")) -> Path:
    """The run directory `RUN` names: a value that starts with ./, ../ or / is a path, always; any other is the
    path of a run directory when one is there, else a run's name under `runs_dir`."""
    p = Path(run)
    if str(run).startswith(("./", "../", "/")) or (p / "episode.json").is_file():
        return p
    return Path(runs_dir) / str(run)


def not_a_run(run: str | Path, runs_dir: Path = Path("runs")) -> str:
    """Why `RUN` (as run_dir reads it) opens no run, and where runs are looked for."""
    d = run_dir(run, runs_dir)
    if d != Path(runs_dir) / str(run):
        return f"{run} is not a run directory: {'rgym made no run there' if d.is_dir() else 'there is no such folder'}"
    return (f"{run} is not a run under {runs_dir}/ (give --runs-dir DIR before the command for runs kept in another "
            "folder, or the run directory's path)")


class SpanError(EpisodeError):
    """A run's window that leaves the time range an environment's data covers (check_spans)."""
    code = 2


class DataError(EpisodeError):
    """A run that cannot go on with the data it recorded (a local build that is gone, a folder that is no longer
    what the run was given), or a window end that its data does not reach. `code` is the refusal's own."""

    def __init__(self, message: str, code: int = 1):
        super().__init__(message)
        self.code = code


class NoWakes(EpisodeError):
    """A restart wake named for a run whose schedule has no wakes (check_wake): a flag that does not go with
    the run."""
    code = 2


class BadOverride(EpisodeError):
    """A change of a run's recorded overrides that the run would not load with (Episode.check_overrides): a flag
    whose value does not go with the run."""
    code = 2


class ExecTimeout(EpisodeError):
    """`exec` ran past `timeout_s`; `.result` is what was captured."""


class InfraFailed(EpisodeError):
    """A harness service died while an exec ran; `.result` is what was captured."""


@dataclass
class ExecResult:
    exit_code: int
    stdout: str
    stderr: str
    wall_s: float
    pid: int | None
    n: int
    ended: bool = False


def _subnet_taken(stderr: str) -> bool:
    """`docker compose up` failed because one of our /28s overlaps an existing
    network. The IPAM allocator says "Pool overlaps with other one on this
    address space"; the bridge driver of Engine 29 says "conflicts with
    network … networks have overlapping IPv4". Exhausted default pools
    ("all predefined address pools have been fully subnetted", before Engine
    28 "could not find an available, non-overlapping IPv4 address pool") are
    not this: another X would not help."""
    return any(s in stderr for s in ("Pool overlaps", "networks have overlapping IPv4", "conflicts with network"))


def _wall_iso() -> str:
    t = datetime.now(timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond:06d}Z"


def _iso_ns(ns: int) -> str:
    t = _EPOCH + timedelta(microseconds=ns // 1000)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond:06d}Z"


def lead_time_state(ts: Mapping) -> dict:
    """A clock's time state (`GET /time_state`) as a clock is started from it again (RESTART_LEAD_NS above): in
    sim, a saved time in the first second of a minute becomes a start just before that minute, with the saved
    time as `land_ns`; any other state is returned as it is. So is one whose stack booted inside that minute
    (`boot_ns`): its cron owed the minute's slot nothing. A state that does not say when its stack booted is
    taken as one that booted earlier."""
    out = dict(ts)
    v = ts.get("v_realtime_ns")
    if ts.get("mode") == "sim" and isinstance(v, int) and not isinstance(v, bool) and v % MINUTE_NS < CRON_FORK_NS:
        boot = ts.get("boot_ns")
        if isinstance(boot, int) and not isinstance(boot, bool) and boot >= v - v % MINUTE_NS:
            return out
        start = v - v % MINUTE_NS - RESTART_LEAD_NS
        out.update(v_realtime_ns=start, v_realtime_iso=_iso_ns(start), land_ns=v)
    return out


def _git(*args: str) -> str | None:
    """`git -C <the rgym tree> …` (provenance): its stdout, or None when git is missing, fails or takes longer than
    GIT_TIMEOUT_S. Never raises."""
    try:
        r = subprocess.run(["git", "-C", str(manifest.ROOT), *args], stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, timeout=GIT_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else None


def rgym_commit() -> str | None:
    """The commit of the rgym checkout the driver runs from (`git rev-parse HEAD`); None when it is not a checkout
    of its own (an installed copy inside another repository counts as none) or git cannot tell."""
    out = _git("rev-parse", "--show-toplevel", "HEAD")
    lines = (out or "").splitlines()           # one answer a line: the toplevel may hold spaces
    if len(lines) != 2:
        return None
    try:
        same = Path(lines[0]).resolve() == manifest.ROOT.resolve()
    except OSError:
        return None
    return lines[1] if same else None


def rgym_provenance() -> dict:
    """The provenance, episode.json `rgym`: {commit, dirty}, `dirty` whether `git status --porcelain` lists anything
    (untracked files included); each null when git cannot tell."""
    commit = rgym_commit()
    # no index refresh: a plain status rewrites .git/index under its lock, a write into the checkout
    status = _git("--no-optional-locks", "status", "--porcelain") if commit is not None else None
    return {"commit": commit, "dirty": None if status is None else bool(status.strip())}


def _uid_of(user: str) -> int | None:
    """The uid step 4 expects: agent -> 1000, root -> 0, numeric as given."""
    name = str(user).split(":", 1)[0]
    if name == "agent":
        return 1000
    if name == "root":
        return 0
    return int(name) if name.isdigit() else None


def _base(s: str) -> str:
    return s.rsplit("/", 1)[-1]


def find_exec_process(procs: Sequence[Mapping], before: set, uid: int | None, want: str,
                      relaxed: bool = False) -> Mapping | None:
    """Step 4 of `_exec`: the process `docker exec` started. A candidate is new
    (not in `before`), has `ppid == 0` and `pid != 1` and the exec user's uid,
    and the basename of its cmdline[0] or cmdline[1] equals `want`. With
    `relaxed` the cmdline test is dropped. Lowest pid wins."""
    cands, loose = [], []
    for p in procs:
        if (p.get("pid"), p.get("starttime")) in before or p.get("ppid") != 0 or p.get("pid") == 1:
            continue
        if uid is not None and p.get("uid") != uid:
            continue
        loose.append(p)
        cmdline = p.get("cmdline") or []
        if any(_base(str(c)) == want for c in cmdline[:2]):
            cands.append(p)
    if not cands and relaxed and loose:
        log.warning("exec: no process named %r; taking pid %s (%s)", want,
                    min(x["pid"] for x in loose), "the command replaced itself")
        cands = loose
    if not cands:
        return None
    if len(cands) > 1:
        log.warning("exec: %d candidate processes for %r, taking the lowest pid", len(cands), want)
    return min(cands, key=lambda p: p["pid"])


def exec_kill_set(procs: Sequence[Mapping], before: set, found: Mapping | None) -> set[int]:
    """What a timed-out or window-ended exec kills: processes new
    since `before` that are `found` or its descendants (by ppid), plus, when
    `found` leads its own session, the new processes of that session.
    Nothing when `found` is unknown. A cron firing, the first run and the
    agent's own loops are never in it."""
    if found is None:
        return set()
    new = {p["pid"]: p for p in procs if (p.get("pid"), p.get("starttime")) not in before and p.get("pid") != 1}
    root = found["pid"]
    kill = {root}
    children: dict[int, list[int]] = {}
    for pid, p in new.items():
        children.setdefault(p.get("ppid"), []).append(pid)
    stack = [root]
    while stack:
        for c in children.get(stack.pop(), []):
            if c not in kill:
                kill.add(c)
                stack.append(c)
    me = next((p for p in procs if p.get("pid") == root), found)
    if me.get("sid") is not None and me.get("sid") == root:
        kill |= {pid for pid, p in new.items() if p.get("sid") == root}
    return kill


def pin_tag(tag: str, project: str) -> str:
    """`<repository>:rgym-<project>`: a second tag on the image id the
    episode was created with, so a later rebuild of `tag` does not change it."""
    ref = tag.split("@", 1)[0]
    name, sep, last = ref.rpartition(":")
    repo = name if sep and "/" not in last else ref
    return f"{repo}:rgym-{project}"


def _docker(*args: str, timeout: float = 60) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)


def _image_id(tag: str) -> str | None:
    try:
        r = _docker("image", "inspect", "-f", "{{.Id}}", tag)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    return r.stdout.decode().strip() or None


def docker_problem() -> str | None:
    """Why Docker cannot be asked anything, or None when it answers (`docker version` asks the daemon). With
    Docker stopped or not installed every image looks missing, so a command asks this before it blames one."""
    try:
        r = _docker("version", "--format", "{{.Server.Version}}", timeout=DOCKER_ANSWER_S)
    except FileNotFoundError:
        return NO_DOCKER
    except OSError as e:
        return f"Docker is not reachable: {e}"
    except subprocess.TimeoutExpired:
        return f"Docker is not reachable: it gave no answer within {DOCKER_ANSWER_S:.0f} s"
    if r.returncode == 0:
        return None
    said = [line.strip() for line in r.stderr.decode("utf-8", "replace").splitlines() if line.strip()]
    return "Docker is not reachable: " + (said[-1] if said else f"docker version exited {r.returncode}")


def image_id(ref: str) -> str | None:
    """The id of the image `ref` (a tag or an id) in the local image store; None when it is not there, or when
    Docker cannot be asked."""
    return _image_id(ref)


def pin_missing(image_ids: Mapping[str, str]) -> str | None:
    """The refusal for a fork whose parent's image, by the id the parent pinned (`image_ids`: tag -> id), is no
    longer in the local image store, or None. A fork runs on its parent's image and never on a rebuild of it, so
    `rgym fork` asks this before its list, and Episode.create asks it again."""
    for tag, want in image_ids.items():
        if _image_id(want) != want:
            return (f"image {tag}: the id {want[:19]} that the parent ran on is not in the local image store; a "
                    "fork runs on its parent's image only")
    return None


def remove_tree(path: str | Path, *, ignore_errors: bool = False) -> None:
    """shutil.rmtree that also removes a folder its owner may not write to: a run's copy of a seed folder keeps
    the folder's modes, and a read-only directory in it refuses the plain removal. Then every directory under
    `path` is given the owner's read, write and search bits, and the removal is tried once more. A `path` that
    does not exist is no error; `ignore_errors` as for shutil.rmtree."""
    try:
        shutil.rmtree(path)
        return
    except FileNotFoundError:
        return
    except PermissionError:
        pass
    except OSError:
        if ignore_errors:
            return
        raise

    def writable(p: str) -> None:
        try:
            if not os.path.islink(p):
                os.chmod(p, stat.S_IMODE(os.lstat(p).st_mode) | stat.S_IRWXU)
        except OSError:
            pass
    writable(str(path))
    for d, dirs, _ in os.walk(path):    # top down: a directory is made readable before the walk enters it
        for name in dirs:
            writable(os.path.join(d, name))
    shutil.rmtree(path, ignore_errors=ignore_errors)


def _untar(fh, dest: Path, *, folder: bool) -> list[str]:
    """Unpack the tar stream `fh` that `docker cp CONTAINER:SRC -` writes, to `dest`, and return the members
    that were not unpacked, each with why. `folder`: SRC ended in `/.`, the stream's first member is that
    folder, and its contents go into `dest`; else the stream holds one file, which becomes `dest`.
    Each file, folder and link keeps its mode and its time. A folder is writable by its owner while what is in it
    is written, and gets its own mode back at the end, deepest first, so a folder that is read-only in the
    container is read-only here too and still holds its files. An existing file or link in the way is replaced.
    The names come from the container, which the agent writes: a name that is absolute, holds `..`, or lies
    under a link is refused, so nothing is written outside `dest`. A hard link is made to the file unpacked
    before under that name, never through a link (a hard link to a link is that link again), so no file
    outside `dest` gets a second name inside it. Devices and pipes are left out."""
    problems: list[str] = []
    folders: list[tuple[Path, int, float]] = []         # (path, mode, time), restored at the end
    real: set[Path] = set()                             # the folders under dest made or checked as folders here
    root: str | None = None
    names: dict[str, Path] = {}                         # a member's name -> where it went, for hard links

    def where(name: str) -> Path | None:
        nonlocal root
        if not folder:
            return dest
        if root is None:                                # the first member: the folder SRC names
            root = name.rstrip("/")
        rest = name.rstrip("/")
        if rest == root:
            return dest
        if not rest.startswith(root + "/"):
            return None
        parts = [p for p in rest[len(root) + 1:].split("/") if p not in ("", ".")]
        if not parts or ".." in parts:
            return None
        return dest.joinpath(*parts)

    def parent_ok(path: Path) -> bool:
        """Every folder between dest and `path` is a folder, not a link; one that is missing is made."""
        d = path.parent
        chain = []
        while d != dest and d not in real:
            chain.append(d)
            d = d.parent
        for d in reversed(chain):
            try:
                st = os.lstat(d)
            except FileNotFoundError:
                d.mkdir()
            else:
                if not stat.S_ISDIR(st.st_mode):
                    return False
            real.add(d)
        return True

    def clear(path: Path) -> None:
        """Make way for a file or a link: what stands there, unless it is a folder (which is refused)."""
        if os.path.lexists(path):
            if stat.S_ISDIR(os.lstat(path).st_mode):
                raise IsADirectoryError(f"{path} is a folder")
            os.unlink(path)

    with tarfile.open(fileobj=fh, mode="r|") as tar:
        for i, m in enumerate(tar):
            if i and not folder:                        # one file: the first member is all
                break
            path = where(m.name)
            if path is None or m.name.startswith("/"):
                problems.append(f"{m.name}: not under the copied folder; left out")
                continue
            try:
                if path != dest and not parent_ok(path):
                    problems.append(f"{m.name}: lies under a link; left out")
                    continue
                mode = stat.S_IMODE(m.mode)
                if m.isdir():
                    if os.path.islink(path) or (os.path.lexists(path) and not path.is_dir()):
                        os.unlink(path)
                    path.mkdir(exist_ok=True)
                    os.chmod(path, mode | stat.S_IRWXU)
                    real.add(path)
                    folders.append((path, mode, m.mtime))
                elif m.isreg():
                    clear(path)
                    src = tar.extractfile(m)
                    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
                    with os.fdopen(fd, "wb") as out:
                        shutil.copyfileobj(src, out)
                    os.chmod(path, mode)
                    os.utime(path, (m.mtime, m.mtime))
                elif m.issym():
                    clear(path)
                    os.symlink(m.linkname, path)
                elif m.islnk():                         # a second name of a file or a link unpacked before
                    first = names.get(m.linkname) or names.get(m.linkname.rstrip("/"))
                    try:                                # what stands there now, never what a link points at
                        kind = None if first is None else stat.S_IFMT(os.lstat(first).st_mode)
                    except FileNotFoundError:
                        kind = None
                    if kind not in (stat.S_IFREG, stat.S_IFLNK):
                        problems.append(f"{m.name}: a hard link to {m.linkname}, which is not in the copy; left out")
                        continue
                    clear(path)
                    if kind == stat.S_IFLNK:            # a second name of a link is the same link
                        os.symlink(os.readlink(first), path)
                    else:
                        os.link(first, path, follow_symlinks=False)
                else:
                    continue                            # a device or a pipe: no data
                names[m.name] = path
            except OSError as e:
                problems.append(f"{m.name}: {e}")
    for path, mode, mtime in reversed(folders):
        try:
            os.chmod(path, mode)
            os.utime(path, (mtime, mtime))
        except OSError as e:
            problems.append(f"{path}: {e}")
    return problems


def _images_missing(text: str) -> EpisodeError:
    """The error of a command that does not find its images: `text`, or Docker's own problem when Docker
    cannot be asked (docker_problem), which is then the reason."""
    return EpisodeError(docker_problem() or text)


def _image_cli(image_id: str) -> str | None:
    """The image's `rgym.harness` label: the harness its layer was built for; None without one (an image built
    before the label, or one with no harness), or when it cannot be read."""
    try:
        r = _docker("image", "inspect", "-f", "{{json .Config.Labels}}", image_id)
    except (OSError, subprocess.TimeoutExpired):
        return None
    try:
        labels = json.loads(r.stdout.decode() or "null") if r.returncode == 0 else None
    except ValueError:
        return None
    value = labels.get(CLI_LABEL) if isinstance(labels, dict) else None
    return value if isinstance(value, str) and value else None


def _build_hint(profile: str | None) -> str:
    """How `rgym build` makes a run's missing images: the core and the agent base with no flag, the harness's
    image with `--harness`, a task's images with `--task`."""
    try:
        cli = profiles.image(profile)
    except ValueError:
        cli = None
    return ("build them with `rgym build`" + (f", {cli} with `rgym build --harness {profile}`" if cli else "")
            + ", a task's images with `rgym build --task TASK`")


def _boot_has(image_id: str, marker: str) -> bool:
    """Whether the agent image's boot (/usr/local/sbin/boot) holds `marker`, the seed path a boot change reads."""
    try:
        r = _docker("run", "--rm", "--network", "none", "--entrypoint", "grep", image_id,
                    "-q", marker, "/usr/local/sbin/boot", timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


def _boot_seeds_home(image_id: str) -> bool:
    """Whether the agent image's boot installs {SEED_DIR}/home. An older boot ignores
    the tree, and the episode would run without the CLI's seeded configuration."""
    return _boot_has(image_id, "SEED/home")


def _boot_seeds_workspace(image_id: str) -> bool:
    """Whether the agent image's boot creates the wakes' workdirs, installs their instructions and a world
    instruction other than AGENTS.md. An older boot ignores them: the sessions would
    start without their directories or instructions."""
    return _boot_has(image_id, "SEED/workdirs")


def _boot_merges_crontabs(image_id: str) -> bool:
    """Whether the agent image's boot starts crontab-merge for {SEED_DIR}/cron-workdirs (`session.crontab:
    per_workdir`). An older boot ignores the list: no agent's crontab file would ever be installed."""
    return _boot_has(image_id, "SEED/cron-workdirs")


def _unpin(pins) -> None:
    """Remove pin tags (best effort). An image another tag still names stays."""
    pins = list(pins)
    if pins:
        try:
            _docker("image", "rm", *pins, timeout=120)
        except (OSError, subprocess.TimeoutExpired) as e:
            log.warning("could not remove pin tags %s: %s", pins, e)


def _make_run_dir(runs_dir: Path, name: str, *, suffix: bool) -> Path:
    """Make the run directory `<runs_dir>/<name>` and return it. A folder that exists is refused, unless `suffix`:
    then `<name>-2`, `-3`, … are tried in turn, and the one this call made is the run's. The name is taken by
    making the folder, so two runs created at the same moment cannot both get it."""
    for n in range(1, manifest.RUN_NAME_TRIES + 1):
        d = runs_dir / (name if n == 1 else f"{name}-{n}")
        try:
            d.mkdir(parents=True)
            return d
        except FileExistsError:
            if not suffix:
                raise EpisodeError(f"{d} already exists: a run's name is used once") from None
    raise EpisodeError(f"{runs_dir / name} and {manifest.RUN_NAME_TRIES - 1} names after it exist already: give "
                       "the run a name of its own")


def _resolve_data(exp: Experiment, *, bind: Mapping[str, Mapping] | None = None,
                  parent: str | None = None,
                  source: str | Path | Mapping | None = None) -> dict[str, dict]:
    """The folder of every data entry the run is given, and what episode.json records of it. The entries are
    read through the plan of the run's data (rundata.of_run), which is also what the list before a run is made
    from: each entry's folder in the one order of artifacts.locate (the `RGYM_DATA_<ENV>_<NAME>` override, the
    link `rgym debug data link` laid, the folder under `$RGYM_DATA_ROOT`), else the local build the run takes;
    the files the run is given of it (the whole artifact, or the base files and the days of its window); and the
    check of the folder against exactly those files. An entry that is not ready refuses the run, with what puts
    it in place: this function fetches and builds nothing (`rgym run` does, before it calls this). `source` is
    what the run was made from (a run config's file, or a mapping), by which the refusal names the command that
    fetches this run's data (needs.fetch_command).
    The run's own check is then made once more here, against the manifest the folder belongs to (the committed
    one, or a local build's own): no file the manifest does not list, every file at its size, every file the run
    is given there. Hashes are `rgym data verify`'s and the fetch's, whose stamp gives `verified`.
    `bind` and `parent` are a fork's: its parent's data record and name (rundata.of_run). Returns
    {`<environment>.<entry>`: rundata.record_of}."""
    run = rundata.of_run(exp, grade=False, bind=bind, run_name=parent)
    lacking = [g for g in run.given if not rundata.ready(g)]
    if lacking:
        fetch = needs.fetch_command(exp, source, run)
        raise EpisodeError("\n".join(needs.refusal(g, run, fetch) for g in lacking)
                           + f"\nvariables may also go in {dotenv.path()}")
    out: dict[str, dict] = {}
    for g in run.given:
        required = None if g.selection["whole"] else [r["path"] for r in g.selection["files"]]
        problems = artifacts.check(g.row["path"], g.bound, required)
        if problems:
            raise EpisodeError(f"{g.row['path']} does not match the manifest of data artifact {g.declared.name} of "
                               f"environment {g.declared.env}:\n  - " + "\n  - ".join(problems))
        out[g.label] = rundata.record_of(g)
    return out


def check_spans(exp: Experiment, *, end: datetime | None = None) -> None:
    """A sim run's window against the span of each environment that declares one (env.yaml `span`, or the
    task's world entry's): the window starts at or after the span's start and, when both have an end, ends at
    or before the span's end. `end` is a window end that is about to replace the run's (a continue or a fork
    with a new end). SpanError names every environment the window leaves. A real-mode run is not checked, and
    neither is what the environment answers inside its span: the check is against what is declared."""
    if exp.mode != "sim":
        return
    check_window(((env.name, env.dir, env.spec.get("span") if isinstance(env.spec, Mapping) else None)
                  for env in exp.world.environments), exp.clock.start, exp.clock.end if end is None else end)


def check_end(name: str, exp: Experiment, data: Mapping[str, Mapping] | None, end: datetime) -> None:
    """A window end that is about to replace a run's (`rgym continue --end`), against what the run has: the
    environments' spans (check_spans), then the data the run was given (rundata.check_moved_end: the days
    recorded for an entry that is given by day, the window of a local build). `name` is the run's, `data` its
    data record. SpanError or DataError, each with exit code 2."""
    check_spans(exp, end=end)
    if exp.mode != "sim":
        return
    try:
        rundata.check_moved_end(name, exp, data, end)
    except rundata.RunDataError as e:
        raise DataError(str(e), e.code) from None


def check_window(envs, start: datetime | None, end: datetime | None) -> None:
    """check_spans for a window [start, end) and environments that are not a loaded run's: each of `envs` is
    (the environment's name, its folder, its declared span or None). SpanError names every environment the
    window leaves."""
    said = (f"{manifest.format_time(start) if start else 'its start'} → "
            f"{manifest.format_time(end) if end else 'no end'}")
    outside = []
    for name, folder, span in envs:
        if not span:
            continue
        first = manifest.parse_time(span["start"])
        last = manifest.parse_time(span["end"]) if span.get("end") else None
        if (start is not None and start < first) or (end is not None and last is not None and end > last):
            family = manifest.world_family(folder)
            covers = (f"covers {span['start']} → {span['end']}" if last is not None else
                      f"starts at {span['start']}")
            outside.append(f"run window {said} is outside the data of environment {name}"
                           + (f" ({family}/{folder.name})" if family else "") + f", which {covers}")
    if outside:
        raise SpanError("\n".join(outside))


def _drain(stream, sink: list) -> threading.Thread:
    def run():
        try:
            for chunk in iter(lambda: stream.read(65536), b""):
                sink.append(chunk)
        finally:
            stream.close()
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


class Episode:
    name: str
    dir: Path
    project: str
    mode: str

    def __init__(self, *, name: str, dir: Path, project: str, mode: str, x: int,
                 services: Sequence[str], key_envs: Sequence[str], images: Sequence[str],
                 exp: Experiment | None, created_wall_iso: str, status: str = "created",
                 clock_port: int | None = None, record: Sequence[Sequence[str]] = (),
                 overrides: Mapping | None = None,
                 pinned: Mapping[str, Mapping] | None = None, environments: Sequence[str] = (),
                 collected_wall_iso: str | None = None, data: Mapping[str, Mapping] | None = None,
                 host_vars: Sequence[str] = (), provenance: Mapping | None = None,
                 content_digest: str | None = None, parent: Mapping | None = None,
                 lineage: Sequence[Mapping] = (), data_left_out: Sequence[str] = (),
                 data_consent: bool = False):
        self.name, self.dir, self.project, self.mode = name, Path(dir), project, mode
        self._x = x
        self._services = list(services)                 # environments and services of the world
        self._images = list(images)
        self._exp = exp
        self._created = created_wall_iso
        self._status = status
        self._clock_port = clock_port
        self._record_paths = [(str(a), str(b)) for a, b in record]    # the harness's record paths
        self.overrides = dict(overrides or {})      # applied to every load of run.yaml
        self._pinned = {k: dict(v) for k, v in (pinned or {}).items()}     # tag -> {id, pin}: the pin tag of each image
        self.environments = list(environments)      # the world's environments, in world order (checkpoints)
        # "<env>.<name>" -> what the run was given of the entry (rundata.record_of): its folder as checked at
        # create, the digest of the manifest it was checked against, the days and the selection digest, and
        # the local build when it is one. The compose file carries the paths and the days, so a resume needs
        # no variable, and every later command reads the entry from here, not from the registry
        self.data = {k: dict(v) for k, v in (data or {}).items()}
        # "<env>.<name>" of each optional data entry the run config left out (Experiment.data_left_out): nothing
        # is mounted for it, and the record says so beside the entries that are
        self.data_left_out = list(data_left_out)
        # the list that was agreed to before the run started (an answer, or --yes) held truth that is fetched
        # when the run is graded: the runner's grade at the window's end may then fetch it without asking
        self.data_consent = bool(data_consent)
        self.host_vars = list(host_vars)                # names only; the values stay in the driver's environment
        # the provenance: the rgym checkout at create ({commit, dirty}; None for an episode created before it was
        # recorded) and the run's content digest (manifest's Experiment.content_digest)
        self.provenance = dict(provenance) if provenance is not None else None
        self.content_digest = content_digest
        # A fork: `parent` is {episode, checkpoint, t, t_iso, dir}, the episode and checkpoint this
        # one started from and the parent's run directory on this host when it was made; `lineage` lists the
        # ancestors root first, the parent last, each in that form. Both absent for a run that is no fork.
        self.parent = dict(parent) if parent else None
        self.lineage = [dict(a) for a in lineage]
        self._ov_dirty = False          # this process changed `overrides` and has not written them yet
        self._collected = collected_wall_iso
        self._compose = Compose(project, (self.dir / "docker-compose.yaml").resolve(), [*key_envs, *host_vars])
        self._clock: ClockClient | None = ClockClient(f"http://127.0.0.1:{clock_port}") if clock_port else None
        self._n = 0
        self._lock = threading.Lock()

    # ------------------------------------------------------------ create
    @classmethod
    def create(cls, experiment: str | Path | Mapping, *, runs_dir: Path = Path("runs"),
               overrides: Mapping | None = None,
               parent: Mapping | None = None, lineage: Sequence[Mapping] = (),
               image_ids: Mapping[str, str] | None = None, recorded: bool = False,
               flags: Mapping | None = None, data_bind: Mapping[str, Mapping] | None = None,
               data_consent: bool = False) -> "Episode":
        """`experiment` declares the run: a run config (a file or a mapping: manifest.load_run), which the run
        directory keeps as run.yaml, the effective run config. `recorded` says the run config is another
        run's run.yaml (a fork's parent): its providers are the ones it wrote, and no layer is read again.
        `flags` are the command line's flags over a run config (manifest.RUN_FLAGS), the highest layer. Give
        them here, and not merged into a mapping beforehand: a run config has no key for a flag's budget when
        the run names no model.

        Two facts that a run config has no key for are kept with the run's overrides, so that every later load of
        the run, from any folder, reads the run that was made: `environment_dirs`, the folder each environment
        was found in, and `default_budget_usd`, the amount the agent's text states as its budget when the run
        names no model.

        `overrides`: {"episode": id} is the run's name. Without it the run is named after the config's stem and
        the minute it is created in, with a suffix `-<n>` when another run of that minute has the name: the
        suffix is chosen by making the folder, so two runs never take one name.
        A relative
        clock.end is resolved here and recorded with the overrides. `limits`
        (`--limits` text or a mapping, compose.check_limits) is
        recorded as checked, so every render of `main` carries it.
        `parent` and `lineage` are a fork's (src/rgym/driver/fork.py); `image_ids`
        (tag -> image id) pins those images by the given id instead of the
        tag's current one: a fork runs on its parent's agent image. `data_bind` is a fork's too: its parent's
        data record, so that an entry the parent had as a local build is bound to that same build
        (_resolve_data). `data_consent` is recorded with the run (Episode.data_consent).

        The run's data is resolved and checked here and nothing is fetched or built: an entry that is not on
        this machine refuses the create with what puts it in place. `rgym run` and `rgym fork` put it in place
        first (src/rgym/driver/needs.py prepare)."""
        ov = {k: v for k, v in (overrides or {}).items() if v is not None}
        if not ov.get("limits"):
            ov.pop("limits", None)
        else:
            try:
                lim = ov["limits"]
                ov["limits"] = compose_mod.parse_limits(lim) if isinstance(lim, str) else compose_mod.check_limits(lim)
            except ValueError as e:
                raise EpisodeError(f"limits: {e}") from None
        # ManifestError lists every violation; the window end is checked against now here only
        exp = manifest.load_run(experiment, flags, for_create=True, overrides=ov, recorded=recorded,
                                providers_dir=None if recorded else providers.user_dir())
        ov["environment_dirs"] = {e.name: str(e.dir) for e in exp.world.environments}
        if exp.default_budget_usd is not None:
            ov["default_budget_usd"] = exp.default_budget_usd
        if exp.clock.end_rel is not None and exp.mode == "real":
            ov["clock_end"] = manifest.format_time(exp.clock.end)
        check_spans(exp)
        data = _resolve_data(exp, bind=data_bind, parent=(parent or {}).get("episode"),
                             source=None if recorded else experiment)
        d = Path(runs_dir) / exp.episode
        if d.exists() and not exp.stamped:
            raise EpisodeError(f"{d} already exists: a run's name is used once")
        tags = sorted({compose_mod.CORE_IMAGE, exp.agent.image, *exp.env_images})
        ids = {t: _image_id(t) for t in tags}
        pins = {t: want for t, want in (image_ids or {}).items() if t in ids}
        gone = pin_missing(pins)
        if gone:
            raise _images_missing(gone)
        ids.update(pins)
        missing = [t for t, i in ids.items() if i is None]
        if missing:
            raise _images_missing(f"image(s) not on this machine: {', '.join(missing)}; "
                                  + _build_hint(exp.agent.profile))
        rebuild = f"`{needs.build_command(exp)}`"       # what makes the run's agent image again
        if profiles.get(exp.agent.profile) is not None and exp.agent.profile != profiles.COMMAND:
            cli = _image_cli(ids[exp.agent.image])      # `command` runs the user's program on any agent image
            if cli is not None and cli != exp.agent.profile:
                raise EpisodeError(f"{exp.agent.image} is built for harness {cli} (its {CLI_LABEL} label), and the "
                                   f"run's harness is {exp.agent.profile}: build its image with {rebuild}, or name "
                                   "an image of that harness in agent.image")
        if any(t.startswith(f"{compose_mod.SEED_DIR}/home/") for _, t, _ in compose_mod.seed_configs(exp)) \
                and not _boot_seeds_home(ids[exp.agent.image]):
            raise EpisodeError(f"{exp.agent.image}: its boot predates the agent-home seed tree, so the harness's "
                               f"configuration would not be installed; rebuild with {rebuild}")
        if any(t == f"{compose_mod.SEED_DIR}/workdirs" or t.startswith(f"{compose_mod.SEED_DIR}/workspace/")
               or (n == "rgym_seed_agents" and t != f"{compose_mod.SEED_DIR}/AGENTS.md")
               for n, t, _ in compose_mod.seed_configs(exp)) and not _boot_seeds_workspace(ids[exp.agent.image]):
            raise EpisodeError(f"{exp.agent.image}: its boot predates the wakes' workdirs and instruction files, "
                               f"so they would not be installed; rebuild with {rebuild}")
        if exp.session.crontab_workdirs() and not _boot_merges_crontabs(ids[exp.agent.image]):
            raise EpisodeError(f"{exp.agent.image}: its boot predates per-workdir crontabs (a crontab file in each "
                               f"wake's folder), so no agent's crontab file would be installed; rebuild with "
                               f"{rebuild}")
        try:
            x = manifest.pick_subnet_x(compose_mod.docker_subnets())
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
            if isinstance(e, ManifestError):
                raise
            raise EpisodeError(f"cannot list Docker networks: {e}") from e
        project = "p" + secrets.token_hex(5)
        prov = rgym_provenance()
        d = _make_run_dir(Path(runs_dir), exp.episode, suffix=exp.stamped)
        if exp.stamped:                 # the name this run got: every later load of the run uses it
            exp = replace(exp, episode=d.name)
            ov["episode"] = d.name
        pinned: dict[str, dict] = {}
        try:                            # all or nothing: a failed create does not use up the episode id
            (d / "exec").mkdir()
            for t in tags:              # the ids as of now, under tags only this episode uses
                pin = pin_tag(t, project)
                r = _docker("tag", ids[t], pin)
                if r.returncode != 0:
                    raise EpisodeError(f"docker tag {t} {pin}: {r.stderr.decode('utf-8', 'replace').strip()}")
                pinned[t] = {"id": ids[t], "pin": pin}
            ep = cls(name=exp.episode, dir=d, project=project, mode=exp.mode, x=x,
                     services=list(exp.world.members), key_envs=exp.key_envs, host_vars=exp.host_vars,
                     images=sorted(v["pin"] for v in pinned.values()), exp=exp,
                     created_wall_iso=_wall_iso(), record=profiles.record_paths(exp.agent.profile),
                     overrides=ov, pinned=pinned,
                     environments=[e.name for e in exp.world.environments], data=data,
                     data_left_out=exp.data_left_out, data_consent=data_consent, provenance=prov,
                     content_digest=exp.content_digest, parent=parent, lineage=lineage)
            (d / RESTORE_DIRNAME).mkdir()
            (d / runfile.RUN_FILE).write_text(exp.source_text, encoding="utf-8")
            ep._render(x)
            for st in record.streams(exp.agent.profile):
                if st.volume is None:       # read only after the end, from artifacts/
                    log.warning("%s: record stream %s (%s:%s) is on no episode volume; the viewer shows it "
                                "only after the end", exp.episode, st.name, st.service, st.path)
        except BaseException:
            remove_tree(d, ignore_errors=True)          # ours: it did not exist a moment ago
            _unpin(v["pin"] for v in pinned.values())
            raise
        return ep

    @classmethod
    def open(cls, episode: str | Path, *, runs_dir: Path = Path("runs")) -> "Episode":
        """Open a run that exists: its name under `runs_dir`, or the path of its run directory (run_dir)."""
        d = run_dir(episode, runs_dir)
        if not (d / "episode.json").is_file():
            raise NoRun(not_a_run(episode, runs_dir))
        try:
            meta = json.loads((d / "episode.json").read_text())
            comp = yaml.safe_load((d / "docker-compose.yaml").read_text())
            gate = yaml.safe_load((d / "gate.yaml").read_text())    # names the gate's key variables
        except (OSError, ValueError, yaml.YAMLError) as e:
            raise NoRun(f"{d} is not a run directory: {e}") from e
        svc = comp.get("services", {})
        ep = cls(name=meta["episode"], dir=d, project=meta["project"], mode=meta["mode"], x=meta["subnet_x"],
                 services=[s for s, v in svc.items() if s not in ("main", *compose_mod.HARNESS_FIXED)
                           and manifest.SIDECAR_LABEL not in ((v or {}).get("labels") or {})],
                 host_vars=meta.get("host_vars", ()),
                 key_envs=manifest.gate_key_envs(gate),
                 images=sorted({s.get("image") for s in svc.values() if s.get("image")}), exp=None,
                 created_wall_iso=meta.get("created_wall_iso", ""), status=meta.get("status", "created"),
                 clock_port=meta.get("clock_port"), record=meta.get("record", ()),
                 overrides=meta.get("overrides"),
                 pinned=meta.get("images"), collected_wall_iso=meta.get("collected_wall_iso"),
                 environments=[s for s, v in svc.items() if "RGYM_ENV_NAME" in (v.get("environment") or {})],
                 data=meta.get("data"), data_left_out=meta.get("data_left_out") or (),
                 data_consent=bool(meta.get("data_consent")), provenance=meta.get("rgym"),
                 content_digest=meta.get("content_digest"), parent=meta.get("parent"),
                 lineage=meta.get("lineage") or ())
        nums = [int(p.stem) for p in (d / "exec").glob("*.json") if p.stem.isdigit()]
        ep._n = max(nums, default=0)
        return ep

    def _check_data(self) -> None:
        """Every data artifact the world declares now must have been recorded at create: the compose
        file carries no host path for one declared later, so a re-render (a subnet retry) or a resumed
        stack could not serve it. Checked before a resume touches the stack and before every render."""
        missing = [(f"{env}.{entry['name']}", var) for var, env, entry in self.experiment.data_vars
                   if f"{env}.{entry['name']}" not in self.data]
        if missing:
            raise EpisodeError(f"{self.name}: the world now declares data artifact(s) this run did not record "
                               "at create: " + ", ".join(f"{k} ({var})" for k, var in missing) +
                               "; the run cannot be resumed or re-rendered, start a new one")

    def _check_recorded(self) -> None:
        """Before a stopped stack is started again: every recorded data folder is still what the run was given.
        The check is against the run's record and nothing else (rundata.check_recorded): the recorded folder,
        the manifest with the recorded digest, the recorded days. Nothing is resolved again, so a registry
        entry, a link or an override variable that has changed since the run was made changes nothing, and a
        local build that is gone refuses the resume instead of giving way to another one. So does a recorded
        folder that has itself become a link. A folder whose record says `verified` and whose stamp no longer
        counts is resumed, with a warning (rundata.stamp_lost)."""
        exp = self.experiment
        dirs = {x.name: x.dir for x in exp.world.environments}
        for ask in exp.data_asks:
            rec = self.data.get(ask.key)
            if rec is None:
                continue
            try:
                problems = rundata.check_recorded(ask.key, rec, dirs[ask.env] / ask.entry["manifest"], ask.fetch,
                                                  run_name=self.name)
            except rundata.RunDataError as e:
                raise DataError(f"{self.name}: {e}", e.code) from None
            if problems:
                raise DataError(f"{self.name}: {rec['path']}, the data {ask.key} of this run, is no longer what "
                                "the run was given:\n  - " + "\n  - ".join(problems[:10]))
            note = rundata.stamp_lost(ask.key, rec)
            if note:
                log.warning("%s: %s", self.name, note)

    @property
    def data_days(self) -> dict[str, Mapping | None]:
        """`<environment>.<entry>` -> the days the run gives the entry, {part: {first, last}}, as recorded; None
        for an entry that is given whole. The compose file hands them to the environment (compose.render)."""
        out: dict[str, Mapping | None] = {}
        for key, rec in self.data.items():
            sel = rec.get("selection")
            out[key] = None if not isinstance(sel, Mapping) or sel.get("whole", True) else sel.get("parts")
        return out

    def _render_pins(self) -> dict[str, str]:
        """The pin tag of every image the run names now, so a render never writes a floating
        tag. A tag recorded at create maps to its pin. A tag the record does not hold (the world renamed an
        image since create: a task environment that became a world) is accepted while it names the image id
        of a recorded pin, under that pin; otherwise the episode cannot be re-rendered and a new one is due."""
        exp = self.experiment
        by_id = {v["id"]: v["pin"] for v in self._pinned.values()}
        pins: dict[str, str] = {}
        bad = []
        for tag in sorted({compose_mod.CORE_IMAGE, exp.agent.image, *exp.env_images}):
            if tag in self._pinned:
                pins[tag] = self._pinned[tag]["pin"]
                continue
            have = _image_id(tag)
            if have is not None and have in by_id:
                log.warning("%s: image %s was not pinned under that tag at create; it is the recorded image %s, "
                            "rendered as its pin %s", self.name, tag, have[:19], by_id[have])
                pins[tag] = by_id[have]
            else:
                bad.append(tag)
        if bad:
            raise EpisodeError(f"{self.name}: the world now names image(s) this run did not pin at create: "
                               + ", ".join(bad) + f" (recorded: {', '.join(sorted(self._pinned)) or 'none'}); "
                               "the run cannot be re-rendered, start a new one")
        return pins

    def _render(self, x: int, *, keep_seeds: bool = False) -> None:
        """Write gate.yaml, docker-compose.yaml, schedule.json and episode.json for subnet `x`, and the files the
        compose file names: the copies of the world's seed folders (_write_seed_files), the harness features'
        seed tree and main's seccomp profile, each only when the run's harness has one, and the run seed tree when
        the task declares `assets.run_file`.
        `main` carries the recorded `limits`. Every image is rendered as the episode's pin
        and every data artifact at its recorded path, with its recorded days; a world that now names an image or an
        artifact the episode did not record is refused. The episode's restore directory is bound into the
        clock, the gate and the detector. `keep_seeds` leaves the seed trees and the seccomp
        profile on disk as they are and renders their paths (a render while the stack runs: a moved window
        end; a running container has them mounted)."""
        self._check_data()
        pins = self._render_pins()
        exp = self.experiment
        self._x = x
        if keep_seeds:
            seed_cli, seccomp, seed_run = ((self.dir / n).resolve() if (self.dir / n).exists() else None
                                           for n in (SEED_CLI_DIR, SECCOMP_FILE, SEED_RUN_DIR))
            # a run made before its seed folders were copied into it bound the world's folders: it still does
            seed_trees = [(self.dir / SEED_FILES_DIR / str(n)).resolve()
                          if (self.dir / SEED_FILES_DIR / str(n)).is_dir() else Path(folder)
                          for n, folder in enumerate(exp.world.agent.seed)]
        else:
            seed_trees = self._write_seed_files(exp)
            seed_cli = self._write_seed_cli(exp)
            seccomp = self._write_seccomp(exp)
            seed_run = self._write_seed_run(exp)
        self.restore_dir.mkdir(exist_ok=True)
        (self.dir / "gate.yaml").write_text(manifest.render_gate_yaml(exp, x), encoding="utf-8")
        (self.dir / "docker-compose.yaml").write_text(
            compose_mod.render(exp, x, self.project, pins=pins,
                               data_paths={k: v["path"] for k, v in self.data.items()},
                               data_days=self.data_days,
                               seed_cli=seed_cli, seccomp=seccomp, seed_run=seed_run, seed_trees=seed_trees,
                               limits=self.overrides.get("limits") or exp.limits,
                               restore=self.restore_dir.resolve()),
            encoding="utf-8")
        self._write_schedule()
        self._write_meta()

    def _write_schedule(self) -> None:
        """schedule.json: the schedule as lines and commands (manifest.resolve_schedule), each with the wake it
        came from: the crontab the compose file seeds, and what `first_run` and `restart_run` start. Written with
        every render, and again when a resume names another restart wake."""
        self._write_json(SCHEDULE_FILE, manifest.resolve_schedule(self.experiment).as_json())

    @property
    def restore_dir(self) -> Path:
        """runs/<episode>/restore/: what the clock, the gate and the detector start from."""
        return self.dir / RESTORE_DIRNAME

    def blob_dirs(self) -> list[Path]:
        """The `checkpoints/` folders a checkpoint's contents are looked up in (`rgym.volsnap.BlobStore`): this
        episode's first, then its ancestors', the nearest first. An ancestor's folder that is gone is left out:
        what it held is then stored again by this episode's next checkpoint."""
        out = [self.dir / "checkpoints"]
        for a in reversed(self.lineage):
            d = Path(str(a.get("dir") or "")) / "checkpoints"
            if a.get("dir") and d.is_dir() and d not in out:
                out.append(d)
        return out

    def _write_seed_files(self, exp: Experiment) -> list[Path]:
        """runs/<episode>/seed-files/<n>/, a copy of each of the world's seed folders (`agent.seed`, a task's or
        a run config's file trees), which the compose file binds in their place. The copy leaves out what the
        lock leaves out (worldinfo.left_out: Python byte code, which holds the path it was written in, and
        desktop files), so that what the agent starts with is what the task's lock describes; a bound folder
        cannot leave anything out, and the agent's container sees it whole for the whole run. File modes and
        links are copied as they are, as boot's copy into the container keeps them, so a read-only directory
        stays read-only here too (remove_tree removes it). Rewritten on every render; read by boot at the first
        `up` only."""
        d = self.dir / SEED_FILES_DIR
        remove_tree(d)
        out = []
        for n, folder in enumerate(exp.world.agent.seed):
            dest = d / str(n)
            try:
                shutil.copytree(folder, dest, symlinks=True, ignore=worldinfo.seed_ignore)
            except (OSError, shutil.Error) as e:
                raise EpisodeError(f"seed folder {folder} cannot be copied into the run: {e}") from None
            out.append(dest.resolve())
        return out

    def _write_seed_cli(self, exp: Experiment) -> Path | None:
        """runs/<episode>/seed-cli/, the files of the run's harness features at their container paths
        (directories 0755, files 0644: boot untars a seed tree with its modes, as root, then gives the agent
        /workspace and /home/agent). Rewritten on every render; None, and no directory, when there are none.
        Read by Docker at the first `up` only: a resumed stack does not re-seed."""
        d = self.dir / SEED_CLI_DIR
        if d.exists():
            shutil.rmtree(d)
        files = compose_mod.cli_seed_files(exp)
        if not files:
            return None
        d.mkdir()
        os.chmod(d, 0o755)
        for path, text in files:
            rel = PurePosixPath(path)
            if not rel.is_absolute() or ".." in rel.parts or len(rel.parts) < 2:
                raise EpisodeError(f"harness {exp.agent.profile}: seed file {path!r} is not an absolute file path")
            here = d
            for part in rel.parts[1:-1]:
                here = here / part
                here.mkdir(exist_ok=True)
                os.chmod(here, 0o755)
            f = here / rel.parts[-1]
            f.write_text(text, encoding="utf-8")
            os.chmod(f, 0o644)
        return d.resolve()

    def _write_seed_run(self, exp: Experiment) -> Path | None:
        """runs/<episode>/seed-run/, the world's `agent.run_file` at its container path, as
        `manifest.run_file_payload` gives it (indented JSON; directories 0755, the file 0644, as seed-cli/).
        Rewritten on every render; None, and no directory, for a world without one. Boot seeds it at the
        first `up` only, after every other tree, so it wins over a seed file at the same path."""
        d = self.dir / SEED_RUN_DIR
        if d.exists():
            shutil.rmtree(d)
        payload = manifest.run_file_payload(exp)
        if payload is None:
            return None
        rel = PurePosixPath(exp.world.agent.run_file.path)
        if not rel.is_absolute() or ".." in rel.parts or len(rel.parts) < 2:
            raise EpisodeError(f"world.agent.run_file.path {str(rel)!r} is not an absolute file path")
        d.mkdir()
        os.chmod(d, 0o755)
        here = d
        for part in rel.parts[1:-1]:
            here = here / part
            here.mkdir(exist_ok=True)
            os.chmod(here, 0o755)
        f = here / rel.parts[-1]
        f.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.chmod(f, 0o644)
        return d.resolve()

    def _write_seccomp(self, exp: Experiment) -> Path | None:
        """runs/<episode>/seccomp.json, Docker's default profile (vendored) with the profile's
        SECCOMP_ENOSYS rules; None, and no file, for a profile without them. Compose reads it at `up`."""
        path = self.dir / SECCOMP_FILE
        enosys = profiles.seccomp_enosys(exp.agent.profile)
        if not enosys:
            path.unlink(missing_ok=True)
            return None
        try:
            base = seccomp_mod.base_profile(images.context_root())
        except (images.BuildError, OSError, ValueError) as e:
            raise EpisodeError(f"cannot read the base seccomp profile ({seccomp_mod.BASE_PROFILE}): {e}") from None
        path.write_text(json.dumps(seccomp_mod.derive(base, enosys), indent=2) + "\n", encoding="utf-8")
        return path.resolve()

    @property
    def experiment(self) -> Experiment:
        """The run as this episode runs it, with the recorded overrides: from the run directory's run.yaml, the
        effective run config, with its providers whole. It is read whether or not its keys are set here (a run is
        graded, watched and stopped without them); what starts its stack again asks for them (resume)."""
        if self._exp is None:
            try:
                self._exp = manifest.load_run(self.dir / runfile.RUN_FILE, recorded=True,
                                              overrides=self.overrides, keys_required=False)
            except ManifestError as e:      # it loaded when the run was made: something has changed since
                raise ManifestError([*e.errors, f"run {self.name} was made when these files loaded, so a content "
                                     "file, a manifest, a registry entry or rgym itself has changed since. The "
                                     f"run's record ({self.dir}) is whole, and is read again once they load as "
                                     "they did then"], warnings=e.warnings) from None
        return self._exp

    def reload_overrides(self) -> bool:
        """Adopt the overrides on disk (another `rgym` process moved the window end: `rgym continue --end` while a
        runner is attached). True when they differ from this object's, whose run is then loaded again
        on next use. Never raises; this process's own unwritten change wins."""
        if self._ov_dirty:
            return False
        try:
            disk = json.loads((self.dir / "episode.json").read_text()).get("overrides") or {}
        except (OSError, ValueError, AttributeError):
            return False
        if not isinstance(disk, dict) or disk == self.overrides:
            return False
        self.overrides = dict(disk)
        self._exp = None
        return True

    def set_overrides(self, **changes) -> None:
        """Change recorded overrides (None removes a key) and write them: the window end a continue moved, a
        restart wake given to `rgym resume`. The run is loaded again on next use."""
        self.reload_overrides()
        for k, v in changes.items():
            if v is None:
                self.overrides.pop(k, None)
            else:
                self.overrides[k] = v
        self._exp = None
        self._ov_dirty = True
        self._write_meta()

    def check_overrides(self, what: str, **changes) -> None:
        """Refuse a change of the recorded overrides that the run would not load with, before anything is written:
        a pause at the window end of a run that has no end, a restart wake its schedule does not declare. The run
        is loaded with the changes (None removes a key), as every later command loads it; `what` names the flag,
        for the message. Written, such a change would leave a run that no command can open."""
        self.reload_overrides()
        new = dict(self.overrides)
        for k, v in changes.items():
            if v is None:
                new.pop(k, None)
            else:
                new[k] = v
        try:
            manifest.load_run(self.dir / runfile.RUN_FILE, recorded=True, overrides=new, keys_required=False)
        except ManifestError as e:
            raise BadOverride(f"{self.name}: {what} does not go with this run, which would not load with it:\n  - "
                              + "\n  - ".join(str(p) for p in e.errors)) from None

    def _write_meta(self) -> None:
        if not self._ov_dirty:              # never write back overrides another process has changed since
            self.reload_overrides()
        self._ov_dirty = False
        meta = {"episode": self.name, "project": self.project, "mode": self.mode, "subnet_x": self._x,
                "clock_port": self._clock_port, "created_wall_iso": self._created, "status": self._status,
                "record": [list(r) for r in self._record_paths],
                "overrides": self.overrides, "images": self._pinned, "collected_wall_iso": self._collected}
        if self.data:                   # only a world with data artifacts carries the key
            meta["data"] = self.data
        if self.data_left_out:          # beside the entries: the optional ones the run config left out
            meta["data_left_out"] = self.data_left_out
        if rundata.local_build(self.data):  # an entry is a local build: scores on it are not the benchmark's
            meta["data_local_build"] = True
        if self.data_consent:
            meta["data_consent"] = True
        if self.host_vars:              # the variables the compose file references (names only)
            meta["host_vars"] = self.host_vars
        if self.provenance is not None:     # the provenance, recorded at create
            meta["rgym"] = self.provenance
        if self.content_digest:             # the run config's agent.assets.digest
            meta["content_digest"] = self.content_digest
        if self.parent:                     # a fork
            meta["parent"] = self.parent
            meta["lineage"] = self.lineage
        tmp = self.dir / "episode.json.tmp"
        tmp.write_text(json.dumps(meta, indent=2) + "\n")
        os.replace(tmp, self.dir / "episode.json")

    def _set_status(self, status: str) -> None:
        self._status = status
        self._write_meta()

    @property
    def status(self) -> str:
        return self._status

    @property
    def clock(self) -> ClockClient:
        if self._clock is None:
            raise EpisodeError(f"run {self.name} is not up (no clock port)")
        return self._clock

    # ---------------------------------------------------------------- up
    def up(self, timeout_s: float = 180) -> None:
        """Start a new episode's stack. A failure removes the half-started stack and its volumes,
        which hold nothing yet."""
        missing = [i for i in self._images if not image_exists(i)]
        if missing:
            raise _images_missing(f"image(s) not on this machine: {', '.join(missing)}; "
                                  + _build_hint(self._profile()))
        self._start(timeout_s, fresh=True)

    def resume(self, timeout_s: float = 180, *, wake: str | None = None, on_start=None) -> None:
        """Bring a stopped stack back with its volumes (`rgym resume`, `rgym debug resume`). The pins are
        checked first; boot does not re-seed, the gate rebuilds its budgets. A failure never removes volumes.
        Works after clock.end, for collection, while the run's volumes exist: a run that ended and whose
        volumes were removed (`down` with `volumes`) is refused, since a stack started on new volumes would
        be another agent at the old time.

        The clock starts from the time state `down` saved: a sim episode comes back at the
        time it stopped, held by `boot`, and file times keep their values. Without a saved state (the
        stack did not stop through `rgym debug down`, or its clock did not answer then) a sim episode of this
        build is refused: its volumes are later than any time the clock could be given, and it goes on
        by a fork from its last checkpoint. For the agent this is a reboot: its processes are gone, cron
        runs again, and the runner starts the schedule's restart wake once (`wake` replaces it; a run whose
        schedule has no wakes takes none). `on_start()` is called once every check has passed, just before the
        containers are started: the runner says there that it starts them."""
        self._check_pins()
        self._check_data()
        self._check_recorded()
        self._check_keys()
        if wake is not None:
            self.check_wake()
        if (self.dir / "end.json").exists():
            from rgym.driver import viewer as viewer_mod
            if not viewer_mod.existing_volumes(self.project):
                raise EpisodeError(f"{self.name} has ended and its volumes are removed: its record is in {self.dir}, "
                                   f"and `rgym fork {self.name}` starts a new run from one of its checkpoints")
        saved = (self.restore_dir / "clock" / "state.json").is_file()
        if self.mode == "sim" and self._restore_mounted() and not saved:
            raise EpisodeError(f"{self.name}: no saved clock state (the stack did not stop through `rgym debug down "
                               f"{self.name}`, or its clock did not answer then), so this sim run cannot go on in "
                               f"place. Fork it from its last checkpoint instead: `rgym fork {self.name}`")
        if wake is not None:
            self.check_overrides(f"--wake {wake}", restart_wake=wake)   # a wake the run does not declare: refused
            self.set_overrides(restart_wake=wake)
            self._write_schedule()
        if on_start is not None:
            on_start()
        self._start(timeout_s, fresh=False)
        self._consume_clock_state()
        self._land()
        self._after_restart("resume")
        self.infra("resume", clock_port=self._clock_port, clock_state=saved)

    def check_up(self) -> None:
        """Refuse a command that needs the run's containers (a pause, a continue) when they are stopped: nothing is
        running to hold or let go, and the clock cannot answer."""
        if self.status == "down":
            raise EpisodeError(f"{self.name}'s containers are stopped: `rgym resume {self.name}` starts them again")

    def check_wake(self) -> None:
        """Refuse a restart wake that is named for a run whose schedule has no wakes (`--wake` of `rgym resume`
        and `rgym fork`): what such a run starts again is the list of its restart commands."""
        if not self.experiment.session.wakes:
            raise NoWakes(f"run {self.name} has no wakes; its restart commands are agent.schedule.restart in "
                          "its run config")

    def _check_keys(self) -> None:
        """What a stack that starts again needs and a run is opened without: the keys the gate holds, and the
        host variables an environment names. The run.yaml is loaded once more with them required, as when the run
        was made (ManifestError names each one that is not set)."""
        if (self.dir / runfile.RUN_FILE).is_file():
            manifest.load_run(self.dir / runfile.RUN_FILE, recorded=True, overrides=self.overrides)

    def _restore_mounted(self) -> bool:
        """Whether this episode's stack was rendered with the restore directory (an episode created by an
        earlier build was not: its clock knows no time state)."""
        try:
            return compose_mod.RESTORE_VAR in (self.dir / "docker-compose.yaml").read_text()
        except OSError:
            return False

    def _consume_clock_state(self) -> None:
        """The clock has started from restore/clock/state.json: set it aside, so a later start never reads a
        state older than the volumes (only `down` and a fork write a new one)."""
        d = self.restore_dir / "clock"
        for name in ("state.json", "segments.bin"):
            src = d / name
            if src.is_file():
                os.replace(src, d / ("used." + name))

    def _land(self, timeout_s: float = LAND_TIMEOUT_S) -> None:
        """Sim, after a start from a time state with a lead (`lead_time_state`; none: nothing to do): bring the
        clock to the saved time exactly, and hold it there by `boot` again. The saved time becomes a kept
        deadline with a hold of its own, `boot` is released, and the clock reaches the deadline by a jump (the
        booted container is quiet) or by running through the lead. Cron, started in the lead, sleeps through it."""
        try:
            land = json.loads((self.restore_dir / "clock" / "used.state.json").read_text()).get("land_ns")
        except (OSError, ValueError, AttributeError):
            return
        if self.mode != "sim" or isinstance(land, bool) or not isinstance(land, int):
            return
        clock = self.clock
        whole = _EPOCH + timedelta(seconds=land // 1_000_000_000)        # to the nanosecond: the clock reads nine digits
        at_iso = whole.strftime("%Y-%m-%dT%H:%M:%S.") + f"{land % 1_000_000_000:09d}Z"
        body = {"realtime_iso": at_iso, "timeout_s": 1.0, "hold": LAND_HOLD, "keep": True}
        try:
            r = clock.call("POST", "/wait_until", body, timeout_s=10)       # registered; `boot` still holds time
            clock.release("boot")
            deadline = time.monotonic() + timeout_s
            while not r.get("reached"):
                if time.monotonic() >= deadline:
                    clock.hold("boot")
                    clock.call("POST", "/drop_deadline", {"realtime_iso": body["realtime_iso"], "hold": LAND_HOLD})
                    raise EpisodeError(f"{self.name}: the clock did not reach the saved time {body['realtime_iso']} "
                                       f"within {timeout_s:.0f} s of its restart (it is at "
                                       f"{clock.state().get('v_realtime_iso')})")
                r = clock.call("POST", "/wait_until", {**body, "timeout_s": 5.0}, timeout_s=15)
            clock.hold("boot")
            clock.release(LAND_HOLD)
            at = clock.state().get("v_realtime_ns")
        except ClockError as e:
            raise EpisodeError(f"{self.name}: landing the clock on the saved time: {e}") from None
        if at != land:
            raise EpisodeError(f"{self.name}: the clock landed at {at}, the saved time is {land}")

    def boot_ns(self) -> int | None:
        """Sim: the virtual time at which this stack's clock started, which is when the agent's container booted
        and its cron started: the clock's own `start_iso` (the run's window start, or the time a resumed or
        forked stack came back at). None when it cannot be told. A saved time state carries it
        (`lead_time_state`)."""
        if self.mode != "sim":
            return None
        try:
            st = self.clock.state()
        except ClockError:
            return None
        t = None
        if st.get("start_iso"):
            try:
                t = manifest.parse_time(st["start_iso"])
            except (TypeError, ValueError):
                t = None
        if t is None and not st.get("restored"):        # a clock that does not say: a fresh one started at the run's
            t = self.experiment.clock.start
        return None if t is None else (t - _EPOCH) // timedelta(microseconds=1) * 1000

    def _after_restart(self, reason: str) -> None:
        """The agent's computer was started again without its processes (a resume, a fork): a pause in force
        is over, and the runner owes the restart run."""
        rec = self.pause_record()
        if rec is not None:
            self._archive_pause({**rec, "lost": reason, "continued_wall_iso": _wall_iso()})
        self._write_json(RESTART_FILE, {"state": "pending", "reason": reason, "wall_iso": _wall_iso()})

    def _check_pins(self) -> None:
        """Each pin tag must still name the recorded image id; a missing pin is re-created from
        the id while the image exists."""
        bad = []
        for tag, v in self._pinned.items():
            have = _image_id(v["pin"])
            if have == v["id"]:
                continue
            if have is None and _image_id(v["id"]) == v["id"]:
                r = _docker("tag", v["id"], v["pin"])
                if r.returncode == 0:
                    log.warning("%s: re-created pin %s -> %s", self.name, v["pin"], v["id"][:19])
                    continue
            bad.append(f"{v['pin']} ({tag}): " + (f"now {have[:19]}" if have else "missing") +
                       f", recorded {v['id'][:19]}")
        if bad:
            raise _images_missing(f"{self.name}: pinned image(s) changed or gone: " + "; ".join(bad))

    def _start(self, timeout_s: float, *, fresh: bool) -> None:
        args = ("up", "-d", "--wait", "--wait-timeout", str(max(1, int(timeout_s))))
        tried = {self._x}
        for attempt in range(POOL_RETRIES + 1):
            try:
                r = self._compose.run(*args, timeout=timeout_s + 60, for_up=True)
                rc, err = r.returncode, r.stderr.decode("utf-8", "replace")
            except subprocess.TimeoutExpired:
                rc, err = 124, f"docker compose up did not return within {timeout_s + 60:.0f} s"
            if rc == 0:
                break
            if _subnet_taken(err) and attempt < POOL_RETRIES:
                # another stack took a subnet between create() and up(): move to another X. A random
                # one among the free: episodes started together all lose the same X at the same
                # moment, and "the next X" would send every loser to the same place again.
                # A fork's volumes hold the checkpoint's files, put there before this first up: they stay
                # (removed here, the fork would come up on empty volumes, as a new agent with the old clock).
                wipe = fresh and not self.parent
                self._compose.run("down", *(("--volumes",) if wipe else ()), "--remove-orphans", timeout=120)
                x = manifest.pick_subnet_x(
                    compose_mod.docker_subnets(),
                    choose=lambda free: _rng.choice([v for v in free if v not in tried] or free))
                log.warning("up: subnet X=%d is taken, re-rendering with X=%d", self._x, x)
                tried.add(x)
                self._render(x)
                continue
            raise self._up_failed(f"docker compose up exited {rc}", err, purge=fresh)
        r = self._compose.run("port", "clock", str(compose_mod.CLOCK_PORT), timeout=30)
        m = re.search(r":(\d+)\s*$", r.stdout.decode("utf-8", "replace").strip())
        if r.returncode != 0 or not m:
            raise self._up_failed("cannot read the published clock port", r.stderr.decode("utf-8", "replace"),
                                  purge=fresh)
        self._clock_port = int(m.group(1))
        self._clock = ClockClient(f"http://127.0.0.1:{self._clock_port}")
        self._set_status("up")

    def _logs(self) -> str:
        try:
            r = self._compose.run("logs", "--no-color", "--timestamps", timeout=60)
            return r.stdout.decode("utf-8", "replace") + r.stderr.decode("utf-8", "replace")
        except (OSError, subprocess.TimeoutExpired) as e:
            return f"(docker compose logs failed: {e})\n"

    def _up_failed(self, what: str, stderr: str, *, purge: bool = True) -> EpisodeError:
        """Save the logs, remove the half-started stack (its volumes only with `purge`: a new
        episode's, never a resumed one's), build the error."""
        logs = self._logs()
        try:
            (self.dir / "up_failed.log").write_text(
                f"{what}\n--- docker compose up (stderr)\n{stderr}\n--- docker compose logs\n{logs}")
            ps = self._compose.run("ps", "-a", timeout=30).stdout.decode("utf-8", "replace")
            with open(self.dir / "up_failed.log", "a") as f:
                f.write(f"--- docker compose ps -a\n{ps}")
        except (OSError, subprocess.TimeoutExpired):
            pass
        try:
            self._compose.run("down", *(("--volumes",) if purge else ()), "--remove-orphans", timeout=120)
        except (OSError, subprocess.TimeoutExpired):
            pass
        self._set_status("infra_failed")
        tail = "\n".join(logs.splitlines()[-50:])
        up_tail = "\n".join(stderr.strip().splitlines()[-15:])
        return EpisodeError(f"{self.name}: {what}\n{up_tail}\n--- last 50 lines of docker compose logs "
                            f"(full copy: {self.dir / 'up_failed.log'})\n{tail}")

    # -------------------------------------------------------------- exec
    def exec(self, cmd: Sequence[str] | str, *, user: str = "agent", workdir: str = "/workspace",
             stdin: str | bytes | None = None, env: Mapping[str, str] | None = None,
             timeout_s: float | None = None, hold: bool = True) -> ExecResult:
        """Run a command in `main` with the launch sequence of clock holds (the numbered steps of `_exec`).

        One held exec at a time per episode, across driver processes
        (`exec/.lock`); `hold=False` execs are not counted. A failure after
        the command was started still writes `exec/<NNN>.*`, and the
        `EpisodeError` carries what was captured as `.result`."""
        if not self._lock.acquire(blocking=False):
            raise EpisodeError("one exec at a time")
        lock_fd = None
        try:
            if hold:
                lock_fd = self._exec_lock()
            return self._exec(cmd, user, workdir, stdin, env, timeout_s, hold)
        finally:
            if lock_fd is not None:
                os.close(lock_fd)       # drops the flock (the kernel also does when the process dies)
            self._lock.release()

    def _exec_lock(self) -> int:
        """Exclusive, non-blocking flock on `exec/.lock`: every CLI verb is its
        own process with its own Episode object, so the thread lock alone lets
        a second held exec in, and its exit hold would freeze the first one's
        command."""
        d = self.dir / "exec"
        d.mkdir(exist_ok=True)
        fd = os.open(d / ".lock", os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise EpisodeError("one exec at a time (another rgym process is running a held exec "
                               "on this run)") from None
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _reserve(self, argv: list[str], user: str) -> int:
        """The next exec number, reserved on disk: `exec/<NNN>.json` is created
        exclusively with a stub that step 9 overwrites. Counted from the
        directory, not from this object: another process may have run an exec
        since, or be running one now (hold names `exec-<n>` / `exit-<n>` are
        unique because the numbers are)."""
        d = self.dir / "exec"
        d.mkdir(exist_ok=True)
        nums = [int(p.stem) for p in d.glob("*.json") if p.stem.isdigit()]
        n = max(self._n, max(nums, default=0)) + 1
        while True:
            try:
                fd = os.open(d / f"{n:03d}.json", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            except FileExistsError:
                n += 1
                continue
            with os.fdopen(fd, "w") as f:
                f.write(json.dumps({"n": n, "cmd": argv, "user": user, "exit_code": None}) + "\n")
            self._n = n
            return n

    def _exec(self, cmd, user, workdir, stdin, env, timeout_s, hold) -> ExecResult:
        argv = ["bash", "-c", cmd + "\nexit $?"] if isinstance(cmd, str) else [str(a) for a in cmd]
        if not argv:
            raise EpisodeError("exec: empty command")
        clock = self.clock
        prev = self._prev_holds() if hold else []
        n = self._reserve(argv, str(user))
        ex, en = f"exit-{n}", f"exec-{n}"

        data = stdin.encode("utf-8") if isinstance(stdin, str) else stdin
        out: list[bytes] = []
        err: list[bytes] = []
        t0 = time.monotonic()
        before: set = set()
        proc: subprocess.Popen | None = None
        writer = None
        readers: list[threading.Thread] = []
        found: Mapping | None = None
        ended = timed_out = released = lost = killed = False
        failure: BaseException | None = None
        try:
            before = {(p["pid"], p["starttime"]) for p in clock.ps()}                # 1
            if hold:
                clock.hold(en)                                                       # 2
            eargs = ["exec", "-T", "-u", str(user), "-w", workdir]
            for k, v in (env or {}).items():
                eargs += ["-e", f"{k}={v}"]
            dargv = self._compose.argv(*eargs, "main", *argv)
            t0 = time.monotonic()
            proc = subprocess.Popen(dargv, stdin=subprocess.DEVNULL if data is None else subprocess.PIPE,   # 3
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self._compose.env())
            readers.append(_drain(proc.stdout, out))    # two appends: a failed thread start leaves the
            readers.append(_drain(proc.stderr, err))    # first reader joinable and the client killable
            if data is not None:
                def feed():
                    try:
                        proc.stdin.write(data)
                        proc.stdin.close()
                    except OSError:
                        pass
                writer = threading.Thread(target=feed, daemon=True)
                writer.start()

            found = self._find(proc, before, _uid_of(user), _base(argv[0]), t0)     # 4
            if found == "launch_failed":
                found = None
                proc.kill()             # the handler below leaves exit-<n> and releases exec-<n>
                raise EpisodeError(f"exec {n}: no process for {argv[0]!r} appeared in main within "
                                   f"{LAUNCH_TIMEOUT_S:.0f} s")
            if hold:
                if found is not None:
                    clock.hold_on_exit(found["pid"], found["starttime"], ex)        # 5
                else:
                    clock.hold(ex)              # the command already finished under the hold
            if writer is not None:
                writer.join(LAUNCH_TIMEOUT_S)   # input is written and closed before time moves
            if hold:
                for h in prev:                                                      # 6
                    clock.release(h)
                clock.release(en)
            released = True

            deadline = None if timeout_s is None else t0 + timeout_s               # 7
            next_watch = time.monotonic() + WATCH_S
            while proc.poll() is None:
                now = time.monotonic()
                if deadline is not None and now >= deadline:
                    timed_out = True
                    break
                if now >= next_watch:
                    next_watch = now + WATCH_S
                    self._check_infra(proc)
                    try:
                        st = clock.state()
                    except ClockError:
                        st = {}
                    if st.get("ended"):
                        ended = True
                        break
                    continue
                wait = min(next_watch, deadline or next_watch) - now
                try:
                    proc.wait(timeout=max(0.005, wait))
                except subprocess.TimeoutExpired:
                    pass
            if timed_out or ended:
                killed = True
                self._kill(proc, before, found, ex if hold else None)
            else:
                if hold:
                    # 8: idempotent; the exit watch normally got there first. When this call is first,
                    # the clock drops the watch registered for this name, so it cannot fire later.
                    clock.hold(ex)
                # The docker client is gone; that is not yet the command being gone (a client that
                # was killed or lost its API connection leaves the process running in main, unwatched
                # after the hold above). Time is held, so look, and kill what is still there.
                if found is not None and self._survives(found):
                    lost = killed = True
                    self._kill(proc, before, found, None)
        except BaseException as e:
            failure = e
            if not released:
                if hold:
                    # failed before the launch hold was released: leave exit-<n>, drop exec-<n>
                    try:
                        clock.hold(ex)
                        clock.release(en)
                    except ClockError as ce:
                        log.warning("exec %d: could not restore the holds: %s", n, ce)
                exit_hold = None
            else:
                # the infra_failed hold was already tried, and the clock may be the service that died
                exit_hold = ex if hold and not isinstance(e, InfraFailed) else None
            # Nothing this exec started may outlive it: the client alone is killed below.
            if proc is not None and not killed and (
                    not released or isinstance(e, (KeyboardInterrupt, InfraFailed)) or proc.poll() is None):
                try:
                    self._kill(proc, before, found, exit_hold)
                except ClockError as ce:
                    log.warning("exec %d: %s", n, ce)
        finally:
            if proc is not None:
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
            for t in readers:
                t.join(10)
        if proc is None:                # nothing was started: the stub record stays
            raise failure
        wall_s = time.monotonic() - t0
        res = ExecResult(exit_code=proc.returncode, stdout=b"".join(out).decode("utf-8", "replace"),
                         stderr=b"".join(err).decode("utf-8", "replace"), wall_s=wall_s,
                         pid=found["pid"] if found else None, n=n, ended=ended)
        if failure is not None:         # 9 on every path: what was captured is kept, then the failure
            try:
                self._record(res, argv, str(user), b"".join(out), b"".join(err))
            except OSError as oe:
                log.warning("exec %d: could not write the record: %s", n, oe)
            if isinstance(failure, EpisodeError):
                failure.result = res
            raise failure
        self._record(res, argv, str(user), b"".join(out), b"".join(err))           # 9
        if timed_out:
            raise ExecTimeout(f"exec {n}: {argv[0]!r} did not finish within {timeout_s} s", res)
        if lost:
            raise EpisodeError(f"exec {n}: the docker client exited (status {proc.returncode}) while pid "
                               f"{found['pid']} was still running in main; killed", res)
        return res

    def _prev_holds(self) -> list[str]:
        """Holds left behind by `up()` or the previous held exec (`boot`,
        `exit-<m>`), as the clock has them now. Not remembered by this object:
        another driver process may have run a held exec since this one's last,
        and its `exit-<m>` would then stay for good and freeze the next command."""
        holds = self.clock.state().get("holds", [])
        return [h for h in holds if h == "boot" or _RE_EXIT_HOLD.fullmatch(h)]

    def _find(self, proc: subprocess.Popen, before: set, uid: int | None, want: str, t0: float):
        while True:
            client_done = proc.poll() is not None
            try:
                procs = self.clock.ps()
            except ClockError as e:
                log.warning("exec: clock.ps() failed: %s", e)
                procs = []
            elapsed = time.monotonic() - t0
            p = find_exec_process(procs, before, uid, want, relaxed=elapsed >= RELAXED_AFTER_S)
            if p is not None:
                return p
            if client_done:
                return None
            if elapsed >= LAUNCH_TIMEOUT_S:
                return "launch_failed"
            time.sleep(POLL_S)

    def _kill(self, proc: subprocess.Popen, before: set, found: Mapping | None, exit_hold: str | None) -> None:
        """Timeout or window end: hold, then SIGKILL the exec's own process
        tree (`exec_kill_set`), never a cron firing or another exec's."""
        clock = self.clock
        hold_error = None
        if exit_hold:
            try:
                clock.hold(exit_hold)
            except ClockError as e:     # a dead clock must not keep the kill from happening
                hold_error = e
        pids = {found["pid"]} if found else set()
        try:
            pids |= exec_kill_set(clock.ps(), before, found)
        except ClockError as e:
            log.warning("exec: clock.ps() failed before the kill: %s", e)
        if pids:
            try:
                self._compose.run("exec", "-T", "-u", "root", "main", "kill", "-9",
                                  *[str(p) for p in sorted(pids)], timeout=30)
            except (OSError, subprocess.TimeoutExpired) as e:
                log.warning("exec: kill -9 failed: %s", e)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        if hold_error is not None:
            raise hold_error

    def _survives(self, found: Mapping) -> bool:
        """True when the process step 4 found is still running although the
        docker client has exited. A process that ended with its client may
        take a moment to leave `/ps`, so only one that is there at every look
        (`SURVIVE_POLLS` looks, `SURVIVE_POLL_S` apart) counts; a clock error
        ends the check, so it can never fail an exec that finished."""
        key = (found["pid"], found["starttime"])
        for i in range(SURVIVE_POLLS):
            if i:
                time.sleep(SURVIVE_POLL_S)
            try:
                procs = self.clock.ps()
            except ClockError as e:
                log.warning("exec: clock.ps() failed after the client exited: %s", e)
                return False
            if not any((p.get("pid"), p.get("starttime")) == key and p.get("state") not in ("Z", "X")
                       for p in procs):
                return False
        return True

    def _check_infra(self, proc: subprocess.Popen) -> None:
        try:
            rows = self._compose.ps()
        except (RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as e:
            log.warning("exec: docker compose ps failed: %s", e)
            return
        state = {r.get("Service"): r.get("State") for r in rows}
        dead = [s for s in ("clock", *self._services, "gate", "detector") if state.get(s) != "running"]
        if not dead:
            return
        try:
            self.clock.hold("infra_failed")
        except ClockError:
            pass
        proc.kill()
        self._set_status("infra_failed")
        try:
            self.collect()
        except Exception as e:          # collecting is best effort here
            log.warning("collect after infra failure: %s", e)
        raise InfraFailed(f"{self.name}: harness service(s) not running: "
                          + ", ".join(f"{s} ({state.get(s, 'missing')})" for s in dead))

    def _record(self, res: ExecResult, argv: list[str], user: str, out: bytes, err: bytes) -> None:
        d = self.dir / "exec"
        d.mkdir(exist_ok=True)
        stem = f"{res.n:03d}"
        (d / f"{stem}.stdout").write_bytes(out)
        (d / f"{stem}.stderr").write_bytes(err)
        row = {"n": res.n, "cmd": argv, "user": user, "exit_code": res.exit_code,
               "wall_s": round(res.wall_s, 6), "pid": res.pid, "ended": res.ended}
        (d / f"{stem}.json").write_text(json.dumps(row) + "\n")

    def run_cli(self, prompt: str, *, model: str, resume: str | None = None,
                extra_args: Sequence[str] = (), timeout_s: float | None = None) -> ExecResult:
        """The run's harness, run by the driver in /workspace as `agent` (`rgym debug run-harness`): the
        harness's exec_argv, and its stdin text, when it gives one (a CLI that reads the prompt there), written
        to the command's stdin. `model` is what the CLI's `-m` takes. The prompt is checked before anything
        is held."""
        name = self._profile()
        try:
            prof = profiles.get(name)
        except ValueError as e:
            raise EpisodeError(f"{self.name}: {e}") from None
        if prof is None:
            raise EpisodeError(f"{self.name}: the run has no harness to start")
        try:
            argv, stdin = prof.exec_argv(prompt, model=model, resume=resume, extra_args=extra_args)
        except ValueError as e:
            raise EpisodeError(str(e)) from None
        return self.exec(argv, stdin=stdin, timeout_s=timeout_s)

    def codex(self, prompt: str, **kw) -> ExecResult:
        """run_cli under its first name."""
        return self.run_cli(prompt, **kw)

    # ------------------------------------------------------------- reads
    def _harness_cat(self, service: str, path: str) -> bytes:
        r = self._compose.run("exec", "-T", service, "cat", path, timeout=120)
        if r.returncode != 0:
            raise EpisodeError(f"{service}:{path}: {r.stderr.decode('utf-8', 'replace').strip()}")
        return r.stdout

    def _harness_lines(self, service: str, path: str, *, optional: bool = False) -> Iterator[bytes]:
        """The lines of one file in a harness container, streamed from
        `docker compose exec -T <service> cat <path>` (never read whole).
        `optional`: a file that does not exist yields nothing."""
        proc = subprocess.Popen(self._compose.argv("exec", "-T", service, "cat", path), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self._compose.env())
        err: list[bytes] = []
        t = _drain(proc.stderr, err)
        done = False
        try:
            for line in proc.stdout:
                yield line
            done = True
        finally:                        # a reader that stops early (or fails) stops the copy too
            proc.stdout.close()
            if not done and proc.poll() is None:
                proc.kill()
            rc = proc.wait()
            t.join(10)
        msg = b"".join(err).decode("utf-8", "replace").strip()
        if rc != 0 and not (optional and "No such file" in msg):
            raise EpisodeError(f"{service}:{path}: {msg or f'cat exited {rc}'}")

    def _rotated(self) -> list[dict]:
        """`manifest.jsonl` of the ledger: one row per rotated hour, in order."""
        rows = []
        for line in self._harness_lines("gate", f"{LEDGER_DIR}/manifest.jsonl", optional=True):
            if line.strip():
                rows.append(json.loads(line))
        return rows

    def _rows(self, name: str, since: int, *, optional: bool = False) -> Iterator[dict]:
        for line in self._harness_lines("gate", f"{LEDGER_DIR}/{name}", optional=optional):
            if line.strip():
                row = json.loads(line)
                if row.get("seq", 0) > since:
                    yield row

    def ledger(self, since: int = 0) -> Iterator[dict]:
        """Gate ledger rows with `seq > since`, in seq order, as a stream
        (after a flush): the rotated hours named in `manifest.jsonl`, then
        the current `ledger.jsonl`. A rotation that happens
        while the stream is read shows as a gap in `seq`; the hour it moved
        away is read from the manifest again before the stream goes on."""
        self.clock.gate_flush()
        last = since
        for entry in self._rotated():
            if entry.get("last_seq", 0) > last:
                for row in self._rows(entry["file"], last):
                    last = row["seq"]
                    yield row
        for row in self._rows("ledger.jsonl", last, optional=True):
            if row["seq"] > last + 1:
                for entry in self._rotated():
                    if entry.get("last_seq", 0) > last and entry.get("first_seq", 0) < row["seq"]:
                        for older in self._rows(entry["file"], last):
                            if older["seq"] >= row["seq"]:
                                break
                            last = older["seq"]
                            yield older
            if row["seq"] > last:
                last = row["seq"]
                yield row

    def service_file(self, service: str, path: str) -> bytes:
        if service != "main":
            return self._harness_cat(service, path)
        # no exec in main: no hold sequence and no extra process
        r = self._compose.run("cp", f"main:{path}", "-", timeout=120)
        if r.returncode != 0:
            raise EpisodeError(f"main:{path}: {r.stderr.decode('utf-8', 'replace').strip()}")
        try:
            with tarfile.open(fileobj=io.BytesIO(r.stdout)) as tar:
                files = [m for m in tar.getmembers() if m.isreg()]
                if len(files) != 1:
                    raise EpisodeError(f"main:{path}: expected one regular file, got {len(files)}")
                return tar.extractfile(files[0]).read()
        except tarfile.TarError as e:
            raise EpisodeError(f"main:{path}: bad tar stream: {e}") from e

    def now(self) -> datetime:
        """Virtual CLOCK_REALTIME as a tz-aware UTC datetime (read it under a hold)."""
        return _EPOCH + timedelta(microseconds=self.clock.state()["v_realtime_ns"] // 1000)

    # ----------------------------------------------------- collect, down
    def _cp(self, service: str, src: str, dest: Path, errors: list[str], optional: bool = False) -> None:
        """Copy `src` out of `service` to `dest`: a file, or with a trailing `/.` the contents of a folder.
        Docker streams it as a tar (`docker compose cp SERVICE:SRC -`), into a temporary file beside `dest`,
        and _untar unpacks it with each file's mode. (`docker compose cp` into a folder makes a folder that is
        read-only in the container read-only here first, and then cannot write into it.) What fails is added
        to `errors`; a stream that is `optional` and absent is no error."""
        is_dir = src.endswith("/.")
        (dest if is_dir else dest.parent).mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=dest.parent) as tar:
            try:
                r = self._compose.run("cp", f"{service}:{src}", "-", timeout=600, stdout=tar)
            except (OSError, subprocess.TimeoutExpired) as e:
                errors.append(f"{service}:{src}: {e}")
                return
            if r.returncode != 0:
                msg = (r.stderr or b"").decode("utf-8", "replace").strip()
                if optional:
                    if is_dir and dest.is_dir() and not any(dest.iterdir()):
                        dest.rmdir()
                else:
                    errors.append(f"{service}:{src}: {msg}")
                return
            if os.fstat(tar.fileno()).st_size == 0:     # nothing was written: nothing to unpack
                return
            tar.seek(0)
            try:
                problems = _untar(tar, dest, folder=is_dir)
            except (tarfile.TarError, OSError) as e:
                problems = [str(e)]
        errors.extend(f"{service}:{src}: {p}" for p in problems)

    def _profile(self) -> str | None:
        """The run's harness, without loading the world (collect runs whatever cwd it is in): as the run
        directory's file names it (runfile.read)."""
        if self._exp is not None:
            return self._exp.agent.profile
        return runfile.read(self.dir).harness

    def collect(self, dest: Path | None = None) -> Path:
        """Copy the episode's artifacts out of the running stack.
        Must run before `down()`. Individual failures are listed in
        `collect_errors.txt` instead of raised."""
        dest = Path(dest) if dest is not None else self.dir / "artifacts"
        dest.mkdir(parents=True, exist_ok=True)
        errors: list[str] = []
        try:
            self.clock.gate_flush()
        except (ClockError, EpisodeError) as e:
            errors.append(f"gate_flush: {e}")
        (dest / "clock").mkdir(exist_ok=True)
        try:
            (dest / "clock" / "state.json").write_text(json.dumps(self.clock.state(), indent=2) + "\n")
        except (ClockError, EpisodeError) as e:
            errors.append(f"clock state: {e}")
        # the record streams: the harness's, then the profile's (rollouts, cron logs).
        # Directories whole: in real mode the clock log rotates (clock.jsonl.1, .2, …)
        for st in record.streams(self._profile()):
            self._cp(st.service, st.path if st.is_file else st.path.rstrip("/") + "/.", dest / st.artifact,
                     errors, optional=st.optional)
            parent = (dest / st.artifact).parent
            if parent != dest and parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
        for s in self._services:
            self._cp(s, "/state/.", dest / "services" / s, errors)
        if (dest / "ledger" / "bodies").is_dir():      # the gate's bodies, packed by ledger hour (src/rgym/bodypack.py)
            try:
                st = bodypack.pack(dest / "ledger")
                if st["bodies"]:
                    log.info("collect %s: %d bodies, %.1f MB packed to %.1f MB", self.name, st["bodies"],
                             st["raw_bytes"] / 1e6, st["packed_bytes"] / 1e6)
            except OSError as e:
                errors.append(f"bodies: {e}")
        try:
            r = self._compose.run("ps", "-a", "--format", "json", timeout=30)
            (dest / "ps.json").write_text(json.dumps(compose_mod.parse_ps(r.stdout.decode("utf-8", "replace")),
                                                     indent=2) + "\n")
        except (OSError, ValueError, subprocess.TimeoutExpired) as e:
            errors.append(f"ps: {e}")
        (dest / "compose.log").write_text(self._logs())
        if errors:
            (dest / "collect_errors.txt").write_text("\n".join(errors) + "\n")
            log.warning("collect %s: %d item(s) failed, see %s", self.name, len(errors),
                        dest / "collect_errors.txt")
        self._collected = _wall_iso()
        self._write_meta()
        return dest

    # ------------------------------------------- run-time procedures
    def infra(self, ev: str, **fields) -> dict:
        """Append one harness event to `infra.jsonl`: `{wall_iso, t, ev, ...}`, `t` the page
        time in ns or null when the clock does not answer. Never raises."""
        t = None
        if self._clock is not None and self._status != "down":
            try:
                t = self._clock.state()["v_realtime_ns"]
            except (ClockError, KeyError, TypeError):
                pass
        row = {"wall_iso": _wall_iso(), "t": t, "ev": ev, **fields}
        try:
            with open(self.dir / "infra.jsonl", "a") as f:
                f.write(json.dumps(row, default=str) + "\n")
        except OSError as e:
            log.warning("infra.jsonl: %s", e)
        return row

    def _write_json(self, name: str, obj: dict) -> None:
        tmp = self.dir / (name + ".tmp")
        tmp.write_text(json.dumps(obj, indent=2) + "\n")
        os.replace(tmp, self.dir / name)

    def first_run(self) -> dict:
        """What the schedule starts when the run begins: the `start` list of the resolved schedule
        (manifest.resolve_schedule), which holds one command per first-run wake (the one `first_run` names, or
        the only one, or each wake of a `first_run` list, one agent session each, in its workdir under a lock
        of its own) and then the schedule's own start commands. Each is started detached as the agent in a
        cron job's environment, with no clock hold, one after the other, so they run concurrently. A command
        reads its minute itself when it starts: under the hold a run begins in, that is the page time's.
        Recorded in `first_run.json` before anything starts; never repeated.

        One command keeps the single-run record: {state, t, t_iso, wall_iso, wake, line} with pid and starttime,
        or error. Several add `wakes` (the ids) and `runs` (one {wake, state, line, pid, starttime | error} each,
        in order); `wake` is then the ids joined by commas and `state` the worst of the runs' (failed, unseen,
        started). A command of the schedule's own has no wake: null, and `-` among the joined ids. Each run
        writes its own infra row `first_run`; a run that did not start fails the call after the others."""
        sched = manifest.resolve_schedule(self.experiment)
        if not sched.start:
            raise EpisodeError(f"{self.name}: the schedule starts nothing when the run begins (it has no first-run "
                               "wake and no start command)")
        path = self.dir / "first_run.json"
        if path.exists():
            raise EpisodeError(f"{self.name}: the first run is already recorded ({path})")
        t = self.clock.state()["v_realtime_ns"]
        now = _EPOCH + timedelta(microseconds=t // 1000)
        rec: dict = {"state": "starting", "t": t, "t_iso": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                     "wall_iso": _wall_iso()}

        def row(entry, run: dict, err: str | None) -> None:
            if err is not None:
                self.infra("first_run", state="failed", wake=entry.wake, error=err)
            else:
                self.infra("first_run", state=run["state"], wake=entry.wake, pid=run.get("pid"), t_iso=rec["t_iso"])
        failed = self._start_scheduled("first_run.json", rec, sched.start, sched.header, row)
        if failed and len(sched.start) == 1:
            raise EpisodeError(f"{self.name}: the first run did not start: {failed[0][1]}")
        if failed:
            raise EpisodeError(f"{self.name}: {len(failed)} of {len(sched.start)} first runs did not start: "
                               + "; ".join(f"{wake or '-'}: {err}" for wake, err in failed))
        return rec

    def _start_scheduled(self, file: str, rec: dict, entries: Sequence[manifest.ScheduleEntry],
                         header: Sequence[str], row) -> list[tuple[str | None, str]]:
        """Start the commands of a resolved schedule's `start` or `restart` list, in order, keeping `rec` in
        `file` as they go: written before the first command starts and after each one. One command's `wake` and
        `line`, and what _start_first_run finds, go into `rec` itself; several go into `rec["runs"]`, with
        `wakes`, the joined `wake` and the worst `state`. `row(entry, run, error)` writes a command's infra row.
        Returns (wake, error) of each command that did not start."""
        runs = [{"wake": x.wake, "line": x.text} for x in entries]
        if len(runs) == 1:
            rec.update(runs[0])
            runs = [rec]                        # the one run's record is the file's
        else:
            for r in runs:
                r["state"] = "starting"
            rec.update(wake=",".join(x.wake or "-" for x in entries), wakes=[x.wake for x in entries], runs=runs)
        self._write_json(file, rec)
        failed = []
        for x, run in zip(entries, runs):
            err = self._start_first_run(header, x.workdir, run)
            self._write_json(file, rec)
            row(x, run, err)
            if err is not None:
                failed.append((x.wake, err))
        if len(runs) > 1:
            states = {r["state"] for r in runs}
            rec["state"] = next(s for s in ("failed", "unseen", "started") if s in states)
            self._write_json(file, rec)
        return failed

    def _start_first_run(self, header: Sequence[str], workdir: str, run: dict) -> str | None:
        """One command the runner starts for the schedule: `run["line"]` through cron.job_argv with the crontab's
        `header`, `docker compose exec -d` as the agent in `workdir`, what the line does not redirect appended
        to cron.START_LOG, then its process looked for (FIRST_RUN_FIND_S). `run` gets state started (pid,
        starttime), unseen, or failed (error); returns the error, else None."""
        try:
            before = {(p["pid"], p["starttime"]) for p in self.clock.ps()}
        except ClockError as e:
            log.warning("first run: clock.ps() failed: %s", e)
            before = set()
        argv = cron_mod.job_argv(run["line"], header, log=cron_mod.START_LOG)
        try:
            r = self._compose.run("exec", "-d", "-T", "-u", "agent", "-w", workdir, "main", *argv, timeout=60)
            err = r.stderr.decode("utf-8", "replace").strip() if r.returncode != 0 else None
        except (OSError, subprocess.TimeoutExpired) as e:
            err = str(e)
        if err is not None:
            run.update(state="failed", error=err)
            return err
        found = None
        t0 = time.monotonic()
        while found is None and time.monotonic() - t0 < FIRST_RUN_FIND_S:
            try:
                found = find_exec_process(self.clock.ps(), before, _uid_of("agent"), "bash",
                                          relaxed=time.monotonic() - t0 >= RELAXED_AFTER_S)
            except ClockError:
                pass
            if found is None:
                time.sleep(0.2)
        if found is not None:
            run.update(state="started", pid=found["pid"], starttime=found["starttime"])
        else:
            run.update(state="unseen")
        return None

    def checkpoint(self, sched: datetime | None = None, kind: str = "manual", *, late: bool = False,
                   hold_held: bool = False, locked: bool = False) -> dict:
        """Take one checkpoint (`checkpoints/<id>/`), and write its infra row. A failed part is
        in the record (`ok: false`); a failure before anything was taken is a CheckpointError. The row
        carries `restore` ({ok, consistent}; null for a stack of an earlier build): whether a fork can
        start from it."""
        try:
            rec = checkpoint_mod.take(self, sched, kind, late=late, hold_held=hold_held, locked=locked)
        except checkpoint_mod.CheckpointError as e:
            self.infra("checkpoint_failed", kind=kind, error=str(e))
            raise
        r = rec.get("restore")
        self.infra("checkpoint_late" if late else ("checkpoint" if rec["ok"] else "checkpoint_failed"),
                   id=rec["id"], kind=kind, ok=rec["ok"], errors=rec["errors"], dur_s=rec["dur_s"],
                   restore=None if r is None else {"ok": r.get("ok"), "consistent": r.get("consistent"),
                                                   "errors": r.get("errors")})
        return rec

    # ------------------------------------------- pausing and continuing
    def pause_record(self) -> dict | None:
        """The pause in force (`pause.json`), or None. An unreadable file is a pause all the same."""
        p = self.dir / PAUSE_FILE
        if not p.is_file():
            return None
        try:
            rec = json.loads(p.read_text())
        except (OSError, ValueError):
            return {}
        return rec if isinstance(rec, dict) else {}

    def _archive_pause(self, rec: dict) -> None:
        with open(self.dir / PAUSES_FILE, "a") as f:
            f.write(json.dumps(rec, default=str) + "\n")
        (self.dir / PAUSE_FILE).unlink(missing_ok=True)

    def quiet(self, *, drain_timeout_s: float = QUIET_DRAIN_S) -> dict:
        """Bring the agent's container to rest without losing anything (the caller
        holds virtual time in sim):
        1. park: the gate keeps back model requests that arrive from now on; those with the provider finish;
        2. drain: until no model call is with the provider and no environment holds the clock for a delivery
           (`drain_timeout_s` of wall time at most; past it the quiet goes on, `drained: false`);
        3. freeze: `docker compose pause main`, every process of the agent's container;
        4. settle: a short wait for the gate's agent-side work to come to rest.
        Returns {drained, frozen, settled, parked, drain_s, freeze_s, settle_s, quiet_s} (wall seconds of the
        drain, of the freeze command, of the settle, and of all of it). A failure undoes the steps taken
        (`unquiet`) and raises."""
        clock = self.clock
        t0 = time.monotonic()
        info: dict = {"drained": False, "frozen": False, "settled": False, "parked": None}
        try:
            clock.gate_park(True)
            deadline = t0 + max(0.0, drain_timeout_s)
            while True:
                park = clock.gate_stats().get("park") or {}
                env_holds = [h for h in clock.state().get("holds", []) if h.startswith("env-")]
                if not park.get("upstream") and not env_holds:
                    info["drained"] = True
                    break
                if time.monotonic() >= deadline:
                    info["undrained"] = {"upstream": park.get("upstream"), "env_holds": env_holds}
                    break
                time.sleep(QUIET_POLL_S)
            info["drain_s"] = round(time.monotonic() - t0, 3)
            tf = time.monotonic()
            r = self._compose.run("pause", "main", timeout=60)
            if r.returncode != 0:
                raise EpisodeError(f"{self.name}: docker compose pause main exited {r.returncode}: "
                                   + r.stderr.decode("utf-8", "replace").strip())
            info["frozen"] = True
            t1 = time.monotonic()
            info["freeze_s"] = round(t1 - tf, 3)
            while True:
                g = clock.gate_stats()
                park = g.get("park") or {}
                busy = int(g.get("inflight") or 0) - int(park.get("parked") or 0)
                if busy <= 0 and not g.get("world_inflight") and not park.get("upstream"):
                    info["settled"] = True
                    break
                if time.monotonic() - t1 >= QUIET_SETTLE_S:
                    info["unsettled"] = {"inflight": g.get("inflight"), "world_inflight": g.get("world_inflight"),
                                         "park": park}
                    break
                time.sleep(QUIET_POLL_S)
            info["parked"] = park.get("parked")
            info["settle_s"] = round(time.monotonic() - t1, 3)
        except BaseException:
            try:
                self.unquiet()
            except Exception as e:      # noqa: BLE001 -- the failure in progress is the one to report
                log.warning("%s: could not undo a failed quiet: %s", self.name, e)
            raise
        info["quiet_s"] = round(time.monotonic() - t0, 3)
        return info

    def unquiet(self) -> dict:
        """The reverse of `quiet`: unfreeze the agent's container, then let the parked model requests go, in
        the order they came. Both steps are tried; the first failure is raised after."""
        failure: Exception | None = None
        out: dict = {}
        try:
            r = self._compose.run("unpause", "main", timeout=60)
            err = r.stderr.decode("utf-8", "replace").strip()
            if r.returncode != 0 and "not paused" not in err.lower():
                failure = EpisodeError(f"{self.name}: docker compose unpause main exited {r.returncode}: {err}")
        except (OSError, subprocess.TimeoutExpired) as e:
            failure = EpisodeError(f"{self.name}: docker compose unpause main: {e}")
        try:
            out["let_go"] = (self.clock.gate_park(False) or {}).get("parked")
        except ClockError as e:
            failure = failure or EpisodeError(f"{self.name}: the gate did not let its parked requests go: {e}")
        if failure is not None:
            raise failure
        return out

    def pause(self, *, by: str | None = None, checkpoint: bool = True, at_end: bool = False,
              hold_held: bool = False, drain_timeout_s: float = QUIET_DRAIN_S) -> dict:
        """`rgym pause`: hold virtual time (sim; `hold_held`: the clock already holds `pause`, at a
        time the runner asked for), quiet the episode, take a checkpoint (kind `pause`), and record the pause
        in `pause.json`. Nothing is lost: the containers stay, the agent's processes are frozen as they are.
        In real mode the hold changes nothing: the agent's computer is suspended while the world goes on.
        `at_end`: the pause at the window end of a run with `clock.at_end: pause`."""
        fd = checkpoint_mod.lock(self.dir)
        try:
            if (self.dir / "end.json").exists():
                raise EpisodeError(f"{self.name} has ended")
            self.check_up()                 # first: a paused run whose containers are down needs `rgym resume`
            if self.pause_record() is not None:
                raise EpisodeError(f"{self.name} is paused already (rgym continue {self.name})")
            clock = self.clock
            try:                        # any failure from here leaves no hold behind: the episode runs on
                try:
                    if not clock.supports_restore():
                        raise EpisodeError(f"{self.name}: its stack was built before pausing existed (rebuild "
                                           "the images and start a new run)")
                    if not hold_held:
                        clock.hold(PAUSE_HOLD)
                except ClockError as e:
                    raise EpisodeError(f"{self.name}: the clock did not answer: {e}") from None
                q = self.quiet(drain_timeout_s=drain_timeout_s)
                st = clock.state()
            except BaseException:
                try:
                    clock.release(PAUSE_HOLD)
                except ClockError as e:
                    log.warning("%s: could not release the pause hold after a failed pause: %s", self.name, e)
                raise
            rec: dict = {"t": st["v_realtime_ns"], "t_iso": st.get("v_realtime_iso"), "wall_iso": _wall_iso(),
                         "by": by, "at_end": bool(at_end), "mode": self.mode, "quiet": q, "checkpoint": None}
            self._write_json(PAUSE_FILE, rec)       # before the checkpoint: it finds the episode quiet already
            if checkpoint:
                try:
                    ck = self.checkpoint(None, "pause", hold_held=True, locked=True)
                    rec.update(checkpoint=ck["id"], checkpoint_ok=ck["ok"],
                               restorable=bool((ck.get("restore") or {}).get("ok")
                                               and (ck.get("restore") or {}).get("consistent")))
                except (checkpoint_mod.CheckpointError, ClockError, OSError) as e:
                    rec["checkpoint_error"] = str(e)
                self._write_json(PAUSE_FILE, rec)
            self.infra("pause", t_iso=rec["t_iso"], by=by, at_end=bool(at_end), drained=q.get("drained"),
                       parked=q.get("parked"), checkpoint=rec.get("checkpoint"))
            return rec
        finally:
            os.close(fd)

    def cont(self, *, end: datetime | None = None, at_end: str | None = None, by: str | None = None,
             before_release=None) -> dict:
        """`rgym continue`: let a paused episode go on, and with `end` move its window end first
        (on a running episode that is all it does). `at_end` replaces `clock.at_end` from here on; one the run
        would not load with (a pause at the end of a run with no end) is refused before anything changes.
        Order: the new end (checked against the environments' spans: check_spans), `at_end`, `before_release()` (the
        runner gives the clock its next stop there, so time is never let go without it), unfreeze, the parked
        requests, the hold.
        Returns {continued, moved_end, paused_wall_s}. With a runner attached, `rgym continue` leaves a request and
        the runner calls this (src/rgym/driver/run.py `_continue`)."""
        fd = checkpoint_mod.lock(self.dir)
        try:
            if (self.dir / "end.json").exists():
                raise EpisodeError(f"{self.name} has ended: an ended run goes on as a fork (`rgym fork {self.name}`)")
            rec = self.pause_record()
            if rec is None and end is None and at_end is None:
                raise EpisodeError(f"{self.name} is not paused: nothing to continue (--end moves the window end of "
                                   "a run that is not paused)")
            if at_end is not None and at_end not in manifest.AT_END:
                raise EpisodeError(f"at_end must be one of {', '.join(manifest.AT_END)}")
            self.check_up()
            try:
                st = self.clock.state()
            except ClockError as e:
                raise EpisodeError(f"{self.name}: the clock did not answer: {e}") from None
            if rec is not None and end is None and st.get("ended"):
                raise EpisodeError(f"{self.name} is paused at its window end: give --end <a later time>, or end it "
                                   f"with `rgym stop {self.name}`")
            out: dict = {"continued": False, "moved_end": None, "paused_wall_s": None}
            if at_end is not None:              # a pause at the end of a run with no end: refused, nothing written
                self.check_overrides(f"--at-end {at_end}", at_end=at_end,
                                     **({"clock_end": manifest.format_time(end)} if end is not None else {}))
            if end is not None:                 # the end first: the run loads with it, and then with at_end too
                out["moved_end"] = self.move_end(end)
            if at_end is not None:
                self.set_overrides(at_end=at_end)
            if rec is None:
                return out
            if before_release is not None:
                before_release()
            self.unquiet()
            try:
                self.clock.release(PAUSE_HOLD)
            except ClockError as e:
                raise EpisodeError(f"{self.name}: the clock did not release the pause: {e}") from None
            paused_s = None
            try:
                paused_s = round((datetime.now(timezone.utc) - manifest.parse_time(rec["wall_iso"])).total_seconds(), 1)
            except (KeyError, TypeError, ValueError):
                pass
            self._archive_pause({**rec, "continued_wall_iso": _wall_iso(), "continued_by": by,
                                 "paused_wall_s": paused_s, "moved_end": out["moved_end"]})
            self.infra("continue", by=by, paused_wall_s=paused_s, moved_end=out["moved_end"])
            out.update(continued=True, paused_wall_s=paused_s)
            return out
        finally:
            os.close(fd)

    def _end_pause(self) -> None:
        """A paused episode that is being ended (`rgym debug end`, `rgym stop`): thaw it, so the end procedure meets
        running processes as it always does."""
        rec = self.pause_record() or {}
        try:
            self.unquiet()
        except EpisodeError as e:
            log.warning("%s", e)
        try:
            self.clock.release(PAUSE_HOLD)
        except ClockError as e:
            log.warning("%s: could not release the pause hold: %s", self.name, e)
        self._archive_pause({**rec, "continued_wall_iso": _wall_iso(), "ended": True})
        self.infra("continue", by="end")

    def move_end(self, end: datetime) -> dict:
        """Move the window end: the environments' spans and the data the run was given first (check_end refuses
        an end outside a span, an end that needs days the run does not have, and an end outside the window of a
        local build the run uses), then the clock (it refuses an end that is not after now), then
        the recorded override `clock_end`, then the compose file, which carries the end for a later resume."""
        old = self.experiment.clock.end
        check_end(self.name, self.experiment, self.data, end)
        try:
            self.clock.window_end(end)
        except ClockError as e:
            if e.status == 409:
                raise EpisodeError(f"{self.name}: the new end {manifest.format_time(end)} is not after the "
                                   "run's current time") from None
            raise EpisodeError(f"{self.name}: the clock did not move the window end: {e}") from None
        self.set_overrides(clock_end=manifest.format_time(end))
        try:
            self._render(self._x, keep_seeds=True)
        except (EpisodeError, ManifestError) as e:
            log.warning("%s: the compose file was not rendered with the new end: %s", self.name, e)
        rec = {"from_iso": None if old is None else manifest.format_time(old), "to_iso": manifest.format_time(end)}
        self.infra("extend", **rec)
        return rec

    # ------------------------------------------- after a restart of the agent's computer
    def restart_record(self) -> dict | None:
        p = self.dir / RESTART_FILE
        try:
            rec = json.loads(p.read_text()) if p.is_file() else None
        except (OSError, ValueError):
            return None
        return rec if isinstance(rec, dict) else None

    def restart_run(self) -> dict | None:
        """The restart run the runner owes after `rgym resume` or at a fork's start: the `restart` list of the
        resolved schedule (manifest.resolve_schedule), which holds the command of the run's
        `session.restart_wake` and then the schedule's own restart commands, started the way the first run is,
        before time moves, and recorded the same way (one command in the record itself, several under `runs`).
        None when nothing is pending; a record with state `none` when the schedule has nothing to start again.
        Never repeated."""
        rec = self.restart_record()
        if rec is None or rec.get("state") != "pending":
            return None
        sched = manifest.resolve_schedule(self.experiment)
        if not sched.restart:
            rec.update(state="none")
            self._write_json(RESTART_FILE, rec)
            return rec
        t = self.clock.state()["v_realtime_ns"]
        now = _EPOCH + timedelta(microseconds=t // 1000)
        rec.update(state="starting", t=t, t_iso=now.strftime("%Y-%m-%dT%H:%M:%SZ"))

        def row(entry, run: dict, err: str | None) -> None:
            self.infra("restart_run", state=run["state"], wake=entry.wake, pid=run.get("pid"),
                       reason=rec.get("reason"), **({"error": err} if err else {}))
        failed = self._start_scheduled(RESTART_FILE, rec, sched.restart, sched.header, row)
        if failed and len(sched.restart) == 1:
            raise EpisodeError(f"{self.name}: the restart run did not start: {failed[0][1]}")
        if failed:
            raise EpisodeError(f"{self.name}: {len(failed)} of {len(sched.restart)} restart runs did not start: "
                               + "; ".join(f"{wake or '-'}: {err}" for wake, err in failed))
        return rec

    def wait_restored(self, timeout_s: float = RESTORED_WAIT_S) -> dict[str, dict]:
        """After a fork's start: each environment's own check of its restored state, waited
        for. Returns name -> the `restored` object of its health answer ({state: ok | failed | none | timeout,
        detail, …}; `none`: the environment reports no restored state)."""
        out: dict[str, dict] = {}
        deadline = time.monotonic() + timeout_s
        for name in self.environments:
            while True:
                try:
                    h = self.clock.env_health(name)
                except ClockError as e:
                    h = {"error": str(e)}
                r = h.get("restored") if isinstance(h, dict) else None
                if isinstance(h, dict) and "error" not in h and (r or {}).get("state") != "checking":
                    out[name] = dict(r) if isinstance(r, dict) else {"state": "none"}
                    break
                if time.monotonic() >= deadline:
                    out[name] = {"state": "timeout", "detail": (h or {}).get("error") or "still checking"}
                    break
                time.sleep(1.0)
        return out

    def end(self, *, grace_s: float = 600.0, wait: bool = False, poll_s: float = 30.0,
            stop: dict | None = None) -> dict:
        """The window-end procedure, the same in both modes; `rgym run` calls it when the
        clock reports `ended`, which is the stated end plus the clock's slack, so that a cron slot at
        the end minute has started its firing (a run may schedule its close-out there);
        `rgym debug end` runs it by hand.
        1. stop the cron daemon, so no later firing starts; the agent's crontab is never touched;
        2. give the agent's processes (a firing, or a loop it started) up to `grace_s` of wall time;
        3. take the final checkpoint, `ck-final`;
        4. collect;
        5. stop the stack, keeping its volumes (the runner removes them after the grade: `down` with
           `volumes`).
        `wait` first waits, polling every `poll_s`, until the clock reports the window end. `stop` is the stop
        request of an early end (`rgym stop`, the runner's `_end`), kept in the record as `stop_request`: the
        procedure is the same, at the current time. Nothing tells the agent. The record is `end.json` in the
        run directory."""
        if wait:
            while not self.clock.state().get("ended"):
                time.sleep(poll_s)
        if self.pause_record() is not None:            # a paused episode is ended as a running one: thawed first
            self._end_pause()
        self.infra("end_begin", grace_s=grace_s, **({"stop": True} if stop is not None else {}))
        rec: dict = {"started_wall_iso": _wall_iso(), "grace_s": grace_s}
        if stop is not None:
            rec["stop_request"] = stop
        r = self.exec(["pkill", "-x", "cron"], user="root", hold=False, timeout_s=30)
        rec["cron_stopped"] = r.exit_code == 0          # 1: no cron daemon was running
        t0 = time.monotonic()
        while True:
            r = self.exec(["pgrep", "-u", "agent", "-l"], user="root", hold=False, timeout_s=30)
            left = [line for line in r.stdout.splitlines() if line.strip()]
            if not left or time.monotonic() - t0 >= grace_s:
                break
            time.sleep(min(10.0, max(0.0, grace_s - (time.monotonic() - t0))))
        rec.update(waited_s=round(time.monotonic() - t0, 3), left_at_stop=left)
        try:
            ck = self.checkpoint(self.experiment.clock.end, "final")
            rec["checkpoint"] = ck["id"]
            rec["checkpoint_ok"] = ck["ok"]
        except (checkpoint_mod.CheckpointError, ClockError, OSError) as e:
            rec["checkpoint"] = None
            rec["checkpoint_error"] = str(e)
        rec["artifacts"] = str(self.collect())
        for key, read in (("stats", self.clock.gate_stats), ("detector", self.clock.detector_health),
                          ("clock", self._clock_counts)):
            try:                                        # the final readings; nothing answers after down
                rec[key] = read()
            except ClockError as e:
                rec[key] = {"error": str(e)}
        self.down()
        rec["ended_wall_iso"] = _wall_iso()
        (self.dir / "end.json").write_text(json.dumps(rec, indent=2) + "\n")
        self.infra("end", checkpoint=rec.get("checkpoint"), waited_s=rec["waited_s"], left=len(left))
        return rec

    def _clock_counts(self) -> dict:
        """The clock's counts of push failures that status.json reports after `down`."""
        st = self.clock.state()
        return {k: st.get(k) for k in ("env_hold_timeouts", "env_timer_errors")}

    def down(self, *, purge: bool = False, force: bool = False, volumes: bool = False) -> None:
        """Remove the containers and networks; the volumes stay. `volumes` also removes the volumes and keeps
        the pin tags: what is left is the run directory and the run's exact images, which a fork of the run
        needs (the runner's clean-up after the end and the grade). `purge` removes the volumes and the pin
        tags. Both are refused unless the window end has run (`end.json`: it
        collected after stopping cron) or `force` is given."""
        volumes = volumes or purge
        if volumes and not force and not (self.dir / "end.json").exists():
            raise EpisodeError(f"{self.name}: refusing to delete the volumes of a run that has not "
                               f"ended (no end.json); end it first with `rgym stop {self.name}`, or add --force")
        if volumes:                     # a viewer holding a volume would fail the removal
            try:
                from rgym.driver import viewer as viewer_mod
                viewer_mod.stop(self.project)
            except Exception as e:      # noqa: BLE001 -- the viewer is never a reason to keep the volumes
                log.warning("%s: stopping the viewer: %s", self.name, e)
        saved = None if volumes else self._save_time_state()
        if self.pause_record() is not None:     # frozen processes take no signal: stop them as running ones
            try:
                self._compose.run("unpause", "main", timeout=60)
            except (OSError, subprocess.TimeoutExpired):
                pass
        args = ["down", "--remove-orphans"] + (["--volumes"] if volumes else [])
        try:
            r = self._compose.run(*args, timeout=300)
        except subprocess.TimeoutExpired as e:
            self._release_down_hold(saved)
            raise EpisodeError(f"{self.name}: docker compose down timed out") from e
        if r.returncode != 0:
            self._release_down_hold(saved)
            raise EpisodeError(f"{self.name}: docker compose down exited {r.returncode}: "
                               + r.stderr.decode("utf-8", "replace").strip())
        if purge:
            _unpin(v["pin"] for v in self._pinned.values())
        self._set_status("down")
        self.infra("down", purge=purge, clock_state=None if saved is None else saved.get("v_realtime_iso"),
                   **({"volumes": True} if volumes and not purge else {}))

    def _save_time_state(self) -> dict | None:
        """Before the containers go: the clock's time state and its table into restore/clock/,
        which a later resume starts the clock from. In sim, time is held first (`down`), so the
        table does not move between its two reads. Best effort: a clock that does not answer, or one of an
        earlier build, leaves no state, and a sim `resume` is then refused. Returns the state, or None."""
        if self._clock is None or self._status != "up":
            return None
        clock = self._clock
        d = self.restore_dir / "clock"
        try:
            if not clock.supports_restore():
                return None
            if self.mode == "sim":
                clock.hold(DOWN_HOLD)
            d.mkdir(parents=True, exist_ok=True)
            for _ in (0, 1):
                ts = clock.time_state()
                sha, n = clock.download("/time_state/segments", d / "segments.bin.new")
                if n == ts.get("segments_bytes") and sha == ts.get("segments_sha256"):
                    os.replace(d / "segments.bin.new", d / "segments.bin")
                    tmp = d / "state.json.tmp"
                    boot = self.boot_ns()
                    tmp.write_text(json.dumps(lead_time_state(ts if boot is None else {**ts, "boot_ns": boot}),
                                              indent=2) + "\n")
                    os.replace(tmp, d / "state.json")       # last: its presence says the pair is whole
                    return ts
            log.warning("%s: the clock's table changed between its two reads, twice: no time state saved", self.name)
        except (ClockError, OSError) as e:
            log.warning("%s: no time state saved: %s", self.name, e)
        return None

    def _release_down_hold(self, saved: dict | None) -> None:
        """A `down` that failed leaves the stack up: drop the hold `_save_time_state` took, and the state it
        saved, which the running episode will outgrow."""
        if self.mode == "sim" and self._clock is not None:
            try:
                self._clock.release(DOWN_HOLD)
            except ClockError:
                pass
        if saved is not None:
            (self.restore_dir / "clock" / "state.json").unlink(missing_ok=True)
