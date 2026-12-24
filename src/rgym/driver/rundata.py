"""The data one run is given, where each entry stands on this machine, and what puts the rest in place.

A run's environments declare data entries, and its grader may declare truth. A run is given each entry whole, or,
for an artifact that is kept as one file per stream and day and whose environment says which days a run needs
(`fetch` in env.yaml), its base files and the days of the run's window (rgym.driver.selection). This module is
the one plan of that: for each entry, the files the run is given, the folder that stands for them here, and what
stands between the run and the entry. `rgym run` and `rgym fork` make their list from it and start on what it
found (src/rgym/driver/needs.py, src/rgym/driver/episode.py `_resolve_data`); `rgym data status TASK`,
`rgym data fetch --task TASK` and the listings of `rgym tasks` read the same plan for a run that is not made yet.
So a listing never calls data ready that a run would refuse, and a run never starts on a folder its own list
would have asked to complete.

    of_run(exp, grade=True, bind=None, built_here=())     -> RunData    the plan of a loaded run
    of_task(task, variant=None, config=None, truth=True)  -> RunData    the same for the run a task's name makes
    built_instead(run, error)                             -> frozenset  what to build in place of a published copy
                                                                        that could not be fetched (`error`)
    load(ref)                                             -> Task       the task a name or a path names
    of_environment(env_yaml)                              -> [Given]    an environment's own entries, each whole
    entry_of(declared, ask, root, env, build=True, built_here=())  -> Given   one entry, for a run that asks `ask`
    ready(given)                                          -> bool       the run can start on the entry as it stands
    obtain(run)                                           the recipes, then the fetches, of a plan
    record_of(given)                                      -> dict       what the run's record keeps of the entry
    recorded_files(key, record, committed, fetch)         -> (manifest, rows)   a recorded entry, read back
    check_recorded(key, record, committed, fetch)         -> problems   the recorded folder against the record
    stamp_lost(key, record)                               -> a line, or None: the record's `verified` no longer holds
    check_moved_end(run, exp, data, end)                  refuses an end the run's data does not reach
    build_command(given, run)                             -> the `rgym data build` command that builds as a run would
    summary(given), given_text(given), want_of(given), window_of(window)    words and pieces for the callers

Nothing here asks Docker, and only obtain() asks the network: a plan reads registry entries, committed manifests,
local builds' records and the files of the data folder.

What stands between a run and an entry is one of ROUTES (Given.route):

    here            every file the run is given is on this machine, in a registered copy of the artifact
    local build     no registered copy is here, and a local build stands for the artifact: the newest build of
                    its recipe whose window holds the run's, the same build for every entry of that recipe; for a
                    fork, the build its parent ran on and no other
    fetch           files are lacking, and the artifact has a published copy. A run fetches them before it
                    starts; a grader's truth is fetched when the run is graded. A published copy is the default:
                    an artifact that also has a recipe is fetched, not built
    build           files are lacking, the artifact has no published copy that can be fetched (it has none, no
                    client here reads its remotes, or the plan was made with the artifact in `built_here` because
                    its fetch failed), and a recipe builds it: a run runs the recipe before it starts
    built with      the entry is not here, and its recipe is run for a `build` entry of the same plan (Given.via),
                    which builds this one too, whatever published copy it has
    own folder      only a folder of the person's own gives it: the entry names no registered artifact, or files
                    are lacking in a folder rgym does not write into (the override variable's, a linked one)
    not available   the artifact has neither a published copy nor a recipe, or the run cannot be given the entry
                    (Given.problem: the artifact holds no day of the window, a stream no part names), or the rule
                    for the truth of a local build gives none
    broken          the entry's manifest cannot be read, or its folder holds what is not the artifact's

A run starts on `here` and `local build` (ready). It settles `fetch`, `build` and `built with` itself, after it
has asked. When a published copy cannot be fetched (the remote cannot be reached, refuses access, lacks the files),
built_instead() names the artifacts of the same recipe in the plan, and the caller makes the plan again with them
in `built_here`: they are then built from their sources, after a second question (src/rgym/driver/needs.py). Every other route carries the reason in Given.why, and so does a `fetch` or a `build` that cannot be
carried out as things stand (a remote whose client is not installed, a recipe that needs a variable which is not
set): the run is refused whatever is answered.

The record. `record_of` is what episode.json keeps of an entry under `data.<environment>.<entry>`:

    {"path", "artifact", "digest", "resolved", "origin", "verified", "remotes", "selection", "build", "layout"}

`path` is the folder itself: for an entry found through a link (`resolved: link`), the folder the link led to.
`digest` is the digest of the manifest the folder was checked against: the committed one, or a local build's own
(then `registered_digest` is the registry's). `origin` is `registered`, `local build` or `unregistered` (an entry
that names no registered artifact).
`selection` is rgym.driver.selection.record_of: whether the run has the whole artifact, the first and last day
and the streams of each part, the count, the bytes and the selection digest. `layout` is the registry's layout the
days were read with (None for a whole artifact), so that a later command turns the recorded days back into files
without the registry and without the environment's fetch block (recorded_files): a run is resumed, continued and
graded against what it recorded, never against content that has changed since. `build` is None, or {id, window,
recipe, recipe_sha256, built_wall_iso} of the local build.

`verified` says that the folder's stamp counted when the run was made: every file in it had been hashed against
its manifest, on arrival or by `rgym data verify`. The checks a run, a resume and a grade make themselves compare
names and sizes and hash nothing, so a file that is edited in place and keeps its size is not found by them, and
not by the stamp either, which counts files and bytes: `rgym data verify` is what hashes a folder again.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from rgym import manifest
from rgym.driver import artifacts, datafetch, recipes, remotes, selection
from rgym.driver import registry as registry_mod

__all__ = ["Given", "RunData", "ToBuild", "RunDataError", "ROUTES", "HERE", "FETCH", "BUILD", "WITH", "LOCAL", "OWN",
           "UNAVAILABLE", "BROKEN", "TO_BUILD", "NOT_BENCHMARK", "REGISTERED", "UNREGISTERED", "load", "of_run", "of_task",
           "of_environment", "entry_of", "ready", "obtain", "built_instead", "FALL_BACK", "record_of",
           "recorded_files", "check_recorded", "stamp_lost", "check_moved_end", "summary", "given_text", "want_of", "window_of", "local_build",
           "build_command"]

HERE, FETCH, BUILD, WITH, LOCAL, OWN, UNAVAILABLE, BROKEN = ("here", "fetch", "build", "built with", "local build",
                                                            "own folder", "not available", "broken")
ROUTES = (HERE, FETCH, BUILD, WITH, LOCAL, OWN, UNAVAILABLE, BROKEN)
TO_BUILD = "to build"           # what a listing says of data that the first run builds from its source
# what the closing line of a run, `rgym status` and the score line of a grade add for a run on a local build
NOT_BENCHMARK = "local build of the data: not a benchmark score"
REGISTERED, UNREGISTERED = recipes.REGISTERED, "unregistered"     # an entry's `origin` in a run's record; and LOCAL

Say = Callable[[str], None]

_NO_ROW: Mapping[str, Any] = {"state": "missing", "verified": False, "path": None, "resolved": None, "build": None,
                              "files": 0, "bytes": 0, "present": frozenset(), "present_files": 0,
                              "present_bytes": 0, "problems": []}


def _say(line: str) -> None:
    print(f"rgym: {line}", file=sys.stderr, flush=True)


class RunDataError(Exception):
    """Why a run cannot go on with the data it recorded, or cannot be given data: `code` is the exit code of a
    command that ends on it (1 it could not be done, 2 what was asked for is wrong)."""

    def __init__(self, message: str, *, code: int = 1):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Given:
    """One data entry of a run, and where it stands on this machine."""
    declared: artifacts.Declared            # the entry: its environment (or the grader), its artifact, its manifest
    entry: Mapping[str, Any] | None         # the artifact's registry entry; None: no registry read here holds it
    manifest: Mapping[str, Any] | None      # the committed manifest; None: it cannot be read
    fetch: Mapping[str, Any] | None         # the environment's fetch block for the entry; None: it has none
    selection: Mapping[str, Any] | None     # the files the run is given (selection.select), of `bound`; None: see
                                            # `problem`
    problem: str | None                     # why the run cannot be given the entry
    row: Mapping[str, Any]                  # what stands for the artifact here (artifacts.state's keys)
    lacking: tuple[Mapping[str, Any], ...]  # the manifest rows the run is given and this machine lacks
    route: str                              # one of ROUTES
    optional: bool = False                  # a run config may leave the entry out
    bound: Mapping[str, Any] | None = None  # the manifest the run's folder is checked against: the committed one,
                                            # or a local build's own
    why: str | None = None                  # why no run can settle the entry by itself; None: it is ready, or a
                                            # run fetches or builds it
    via: str | None = None                  # for `built with`: the entry, `<environment>.<entry>`, whose recipe
                                            # run builds this one
    build: Any = None                       # for `local build`: the recipes.Build the entry is bound to
    ask: Any = None                         # what the run asks of the entry (a rgym.manifest.DataAsk); None: all
    unread: str | None = None               # for `build`: why the published copy it has is not read here (no
                                            # client reads its remotes); None: it has none, or its fetch failed

    @property
    def label(self) -> str:
        """`<environment>.<entry>`; a grader's truth entry is `grader.<entry>`."""
        return f"{self.declared.env}.{self.declared.name}"

    @property
    def by_day(self) -> bool:
        """The run is given days of the entry, not the whole artifact."""
        return self.selection is not None and not self.selection["whole"]

    @property
    def lacking_bytes(self) -> int:
        return sum(r["size"] for r in self.lacking)

    @property
    def layout(self) -> Mapping[str, Any] | None:
        """The registry's layout of the artifact: how its file names map to streams and days; None: it has none."""
        return self.entry.get("layout") if self.entry is not None else None


