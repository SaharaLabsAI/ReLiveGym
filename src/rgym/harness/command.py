"""The command harness: the user's own program, started by the lines of a run config's schedule. The contract is
src/rgym/harness/__init__.py's; this module has the attributes a run config's harness needs, and says what differs.

rgym starts nothing of its own here. The run config's schedule, in its base form only, is the whole of it
(rgym.manifest.resolve_schedule): each `start` command once when the run begins, each `restart` command once after
a stopped run is brought back and at the start of a fork, and the `crontab` lines below CRONTAB_HEADER as the
agent's crontab at the start. Every command runs as the agent user in /workspace, by bash. A schedule with wakes is
refused (WAKES), and a task's default schedule is taken only when it has no wake.

    the instruction       INSTRUCTION_FILE, /workspace/AGENTS.md, seeded as the instruction of any harness is
    what is collected     RECORD_PATHS: /home/agent/cron-logs, where `start` and `restart` write what a command
                          does not redirect itself (start.log), and where a program should keep its logs
    a firing              the process FIRING_ROOT, `program`, by default: the agent base image's launcher, which
                          runs /workspace/program/run and prints one line when it begins and one when it ends
                          (images/agent/program/program). A run config names another process in
                          `agent.firing_root`; the detector groups the processes below it into one firing
    its image             none of its own (IMAGE is None): the agent base image BASE_IMAGE, or a task's layer
                          built on it, tagged rgym-agent-<task>-command (rgym.driver.images.run_image), or the
                          run config's `agent.image`
    models                rgym passes the program none. The program may call any provider the run keeps
                          (ANY_PROVIDER): with no model named, every provider of the task whose key is set.
                          `agent.model` and `agent.provider` only choose the providers kept and fill the money
                          placeholders of the instruction
    {{run}}, {{resume}}   the run config's `agent.run_command` and `agent.resume_command`, else RUN_TEXT and
                          RESUME_TEXT, which say what goes there (run_command)
    effort, features      none: an effort is refused (validate_effort), and FEATURES is empty
"""

from __future__ import annotations

from typing import Any, Sequence

from rgym.harness import firing

__all__ = ["NAME", "SUMMARY", "IMAGE", "BASE_IMAGE", "TARGET", "BUILD_NEEDS", "BUILD_HINTS", "TASK_IMAGE_SUFFIX",
           "TOOL_TYPES", "RESP_HEADERS", "INSTRUCTION_FILE", "FIRING_ROOT", "LOG_NAME", "RECORD_PATHS",
           "CRONTAB_HEADER", "PIN_DIRS", "SECCOMP_ENOSYS", "FEATURES", "PROVIDERS", "ANY_PROVIDER", "WAKES",
           "RUN_TEXT", "RESUME_TEXT", "validate_effort", "render_home_files", "render_seed_files", "render_firing",
           "render_crontab", "hang_limit_s", "wake_limit_s", "wake_of", "exec_argv", "run_command"]

NAME = "command"
SUMMARY = "your own program, started by the lines of the run config's schedule; rgym passes it no model"
IMAGE = None                                # no image of its own: it runs on BASE_IMAGE or a layer built on it
BASE_IMAGE = "rgym-agent-base:dev"          # images/agent/Dockerfile, target `base`; it carries the launcher
TARGET = None
BUILD_NEEDS: tuple[str, ...] = ()
BUILD_HINTS: dict[str, str] = {}
TASK_IMAGE_SUFFIX = "-command"              # a task's layer on the agent base: rgym-agent-<task>-command:dev
TOOL_TYPES: tuple[str, ...] = ()            # the gate's model routes are the providers' own
RESP_HEADERS: tuple[str, ...] = ()
INSTRUCTION_FILE = "/workspace/AGENTS.md"   # boot installs the run's instruction there, as for any harness
FIRING_ROOT = "program"                     # the launcher's process name; a run config's agent.firing_root replaces it
LOG_NAME = "program"                        # the launcher's log, cron-logs/program.log, which `rgym debug summary`
                                            # reads the firings' begin and end lines from
RECORD_PATHS = (("cron-logs", "/home/agent/cron-logs"),)    # what the commands write; the program's files are in
                                                            # /workspace
CRONTAB_HEADER = firing.CRONTAB_HEADER
PIN_DIRS: tuple[str, ...] = ()
SECCOMP_ENOSYS: tuple[str, ...] = ()
FEATURES: tuple[str, ...] = ()
PROVIDERS: dict[str, str] = {}              # no fixed host: see ANY_PROVIDER
ANY_PROVIDER = True                         # the program decides which hosts it calls
WAKES = False                               # the schedule's base form only: start, crontab, restart
RUN_TEXT = "<command that starts your agent>"
RESUME_TEXT = "<command that continues your agent's last session>"

hang_limit_s = firing.hang_limit_s
wake_limit_s = firing.wake_limit_s


def wake_of(argv: Sequence[str] | None) -> str | None:
    """The wake a firing ran under, which a schedule's line may pass to the launcher: the value of the first
    `--wake X` or `--wake=X` after argv[0]."""
    args = list(argv or [])[1:]
    for i, a in enumerate(args):
        if a == "--wake":
            return args[i + 1] if i + 1 < len(args) else None
        if a.startswith("--wake="):
            return a[len("--wake="):] or None
    return None


def validate_effort(effort: str | None) -> str | None:
    """None when unset; any effort is an error, since rgym passes the program no model and no setting of one."""
    return None if effort is None else ("the command harness takes no effort: rgym passes its program no model "
                                        "and no setting of one")


def render_home_files(agent: Any = None, tools: Any = None, session: Any = None) -> list[tuple[str, str]]:
    """No configuration of rgym's own in the agent's home: what the program needs comes with its files."""
    return []


def render_seed_files(features: Sequence[str] = ()) -> list[tuple[str, str]]:
    if features:
        raise ValueError(f"the command harness has no feature {', '.join(features)}")
    return []


def render_firing(when: str, limit_s: int, thread: str = "fresh", wake: Any = None, agent: Any = None) -> str:
    """A firing of a wake. The command harness starts no wake, and the loader refuses a schedule that has one."""
    raise ValueError("the command harness starts no wake: its schedule is the lines of start, crontab and restart")


def render_crontab(session: Any, agent: Any = None) -> str:
    """The agent's crontab: the header, then the schedule's own lines (a wake gives none)."""
    return firing.render_crontab(session, render_firing, agent=agent)


def exec_argv(prompt: str, *, model: str | None = None, resume: str | None = None,
              extra_args: Sequence[str] = ()) -> tuple[list[str], None]:
    """A driver-run harness (`rgym debug run-harness`). The command harness has no command of its own to run."""
    raise ValueError("the command harness has no command of its own to run: start one with "
                     "`rgym debug exec RUN -- CMD`")


def run_command(*, resume: bool = False, agent: Any = None) -> str:
    """What {{run}} (and, with `resume`, {{resume}}) becomes in the instruction: the run config's
    `agent.run_command` or `agent.resume_command`, else the text that says what goes there."""
    given = getattr(agent, "resume_command" if resume else "run_command", None)
    return given or (RESUME_TEXT if resume else RUN_TEXT)
