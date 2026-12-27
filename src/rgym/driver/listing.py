"""`rgym tasks | envs | harnesses list` and `... show NAME [--json]`: the names rgym finds, and one task, one
environment or one harness as rgym loads it.

    tasks_list(), envs_list(), harnesses_list()                     -> exit code
    tasks_show(name, as_json=False), envs_show(...), harnesses_show(...)   -> exit code
    origin_text(found)      -> text     where a name comes from, as a listing says it
    image_here(tag)         -> (True | False | None, why)   whether an image is on this machine

The names, and where each comes from, are rgym.discovery's: the current folder, the installed content packages,
rgym's own content. What a card holds is rgym.driver.worldinfo's (describe_task, describe_environment,
describe_harness), and where a task's or an environment's data stands on this machine is rgym.driver.rundata's.
This module words them. A listing or a card goes to stdout; a note (a content package that is not loaded, a name
that is not found) goes to stderr, each line starting `rgym: `. Each function returns the exit code: 0, or 2 for
a name that is not found, with the names that are close to it. A file that does not load raises
rgym.manifest.ManifestError, which the command line reports with exit code 2.

A listing loads every installed content package, as rgym.discovery says a listing does; `harnesses list` and
`harnesses show` load none, since the harnesses are rgym's own. A card loads the package of the name's prefix,
and, for content that declares data, the packages that bring a data registry. Nothing here reads the network.
Docker is asked one thing, by `harnesses show`: whether the harness's image is on this machine, and only when
Docker answers at all (image_here).

`rgym tasks list` prints one line per task: its name; where it comes from (`rgym`, a content package with its
version, or its folder under the current one, with what it hides); and, of the run that `rgym run TASK` makes
(the task's default config when it has one, with the config's variant or else the task's default), the length of
the window and the state of the data it needs (rundata.summary). A task with neither a default variant nor a
default config has no such run: its length is `-`, and its data is that of its first variant, which the line
names. `rgym envs list` prints each environment's name and where it comes from; `rgym harnesses list` each
harness and what it runs.
"""

from __future__ import annotations

import difflib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

import yaml

from rgym import discovery, manifest, roots
from rgym.driver import datacommands, datafetch, images, rundata, worldinfo
from rgym.driver.episode import EpisodeError

__all__ = ["tasks_list", "tasks_show", "envs_list", "envs_show", "harnesses_list", "harnesses_show", "origin_text",
           "image_here"]

CLOSE = 3                               # names offered for one that is not found
CLOSE_RATIO = 0.7                       # how alike two names are at least, for one to be offered for the other


def _say(text: str) -> None:
    print(f"rgym: {text}", file=sys.stderr, flush=True)