@dataclass(frozen=True)
class ToBuild:
    """One run of a recipe that a run starts before it starts itself."""
    label: str                              # the entry whose row says it, `<environment>.<entry>`
    plan: Any                               # the recipes.Plan that recipes.run() carries out


@dataclass(frozen=True)
class RunData:
    """The plan of one run's data (of_run, of_task)."""
    task: Any                               # the rgym.manifest.Task; None for a plan made from a loaded run
    variant: str | None
    config: str | None                      # the shipped config the run is read from; None: the task alone
    window: tuple[datetime | None, datetime | None]
    given: tuple[Given, ...]                # the environments' entries in the world's order, then the truth
    left_out: tuple[str, ...]               # `<environment>.<entry>`: optional entries the config leaves out
    builds: tuple[ToBuild, ...] = ()        # the recipes a run of this plan runs first, in the list's order


def ready(g: Given) -> bool:
    """A run can start on the entry as it stands: every file it is given is here, in a registered copy or in the
    local build the run is bound to."""
    return g.route in (HERE, LOCAL)


def load(ref: str | os.PathLike) -> Any:
    """The task `ref` names, a name or a path to its folder that starts with `./`, `../` or `/`
    (rgym.manifest.find_task), loaded without its model providers: no data depends on one. Raises
    rgym.manifest.ManifestError."""
    return manifest.load_task(manifest.find_task(ref), models=False)


def window_of(window: Mapping[str, str]) -> tuple[datetime, datetime]:
    """A variant's window `{start, end}` as two instants; `end` is a time, or a length from the start (`+2d`)."""
    start, end = manifest.parse_time(window["start"]), window["end"]
    return start, (start + manifest.parse_duration(end[1:]) if end.startswith("+") else manifest.parse_time(end))


# ------------------------------------------------------------------ one entry

def _who(run_name: str | None) -> tuple[str, str]:
    """How a message names a run: ("run R", "R"), or ("the run", "it") when it has no name to give."""
    return (f"run {run_name}", run_name) if run_name else ("the run", "it")


def _window_text(window: Mapping[str, str] | None) -> str:
    """A build's window for a message: `2026-03-01 → 2026-03-03` when both ends are midnights, else the instants."""
    if window is None:
        return "the whole span"
    ends = [window["start"], window["end"]]
    if all(e.endswith("T00:00:00Z") for e in ends):
        ends = [e[:10] for e in ends]
    return f"{ends[0]} → {ends[1]}"


