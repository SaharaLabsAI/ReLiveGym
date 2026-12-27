"""What a run needs on this machine before it starts, and what puts it in place.

    plan(exp, grade=True)   -> the plan of the run's data (rundata.of_run): each entry, what the run is given of
                               it, where that stands here
    rows(run)               -> [Need]: the rows of that plan for the list, the entries that are not ready
    image_rows(exp, ...)    -> [Need]: the images of the run that are not on this machine, in the order a run
                               builds them, each with its build
    missing(exp)            -> [Need]: the data rows and the image rows
    listing(exp)            -> [Need]: everything the run uses, each with where it stands (a dry run; no Docker)
    prepare(exp, ...)       -> Prepared: print the list, ask, fetch and build, and say whether the run may start
    refusal(g, run, fetch)  -> why a run cannot start on an entry, for a command that shows no list
    fetch_command(exp, src, run) -> the `rgym data fetch --task ...` command that fetches what the run is given
    harness_image(exp)      -> the refusal for a harness image that is not here, or None
    lines(needs)            -> the rows as the list prints them
    build_command(exp)      -> the `rgym build` command that makes the run's agent image
    key_lines(exp)          -> each key variable the gate adds and where it sends it, as a dry run and a run print

`rgym run`, `rgym bash` and `rgym fork` call prepare() before anything starts (src/rgym/driver/cli.py). The data
rows are the plan's (src/rgym/driver/rundata.py), which is also what the run then starts on
(src/rgym/driver/episode.py `_resolve_data`) and what `rgym data status TASK` shows: a run whose list is empty is
one that the run's own check lets start.

What prepare() does, in this order:

1. The plan. An entry that is ready (every file the run is given is here, in a registered copy or in a local
   build) is not listed.
2. The list, when something is not ready or an image is missing: one row for each data entry and each truth
   artifact, then the images (image_rows). A row that is fetched has the entry's `availability` sentence, when
   it has one, on a line below it: what the remote holds is said before the question.

       data    market.world         core 2026-04-26 → 2026-05-04    462 files    3.9 GB    from Hugging Face (org/repo@4f2a91c)
               Every day from 2026-01-01 to 2026-11-15 is published.
       data    exchanges.candles    2026-03-01 → 2026-03-03    no published copy; built from <its source> (<time>; <size>)
       data    exchanges.traces     whole    built with exchanges.candles
       truth   closes               built with exchanges.candles
       truth   answers              1 file    0.2 MB    fetched when the run is graded
       image   rgym-agent-demo.watch-codex    the task's layer    built here (a few minutes)
       image   rgym-grader-demo.watch         the grader          built here

3. A row that says `not available` refuses the run, whatever is answered: nothing a run does puts it in place.
   So does an image that a run does not build (an image of the run's own, a service's image pulled from a
   registry), and a data folder with too little free space for what is to be fetched.
4. One line that sums it up (`…, 1 recipe to run, 2 images to build`), and the question, once. `yes` (the flag
   `--yes`) answers it. With no terminal to ask at and no `yes` the run is refused, with exit code 2 and the
   command to run. The question says what a yes starts: `fetch and build them now?`, `fetch them now?`,
   `build them now?`, or, for a list of truth alone, `start the run, and fetch the truth when it is graded?`.
5. After a yes: every remote is asked whether it holds the files, then the recipes run, then the data is fetched
   (rundata.obtain). A grader's truth is only asked for: its bytes are fetched when the run is graded.
   **A published copy that cannot be fetched** (its remote cannot be reached, refuses access or lacks the files)
   is built from its source instead when a recipe builds it: the error is printed, then the list again with the
   artifacts of that recipe as rows to build (rundata.built_instead), and one more question, `build them from
   their sources now?` (`yes` answers it too). A published copy that no client here reads (for hf://, the
   client is not installed) is listed as built from the start, and its row says why (rundata.entry_of). An
   artifact with no recipe has fetching as its only route: its failure refuses the run. What is built this way is a
   local build: scores on it are not the benchmark's (step 8).
6. The plan once more: what the run starts on. An entry that is still not ready refuses the run.
7. The images, after the data, one after another in the list's order, with the builds of `rgym build`
   (images.run_builds): the core image, the agent base image, the environments' images, the task's layer, the
   grader's image. A build that fails refuses the run. A harness's own image is never built for a run
   (harness_image), and is never in the list.
8. One line for each data entry that stands as a local build (scores on it are not the benchmark's), and one for
   an entry whose environment asks for days of an artifact that is not kept by day.

Consent (Prepared.consent) is what the run's record keeps as `data_consent`: the list that was agreed to, by an
answer or by `yes`, held a truth row that is fetched when the run is graded. Only then may the runner's own grade
at the window's end fetch that truth without asking again; a run whose list held no such row has agreed to no
fetch of truth, whatever else was listed.

The image rows ask Docker whether each tag exists, and whether the task's layer was built on the harness image that is
here now: a layer made before that image was rebuilt (another release of the CLI, for one) is built again
(images.outdated). A harness's own image is not in the list: it is never built for
a run, and a run that lacks it is refused with the command that builds it (harness_image). With Docker stopped
every image looks missing, so `rgym run`, `rgym bash` and `rgym fork` ask first whether Docker answers
(episode.docker_problem).
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from rgym import harness as harnesses
from rgym import manifest
from rgym.driver import artifacts, datafetch, images, recipes, rundata, terminal

__all__ = ["Need", "Prepared", "plan", "rows", "missing", "listing", "prepare", "image_rows", "harness_image",
           "lines", "build_command", "shown", "refusal", "fetch_command", "key_lines"]

KINDS = ("data", "truth", "image")
IN_PLACE = "on this machine"
AT_GRADE = "fetched when the run is graded"                  # a grader's truth that has a published copy
STOPPED = "stopped; run the same command again to resume"
BUILT_HERE = "built here"                                    # an image a run builds: the grader's
MINUTES = "built here (a few minutes)"                       # the other images a run builds

Out = Callable[[str], None]


@dataclass(frozen=True)
class Need:
    """One thing the run needs: a data entry, a truth artifact or an image."""
    kind: str                   # one of KINDS
    what: str                   # the data entry `<environment>.<entry>`, the truth entry's name, or the image's tag
    of: str                     # who needs it: an environment, the grader, the task's layer
    fix: str                    # what puts it in place, or where it stands, in words
    command: str | None = None  # an image: the command that puts it in place by hand, when one does
    available: bool = True      # False: nothing a run does puts it in place, and the run is refused
    given: str = ""             # data: what the run is given of the entry (`whole`, its days, a build's window)
    amount: str = ""            # data and truth that are fetched: the files and the bytes still to come
    build: Any = None           # an image a run builds: its build (images.ImageBuild); None for any other row
    note: str = ""              # data and truth that are fetched: the entry's availability sentence, on a line below


@dataclass(frozen=True)
class Prepared:
    """What prepare() found. `code` is None when the run may start, else the exit code the command ends with."""
    code: int | None
    run: Any = None             # the plan the run starts on (rundata.RunData)
    consent: bool = False       # the list that was agreed to, by an answer or by `yes`, held truth that is fetched
                                # when the run is graded: the run's record keeps it, and the runner's grade at the
                                # window's end fetches that truth without asking


def _err(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def shown(tag: str) -> str:
    """An image tag as a message names it: a local tag without its `:dev`."""
    return tag[:-len(":dev")] if tag.endswith(":dev") else tag


def plan(exp, *, grade: bool = True, **kw) -> Any:
    """The plan of the run's data (rundata.of_run, with its arguments)."""
    return rundata.of_run(exp, grade=grade, **kw)