def _table(rows: Sequence[Sequence[str]], indent: str = "") -> list[str]:
    """Rows as lines, each column as wide as its widest cell; the last column is not padded."""
    if not rows:
        return []
    widths = [max(len(row[i]) for row in rows if i < len(row)) for i in range(max(len(row) for row in rows))]
    return [indent + "   ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip() for row in rows]


def _whose(origin: str | None, version: str | None) -> str:
    return f"{origin} {version}" if version else str(origin)


def origin_text(found: discovery.Found) -> str:
    """Where a name comes from: `rgym`; a content package's distribution with its version; for a folder of the
    current one, its path from there, `./tasks/mygroup/mytask`, followed by what it hides, since the same name
    further down the search is then not used; for a folder that lies in none of the places names are looked
    for in, its path."""
    if found.origin in (".", None):
        shown = manifest.shown_path(found.path)
        text = shown if shown.startswith("/") else "./" + shown
        return text + (f" (hides {_whose(found.hides[0].origin, found.hides[0].version)}'s)" if found.hides else "")
    return _whose(found.origin, found.version)


def _not_listed() -> None:
    """One line for each content package that is installed and not loaded: nothing of it is in the listing."""
    for refused in roots.refused():
        _say(f"not listed: {refused.why}")


def _close(name: str, names: Sequence[str]) -> list[str]:
    """The names of `names` that are close to `name`, the closest first. Names are compared by their last part,
    since a prefix that many names share would make them all look alike; so a name given without its prefix, or
    with a mistyped one, finds the name that has it. Of two that are as close, one under the same prefix comes
    first."""
    prefix, _, own = name.rpartition("/")
    scored = sorted(((difflib.SequenceMatcher(None, own, n.rpartition("/")[2]).ratio(),
                      n.rpartition("/")[0] == prefix, n) for n in names), reverse=True)
    return [n for ratio, _, n in scored if ratio >= CLOSE_RATIO][:CLOSE]


def _not_found(name: str, why: Any, names: Sequence[str], listed_by: str) -> int:
    """A name that is not found: why, then the names that are close to it, or `listed_by`, the sentence that
    names the command which lists them."""
    _say(str(why))
    close = [] if name.startswith(("./", "../", "/")) else _close(name, names)
    _say(f"did you mean {' or '.join(close)}?" if close else listed_by)
    return 2


def _length(start: datetime, end: datetime) -> str:
    """A window's length in the largest unit that gives a whole number: months for a window from the first of a
    month to the first of a later one (UTC midnight), else days, hours, minutes or seconds."""
    start, end = start.astimezone(timezone.utc), end.astimezone(timezone.utc)
    if all((t.day, t.hour, t.minute, t.second, t.microsecond) == (1, 0, 0, 0, 0) for t in (start, end)):
        n, unit = (end.year - start.year) * 12 + end.month - start.month, "month"
    else:
        seconds = int((end - start).total_seconds())
        unit, size = next(((u, s) for u, s in (("day", 86400), ("hour", 3600), ("minute", 60)) if seconds % s == 0),
                          ("second", 1))
        n = seconds // size
    return f"{n} {unit}{'' if n == 1 else 's'}"


def _first_variant(task: Any) -> str | None:
    """The task's first variant, when a run of the task has to name one: the task has neither a default variant
    nor a default config, so `rgym run TASK` and `rgym data status TASK` refuse it without `--variant`. None for
    a task with a default run."""
    named = task.default_variant is not None or task.defaults.run_config is not None
    return None if named else next(iter(task.variants))


def _default_run(task: Any) -> Any:
    """The data of the run a listing and a card speak of: the one `rgym run TASK` makes, the task's default
    config when it has one, with the config's variant or else the task's default; for a task with neither, a
    run of its first variant (_first_variant)."""
    return rundata.of_task(task, variant=_first_variant(task))


# ------------------------------------------------------------------ tasks

def tasks_list() -> int:
    """`rgym tasks list` (the module docstring). A task that does not load keeps its line, which says so."""
    rows = []
    for found in discovery.tasks():
        try:
            task = manifest.load_task(found.file, models=False)
        except (ValueError, OSError):           # a file that does not load, or cannot be read
            rows.append([found.name, origin_text(found), "-", f"does not load: `rgym tasks show {found.name}` "
                                                              "says why"])
            continue
        length, first = "-", _first_variant(task)
        try:
            run = _default_run(task)
            data = rundata.summary(run.given) + (f" (variant {first})" if first is not None else "")
            if first is None and None not in run.window:    # the window of the run the data column is of
                length = _length(*run.window)
        except (ValueError, OSError, EpisodeError):     # its default run does not load, or its window leaves an
            data = f"not known: `rgym data status {found.name}` says why"      # environment's span: one task
            if task.default_variant is not None:                                # never ends a listing
                length = _length(*rundata.window_of(task.variants[task.default_variant].window))
        rows.append([found.name, origin_text(found), length, f"data: {data}"])
    for line in _table(rows):
        print(line)
    _not_listed()
    if not rows:
        _say("no task is found: none in ./tasks of this folder, in an installed content package or in rgym "
             "itself")
    return 0


def _inside(path: str, folder: str) -> str:
    """`path` from `folder` when it lies inside it, else as it is."""
    try:
        return Path(path).relative_to(folder).as_posix()
    except ValueError:
        return path


def _modes(modes: Mapping[str, Any]) -> str:
    return "; ".join(f"{mode}: {modes.get(mode) or 'cannot run'}" for mode in ("sim", "real"))


def _span(span: Mapping[str, Any] | None) -> str:
    return f"{span['start']} → {span.get('end') or 'no end'}" if span else "none declared"


def _data_cells(g: Any) -> list[str]:
    """An entry's artifact, its registry status, its state here and what the run is given of it."""
    sel = g.selection
    what = ("" if sel is None else
            f"{rundata.given_text(g)}: {sel['count']} file{'' if sel['count'] == 1 else 's'}, "
            f"{datafetch.size_text(sel['bytes'])}")
    return [g.declared.artifact or "(no registered artifact)", datacommands.status_word(g.entry),
            datacommands.state_word(g.row), what]


def _money(v: Any) -> str:
    return f"${v:g}" if isinstance(v, (int, float)) else str(v)


def _defaults(d: Mapping[str, Any]) -> list[list[str]]:
    rows = []
    if d.get("budget_usd") is not None:
        per_day = f", {_money(d['budget_usd_per_day'])} a day" if d.get("budget_usd_per_day") is not None else ""
        rows.append(["budget", f"{_money(d['budget_usd'])} for each provider a run keeps{per_day}"])
    for key in ("clock", "checkpoints", "limits"):
        if d.get(key):
            rows.append([key, ", ".join(f"{k} {v}" for k, v in d[key].items())])
    schedule = d.get("schedule")
    if schedule:
        wakes = [str(w.get("id")) for w in schedule.get("wakes") or () if isinstance(w, Mapping)]
        said = [f"{k} {schedule[k]}" for k in ("first_run", "restart_wake") if schedule.get(k) is not None]
        said += [f"wakes {', '.join(wakes)}"] if wakes else []
        said += [f"{k}: {len(schedule[k])} line{'' if len(schedule[k]) == 1 else 's'}"
                 for k in ("start", "crontab", "restart") if schedule.get(k)]
        rows.append(["schedule", "; ".join(said) or "as written in task.yaml"])
    return rows


def _template(c: Mapping[str, Any]) -> bool:
    """A shipped config of the `command` harness that is refused only because the folder of the user's own program
    that it names is not there: a template, to be copied beside that folder."""
    return c["harness"] == "command" and str(c.get("problem") or "").startswith("agent.assets.files")


def _tree_names(config: str) -> str:
    """The file trees a run config names in agent.assets.files, as written; `its agent.assets.files` when the file
    does not say."""
    try:
        files = yaml.safe_load(Path(config).read_text(encoding="utf-8"))["agent"]["assets"]["files"]
        return ", ".join(str(f) for f in files) or "its agent.assets.files"
    except (OSError, ValueError, TypeError, KeyError, yaml.YAMLError):
        return "its agent.assets.files"


def _task_text(card: Mapping[str, Any], found: discovery.Found, run: Any, problem: str | None) -> list[str]:
    """A task's card as lines."""
    folder = card["path"]
    given = {g.label: g for g in run.given} if run is not None else {}
    out = [f"{card['name']}   {origin_text(found)}"]
    out += [f"  {card['summary']}"] if card["summary"] else []
    out += _table([["folder", folder], ["tag", f"{card['tag']} (its part of an image tag)"]], "  ")

    default = card["default_variant"]
    out += ["", "variants" + (f" (default: {default})" if default else " (no default: a run names one)")]
    windows = {name: rundata.window_of(v["window"]) for name, v in card["variants"].items()}
    out += _table([[name, f"{manifest.format_time(start)} → {manifest.format_time(end)}", _length(start, end)]
                   for name, (start, end) in windows.items()], "  ")

    run_config = card["defaults"].get("run_config")
    instructed = bool(card["assets"]["instructions"])
    templates = [c for c in card["configs"] if _template(c)]
    out += ["", "configs" + (f" (default: {run_config})" if run_config else
                             " (no default: a run names one" + (", or a harness)" if instructed else ")")
                             if card["configs"] else "")]
    out += _table([["name", "harness", "model", "variant", "run it with"]] +
                  [[c["name"], c["harness"] or "-", c["model"] or "-", c["variant"] or default or "-",
                    c["command"] if c.get("problem") is None else
                    "a template for your own program (below)" if c in templates else
                    f"does not load: `{c['command']} --dry-run` says why"]
                   for c in card["configs"]], "  ") if card["configs"] else [
        "  none: a run names a harness" if instructed else
        "  none, and no instruction for a harness: " + (manifest.test_configs_text(folder) or "a run config gives one")]
    for c in templates:                 # it names a folder of the user's own, read beside the config
        out += [f"  {c['name']}: copy {manifest.shown_path(c['path'])} into a folder of your own as my-run.yaml, make "
                f"the folder it names ({_tree_names(c['path'])}) beside it with your program's files, add `task: "
                f"{card['name']}`, and run `rgym run ./my-run.yaml` (rgym's docs/your-own-agent.md)"]

    out += ["", "environments"]
    for env in card["environments"]:
        if env["origin"] is None:
            whose = f"the task's own ({_inside(env['dir'], folder)})"
        else:
            whose = f"{env['environment']} of " + ("the current folder" if env["origin"] == "." else env["origin"])
        out.append(f"  {env['name']}   {whose}" + ("   the default environment" if env["default"] else ""))
        out += [f"    {env['summary']}"] if env["summary"] else []
        rows = [["hosts", ", ".join(env["hosts"]) or "every host no other environment answers"],
                ["modes", _modes(env["modes"])]]
        rows += [["span", _span(env["span"])]] if env["span"] else []
        rows += [["feeds", ", ".join(str(f.get("path", f)) if isinstance(f, Mapping) else str(f)
                                     for f in env["feeds"])]] if env["feeds"] else []
        rows += [["image", env["image"]]] if env["image"] else []
        out += _table(rows, "    ")
        for x in env["data"]:
            g = given.get(f"{env['name']}.{x['name']}")
            head = f"data {x['name']} at {x['mount']}" + (" (optional)" if x["optional"] else "")
            if g is not None:
                out.append("    " + "   ".join([head, *(c for c in _data_cells(g) if c)]))
            elif run is not None:
                out.append(f"    {head}   {x['artifact'] or '(no registered artifact)'}   left out by config "
                           f"{run.config}")
            else:
                out.append(f"    {head}   {x['artifact'] or '(no registered artifact)'}")

    if card["providers"]:
        out += ["", "providers"]
        out += _table([[p["name"], ", ".join(p["hosts"]), ", ".join(p["models"])] for p in card["providers"]], "  ")

    assets = card["assets"]
    rows = [[f"instruction ({k})" if k != "default" else "instruction", _inside(f, folder)]
            for k, f in assets["instructions"].items()]
    rows += [["files", ", ".join(_inside(f, folder) for f in assets["files"])]] if assets["files"] else []
    rows += [[f"wake message {k}", _inside(f, folder)] for k, f in assets["wake_messages"].items()]
    rows += [[f"features ({k})", ", ".join(v)] for k, v in assets["features"].items()]
    rows += [["run file", str(assets["run_file"])]] if assets["run_file"] else []
    rows += [["tools", ", ".join(assets["tools"])]] if assets["tools"] else []
    if rows:
        out += ["", "assets"] + _table(rows, "  ")

    if card["commitments"]:
        out += ["", "commitments"]
        out += _table([[c["id"], f"environment {c['env']}" if c["env"] else f"file {c['file']}", ", ".join(c["kinds"])]
                       for c in card["commitments"]], "  ")

    rows = _defaults(card["defaults"])
    if rows:
        out += ["", "defaults"] + _table(rows, "  ")

    grader = card["grader"]
    out += ["", "grader" + ("" if grader else ": none, a run of this task is not graded")]
    if grader:
        out += _table([["folder", _inside(grader["dir"], folder)], ["image", grader["image"]]], "  ")
        for t in grader["data"]:
            g = given.get(f"grader.{t['name']}")
            if "env" in t:
                envs = t["env"] if isinstance(t["env"], list) else [t["env"]]
                out.append(f"  truth {t['name']}   the data {t.get('data')} of environment {' or '.join(envs)}")
            elif g is not None:
                out.append("  " + "   ".join([f"truth {t['name']}", *(c for c in _data_cells(g) if c)]))
            else:
                out.append(f"  truth {t['name']}   {t.get('artifact')}")

    out.append("")
    if run is not None:
        of = f"variant {run.variant}" + (f", config {run.config}" if run.config else "")
        named = "" if card["default_variant"] or run.config else f" --variant {run.variant}"
        out.append(f"data of a run ({of}): {rundata.summary(run.given)}; `rgym data status {card['name']}{named}` "
                   "says what is on this machine")
    else:
        out.append(f"data: not shown ({problem})")
    return out


def tasks_show(name: str, as_json: bool = False) -> int:
    """`rgym tasks show NAME [--json]`: the task's card (worldinfo.describe_task), with where the data of its
    default run stands on this machine. `NAME` is a task's name, or a path to its folder that starts with `./`,
    `../` or `/`. Each shipped config is loaded as a dry run loads it, and one that does not load is marked: its
    row says so in place of the command that runs it. With `--json` the card is printed as one JSON object, with
    more keys: in each item of `configs`, `problem` (None, or the first line of why the config does not load);
    `data`, the rows of `rgym data status NAME --json` (None when that run does not load); and `data_of`, the
    variant and the config they are of."""
    from rgym.config import providers           # it imports the manifest
    try:
        file = manifest.find_task(name)
    except manifest.ManifestError as e:
        return _not_found(name, e, [f.name for f in discovery.tasks()],
                          "`rgym tasks list` prints the names rgym finds")
    task = manifest.load_task(file, providers_dir=providers.user_dir())
    card = worldinfo.describe_task(task)
    for c in card["configs"]:                   # a config that would not run is not offered as a command
        c["problem"] = None
        try:
            manifest.load_run(c["path"], providers_dir=providers.user_dir(), keys_required=False)
        except (ValueError, OSError) as e:
            said = str(e).splitlines() or [type(e).__name__]
            c["problem"] = said[min(1, len(said) - 1)].strip(" -")     # the first problem, after the file's line
    run, problem = None, None
    try:
        run = _default_run(task)
    except (ValueError, OSError, EpisodeError) as e:    # its default config does not load, or its window leaves
        problem = str(e).splitlines()[0]                # an environment's span: the card says so
    if as_json:
        card["data"] = datacommands.given_rows(run.given) if run is not None else None
        card["data_of"] = {"variant": run.variant, "config": run.config} if run is not None else None
        print(json.dumps(card, indent=2, ensure_ascii=False))
        return 0
    found = discovery.find(discovery.TASK, task.public_name)
    if found is None or found.path.resolve() != task.dir.resolve():     # reached by a path: the folder's own name
        found = discovery.name_of(discovery.TASK, task.dir)
    print("\n".join(_task_text(card, found, run, problem)))
    return 0


# ------------------------------------------------------------ environments

def envs_list() -> int:
    """`rgym envs list`: each environment a world can name in `use`, and where it comes from. A task's own
    environments have no name: the task reaches them by a path."""
    rows = [[found.name, origin_text(found)] for found in discovery.environments()]
    for line in _table(rows):
        print(line)
    _not_listed()
    return 0


def _fetch_text(parts: Mapping[str, Any]) -> str:
    return "; ".join(
        f"{part} ({'every other stream' if p['streams'] == '*' else ', '.join(p['streams'])}) {p['from']} → {p['to']}"
        + ("" if p.get("default", True) else ", off by default") for part, p in parts.items())


def envs_show(name: str, as_json: bool = False) -> int:
    """`rgym envs show NAME [--json]`: the environment's name and where it comes from, its hosts, modes, span and
    data, with where each data artifact stands on this machine, then its env.yaml as loaded, every default
    filled in. `NAME` is an environment's name, or a path to its folder that starts with `./`, `../` or `/`.
    With `--json` the card of worldinfo.describe_environment is printed as one JSON object, with one more key:
    `data`, a row for each data entry as `rgym data status --json` prints one."""
    try:
        folder = manifest.find_environment(name)
    except manifest.ManifestError as e:
        if manifest.RE_WORLD_NAME.fullmatch(name) and discovery.find(discovery.WORLD, name) is not None:
            _say(f"{name} is a world, not an environment: `rgym bash --world {name}` opens a shell in it, and its "
                 "world.yaml names its environments")
            return 2
        return _not_found(name, e, [f.name for f in discovery.environments()],
                          "`rgym envs list` prints the names rgym finds")
    found = discovery.find(discovery.ENVIRONMENT, name) if not name.startswith(("./", "../", "/")) else None
    if found is None or found.path.resolve() != folder.resolve():
        found = discovery.name_of(discovery.ENVIRONMENT, folder)
    card = worldinfo.describe_environment(found)
    given = rundata.of_environment(found.file)
    if as_json:
        card["data"] = datacommands.given_rows(given)
        print(json.dumps(card, indent=2, ensure_ascii=False))
        return 0
    spec = card["spec"]
    out = [f"{card['name']}   {origin_text(found)}"]
    out += [f"  {spec['summary']}"] if spec.get("summary") else []
    if card["image"]:
        image = f"{card['image']}, built from its {spec['image']}"
    elif spec.get("image"):
        image = f"built from its {spec['image']}; the tag names the task that uses it"
    else:
        image = "the core image"
    rows = [["folder", card["dir"]], ["image", image],
            ["hosts", ", ".join(spec["hosts"]) or "every host no other environment answers"],
            ["modes", _modes(spec["modes"])], ["span", _span(spec.get("span"))]]
    rows += [["feeds", ", ".join(str(f.get("path", f)) if isinstance(f, Mapping) else str(f)
                                 for f in spec["feeds"])]] if spec.get("feeds") else []
    out += _table(rows, "  ")
    by_name = {g.declared.name: g for g in given}
    for x in spec["data"]:
        g = by_name.get(x["name"])
        head = f"data {x['name']} at {x['mount']}" + (" (optional)" if x.get("optional") else "")
        cells = [*_data_cells(g)[:3], datacommands.amount(g.row)] if g is not None else []
        out.append("  " + "   ".join([head, *cells]))
    out += [f"  fetch {entry}   {_fetch_text(parts)}" for entry, parts in (spec.get("fetch") or {}).items()]
    out += ["", "env.yaml as loaded:"]
    plain = json.loads(json.dumps(spec))        # as the environment's container is handed it: plain values
    out += ["  " + line for line in yaml.safe_dump(plain, sort_keys=False, allow_unicode=True,
                                                   width=110).rstrip().splitlines()]
    print("\n".join(out))
    return 0


# ---------------------------------------------------------------- harnesses

def image_here(tag: str) -> tuple[bool | None, str | None]:
    """Whether the image `tag` is on this machine: (True or False, None), or (None, why) when Docker cannot be
    asked. Docker is asked first whether it answers (rgym.driver.episode.docker_problem): with no docker command
    nothing is run, and with Docker stopped no image is called missing."""
    from rgym.driver import episode
    down = episode.docker_problem()
    if down is not None:
        return None, down
    return episode._image_id(tag) is not None, None


def harnesses_list() -> int:
    """`rgym harnesses list`: each harness a run config may name, and what it runs."""
    rows = [[found.name, origin_text(found), worldinfo.describe_harness(found.name)["summary"]]
            for found in discovery.harnesses()]
    for line in _table(rows):
        print(line)
    return 0


def harnesses_show(name: str, as_json: bool = False) -> int:
    """`rgym harnesses show NAME [--json]`: what the harness runs, the providers it can call, its features, its
    instruction file, its run command, and its image with whether that image is on this machine. With `--json`
    the card of worldinfo.describe_harness is printed as one JSON object, with `image_here` (true, false, or
    null when Docker cannot be asked), `image_version`, the release of the CLI that image holds (null when it does
    not say), and, when `image_here` is null, `image_not_checked`, the reason."""
    names = list(discovery.harness_names())
    if name not in names:
        return _not_found(name, f"no harness {name} (the harnesses: {', '.join(names)})", names,
                          "`rgym harnesses list` prints each with what it runs")
    card = worldinfo.describe_harness(name)
    here, why = image_here(card["image"])
    card["image_here"] = here
    card["image_version"] = holds = images.label(card["image"], images.VERSION_LABEL) if here else None
    if why is not None:
        card["image_not_checked"] = why
    if as_json:
        print(json.dumps(card, indent=2, ensure_ascii=False))
        return 0
    providers = card["providers"]
    build = f"rgym build --harness {name}" if name in _image_names() else "rgym build"
    image = card["image"] + (": on this machine" + (f", with {name} {holds}" if holds else "") if here else
                             f": not on this machine; `{build}` builds it" if here is False else
                             f": not checked ({why})")
    rows = [["providers", "any provider of the task (rgym passes the program no model)" if providers is None else
             ", ".join(f"{p} ({host})" for host, p in providers.items())],
            ["features", ", ".join(card["features"]) or "none"],
            ["instruction file", card["instruction_file"]],
            ["schedule", "wakes, or the lines of start, crontab and restart" if card["wakes"] else
             "the lines of start, crontab and restart; no wakes"],
            ["run command", card["run_command"] or "the run config's own (agent.run_command)"],
            ["resume command", card["resume_command"] or "the run config's own (agent.resume_command)"],
            ["image", image]]
    if card["version"] is not None:
        rows.append(["version", f"tested with {card['version']}; `rgym build --harness {name}@VERSION` installs another"])
    print("\n".join([f"{name}   {card['origin']}", f"  {card['summary']}", *_table(rows, "  ")]))
    return 0


def _image_names() -> tuple[str, ...]:
    """The harnesses that have an image of their own, which `rgym build --harness NAME` builds (`command` runs on
    the agent base)."""
    from rgym import harness
    return tuple(n for n in discovery.harness_names() if harness.image(n) is not None)