def _no_route(d: artifacts.Declared, entry: Mapping[str, Any] | None) -> str:
    """Why nothing rgym runs gives the entry, and the two ways to stand a folder of one's own in for it."""
    hint = artifacts.fix_hint(entry if entry is not None else d.artifact, d.var, beside=d.manifest.parent,
                              manifest=d.manifest)
    return hint.removeprefix("not available: ")


def _build_row(b: Any, name: str) -> tuple[dict[str, Any], Mapping[str, Any] | None]:
    """What the build `b` (a recipes.Build) holds of the artifact `name`, as a row of artifacts.state's keys, and
    the build's own manifest, which its folder is checked against (None when it cannot be read)."""
    path, rec = b.path(name), b.record(name)
    try:
        own = artifacts.read_manifest(b.manifest(name))
    except artifacts.ArtifactError as e:
        return {**_NO_ROW, "state": "mismatch", "path": str(path), "resolved": "local-build", "build": rec,
                "problems": [str(e)]}, None
    problems = artifacts.check(path, own)
    present = [r for r in own["files"] if datafetch.present(path / r["path"], r["size"])]
    return {"state": "mismatch" if problems else "local build", "path": str(path), "resolved": "local-build",
            "verified": not problems and artifacts.is_verified(path, own["digest"]), "build": rec,
            "files": own["count"], "bytes": own["bytes"], "present": {r["path"] for r in present},
            "present_files": len(present), "present_bytes": sum(r["size"] for r in present),
            "problems": problems}, own


def _selection_problem(e: selection.SelectionError, ask: Any) -> str:
    """A selection's refusal in the words of a run: an entry that is fetched by day needs a window with an end."""
    if ask is not None and (ask.window is None or ask.window[1] is None) and "no window end" in str(e):
        return "it is fetched by day, and this run has no window end: give one (window.end)"
    return str(e)


def entry_of(d: artifacts.Declared, ask: Any, root: Path, env: Mapping[str, str], *, build: Any = True,
             built_here: frozenset[str] = frozenset()) -> Given:
    """The entry `d` of a run that asks `ask` of it (a rgym.manifest.DataAsk; None: the whole artifact, as for a
    grader's truth). The registry is read from the entry's own folder on, as a run reads it. `build` says which
    local build may stand for the artifact: True, the newest one when no registered copy is here (an entry that
    is looked at with no run in mind); None, none; a recipes.Build, that build's folder and nothing else (a run
    that is bound to it). The route of an entry that is not here is the one its registry entry alone gives
    (`fetch`, `build`, `not available`); what a run's other entries add (`built with`, the truth of a local
    build) is the plan's (of_run). An artifact named in `built_here` that has a recipe is `build`, whatever
    published copy it has; so is one with a recipe whose remotes no code here reads (Given.unread says why:
    for hf://, the client is not installed)."""
    fetch = ask.fetch if ask is not None else None
    optional = bool(ask is not None and ask.entry.get("optional"))
    try:
        m = artifacts.read_manifest(d.manifest)
    except artifacts.ArtifactError as e:
        row = {**_NO_ROW, "state": "manifest error", "problems": [str(e)]}
        return Given(d, None, None, fetch, None, None, row, (), BROKEN, optional, why=str(e), ask=ask)
    entry = None
    if d.artifact is not None:
        try:
            entry = registry_mod.lookup(d.artifact, beside=d.manifest.parent)
        except registry_mod.RegistryError:
            pass
    bound: Mapping[str, Any] | None = m
    taken = build if isinstance(build, recipes.Build) and build.record(d.artifact) is not None else None
    if taken is not None:
        row, bound = _build_row(taken, d.artifact)
    else:
        row = artifacts.state(d.artifact, m, root, entry=entry, override=env.get(d.var))
        if row["resolved"] == "local-build" and build is not True:      # no build may stand in: nothing is here
            routes = entry is not None and (entry.get("remotes") or entry.get("build"))
            row = {**_NO_ROW, "state": "missing" if routes or entry is None else "not available",
                   "files": m["count"], "bytes": m["bytes"]}
        elif row["resolved"] == "local-build":
            taken = recipes.get(row["build"]["build_id"], root=root)
            try:
                bound = artifacts.read_manifest(Path(row["path"] + artifacts.MANIFEST_SUFFIX))
            except artifacts.ArtifactError:
                bound = None
    broken = None
    if bound is None or row["state"] == "mismatch":     # the folder holds what is not the artifact's
        broken = (f"{row['path'] or d.manifest} does not match its manifest ({len(row['problems'])} problem(s)):"
                  "\n  - " + "\n  - ".join(row["problems"][:10]))
        if row["resolved"] in ("root", "link") and len(row["problems"]) > 10:
            broken += f"\n  - and more: `rgym data verify {d.artifact}` lists them"
        if bound is None:
            return Given(d, entry, m, fetch, None, None, row, (), BROKEN, optional, None, broken, build=taken,
                         ask=ask)
    layout = entry.get("layout") if entry is not None else None
    try:
        sel = ask.select(bound, layout) if ask is not None else selection.select(bound, None, None)
    except selection.SelectionError as e:
        problem = _selection_problem(e, ask)
        return Given(d, entry, m, fetch, None, problem, row, (), UNAVAILABLE, optional, bound, problem, build=taken,
                     ask=ask)
    lacking = tuple(r for r in sel["files"] if r["path"] not in row["present"])
    g = Given(d, entry, m, fetch, sel, None, row, lacking, HERE, optional, bound, build=taken, ask=ask)
    if broken is not None:
        return replace(g, route=BROKEN, why=broken)
    if row["resolved"] == "local-build":
        return replace(g, route=LOCAL) if not lacking else replace(
            g, route=BROKEN, why=f"{row['path']}, a local build, lacks {len(lacking)} of its files")
    if not lacking:
        return g
    if row["resolved"] in ("override", "link"):
        lacks = datafetch.lacking_text(want_of(g), [r["path"] for r in lacking]) if entry is not None else \
            f"{len(lacking)} file(s) (the first: {lacking[0]['path']})"
        if row["resolved"] == "link":
            at = root / artifacts.dir_name(d.artifact, m["digest"])
            why = (f"{at} is a link to {row['path']}, which rgym does not change; it lacks {lacks}. Add the files "
                   f"there, or `rgym debug data unlink {d.artifact}` and fetch")
        else:
            why = (f"{d.var} names {row['path']}, which rgym does not change; it lacks {lacks}. Add the files "
                   f"there, or unset {d.var}")
        return replace(g, route=OWN, why=why)
    if entry is None:
        return replace(g, route=OWN, why=_no_route(d, None))
    if entry.get("build") and d.artifact in built_here:
        return replace(g, route=BUILD)
    if entry.get("remotes"):
        readable, reasons = datafetch.readable(entry)
        if readable or not entry.get("build"):
            return replace(g, route=FETCH, why=None if readable else "; ".join(dict.fromkeys(reasons)))
        return replace(g, route=BUILD, unread="; ".join(dict.fromkeys(reasons)))   # no code here reads its copy
    if entry.get("build"):
        return replace(g, route=BUILD)
    return replace(g, route=UNAVAILABLE, why=_no_route(d, entry))