def _files(n: int) -> str:
    return f"{n:,} file{'' if n == 1 else 's'}"


def _window(p: Any) -> str:
    """The window a recipe run covers, for a row: `2026-03-01 → 2026-03-03`; `its whole span` with none."""
    if p.window is None:
        return "its whole span"
    ends = [manifest.format_time(t) for t in p.window]
    if all(e.endswith("T00:00:00Z") for e in ends):
        ends = [e[:10] for e in ends]
    return f"{ends[0]} → {ends[1]}"


def _row(g: Any, run: Any) -> Need:
    """The row of one entry of the plan `run` (a rundata.Given)."""
    d = g.declared
    kind = "truth" if d.truth else "data"
    what = d.name if d.truth else g.label
    of = "grader" if d.truth else f"environment {d.env}"
    given = "" if d.truth else rundata.given_text(g)
    if g.why is not None:
        why = " ".join(part.strip() for part in str(g.why).splitlines())
        return Need(kind, what, of, f"not available: {why}", available=False, given=given)
    if g.route == rundata.HERE:
        return Need(kind, what, of, IN_PLACE, given=given)
    if g.route == rundata.LOCAL:
        rec = g.row["build"] or {}
        return Need(kind, what, of, f"a local build (digest {str(rec.get('digest'))[:12]}, built "
                                    f"{str(rec.get('built_wall_iso'))[:10]}), on this machine", given=given)
    if g.route == rundata.FETCH:
        amount = f"{_files(len(g.lacking))}    {datafetch.size_text(g.lacking_bytes)}"
        note = g.entry.get("availability") or ""        # what the remote holds: said before the question
        if d.truth:
            return Need(kind, what, of, AT_GRADE, given=given, amount=amount, note=note)
        readable, _ = datafetch.readable(g.entry)
        return Need(kind, what, of, f"from {readable[0].label()}", given=given, amount=amount, note=note)
    if g.route == rundata.BUILD:
        tb = next((x for x in run.builds if x.label == g.label), None)
        if tb is None:                  # an entry looked at with no run's plan around it
            return Need(kind, what, of, f"{_unpublished(g)}; built from its source", given=given)
        return Need(kind, what, of, f"{_unpublished(g)}; built from {tb.plan.about[tb.plan.name]}",
                    given=_window(tb.plan))
    return Need(kind, what, of, f"built with {g.via}", given=given)


