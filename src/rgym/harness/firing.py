"""What every CLI profile's firing shares: the wakes of a
session, the hang guard, the crontab's frame and its loop over the wakes. A profile renders only its own
command line (`render_firing`); this module knows no CLI.

    wakes(session)                       -> tuple  the session's wakes
    hang_limit_s(cadence)                -> int    the cadence's period minus HANG_MARGIN_S
    wake_limit_s(wake)                   -> int    a wake's hang guard: its limit, else hang_limit_s
    message_suffix(wake)                 -> str    " $(cat <message file>)", or "" for a wake without a message
    workdir(wake)                        -> str    the directory the wake's firings run in (default WORKSPACE)
    lock_path(default, wake)             -> str    the wake's `flock -n` file: the profile's own in /workspace
    crontab_lines(session, render_firing) -> list  (line, wake id): one line per wake with a cadence, then the
                                                   session's crontab_extra lines, which come from no wake (None)
    render_crontab(session, render_firing) -> str  CRONTAB_HEADER, then crontab_lines' lines
    CRON_WHEN                                      the firing's time as cron's `date` substitution
    START_WHEN                                     the same substitution in a command no cron reads: one the
                                                   runner starts itself, when the run begins or after a restart
    CRONTAB_HEADER                                 the crontab's NAME=value lines (cron.job_argv reads them too)

Every firing line runs under bash (CRONTAB_HEADER's SHELL; the first run's cron.job_argv) inside the frame
`cd <workdir> && flock -n <lock> timeout -s INT -k 120 <limit> …`: the 120 s after the INT and the margin
below are one rule, so a hung firing is gone before the next slot of its cadence. A wake in /workspace (every run
before wakes could name a workdir) renders `cd /workspace` and the profile's one lock; a wake with a workdir of
its own gets a lock of its own, so sessions in different workdirs run concurrently.
"""

from __future__ import annotations

from typing import Any, Callable

from rgym.harness import cron

__all__ = ["HANG_MARGIN_S", "CRON_WHEN", "START_WHEN", "CRONTAB_HEADER", "WORKSPACE", "wakes", "hang_limit_s",
           "wake_limit_s", "message_suffix", "workdir", "lock_path", "crontab_lines", "render_crontab"]

HANG_MARGIN_S = 300
CRON_WHEN = "$(date -u +\\%Y-\\%m-\\%dT\\%H:\\%MZ)"         # `%` escaped for cron
START_WHEN = CRON_WHEN.replace("\\%", "%")                   # the same, as cron hands it to bash: the command
                                                            # reads its minute itself, whenever it is started
CRONTAB_HEADER = ("SHELL=/bin/bash", "PATH=/usr/local/bin:/usr/bin:/bin")
WORKSPACE = "/workspace"                                    # a wake's working directory unless it names one


def wakes(session: Any) -> tuple[Any, ...]:
    """The session's wakes; () for no session."""
    if session is None:
        return ()
    return tuple(getattr(session, "wakes", ()) or ())


def hang_limit_s(cadence: str) -> int:
    """The hang guard of one firing: the cadence's period minus 300 s (3300 s
    at an hourly cadence). cron.CronError when the period is 300 s or less."""
    period = cron.period_s(cadence)
    if period <= HANG_MARGIN_S:
        raise cron.CronError(f"{cadence!r} fires every {period} s; the firing template needs more than "
                             f"{HANG_MARGIN_S} s between firings")
    return period - HANG_MARGIN_S


def wake_limit_s(wake: Any) -> int:
    """A wake's hang guard: its `limit_s`, else its cadence's (hang_limit_s). The cadence is parsed
    either way; cron.CronError when it is malformed, or when there is neither."""
    cadence, limit = getattr(wake, "cadence", None), getattr(wake, "limit_s", None)
    if cadence is not None:
        cron.period_s(cadence)
    if limit is not None:
        return int(limit)
    if cadence is None:
        raise cron.CronError("a wake without a cadence needs a limit")
    return hang_limit_s(cadence)


def message_suffix(wake: Any) -> str:
    """What follows "Scheduled run at <when>." in the wake message: ` $(cat <file>)` for a
    wake with a message or a `message_file`, which bash expands when the firing starts (its output is not expanded
    again); empty for none, the shorthand's unnamed wake, or `message: null`."""
    has = getattr(wake, "message", None) is not None or getattr(wake, "message_file", None) is not None
    path = getattr(wake, "message_path", None) if has else None
    return f" $(cat {path})" if path is not None else ""


def workdir(wake: Any) -> str:
    """The directory a wake's firings run in: the line's `cd` and the first run's `compose exec -w`. A wake's
    `workdir` (an absolute path under /workspace, checked by the manifest), else WORKSPACE; also for None and the
    shorthand's unnamed wake."""
    return getattr(wake, "workdir", None) or WORKSPACE


def lock_path(default: str, wake: Any) -> str:
    """The `flock -n` file of a wake's firings. A wake in /workspace uses the profile's `default`
    (/home/agent/.<cli>-cron.lock), as every run did before workdirs: its firings never overlap, and a cron slot
    that falls inside a running firing is skipped. A wake with a workdir of its own gets `default` with that
    directory below /workspace in its name, `/` written `+` (/home/agent/.codex-cron+markets+m1.lock; the manifest
    admits no `+` in a workdir, so two workdirs never share a name): firings in one workdir still exclude each
    other, firings in different workdirs run concurrently."""
    wd = workdir(wake)
    if wd == WORKSPACE:
        return default
    stem = default.removesuffix(".lock")
    return f"{stem}+{wd[len(WORKSPACE) + 1:].replace('/', '+')}.lock"


def crontab_lines(session: Any, render_firing: Callable[..., str], agent: Any = None) -> list[tuple[str, Any]]:
    """The lines of the agent's seeded crontab for `session.policy: cron`, each with the id of the wake it came
    from: one line per wake with a cadence, in declaration order, each `render_firing(CRON_WHEN,
    wake_limit_s(wake), thread, wake, agent=agent)`, then the session's `crontab_extra` lines as written (the
    run's own, checked by the manifest), which come from no wake (None). They run outside the
    firing frame: no lock, no hang guard, and no firing record unless they run the profile's firing root."""
    thread = getattr(session, "thread", "fresh")
    lines = [(f"{w.cadence} {render_firing(CRON_WHEN, wake_limit_s(w), thread, w, agent=agent)}",
              getattr(w, "id", None)) for w in wakes(session) if getattr(w, "cadence", None) is not None]
    return lines + [(line, None) for line in getattr(session, "crontab_extra", None) or ()]


def render_crontab(session: Any, render_firing: Callable[..., str], agent: Any = None) -> str:
    """The agent's seeded crontab for `session.policy: cron` as one text: the header, then crontab_lines'
    lines."""
    lines = [line for line, _ in crontab_lines(session, render_firing, agent)]
    return "\n".join((*CRONTAB_HEADER, *lines)) + "\n"