# ---------------------------------------------------------------- the plan

def _was_local(prior: Mapping[str, Any] | None) -> bool:
    """A parent's record of an entry says the parent ran on a local build."""
    return bool(prior) and isinstance(prior.get("build"), Mapping) and bool(prior["build"].get("id"))


def _entries(d: artifacts.Declared) -> dict[str, dict[str, Any]]:
    """Every registered artifact, as the entry `d` reads the registries (from its own folder on)."""
    return recipes.registered(beside=d.manifest.parent)


def _plan(data: Sequence[tuple[artifacts.Declared, Any]], truth: Sequence[artifacts.Declared], *,
          window: tuple[datetime | None, datetime | None], starts: Mapping[str, datetime | None], root: Path,
          env: Mapping[str, str], bind: Mapping[str, Mapping[str, Any]] | None = None,
          run_name: str | None = None,
          built_here: frozenset[str] = frozenset()) -> tuple[tuple[Given, ...], tuple[ToBuild, ...]]:
    """The plan of the data entries `data` (each with what the run asks of it) and the truth entries `truth`.
    `window` is the run's; `starts` gives each environment the start of the span that counts for the run (None:
    it declares none), which is where the window a run needs of a local build starts. `bind` is the data record
    of the run this one is a fork of (`run_name`): an entry the parent had as a local build is bound to that
    build, and an entry it had as a registered copy never takes a local build. `built_here`: the artifacts that
    are built from their sources in place of their published copies (entry_of)."""
    start, end = window
    given: dict[str, Given] = {}
    groups: dict[str, list[tuple[artifacts.Declared, Any]]] = {}
    for d, ask in data:
        key = f"{d.env}.{d.name}"
        prior = (bind or {}).get(key)
        if _was_local(prior):                           # a fork: the build its parent ran on, and no other
            try:
                b = recipes.bound(prior["build"]["id"], d.artifact, root=root, run_name=run_name)
                if end is not None:
                    recipes.check_end(b, d.artifact, end, run_name=run_name, label=key)
            except recipes.RecipeError as e:
                g = entry_of(d, ask, root, env, build=None)
                given[key] = replace(g, route=UNAVAILABLE, why=str(e), lacking=tuple((g.selection or {}).get(
                    "files", ())), row={**g.row, "path": None, "resolved": None, "present": frozenset()})
                continue
            given[key] = entry_of(d, ask, root, env, build=b)
            continue
        g = given[key] = entry_of(d, ask, root, env, build=None, built_here=built_here)
        recipe = recipes.recipe_of(g.entry or {})
        if g.row["resolved"] is not None or g.route == BROKEN or recipe is None:
            continue
        if prior is not None:                           # a fork of a run that had the registered copy
            if g.route == BUILD:
                long, _ = _who(run_name)
                given[key] = replace(g, route=UNAVAILABLE, why=(
                    f"{long} ran on the registered copy of {d.artifact}, which is not on this machine and has "
                    "no published copy; a build made now has other bytes than the ones it has seen"))
            continue
        groups.setdefault(recipe, []).append((d, ask))
    builds: list[ToBuild] = []
    for members in groups.values():
        names = list(dict.fromkeys(d.artifact for d, _ in members))
        froms = [starts.get(d.env) or start for d, _ in members]
        first = None if any(t is None for t in froms) else min(froms)
        b = recipes.choose(names, start=first, end=end, root=root)
        if b is not None:
            for d, ask in members:
                given[f"{d.env}.{d.name}"] = entry_of(d, ask, root, env, build=b)
            continue
        unhosted = [(d, ask) for d, ask in members if given[f"{d.env}.{d.name}"].route == BUILD]
        if not unhosted:
            continue                                    # each has a published copy: fetched, never built unasked
        head = unhosted[0][0]
        takes = bool((given[f"{head.env}.{head.name}"].entry["build"]).get("window"))
        try:
            p = recipes.plan(head.artifact, entries=_entries(head),
                             window=recipes.run_window(first, end) if takes and first and end else None)
        except recipes.RecipeError as e:                # the recipe cannot be run as things stand (a variable it
            for d, _ in unhosted:                       # needs is not set): still what builds the entry
                key = f"{d.env}.{d.name}"
                given[key] = replace(given[key], why="; ".join(e.lines))
            continue
        label = f"{head.env}.{head.name}"
        builds.append(ToBuild(label, p))
        for d, _ in members:
            key = f"{d.env}.{d.name}"
            if d is not head and d.artifact in p.names and given[key].problem is None:
                given[key] = replace(given[key], route=WITH, via=label, why=None)
    out = [given[f"{d.env}.{d.name}"] for d, _ in data]
    local = {g.label: {"origin": recipes.LOCAL, "build": {"id": g.build.id, "recipe": g.build.recipe}}
             for g in out if g.route == LOCAL}
    for d in truth:
        g = entry_of(d, None, root, env, build=None, built_here=built_here)
        running = next((tb for tb in builds if d.artifact in tb.plan.names), None)
        recipe = recipes.recipe_of(g.entry or {})
        stuck = next((x for x in out if x.why is not None and recipe is not None
                      and recipes.recipe_of(x.entry or {}) == recipe), None)
        if g.route == BROKEN or g.entry is None:
            pass
        elif stuck is not None:                         # it describes data that this run cannot be given
            g = replace(g, route=WITH if stuck.route == BUILD else UNAVAILABLE, via=stuck.label,
                        why=f"it describes the data of {stuck.label}, which the run cannot be given (above)")
        elif running is not None:                       # made from the rows that recipe run builds
            g = replace(g, route=WITH, via=running.label, why=None, lacking=tuple(g.selection["files"]))
        else:
            hosted = bool(g.entry.get("remotes"))
            try:
                got = recipes.truth(d.artifact, data=local, entries=_entries(d), root=root,
                                    have_registered=g.route == HERE or hosted, run_name=run_name)
            except recipes.RecipeError as e:
                g = replace(g, route=UNAVAILABLE, why=str(e))
            else:
                if got["origin"] == recipes.LOCAL:
                    g = entry_of(d, None, root, env, build=recipes.get(got["build"]["id"], root=root))
                elif g.route == BUILD:                  # the registered copy is asked for, and only a build gives it
                    g = replace(g, route=UNAVAILABLE, why=(
                        f"{d.artifact} has no published copy, and the data of this run is the registered copy, "
                        "which a truth built here does not describe (`rgym data build "
                        f"{d.artifact}` gives it only when the build's bytes are the registered ones). "
                        + _no_route(d, {"name": d.artifact})))
        out.append(g)
    return tuple(out), tuple(builds)