def _unpublished(g: Any) -> str:
    """Why an entry that is built has no published copy to fetch, for its row."""
    if not (g.entry or {}).get("remotes"):
        return "no published copy"
    if g.unread is not None:
        return f"its published copy is not read here ({' '.join(g.unread.split())})"
    return "its published copy could not be fetched"


def rows(run: Any, *, every: bool = False) -> list[Need]:
    """The data and truth rows of the plan `run`, in its order: the entries that are not ready; with `every`,
    all of them, a ready one with where it stands as its `fix`."""
    return [_row(g, run) for g in run.given if every or not rundata.ready(g)]


def refusal(g: Any, run: Any = None, fetch: str | None = None) -> str:
    """Why a run cannot start on the entry `g` of a plan as it stands (not ready), for a command that makes a
    run without the list and the question: what is lacking, and what puts it in place. `run` is the plan `g` is
    of (it knows the window a recipe is run for); `fetch` is the command that fetches exactly what this run is
    given (fetch_command), when one names the run. Without it the command named is the artifact's own, and only
    where that fetches no more than the run is given: the whole artifact for an entry that is given whole, the
    run's days for an entry whose fetch block has one part, which then holds every stream."""
    d = g.declared
    where = (f"truth {d.name}" if d.truth else f"data artifact {d.name} of environment {d.env}") + (
        f" ({d.artifact})" if d.artifact else "")
    if g.why is not None:               # nothing is here, and nothing rgym runs brings it; or what is here is wrong
        absent = g.row["resolved"] is None and g.problem is None and g.route in (rundata.OWN, rundata.UNAVAILABLE)
        return f"{where} is not on this host: {g.why}" if absent else f"{where}: {g.why}"
    if g.route == rundata.FETCH:
        lacks = datafetch.lacking_text(rundata.want_of(g), [r["path"] for r in g.lacking])
        days = list(g.selection["parts"].values())
        if fetch is None and g.selection["whole"]:
            fetch = f"rgym data fetch {d.artifact}"
        elif fetch is None and len(g.fetch or {}) == 1 and len(days) == 1:
            fetch = f"rgym data fetch {d.artifact} --days {days[0]['first']} {days[0]['last']}"
        return (f"{where}: {_files(len(g.lacking))} this run is given are not on this host ({lacks}). `rgym run` "
                "fetches them before it starts a run" + (f"; `{fetch}` fetches them now" if fetch else ""))
    return (f"{where} is not on this host ({_unpublished(g)}). `rgym run` builds it from its source before "
            f"it starts a run; `{rundata.build_command(g, run)}` builds it now")


