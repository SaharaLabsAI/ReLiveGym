"""A shell on a world with no task: what `rgym bash --world W` reads before it starts anything.

    open_world(ref, *, at=None, end=None, preset=None, cron=False, now=None) -> Shell
    fetched_by_day(environments) -> [`<environment>.<entry>`, …]

`ref` is what the command was given: a world.yaml, a folder that holds one (both paths that start with ./, ../ or
/), or the name of an example world such as `examples/garden` (rgym.manifest.find_world). The answer has the world
file, the world's effective environments (each environment as the run gets it, with the world entry's overrides
applied), where the run's clock starts and where it stops, and the run config the shell runs, as a mapping that
rgym.manifest.load_run takes:

    schema: rgym/run/v1
    world_file: <the world.yaml>
    mode: sim
    window: {start: <the start>, end: <the end, or null>}
    clock: {preset: <the preset>}           # left out without one: load_run's default, skip-idle
    agent: {harness: command, cron: false}  # no program, no schedule; the image derived is the agent base

The start is `at` when given, else the latest `span.start` among the environments, else the current minute. The
end is the earlier of `end` (the `--end` flag: a time, or `+DURATION` counted from the start, in the forms
`rgym continue --end` takes) and the earliest `span.end` among the environments; with neither, there is none: a
wait past the earliest span end does not return, so the command says when it is. A start outside an environment's
span, or at or after the end, is refused (rgym.driver.episode.SpanError).

A world with a data entry that is fetched by day (fetched_by_day: an entry with a `fetch` block whose registered
artifact has a layout) needs an end, since without one the run would ask for every day up to the end of the span:
open_world raises NeedsEnd for it when `end` is not given, whatever the spans say. `--budget` and `--provider` are
flags of load_run, given with the mapping.

Nothing here starts a container or reads Docker; the registry is read from files only.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from rgym import harness, manifest

__all__ = ["Shell", "NeedsEnd", "open_world", "span_window", "fetched_by_day"]


class NeedsEnd(ValueError):
    """A world with data fetched by day, opened with no end. The command exits 2 with this text."""


@dataclass(frozen=True)
class Shell:
    """A world, ready for a shell."""
    world_file: Path                                    # the world.yaml
    environments: tuple[manifest.Environment, ...]      # the world's effective environments, in its order
    start: datetime                                     # where the run's clock starts
    end: datetime | None                                # where it stops: the earlier of the end given and the
                                                        # earliest span end; None, no end
    config: Mapping[str, Any]                           # the run config, for rgym.manifest.load_run


def _end_of(end: datetime | str | None, start: datetime) -> datetime | None:
    """`end` as an instant: a datetime as it is; a text as `rgym continue --end` reads it, `+DURATION` counted
    from `start`. ValueError says what is wrong with the text."""
    if end is None or isinstance(end, datetime):
        return end
    from rgym.driver.cli import _end_arg     # the parser of `--end` that `rgym continue` and `rgym fork` use
    return _end_arg(end, start)


def span_window(environments, *, at: datetime | None = None, end: datetime | str | None = None,
                now: datetime | None = None) -> tuple[datetime, datetime | None]:
    """(start, end) of a shell on `environments`: `at`, else the latest declared span start, else the minute of
    `now` (the wall clock's by default); the earlier of `end` and the earliest declared span end, or None.
    ValueError for an `end` that does not read, or that is not later than the start."""
    spans = [e.spec.get("span") for e in environments if isinstance(e.spec, Mapping) and e.spec.get("span")]
    starts = [manifest.parse_time(s["start"]) for s in spans]
    ends = [manifest.parse_time(s["end"]) for s in spans if s.get("end")]
    if at is not None:
        start = at
    elif starts:
        start = max(starts)
    else:
        start = (now or datetime.now(timezone.utc)).replace(second=0, microsecond=0)
    given = _end_of(end, start)
    if given is not None and given <= start:
        raise ValueError(f"--end {manifest.format_time(given)}: must be later than the start, "
                         f"{manifest.format_time(start)}")
    if given is not None:
        ends.append(given)
    return start, min(ends) if ends else None


def fetched_by_day(environments) -> list[str]:
    """`<environment>.<entry>` for each data entry of `environments` that a run is given by day: one that the
    environment's `fetch` block names and whose registered artifact has a layout (the registry is read as a run
    reads it, from the entry's own folder on). An entry with no registry name, or a name the registry lacks, is
    given whole, so it is not listed."""
    from rgym.driver import registry
    out = []
    for env in environments:
        spec = env.spec if isinstance(env.spec, Mapping) else {}
        fetch = spec.get("fetch") or {}
        for entry in env.data:
            if not fetch.get(entry["name"]) or not entry.get("artifact"):
                continue
            try:
                registered = registry.lookup(entry["artifact"], beside=(env.dir / entry["manifest"]).parent)
            except registry.RegistryError:
                continue
            if registered.get("layout"):
                out.append(f"{env.name}.{entry['name']}")
    return out


def _check_start(envs, start: datetime, end: datetime | None) -> None:
    """A start at or after the end: a SpanError that names each environment whose data ends by the start, in the
    words of rgym.driver.episode.check_window, which checks the start and the end apart."""
    from rgym.driver import episode
    if end is None or start < end:
        return
    out = []
    for e in envs:
        span = e.spec.get("span") if isinstance(e.spec, Mapping) else None
        if span and span.get("end") and manifest.parse_time(span["end"]) <= start:
            family = manifest.world_family(e.dir)
            out.append(f"run window from {manifest.format_time(start)} is outside the data of environment "
                       f"{e.name}" + (f" ({family}/{e.dir.name})" if family else "")
                       + f", which covers {span['start']} → {span['end']}")
    raise episode.SpanError("\n".join(out) or f"the start {manifest.format_time(start)} is not before the end "
                                              f"{manifest.format_time(end)}")


def open_world(ref: str, *, at: datetime | None = None, end: datetime | str | None = None,
               preset: str | None = None, cron: bool = False, base: Path | None = None,
               now: datetime | None = None) -> Shell:
    """The world `ref` names, its effective environments, the shell's window and its run config. Raises
    ManifestError for a world that cannot be found or does not load, NeedsEnd for a world with data fetched by
    day and no `end`, ValueError for an `end` that does not read or is not later than the start, and
    episode.SpanError for a start or an end outside an environment's span."""
    from rgym.driver import episode         # it imports the manifest at load; this module is imported early
    path = manifest.find_world(ref, base=base)
    world = manifest.load_world_file(path, models=False).world()
    envs = tuple(world.environments)
    if end is None:
        by_day = fetched_by_day(envs)
        if by_day:
            raise NeedsEnd(f"world {ref} fetches {', '.join(by_day)} by day; say how long the shell may run: "
                           "--end TIME or --end +DURATION (for example --end +1d)")
    start, stop = span_window(envs, at=at, end=end, now=now)
    _check_start(envs, start, stop)
    episode.check_window(((e.name, e.dir, e.spec.get("span")) for e in envs), start, stop)
    config: dict[str, Any] = {
        "schema": "rgym/run/v1", "world_file": str(path), "mode": "sim",
        "window": {"start": manifest.format_time(start), "end": manifest.format_time(stop) if stop else None},
        **({"clock": {"preset": preset}} if preset is not None else {}),
        "agent": {"harness": harness.COMMAND, "cron": bool(cron)}}
    return Shell(world_file=path, environments=envs, start=start, end=stop, config=config)