def _span_start(span: Any) -> datetime | None:
    return manifest.parse_time(span["start"]) if isinstance(span, Mapping) and span.get("start") else None


def of_run(exp: Any, *, grade: bool = True, root: str | os.PathLike | None = None,
           env: Mapping[str, str] | None = None, bind: Mapping[str, Mapping[str, Any]] | None = None,
           run_name: str | None = None, built_here: Iterable[str] = ()) -> RunData:
    """The plan of the run `exp` (a loaded rgym.manifest.Experiment, of a run config): each data entry of its
    environments with what the run asks of it (Experiment.data_asks; an optional entry the run config leaves out
    is no entry of the run) and, with `grade`, each truth entry of its grader that
    names an artifact of its own (one that names an environment's data is that environment's entry). `root` is
    the data folder (default artifacts.data_root()), `env` where the override variables are read (default
    os.environ). `bind` and `run_name` are a fork's: the data record of its parent and the parent's name
    (_plan). `built_here` names artifacts to build from their sources in place of their published copies."""
    from rgym.driver import grade as grade_mod          # it imports the run's modules
    root = artifacts.data_root() if root is None else Path(root)
    env = os.environ if env is None else env
    asks = {a.key: a for a in exp.data_asks}
    spec = getattr(exp.world, "path", None)
    data, starts = [], {}
    for x in exp.world.environments:
        starts[x.name] = _span_start(x.spec.get("span") if isinstance(x.spec, Mapping) else None)
        for entry in x.data:
            d = artifacts.Declared(env=x.name, name=entry["name"], artifact=entry.get("artifact"),
                                   manifest=(x.dir / entry["manifest"]).resolve(),
                                   spec=Path(spec).resolve() if spec is not None else (x.dir / "env.yaml").resolve())
            data.append((d, asks.get(f"{x.name}.{entry['name']}")))
    truth: list[artifacts.Declared] = []
    grader = grade_mod.grader_of(exp)
    if grade and grader is not None and grade_mod.has_grader(exp):
        try:
            entries = grade_mod._truth_spec(grader)
        except grade_mod.GradeError:                    # a grader's data file that does not load: the grade says
            entries = []
        truth = [artifacts.Declared(env=artifacts.GRADER_ENV, name=t["name"], artifact=t.get("artifact"),
                                    manifest=(grader.dir / t["manifest"]).resolve(),
                                    spec=grader.data_file.resolve(), truth=True) for t in entries if "env" not in t]
    window = (exp.clock.start, exp.clock.end)
    given, builds = _plan(data, truth, window=window, starts=starts, root=root, env=env, bind=bind,
                          run_name=run_name, built_here=frozenset(built_here))
    return RunData(None, exp.variant, None, window, given, tuple(exp.data_left_out), builds)


def of_task(task: Any, *, variant: str | None = None, config: str | None = None, truth: bool = True,
            root: str | os.PathLike | None = None, env: Mapping[str, str] | None = None,
            built_here: Iterable[str] = ()) -> RunData:
    """The plan of the run that `rgym run TASK [--variant V] [--config NAME]` makes of `task` (a
    rgym.manifest.Task), as far as its data goes: `config` names one of the task's shipped configs, by default
    the task's `defaults.run_config`; the variant is `variant`, else the config's, else the task's default. The
    config is loaded as a dry run loads it (rgym.manifest.load_run with no key required), so that the entries it
    leaves out, the parts it switches on and a window of its own count. With no config the run is the task's own:
    every entry it declares, each part as its `default` says, the variant's window. `truth` adds the grader's
    truth entries that name an artifact of their own. `root` is the data folder (default artifacts.data_root()),
    `env` where the override variables are read (default os.environ). `built_here` as of_run's.
    Raises rgym.manifest.ManifestError: a config that does not load, a variant the task does not have; and
    rgym.driver.episode.SpanError: a window that leaves the span an environment declares, which `rgym run`
    refuses in the same words, so no data is shown or fetched for a run that cannot start."""
    from rgym.config import providers           # it imports the manifest
    from rgym.driver import episode             # it imports the run's modules
    root = artifacts.data_root() if root is None else Path(root)
    env = os.environ if env is None else env
    name = config if config is not None else task.defaults.run_config
    if name is not None:
        exp = manifest.load_run(manifest.task_config(task.dir, name), {"variant": variant},
                                providers_dir=providers.user_dir(), keys_required=False)
        episode.check_spans(exp)
        return replace(of_run(exp, grade=truth, root=root, env=env, built_here=built_here), task=task, config=name)
    variant = variant if variant is not None else task.default_variant
    if variant is None:
        raise manifest.ManifestError(f"task {task.public_name} has variants {', '.join(task.variants)} and no "
                                     "defaults.variant; name one with --variant")
    if variant not in task.variants:
        raise manifest.ManifestError(f"task {task.public_name} has no variant {variant}; it has "
                                     f"{', '.join(task.variants)}")
    window = window_of(task.variants[variant].window)
    envs = task.definition.envs
    episode.check_window(((d.name, d.dir, d.spec.get("span")) for d in envs), *window)
    asks = {a.key: a for a in manifest.data_asks_of(((d.name, d.spec["data"], d.spec) for d in envs), window)}
    declared = artifacts.task_declared(task, truth=truth)
    given, builds = _plan([(d, asks.get(f"{d.env}.{d.name}")) for d in declared if not d.truth],
                          [d for d in declared if d.truth], window=window,
                          starts={d.name: _span_start(d.spec.get("span")) for d in envs}, root=root, env=env,
                          built_here=frozenset(built_here))
    return RunData(task, variant, None, window, given, (), builds)