def fetch_command(exp, source: Any = None, run: Any = None) -> str | None:
    """The command that fetches exactly what the run `exp` is given, `rgym data fetch --task TASK [--variant V]
    [--config NAME]`, or None when no such command names this run. `source` is what the run was made from: a run
    config's file, or a mapping; `run` is the plan of the run's data, when the caller has made it. The command
    reads the task with one of its shipped configs (`--config NAME`, when `source` is that config's file) or
    with its default one, so it is named only when the run it reads is given the same files of every entry as
    this one, and leaves the same entries out. None for every other run: one with no task, a run config of the
    person's own, a run whose flags or mapping change what it is given."""
    path = getattr(exp.world, "path", None)
    if path is None or path.name != manifest.TASK_FILE:
        return None
    config = None
    try:
        task = manifest.load_task(path, models=False)
        if isinstance(source, (str, os.PathLike)):
            shipped = {Path(f).resolve(): name for name, f in manifest.task_configs(path.parent).items()}
            config = shipped.get(Path(source).resolve())
            if config is None:
                return None
        named = rundata.of_task(task, variant=exp.variant, config=config, truth=False)
    except Exception:                   # noqa: BLE001 -- the command is a hint: when the run it would read does
        return None                     # not load or cannot be planned, none is named
    run = plan(exp, grade=False) if run is None else run

    def given(r: Any) -> dict[str, Any]:
        return {g.label: (g.selection or {}).get("digest") for g in r.given if not g.declared.truth}
    if given(named) != given(run) or tuple(named.left_out) != tuple(run.left_out):
        return None
    return (f"rgym data fetch --task {_task_ref(exp)}" + (f" --variant {exp.variant}" if exp.variant else "")
            + (f" --config {config}" if config else ""))


def _task_ref(exp) -> str | None:
    """How `rgym build --task` is told the run's task: its name when the name finds it from the current folder,
    else its folder as a path; the world.yaml of a run of a world with no task."""
    path = getattr(exp.world, "path", None)
    if path is None:
        return None
    if path.name != manifest.TASK_FILE:
        return str(path)
    name = (exp.run_config or {}).get("task")
    try:
        if name and manifest.find_task(name) == path:
            return name
    except manifest.ManifestError:
        pass
    return str(path.parent)


def build_command(exp) -> str:
    """The command that builds the run's agent image: the harness's own, and with a task the task's layer on it
    (`command` has no image of its own: its layer is built on the agent base)."""
    harness = exp.agent.profile
    task = _task_ref(exp)
    named = harness in harnesses.NAMES
    return "rgym build" + (f" --harness {harness}" if named else "") + (f" --task {task}" if task else "")


def _exists(exists: Callable[[str], bool] | None, tag: str) -> bool:
    """Whether the image `tag` is on this machine: `exists` says, by default Docker (images.image_exists)."""
    try:
        return (exists or images.image_exists)(tag)
    except OSError:                     # no docker on PATH: nothing can be said to be here
        return False


