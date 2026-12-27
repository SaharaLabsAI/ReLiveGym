"""Harnesses: the only place facts of one harness live. A run config names its harness in `agent.harness`; each
harness is one module of this package.

    get(name) -> module | None      the module of the harness `name`; None for None (a run directory whose file
                                    names no harness)
    find(name) -> module | None     get(), with None for a name that is no harness instead of an error
    reader(name) -> Reader | None   the harness's trajectory reader for the viewer
    wake_of(name, argv) -> str|None the wake a firing ran under, from its root's argv
    record_paths, firing_root, gate_contributions, image, seccomp_enosys, pin_dirs, features
                                    one attribute each, with a neutral value for None
    summary(name) -> str | None     what a harness runs, in a few words
    any_provider(name), takes_wakes(name) -> bool
                                    ANY_PROVIDER and WAKES, with their defaults (False, True; False for None)
    NAMES                           every harness a run config may name, in the order lists show them
    COMMAND                         the harness of a run config whose agent is the user's own program
                                    (src/rgym/harness/command.py)

The contract (tests/unit/profiles/test_contract.py checks every name for each harness). Attributes:
    NAME                str         the `agent.harness` value
    SUMMARY             str         what the profile runs, in a few words (`rgym harnesses list`)
    IMAGE, TARGET       str         the CLI image (`rgym build --harness NAME`) and its images/agent/Dockerfile target
    BUILD_NEEDS         tuple[str]  images the CLI image is built from that `rgym build` does not make
    BUILD_HINTS         dict        need -> the command that builds it
    VERSION             str         optional: the CLI release rgym is tested with, of a harness whose image can be built
                                    at another one (`rgym build --harness NAME@VERSION`; `codex`)
    release(version)                with VERSION: what the image is built from at a release: `.needs`, the image in
                                    BUILD_NEEDS' place; `.published`, where rgym publishes it; `.compile`, the
                                    command that makes it; `.build_args` of the CLI image's own build
    TASK_IMAGE_SUFFIX   str         `-<NAME>`: a task layer of this CLI is rgym-agent-<task><suffix>:dev
    TOOL_TYPES, RESP_HEADERS        gate contributions to every model route
    RECORD_PATHS        tuple       (artifact directory, container directory) pairs `collect` copies;
                                    the detector's journal leaves these directories out (RGYM_JOURNAL_SKIP)
    JOURNAL_SKIP        tuple[str]  optional: more container paths or globs (`*` within one component) the journal
                                    leaves out, the CLI's own files that change on every firing
    FIRING_ROOT         str         the process a firing is rooted at (the detector's RGYM_FIRING_ROOT)
    CRONTAB_HEADER      tuple[str]  the crontab's NAME=value lines; the first run's environment (cron.job_argv)
    INSTRUCTION_FILE    str         where the CLI reads the task's instruction: /workspace/<name>.md, where boot
                                    installs the world's (seeded as /etc/rgym/seed/<name>.md); a wake's own goes to
                                    <its workdir>/<name>.md
    PIN_DIRS            tuple[str]  the image's root-owned pin directories (the differential probe lists them)
    SECCOMP_ENOSYS      tuple[str]  syscalls `main` gets as ENOSYS, on Docker's default profile
    FEATURES            tuple[str]  features a task or a run config may ask for (`assets.features`,
                                    `agent.features`)
    PROVIDERS           dict        a provider's first host -> the CLI's provider id (a run's provider must be one)
    ANY_PROVIDER        bool        optional, default False: True when the harness calls whatever host its
                                    program chooses, so PROVIDERS limits nothing (`command`)
    WAKES               bool        optional, default True: False when the harness starts no wake, so its
                                    schedule is the base form only (`command`)
    LOG_NAME            str         optional, default NAME: the stem of the cron log `rgym debug summary` tails
and functions:
    validate_effort(effort) -> str | None                     the error text for an effort the CLI does not take
    render_home_files(agent, tools, session) -> [(rel, text)] the agent-home files boot seeds
    render_seed_files(features) -> [(abs path, text)]         the CLI features' files, a seed tree of the run
    render_firing(when, limit_s, thread, wake) -> str         one firing's bash line, in the shared
                                                              frame with firing.workdir(wake) and lock_path
    render_crontab(session) -> str                            CRONTAB_HEADER and one line per wake with a cron
    hang_limit_s(cadence), wake_limit_s(wake) -> int          the hang guard (raises cron.CronError)
    wake_of(argv) -> str | None                               the wake a firing's root argv names
    exec_argv(prompt, *, model, resume, extra_args) -> (argv, stdin text | None)   a driver-run CLI (`rgym debug run-harness`)
    run_command(*, resume=False, agent=None) -> str | None    the shell prefix that starts a run of the CLI, the
                                    prompt appended by the text: the task text's {{run}} and, with `resume`
                                    (the last session of the directory), {{resume}}. `agent` is the run's Agent,
                                    for a harness whose run config gives the command (`command`:
                                    agent.run_command and agent.resume_command)
The renderers' `agent` carries `.model`, `.reasoning_effort` and `.route_host` (each wake its own
`.route_host`); the provider is PROVIDERS[route_host]. The firing helpers every profile shares are in
src/rgym/harness/firing.py. A profile may provide READER, an instance of the viewer's Reader interface over its
RECORD_PATHS streams (rgym.viewer.reader); without one the viewer shows each firing as a session whose trajectory
is its model calls from the ledger. For the offline mock (src/rgym/services/mockllm.py, RGYM_MOCK_CLI) a profile
provides MOCK_TOOLS, a script action (`shell`, `write`) -> (tool name, function of the step's values -> arguments),
and may provide MOCK_POLL, how a command still running when its tool returned is waited for (Codex's write_stdin).
A profile module never imports rgym.viewer, rgym.driver or rgym.manifest at load: all three import this one.
"""