def of_environment(env_yaml: str | os.PathLike, *, root: str | os.PathLike | None = None,
                   env: Mapping[str, str] | None = None) -> list[Given]:
    """The data entries an environment declares by itself (artifacts.declared_in of its env.yaml), each as the
    whole artifact: which days a run needs of one depends on the run's window."""
    root = artifacts.data_root() if root is None else Path(root)
    return [entry_of(d, None, root, os.environ if env is None else env) for d in artifacts.declared_in(env_yaml)]


# ----------------------------------------------------- putting the rest in place

def want_of(g: Given) -> datafetch.Want:
    """What a fetch is asked for, for an entry with a registry entry and a selection: the rows the run is given
    of the registered artifact. For an entry that stands as a local build these are the rows of the committed
    manifest, which a fetch of the registered copy brings."""
    sel = g.selection
    if g.bound is not g.manifest:                       # a local build's selection is of its own manifest
        sel = g.ask.select(g.manifest, g.layout) if g.ask is not None else selection.select(g.manifest, None, None)
    return datafetch.Want(g.entry, g.manifest, list(sel["files"]), dict(sel["of_part"]), asked="this run needs")


def build_command(g: Given, run: RunData | None = None) -> str:
    """The `rgym data build` command that builds the entry `g` as a run of the plan `run` would: the artifact
    the run's recipe run is started for, with the window the run asks of it (from the start of the environment's
    span to the run's end), where the recipe takes one. With no plan, or for an entry that no recipe run of the
    plan builds, the artifact alone: that builds its whole span."""
    tb = next((x for x in (run.builds if run is not None else ()) if g.declared.artifact in x.plan.names), None)
    if tb is None:
        return f"rgym data build {g.declared.artifact}"
    window = "" if tb.plan.window is None else \
        f" --window {manifest.format_time(tb.plan.window[0])} {manifest.format_time(tb.plan.window[1])}"
    return f"rgym data build {tb.plan.name}{window}"


def _built_line(b: Any, result: Any) -> str:
    if not b.local:
        kind = "the registered artifact"
    elif b.build_id != result.build_id:
        kind = f"a local build; the same bytes as build {b.build_id}"
    else:
        kind = f"a local build; the registered artifact is {b.registered_digest[:12]}"
    return (f"built {b.name}: {b.files} file{'' if b.files == 1 else 's'}, {datafetch.size_text(b.bytes)}, "
            f"{_window_text(b.window)}, digest {b.digest[:12]} ({kind})")


def obtain(run: RunData, *, root: str | os.PathLike | None = None, jobs: int = datafetch.JOBS,
           say: Say = _say) -> None:
    """Put in place what the plan `run` lists and a run settles by itself. First every remote is asked whether it
    holds the files, for the data to fetch and for the truth that is fetched when the run is graded: no byte
    moves before each has answered. Then the recipes run, one after another, then the data is fetched, one
    artifact after another. A grader's truth is not fetched here. Raises datafetch.FetchError (a file that is not
    published, a remote that cannot be reached or refuses access, a download that stopped) and
    recipes.RecipeError (a recipe that failed); what was fetched or built before it stays, and the same call
    resumes. The caller makes the plan again afterwards: it then says what the run starts on."""
    root = artifacts.data_root() if root is None else Path(root)
    fetches = [g for g in run.given if g.route == FETCH]
    chosen: dict[str, Any] = {}
    try:
        for is_truth in (False, True):
            for w in datafetch.merged([want_of(g) for g in fetches if g.declared.truth == is_truth]):
                rows = datafetch.need(w, root)
                if not rows:
                    continue
                try:
                    chosen[(is_truth, w.name)] = datafetch.choose(w, rows, say=say)
                except datafetch.FetchError as e:
                    if is_truth and e.kind == "network":
                        raise datafetch.FetchError(
                            f"the grader's truth {w.name} cannot be checked now ({e.lines[0].split(':')[0]}): "
                            "run again when online, or with --no-grade", kind="network", host=e.host,
                            artifact=w.name) from None
                    e.artifact = w.name
                    raise
        for tb in run.builds:
            say(f"building {tb.label}: {tb.plan.name}, from {tb.plan.about[tb.plan.name]}")
            result = recipes.run(tb.plan, root=root, say=say)
            for b in result.built.values():
                say(_built_line(b, result))
            for name, why in result.skipped.items():
                say(f"skipped {name}: {why}")
        for w in datafetch.merged([want_of(g) for g in fetches if not g.declared.truth]):
            try:
                datafetch.fetch(w, root=root, jobs=jobs, say=say, remote=chosen.get((False, w.name)))
            except datafetch.FetchError as e:
                e.artifact = w.name
                raise
    finally:
        remotes.remove_chunk_cache()


FALL_BACK = ("no-handler", "auth", "not-found", "network", "not-published", "failed")   # FetchError kinds after
                                        # which a recipe may build what a published copy did not give