def harness_image(exp, *, exists: Callable[[str], bool] | None = None) -> str | None:
    """The refusal for a run whose harness's own image is not on this machine, or None. The image is needed when
    the run's agent image is the harness's, or a task's layer that is still to be built on it."""
    harness = exp.agent.profile
    tag = harnesses.image(harness)      # None for a run with no harness, and for `command` (the agent base)
    if tag is None or _exists(exists, tag):
        return None
    if exp.agent.image != tag:
        if exp.agent.image not in _layer_tags(exp):
            return None                 # an image of the run's own: the harness's is not asked for
        if _exists(exists, exp.agent.image):
            return None                 # the task's layer is built: it holds the harness
    return f"image {shown(tag)} is not on this machine: rgym build --harness {harness}"


def _layer_tags(exp) -> tuple[str, ...]:
    """The tags the task's agent layer may have for this run: per harness, and the one of a layer with a fixed
    base."""
    task = exp.world.task
    try:
        per_harness = images.task_image(task, exp.agent.profile)
    except images.BuildError:           # a harness with no image of its own (an agent block with no harness)
        per_harness = None
    return tuple(t for t in (per_harness, f"rgym-agent-{task}:dev") if t)


def _layer_build(exp) -> Any:
    """The build of the run's agent image when that image is the task's layer (images.layer_builds for the run's
    harness), else None."""
    if exp.agent.image not in _layer_tags(exp):
        return None
    try:
        return next((b for b in images.layer_builds(exp.world, (exp.agent.profile,)) if b.tag == exp.agent.image),
                    None)
    except images.BuildError:           # a harness with no image of its own and no layer
        return None


def image_rows(exp, *, grade: bool = True, exists: Callable[[str], bool] | None = None,
               pinned: Sequence[str] = (), every: bool = False) -> list[Need]:
    """The images of the run that are not on this machine, in the order a run builds them (prepare): the core
    image, the agent base image when the run's agent image is the base or a build starts from it, the
    environments' images, the task's layer, and for a graded run (`grade`) the grader's image. Each of these
    rows carries its build (images.run_builds builds it, as `rgym build` would) and the command that builds it
    by hand. An image the run does not build has a row with no build and `available` False: an agent image or
    an environment's image of the run's own, a service's image that is pulled from its registry. `pinned`: the
    tags that are not looked for and never built, such as a fork's agent image, which is its parent's by the id
    the parent pinned (Episode.create checks that id). The harness's own image is harness_image's. `every`:
    every image the run uses, in the same order, and Docker is not asked (a dry run's listing): each row as if
    its image were missing, and the harness's own image in the agent image's place, or before the task's layer
    that is built on it."""
    def here(tag: str) -> bool:
        return tag in pinned or (not every and _exists(exists, tag))
    task = _task_ref(exp)
    with_task = f"rgym build --task {task}" if task else None
    fixed = {b.tag: b for b in images.FIXED}
    world, agent = exp.world, exp.agent.image
    body: list[Need] = []
    own = {b.tag: b for b in images.env_builds_of(world)}
    names = {x.image: x.name for x in world.environments}
    sidecars = {s["image"]: (x, s) for x in world.environments for s in x.sidecars}
    for tag in exp.env_images:
        if tag == images.CORE_IMAGE or here(tag):
            continue
        if tag in own:
            body.append(Need("image", shown(tag), f"the {names[tag]} environment", MINUTES, with_task,
                             build=own[tag]))
        elif tag in sidecars:
            x, s = sidecars[tag]
            body.append(Need("image", tag, f"environment {x.name}, its service {s['name']}",
                             f"pulled from its registry: docker pull {tag}", f"docker pull {tag}", available=False))
        else:
            body.append(Need("image", shown(tag), "an environment", "an image of your own: build or pull it",
                             available=False))
    if agent == harnesses.image(exp.agent.profile):
        if every:
            body.append(Need("image", shown(agent), "the harness's image", ""))
    elif agent != images.AGENT_BASE_IMAGE:
        layer = _layer_build(exp)
        harness = harnesses.image(exp.agent.profile)
        if every and layer is not None and harness in layer.needs:     # what the layer is built on
            body.append(Need("image", shown(harness), "the harness's image", ""))
        if not here(agent) and layer is None:
            body.append(Need("image", shown(agent), "agent.image of the run", "an image of your own: build or pull "
                                                                               "it", available=False))
        elif not here(agent):
            body.append(Need("image", shown(agent), "the task's layer", MINUTES, build_command(exp), build=layer))
        elif layer is not None and exists is None and agent not in pinned and images.outdated(layer):
            body.append(Need("image", shown(agent), f"the task's layer, made from an earlier {shown(layer.needs[0])}",
                             MINUTES, build_command(exp), build=layer))
    grader = images.grader_build_of(world) if grade else None
    if grader is not None and not here(grader.tag):
        body.append(Need("image", shown(grader.tag), "the grader", BUILT_HERE, with_task, build=grader))
    head: list[Need] = []
    if not here(images.CORE_IMAGE):     # every run's services run on it
        head.append(Need("image", shown(images.CORE_IMAGE), "the core image", MINUTES, "rgym build",
                         build=fixed[images.CORE_IMAGE]))
    base = images.AGENT_BASE_IMAGE
    if (agent == base or any(base in n.build.needs for n in body if n.build)) and not here(base):
        head.append(Need("image", shown(base), "the agent base image", MINUTES, "rgym build", build=fixed[base]))
    return [*head, *body]