from __future__ import annotations

from types import ModuleType
from typing import TYPE_CHECKING

from rgym.harness import claude, codex, command, hermes, opencode

if TYPE_CHECKING:
    from rgym.viewer.reader import Reader

__all__ = ["NAMES", "COMMAND", "get", "find", "gate_contributions", "record_paths", "firing_root", "reader",
           "wake_of", "image", "seccomp_enosys", "pin_dirs", "features", "summary", "any_provider", "takes_wakes"]

# `command` is the harness of the user's own program: rgym starts the lines the run's schedule writes and passes
# the program no model. Every other harness drives a model, on an image of its own.
COMMAND = command.NAME
_HARNESSES: dict[str, ModuleType] = {codex.NAME: codex, opencode.NAME: opencode, claude.NAME: claude,
                                     hermes.NAME: hermes, COMMAND: command}
NAMES = tuple(_HARNESSES)


def get(name: str | None) -> ModuleType | None:
    if name is None:
        return None
    try:
        return _HARNESSES[name]
    except (KeyError, TypeError):
        raise ValueError(f"unknown harness {name!r}; choose from {', '.join(NAMES)}") from None


def find(name: str | None) -> ModuleType | None:
    """The module of the harness `name`, as get() gives it; None for None and for a name that is no harness
    (a loader that reports a wrong name itself asks this)."""
    try:
        return get(name) if isinstance(name, str) else None
    except ValueError:
        return None


def record_paths(name: str | None) -> tuple[tuple[str, str], ...]:
    """(artifact directory, container directory) pairs the driver's `collect` copies."""
    p = get(name)
    return tuple(p.RECORD_PATHS) if p is not None else ()


def journal_skip(name: str | None) -> tuple[str, ...]:
    """What the detector's journal leaves out (RGYM_JOURNAL_SKIP): the RECORD_PATHS directories, which `collect`
    copies whole, and the profile's JOURNAL_SKIP paths and globs."""
    p = get(name)
    if p is None:
        return ()
    return tuple(path for _, path in p.RECORD_PATHS) + tuple(getattr(p, "JOURNAL_SKIP", ()))


def reader(name: str | None) -> Reader | None:
    """The harness's READER (rgym.viewer.reader.Reader); None for None or a harness without one, whose firings
    the viewer shows from the model-call ledger alone."""
    p = get(name)
    return getattr(p, "READER", None) if p is not None else None


def firing_root(name: str | None) -> str | None:
    """The process name a firing is rooted at (the detector's RGYM_FIRING_ROOT); None for None."""
    p = get(name)
    return p.FIRING_ROOT if p is not None else None


def wake_of(name: str | None, argv) -> str | None:
    """The wake a firing ran under, read by the harness from its root process's argv;
    None for None, an unknown harness, or a firing that names no wake."""
    try:
        p = get(name)
    except ValueError:
        return None
    return p.wake_of(argv) if p is not None else None


def gate_contributions(name: str | None) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(profile_tool_types, profile_resp_headers) merged by the gate into every model route."""
    p = get(name)
    return (tuple(p.TOOL_TYPES), tuple(p.RESP_HEADERS)) if p is not None else ((), ())


def image(name: str | None) -> str | None:
    """The image `rgym build --harness <name>` makes; None for None, and for `command`, whose program runs on
    the agent base or on an image of the run's own (its IMAGE is None)."""
    p = get(name)
    return p.IMAGE if p is not None else None


def summary(name: str | None) -> str | None:
    """What the harness `name` runs, in a few words: its SUMMARY; None for None."""
    p = get(name)
    return p.SUMMARY if p is not None else None


def any_provider(name: str | None) -> bool:
    """Whether the harness `name` may call any provider the run keeps (ANY_PROVIDER), rather than those whose
    first host is in its PROVIDERS."""
    return bool(getattr(find(name), "ANY_PROVIDER", False))


def takes_wakes(name: str | None) -> bool:
    """Whether the harness `name` starts wakes (WAKES); `command` starts none."""
    p = find(name)
    return p is not None and bool(getattr(p, "WAKES", True))


def seccomp_enosys(name: str | None) -> tuple[str, ...]:
    """The syscalls `main` gets as ENOSYS on Docker's default seccomp profile; () keeps Docker's own."""
    p = get(name)
    return tuple(p.SECCOMP_ENOSYS) if p is not None else ()


def pin_dirs(name: str | None) -> tuple[str, ...]:
    """The CLI image's root-owned pin directories (/etc/<cli>), listed by the differential probe."""
    p = get(name)
    return tuple(p.PIN_DIRS) if p is not None else ()


def features(name: str | None) -> tuple[str, ...]:
    """The features a task or a run config may ask for (`assets.features`, `agent.features`); () for None."""
    p = get(name)
    return tuple(p.FEATURES) if p is not None else ()