def built_instead(run: RunData, error: datafetch.FetchError, *, built_here: Iterable[str] = ()) -> frozenset[str]:
    """The artifacts to build from their sources in place of a published copy whose fetch failed with `error`,
    for the plan `run` made again with them in `built_here` (of_run): the artifact `error` names, when the failure
    is one of FALL_BACK (the remote cannot be reached, refuses access, lacks the files, no client here reads it, or
    failed otherwise), not a fault on this machine (too little space, a file with the wrong bytes, a download that
    keeps stopping, which the same command resumes); and only when it has a recipe, then with every artifact of the
    plan that the same recipe builds, so that a grader's truth is made from the same rows as the data it
    describes. Empty when there is none, or each is in `built_here`."""
    names = {error.artifact} if error.artifact is not None and error.kind in FALL_BACK else set()
    of = {recipes.recipe_of(g.entry or {}) for g in run.given
          if g.declared.artifact in names and g.route == FETCH} - {None}
    same = {g.declared.artifact for g in run.given
            if g.declared.artifact is not None and recipes.recipe_of(g.entry or {}) in of}
    return frozenset(same) - frozenset(built_here)


# ------------------------------------------------------------------ the record

def record_of(g: Given) -> dict[str, Any]:
    """What a run's record keeps of the entry `g`, which the run starts on (ready): the module docstring gives
    the keys. `verified` says that the folder's stamp counts and every file the run is given is there; a folder
    found through a link is never verified."""
    d, row, sel = g.declared, g.row, g.selection
    if g.route == LOCAL:
        rec = recipes.run_entry(g.build, d.artifact)
    else:
        rec = {"path": row["path"], "artifact": d.artifact, "digest": g.bound["digest"], "resolved": row["resolved"],
               "origin": REGISTERED if d.artifact and g.entry is not None else UNREGISTERED, "build": None}
    linked = row["resolved"] == "link"
    stamp = None if linked else artifacts.read_stamp(rec["path"], rec["digest"])
    return {"path": rec["path"], "artifact": rec["artifact"], "digest": rec["digest"],
            **({"registered_digest": rec["registered_digest"]} if "registered_digest" in rec else {}),
            "resolved": rec["resolved"], "origin": rec["origin"],
            "verified": not linked and artifacts.is_verified(rec["path"], rec["digest"], whole=sel["whole"]),
            "remotes": stamp["remotes"] if stamp else [], "selection": selection.record_of(sel),
            "build": rec["build"], "layout": None if sel["whole"] or g.layout is None else dict(g.layout)}


def local_build(data: Mapping[str, Mapping[str, Any]] | None) -> bool:
    """Whether a run's data record (episode.json `data`) names a local build: its scores are then not the
    benchmark's."""
    return any(isinstance(rec, Mapping) and rec.get("origin") == recipes.LOCAL for rec in (data or {}).values())


def recorded_files(key: str, rec: Mapping[str, Any], committed: str | os.PathLike | None,
                   fetch: Mapping[str, Any] | None, *, run_name: str | None = None
                   ) -> tuple[dict[str, Any], list[Mapping[str, Any]]]:
    """A recorded entry read back: (the manifest its folder is checked against, the manifest rows the run was
    given). `rec` is the entry's record (record_of), `key` its `<environment>.<entry>`, `committed` the manifest
    file its declaration names, `fetch` the environment's fetch block for it, which is read only for a record
    that keeps no streams of its own. The manifest is the committed one when its digest is the record's, else
    the one beside a local build's folder; the rows are every row for a whole artifact, else the base files and
    the recorded days (selection.files_of, with the layout and the streams the record keeps), whose selection
    digest must be the record's. A record written before runs took days has no `selection`: it is read as the
    whole artifact. Nothing is resolved again and no registry is read, so a command that comes back to a run (a
    resume, a moved end, a grade) works on what the run was given.
    RunDataError: the recorded folder is now a link, the local build is gone, no manifest has the recorded
    digest, the days no longer give the recorded files."""
    path = Path(rec["path"])
    if path.is_symlink():               # the record names a folder, never a link (a link's target is recorded)
        raise RunDataError(f"{key}: {path}, the folder the run was given, is now a link (to "
                           f"{os.path.realpath(path)}). A run goes on, and is graded, on the folder it recorded; "
                           "a linked folder is one rgym does not own, and its bytes are not known to be the ones "
                           "the run has seen. Put the folder itself back at that path, or start a new run")
    seen: list[str] = []
    m = None
    if _was_local(rec) and not path.is_dir():
        long, short = _who(run_name)
        raise RunDataError(f"the local build {rec['build']['id']} that {long} used is no longer on this machine; "
                           f"another build has other bytes, so {short} cannot be graded or continued on it")
    for file in (committed, path.parent / (path.name + artifacts.MANIFEST_SUFFIX)):
        if file is None or not Path(file).is_file():
            continue
        try:
            found = artifacts.read_manifest(file)
        except artifacts.ArtifactError:
            continue
        if found["digest"] == rec["digest"]:
            m = found
            break
        seen.append(f"{file} has {found['digest'][:12]}…")
    if m is None:
        raise RunDataError(f"{key}: the run recorded the digest {str(rec['digest'])[:12]}… for {path}, and no "
                           "manifest read here has it" + (f" ({'; '.join(seen)})" if seen else "")
                           + ": the committed manifest has changed since the run was made")
    sel = rec.get("selection")
    if not isinstance(sel, Mapping) or sel.get("whole", True):
        return m, sorted(m["files"], key=lambda r: r["path"])
    if not isinstance(rec.get("layout"), Mapping) or not isinstance(sel.get("parts"), Mapping):
        lacks = "layout" if not isinstance(rec.get("layout"), Mapping) else "selection.parts"
        raise RunDataError(f"{key}: the run's record gives the entry by day and keeps no `{lacks}` for it, so its "
                           "days cannot be turned back into files: the record (episode.json) is not as the run "
                           "wrote it")
    own = sel.get("streams") if isinstance(sel.get("streams"), Mapping) else None
    try:
        rows = selection.files_of(m, rec["layout"], fetch, sel["parts"], own)
    except selection.SelectionError as e:
        raise RunDataError(f"{key}: the days the run recorded cannot be read back: {e}") from None
    if selection.selection_digest(rows) != sel.get("digest"):
        why = ("the record's `selection` or `layout` is not as the run wrote it" if own is not None else
               "the record keeps no streams of its own, and the environment's fetch block has changed since the "
               "run was made")
        raise RunDataError(f"{key}: the days the run recorded no longer give the files it was given (the "
                           f"selection digest differs): {why}")
    return m, rows