def missing(exp, *, grade: bool = True, exists: Callable[[str], bool] | None = None, run: Any = None) -> list[Need]:
    """Everything the run needs and does not find: the rows of its data and, when the run is graded (`grade`),
    of its grader's truth, and its images. `run`: the plan, when the caller has made it."""
    return [*rows(plan(exp, grade=grade) if run is None else run), *image_rows(exp, grade=grade, exists=exists)]


def listing(exp, *, grade: bool = True) -> list[Need]:
    """Everything the run uses, for a dry run: every data entry and, for a graded run, every truth artifact,
    each with where it stands on this machine, then every image, in the order and the words of the run's own
    list (image_rows with `every`), and the harness's own image when the agent runs on it or on a task's layer
    built from it. Docker is not asked, so an image's row does not say whether the image is here."""
    return [*rows(plan(exp, grade=grade), every=True),
            *(Need(n.kind, n.what, n.of, "") for n in image_rows(exp, grade=grade, every=True))]


def lines(needs: Sequence[Need]) -> list[str]:
    """The rows of the list: the kind, in a column as wide as the longest kind and three spaces, and what is
    needed, in a column of its own; then, four spaces apart, for data and truth what the run is given of it, how
    much is still to come and what puts it in place, and for an image who needs it, in a column of its own, and
    what puts it in place. The data and truth rows share their columns' width, and the image rows theirs. A
    row's note is a line of its own below it, under the column of what is needed."""
    def width(rows: list[Need], col: Callable[[Need], str]) -> int:
        return max((len(col(n)) for n in rows), default=0)
    pics = [n for n in needs if n.kind == "image"]
    kind = max(len(k) for k in KINDS) + 3
    what = width([n for n in needs if n.kind != "image"], lambda n: n.what)
    tag, of = width(pics, lambda n: n.what), width(pics, lambda n: n.of)
    out = []
    for n in needs:
        cols = ([n.what.ljust(tag), n.of.ljust(of), n.fix] if n.kind == "image" else
                [n.what.ljust(what), n.given, n.amount, n.fix])
        out.append(("  " + n.kind.ljust(kind) + "    ".join(c for c in cols if c)).rstrip())
        if n.note:
            out.append(" " * (2 + kind) + n.note)
    return out


def key_lines(exp) -> list[str]:
    """Each key variable the gate adds to the requests it forwards, with the address it adds it for and who names
    that address: a provider of the run (its `target`, which a task, a run config or your own provider file may
    set) or an environment of the world (a host of its `credentials`, in sim mode too). A head line, then one
    detail line per variable and address; [] when the run sends no key."""
    pairs: list[tuple[str, str, str]] = []
    for r in exp.world.routes:
        for k in (r.llm.key_env, *(h["key_env"] for h in r.llm.key_headers)):
            if k and (k, r.llm.target) not in [(a, b) for a, b, _ in pairs]:
                pairs.append((k, r.llm.target, f"provider {r.id}"))
    for x in exp.world.environments:
        for c in x.credentials:
            pairs.append((c["key_env"], f"https://{c['host']}", f"environment {x.name}"))
    if not pairs:
        return []
    width = max(len(k) for k, _, _ in pairs)
    return ["the gate adds these keys to the requests it forwards, each to this address only:",
            *(f"  {k.ljust(width)} -> {to} ({by})" for k, to, by in pairs)]


# ------------------------------------------------- the list, the question, the fetch and the build

_ask = terminal.ask             # the question before the run (a name of this module, which tests replace)


def _docker_build(argv: Sequence[str], cwd: Any = None) -> subprocess.CompletedProcess:
    """One `docker build` of a run's own builds. Its output goes to standard error with the run's other
    messages, so that standard output keeps only what a script reads (a run's name)."""
    try:
        err = sys.stderr.fileno()
    except (AttributeError, OSError, ValueError):   # a standard error that is no file: the process's own
        err = 2
    return subprocess.run(list(argv), cwd=cwd, stdout=err)


_build = _docker_build          # how a run runs docker build (a name of this module, which tests replace)


def _plural(n: int, one: str) -> str:
    return f"{n} {one}{'' if n == 1 else 's'}"


def prepare(exp, *, grade: bool = True, yes: bool = False, image_needs: Sequence[Need] = (),
            bind: Mapping[str, Mapping[str, Any]] | None = None, run_name: str | None = None,
            again: str = "run again with --yes", jobs: int | None = None, root=None, out: Out = _err) -> Prepared:
    """Before a run of `exp` starts (the module docstring gives the steps): list what its data and its grader's
    truth lack on this machine, and the images `image_needs` (image_rows); ask once, unless `yes`; fetch the data,
    run the recipes, build the images; and say whether the run may start. `grade`: the run is graded, so its
    grader's truth is part of the plan. `bind` and `run_name` are a fork's: the data record of its parent and
    the parent's name (rundata.of_run). `again` completes the refusal of a run that cannot ask. `root` is the
    data folder. Every line goes to `out` as it is printed (by default, standard error): a message after
    `rgym: `, a row of the list after two spaces.
    Returns a Prepared: its `code` is None when the run may start (`run` is then the plan it starts on), 1 when
    it cannot, 2 when nothing could be asked, 130 on Ctrl-C."""
    root = artifacts.data_root() if root is None else root
    built_here: frozenset[str] = frozenset()    # built from their sources in place of their published copies

    def say(line: str) -> None:
        out(f"rgym: {line}")

    def replan() -> Any:
        return plan(exp, grade=grade, root=root, bind=bind, run_name=run_name, built_here=built_here)
    try:
        run = replan()
        todo = [g for g in run.given if not rundata.ready(g)]
        if todo or image_needs:
            say("this run needs things that are not on this machine:")
            for line in lines([*rows(run), *image_needs]):
                out(line)
        if any(g.why is not None for g in todo):
            say("the run was not started: nothing a run does puts in place what a row calls `not available`")
            return Prepared(1)
        if any(n.build is None for n in image_needs):
            say("the run was not started: a run builds rgym's images and a task's, and pulls none: put each other "
                "image in place as its row says, then run again")
            return Prepared(1)
        if todo or image_needs:
            fetched = [g for g in todo if g.route == rundata.FETCH and not g.declared.truth]
            later = [g for g in todo if g.route == rundata.FETCH and g.declared.truth]
            size, free = sum(g.lacking_bytes for g in fetched), datafetch.free_bytes(root)
            if size * (1 + datafetch.SPACE_MARGIN) > free:
                say(f"the run was not started: {datafetch.size_text(size)} are to download into {root}, which "
                    f"has {datafetch.size_text(free)} free")
                return Prepared(1)
            said = (f"{datafetch.size_text(size)} to download into {root} ({datafetch.size_text(free)} free)"
                    if fetched else "nothing to download from a data remote")
            more = ([f"{_plural(len(run.builds), 'recipe')} to run"] if run.builds else []) + (
                [f"{datafetch.size_text(sum(g.lacking_bytes for g in later))} of truth to download when the run "
                 "is graded"] if later else []) + (
                [f"{_plural(len(image_needs), 'image')} to build"] if image_needs else [])
            say(said + ((", " if fetched else "; ") + ", ".join(more) if more else ""))
            if not yes:
                builds = bool(run.builds or image_needs)
                question = ("fetch and build them now?" if fetched and builds else "fetch them now?" if fetched
                            else "build them now?" if builds else
                            "start the run, and fetch the truth when it is graded?")
                answer = _ask(question)
                if answer is None:
                    say(f"the run needs data or images (listed above); {again}")   # no terminal to ask at
                    return Prepared(2)
                if not answer:
                    say("nothing was fetched or built; the run was not started")
                    return Prepared(1)
        if todo:
            while True:
                try:
                    rundata.obtain(run, root=root, jobs=datafetch.JOBS if jobs is None else jobs, say=say)
                    break
                except datafetch.FetchError as e:
                    instead = rundata.built_instead(run, e, built_here=built_here)
                    if not instead:
                        raise
                    for line in e.lines:
                        out(line if line.startswith("  ") else f"rgym: {line}")
                    built_here |= instead
                    run = replan()
                    todo = [g for g in run.given if not rundata.ready(g)]
                    say(f"the published copy of {e.artifact} cannot be fetched; it can be built from its source on "
                        "this machine instead (a local build: scores on it are not the benchmark's):")
                    for line in lines(rows(run)):
                        out(line)
                    if any(g.why is not None for g in todo):
                        say("the run was not started: nothing a run does puts in place what a row calls "
                            "`not available`")
                        return Prepared(1)
                    if not yes:
                        answer = _ask("build them from their sources now?")
                        if answer is None:
                            say(f"the published copy cannot be fetched and the data must be built; {again}")
                            return Prepared(2)
                        if not answer:
                            say("nothing more was fetched or built; the run was not started")
                            return Prepared(1)
            run = replan()
            still = [g for g in run.given
                     if not rundata.ready(g) and not (g.declared.truth and g.route == rundata.FETCH)]
            if still:
                say("the run was not started: after the fetch and the build this is still not on this machine:")
                for line in lines([_row(g, run) for g in still]):
                    out(line)
                return Prepared(1)
        if image_needs:                 # after the data, one after another, in the list's order
            def starting(b: Any) -> None:
                say(f"building {shown(b.tag)}")
            try:
                images.run_builds([n.build for n in image_needs], run=_build, before=starting,
                                  exists=lambda tag: _exists(None, tag))
            except images.BuildError as e:
                say(str(e))
                say(("the data is in place; " if todo else "") + "the run was not started. The images built so far "
                    "are kept: fix what the build says, then run the same command again")
                return Prepared(1)
        for g in run.given:
            if g.declared.truth:
                continue
            if g.route == rundata.LOCAL:
                say(recipes.notice(g.label, rundata.record_of(g)))
            elif g.fetch is not None and g.layout is None and g.selection is not None:
                say(f"{g.label}: artifact {g.declared.artifact or 'of this entry'} has no layout; it is given "
                    "whole")
        return Prepared(None, run, consent=any(g.declared.truth and g.route == rundata.FETCH for g in todo))
    except datafetch.FetchError as e:
        for line in e.lines:            # a line that starts with two spaces is a detail of the line above it
            out(line if line.startswith("  ") else f"rgym: {line}")
        say("the run was not started")
        return Prepared(e.code)
    except recipes.RecipeError as e:
        built_none = e.lines[-1:] == [recipes.NOTHING_BUILT]
        for line in e.lines[:-1] if built_none else e.lines:
            say(line)
        say(f"{recipes.NOTHING_BUILT}; the run was not started" if built_none else "the run was not started")
        return Prepared(e.code)
    except KeyboardInterrupt:
        say(STOPPED)
        return Prepared(130)