def check_recorded(key: str, rec: Mapping[str, Any], committed: str | os.PathLike | None,
                   fetch: Mapping[str, Any] | None, *, run_name: str | None = None) -> list[str]:
    """What keeps the recorded folder of an entry from being what the run was given, one line an item; empty:
    nothing. The folder is checked against the record alone (recorded_files): no file the manifest does not
    list, every file at its size, every file the run was given there. RunDataError as recorded_files."""
    m, rows = recorded_files(key, rec, committed, fetch, run_name=run_name)
    return artifacts.check(rec["path"], m, [r["path"] for r in rows])


def stamp_lost(key: str, rec: Mapping[str, Any]) -> str | None:
    """One line for a recorded entry whose record says `verified` while the stamp of its folder no longer counts
    (artifacts.is_verified): files were put into the folder or taken out of it by something other than a fetch,
    or a later `rgym data verify` found a wrong file and removed the stamp. None when the record's word still
    holds, or the record never said so. The caller prints it: a resume and a grade go on, since the files the
    run was given are there at their sizes, and say that the hashes are no longer vouched for."""
    if not rec.get("verified"):
        return None
    sel = rec.get("selection")
    whole = not isinstance(sel, Mapping) or bool(sel.get("whole", True))
    if artifacts.is_verified(rec["path"], rec["digest"], whole=whole):
        return None
    return (f"{key}: the run's record says every file of {rec['path']} had been hashed; the folder's stamp no "
            "longer counts (files were added or removed outside a fetch, or a verify found a wrong file), so "
            "that is not known of the folder as it is now. `rgym data verify` hashes it again")


def _range(first: date, last: date) -> str:
    return str(first) if first == last else f"{first} → {last}"


def check_moved_end(run_name: str, exp: Any, data: Mapping[str, Mapping[str, Any]] | None, end: datetime) -> None:
    """Refuse a window end that the data a run was given does not reach (`rgym continue --end`). A run's days
    are fixed when it starts: its environments were started with them. So an end whose window needs a day
    outside the days recorded for an entry is refused, with the fork that gives a run of that length; and an end
    outside the window of a local build the run uses is refused, since another build has other bytes than the
    ones the run has seen. `exp` is the run as loaded, `data` its data record. RunDataError, with code 2."""
    data = data or {}
    for ask in exp.data_asks:
        rec = data.get(ask.key)
        if not isinstance(rec, Mapping):
            continue
        if _was_local(rec):
            try:
                b = recipes.bound(rec["build"]["id"], rec["artifact"], run_name=run_name)
                recipes.check_end(b, rec["artifact"], end, run_name=run_name, label=ask.key)
            except recipes.RecipeError as e:
                raise RunDataError(str(e), code=2) from None
        sel = rec.get("selection")
        if not isinstance(sel, Mapping) or sel.get("whole", True) or ask.window is None:
            continue
        env = next(x for x in exp.world.environments if x.name == ask.env)
        m, _ = recorded_files(ask.key, rec, env.dir / ask.entry["manifest"], ask.fetch, run_name=run_name)
        try:
            new = selection.select(m, rec.get("layout"), ask.fetch, (ask.window[0], end), ask.parts)
        except selection.SelectionError as e:
            raise RunDataError(f"{ask.key}: an end of {manifest.format_time(end)} cannot be given its data: {e}",
                               code=2) from None
        for part, days in new["parts"].items():
            had = sel["parts"].get(part) or {}
            first, last = date.fromisoformat(days["first"]), date.fromisoformat(days["last"])
            if had and date.fromisoformat(had["first"]) <= first and last <= date.fromisoformat(had["last"]):
                continue
            if had and last > date.fromisoformat(had["last"]):
                more = _range(date.fromisoformat(had["last"]) + timedelta(days=1), last)
            else:
                more = _range(first, last)
            was = _range(date.fromisoformat(had["first"]), date.fromisoformat(had["last"])) if had else "none"
            raise RunDataError(
                f"run {run_name} was given the {part} days {was} of {ask.key}; an end of "
                f"{manifest.format_time(end)} needs {more}. A run's days are fixed when it starts; start a fork "
                f"with that end: rgym fork {run_name} --end {manifest.format_time(end)}", code=2)


# ---------------------------------------------------------------------- words

def summary(given: Iterable[Given]) -> str:
    """The state of a run's data in a few words: `none needed`; `ready`; `<size> to fetch`; TO_BUILD, followed by
    `(needs <VARIABLE>)` when the recipe needs a variable that is not set; `a local build`; several of the last
    three joined by commas; `missing` when an entry needs a folder of the person's own or is broken; `not
    available` when an entry cannot be had. A truth that is fetched when the run is graded counts as to fetch."""
    given = list(given)
    routes = {g.route for g in given}
    if not given:
        return "none needed"
    if routes <= {HERE}:
        return "ready"
    # a build that cannot run as things stand: a variable its recipe needs is not set (said with the word), or
    # another reason, which a run refuses as not available
    stuck = [g for g in given if g.route == BUILD and g.why is not None]
    needs = sorted({v for g in stuck for v in ((g.entry or {}).get("build") or {}).get("needs") or ()})
    if UNAVAILABLE in routes or (stuck and not needs):
        return "not available"
    if routes & {OWN, BROKEN}:
        return "missing"
    said = []
    if FETCH in routes:
        said.append(f"{datafetch.size_text(sum(g.lacking_bytes for g in given if g.route == FETCH))} to fetch")
    if routes & {BUILD, WITH}:
        said.append(TO_BUILD + (f" (needs {', '.join(needs)})" if needs else ""))
    if LOCAL in routes:
        said.append("a local build")
    return ", ".join(said)


def _days(first: str, last: str) -> str:
    return first if first == last else f"{first} → {last}"


def given_text(g: Given) -> str:
    """What the run is given of the entry: `whole`, or the days of each part, `core 2026-04-26 → 2026-05-04,
    candles 2026-01-01 → 2026-05-03`; `no part` for an entry of which every part is off, so that the run is
    given only the files every run is given; `-` when it cannot be given it."""
    if g.selection is None:
        return "-"
    if g.selection["whole"]:
        return "whole"
    return ", ".join(f"{part} {_days(r['first'], r['last'])}" for part, r in g.selection["parts"].items()) or "no part"
