"""The data commands that look at what is on this machine, and the two that put a folder of one's own in place or
take it away again. The work is in src/rgym/driver/artifacts.py; this module words it.

    status_command(name=None, *, variant=None, config=None, as_json=False)
                                                   `rgym data status [TASK | NAME] [--variant V] [--config NAME]
                                                   [--json]`
    given_rows(given)                              the rows of one run's data entries, as `--json` prints them
    status_word(entry), state_word(row), amount(row)   a row's cells: the registry status, the state, the bytes
    verify_command(what, manifest=None)            `rgym data verify NAME`, `rgym data verify DIR MANIFEST`
    link_command(name, directory, manifest=None)   `rgym debug data link NAME DIR [--manifest FILE]`
    unlink_command(name)                           `rgym debug data unlink NAME`

Each returns the exit code: 0 done; 1 it could not be done, or a row of `status` is `mismatch` or `manifest
error`; 2 a name that is neither a registered artifact's nor a task's. What a command reports goes to stdout; why
it failed goes to stderr, each line starting `rgym: `.

**`rgym data status`** prints one row per artifact: its name, its registry status (`public`, `gated`,
`build-only`, or `no route` for an entry with none), its state on this machine (artifacts.state), and the bytes
present of the total. Under a row, indented: where the folder is; for an entry with a layout (one file per stream and
day), the days present, streams with the same days on one line and days with a gap as several ranges; for a local
build, its build id, the day it was built and its window; what is wrong; and, for an artifact that is not here, the
commands that put it in place. A folder that only lacks files (a fetch that was stopped) is `partly present`, with
the files it lacks and the fetch that brings them; `mismatch` is a folder that holds what is not the artifact's.
Given no name, the rows are the artifacts that the environments, tasks and graders rgym finds declare
(artifacts.declared: the content of the current folder, of the installed content packages and of rgym itself),
each once, labelled by the first entry that declares it, `<environment>.<entry>`, with the other entries under it,
each with the file that declares it (each entry's override variable stands in for that entry alone); an entry that
names no artifact is a row of its own. A file is named by its path from the folder it was found in, a content
package's file with ` of <distribution>` after it and one of rgym's own content with ` of rgym`. A content file that does not load is a row of state `manifest
error`, labelled by that path, with what its loader says. An installed content package that is not loaded has no
row: one line on stderr gives the reason, and says that the data its content declares is not shown.

Given a task, the argument is tried as an artifact's name first and as a task second (a task's name, or a path to
its folder that starts with `./`, `../` or `/`); `--variant` and `--config` go with a task. The rows are the data
entries one run of the task is given and, last, its grader's truth (src/rgym/driver/rundata.py, the plan that
`rgym run` starts on: the variant, the config, the entries a config leaves out, the days the window needs of an
entry that is fetched by day, the local build a run takes). A
row is the artifact's as above; under it, for an entry given by day, the days that are here of each part of the
environment's `fetch` block, then one line that says what this run is given of the entry, how much of that is
not on this machine, and what puts it in place: the fetch, or the run itself, which fetches and builds before it
starts.

**`rgym data verify`** hashes every file that is there. A file with other bytes, or one the manifest does not list,
removes the folder's stamp. Files that are only absent do not: what is there was hashed, so the folder is stamped
over what it holds, the absent files are listed, and the exit code is 1.

**A linked folder** (`rgym debug data link`) is never stamped (artifacts' module docstring): `status` never shows it
as `verified`, and `verify` hashes it and says so instead of stamping it.
"""

from __future__ import annotations

import json
import sys
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Mapping, Sequence

from rgym.driver import artifacts, datafetch, selection
from rgym.driver import registry as registry_mod

__all__ = ["status_command", "given_rows", "status_word", "state_word", "amount", "verify_command", "link_command",
           "unlink_command", "days_present"]

SHOWN = 10                              # problems one row lists


def _say(line: str) -> None:
    print(f"rgym: {line}", file=sys.stderr, flush=True)


def _runs(days: Sequence[date]) -> list[tuple[date, date]]:
    out: list[tuple[date, date]] = []
    for d in sorted(days):
        if out and d == out[-1][1] + timedelta(days=1):
            out[-1] = (out[-1][0], d)
        else:
            out.append((d, d))
    return out


def days_present(entry: Mapping[str, Any] | None, manifest: Mapping[str, Any],
                 present: set[str]) -> dict[str, list[tuple[date, date]]]:
    """For an entry with a layout: stream -> the runs of days of which every file is in `present`, [] for a stream
    with none. {} for an entry with no layout."""
    if not entry or not entry.get("layout"):
        return {}
    _, by_stream, _ = selection.classify(manifest, entry["layout"])
    return {stream: _runs([day for day, rows in by_day.items() if all(r["path"] in present for r in rows)])
            for stream, by_day in sorted(by_stream.items())}


def _days_lines(days: Mapping[str, list[tuple[date, date]]]) -> list[str]:
    """The days as lines, streams with the same days sharing one: `book, trades   2026-04-12 → 2026-04-13`."""
    grouped: dict[str, list[str]] = {}
    for stream, runs in days.items():
        text = ", ".join(f"{a}" if a == b else f"{a} → {b}" for a, b in runs) or "none"
        grouped.setdefault(text, []).append(stream)
    labels = [(", ".join(streams), text) for text, streams in grouped.items()]
    width = max((len(label) for label, _ in labels), default=0)
    return [f"{label:<{width}}   {text}" for label, text in labels]


def _build_text(rec: Mapping[str, Any]) -> str:
    window = rec.get("window")
    span = f"{window['start']} → {window['end']}" if isinstance(window, Mapping) else "the whole span"
    return (f"local build {rec['build_id']}, built {str(rec.get('built_wall_iso') or '?')[:10]}, window {span}, "
            f"digest {rec['digest'][:12]}")


def status_word(entry: Mapping[str, Any] | None) -> str:
    if entry is None:
        return "-"
    return entry.get("status") or "no route"


def _details(row: Mapping[str, Any], hint: str | None, fetch: str | None = None) -> list[str]:
    """The lines under a row of `status`. `hint`: what puts an artifact that is not here in place. `fetch`: the
    name `rgym data fetch` takes, for an artifact that has a published copy."""
    out = []
    how = row["resolved"]
    if how == "link":
        out.append(f"a link to {row['path']}; rgym does not change or stamp that folder")
    elif how == "override":
        out.append(f"{row.get('var') or 'the variable'}: {row['path']}")
    elif how == "local-build":
        out.append(f"{_build_text(row['build'])} (scores on a local build are not the benchmark's): {row['path']}")
    elif how == "root":
        out.append(f"at {row['path']}")
    if row["path"] and how != "local-build" and row["state"] != "mismatch":
        out += _days_lines(row.get("days") or {})
    if row["state"] == "partly present" and row["problems"]:      # files that must be there and are absent
        n, first = len(row["problems"]), row["problems"][0].removesuffix(": missing")
        brings = f"; `rgym data fetch {fetch}` brings {'it' if n == 1 else 'them'}" if fetch and how == "root" else ""
        out.append(f"{n} file{' is' if n == 1 else 's are'} missing (the first: {first}){brings}")
        return out
    out += [f"- {line}" for line in row["problems"][:SHOWN]]
    if len(row["problems"]) > SHOWN:
        out.append(f"- and {len(row['problems']) - SHOWN} more")
    if hint and row["state"] in ("missing", "not available"):     # with the availability sentence, when there is one
        out.append(hint)
    if row["state"] == "mismatch" and how == "root":              # a folder rgym fetched or built: made again
        out.append(f"remove the folder {row['path']} and put the artifact in place again"
                   + (f": {hint}" if hint else f" (rgym data status {row.get('artifact') or 'NAME'} says how)"))
    elif row["state"] == "mismatch" and how in ("link", "override"):
        out.append(f"{row['path']} is a folder of yours, which rgym does not change: correct its files, or point "
                   "the link or the variable at a folder that holds the artifact's")
    return out


def _fetched_as(entry: Mapping[str, Any] | None) -> str | None:
    """The artifact's name when `rgym data fetch` can bring files of it: its entry names a remote."""
    return entry["name"] if entry and entry.get("remotes") else None


def amount(row: Mapping[str, Any]) -> str:
    if row["state"] == "manifest error":
        return "-"
    return f"{datafetch.size_text(row['present_bytes'])} of {datafetch.size_text(row['bytes'])}"


def state_word(row: Mapping[str, Any]) -> str:
    return "partly present, verified" if row["state"] == "partly present" and row["verified"] else row["state"]


def _print(cells: Sequence[Sequence[str]], details: Sequence[Sequence[str]]) -> None:
    widths = [max(len(c[i]) for c in cells) for i in range(len(cells[0]))] if cells else []
    for row_cells, lines in zip(cells, details):
        print("   ".join(c.ljust(w) for c, w in zip(row_cells, widths)).rstrip())
        for line in lines:
            print("    " + line.replace("\n", "\n    "))     # a loader's words run over several lines


def _json_row(row: Mapping[str, Any], **extra: Any) -> dict[str, Any]:
    keep = ("state", "verified", "path", "resolved", "files", "bytes", "present_files", "present_bytes", "problems")
    out = {**extra, **{k: row[k] for k in keep}}
    out["build"] = dict(row["build"]) if row["build"] else None
    out["days"] = {s: [[str(a), str(b)] for a, b in runs] for s, runs in (row.get("days") or {}).items()}
    return out


def _failed(rows: Sequence[Mapping[str, Any]]) -> int:
    return 1 if any(r["state"] in ("mismatch", "manifest error") for r in rows) else 0


def status_command(name: str | None = None, *, variant: str | None = None, config: str | None = None,
                   as_json: bool = False) -> int:
    """`rgym data status [TASK | NAME] [--variant V] [--config NAME] [--json]`: the module docstring. A task
    that does not load, a variant it does not have and a config it does not ship raise
    rgym.manifest.ManifestError, which the command line reports with exit code 2."""
    root = artifacts.data_root()
    if name is None:
        if variant is not None or config is not None:
            _say("--variant and --config go with a task: rgym data status TASK")
            return 2
        return _status_declared(root, as_json)
    entry, why = None, None
    if registry_mod.RE_NAME.fullmatch(name):        # only a text of that shape can be an artifact's name
        try:
            entry = registry_mod.lookup(name)
        except registry_mod.RegistryError as e:
            why = str(e)
    if entry is None:
        return _status_task(name, variant, config, root, as_json, why)
    if variant is not None or config is not None:
        _say(f"{name} is a registered artifact: --variant and --config go with a task")
        return 2
    try:
        _, m = artifacts.registered(name)
    except artifacts.ArtifactError as e:
        if as_json:
            print(json.dumps([{"artifact": name, "status": entry.get("status"), "state": "manifest error",
                               "problems": [str(e)]}], indent=1))
        else:
            _print([[name, status_word(entry), "manifest error", "-"]], [[f"- {e}"]])
        return 1
    row = artifacts.state(name, m, root, entry=entry)
    row["days"] = days_present(entry, m, row["present"]) if row["resolved"] not in (None, "local-build") else {}
    others = [rec for rec in artifacts.local_builds(name, root) if rec != row["build"]]
    if as_json:
        print(json.dumps([_json_row(row, artifact=name, status=entry.get("status"),
                                    local_builds=[dict(rec) for rec in others])], indent=1))
        return _failed([row])
    lines = _details(row, artifacts.fix_hint(entry), _fetched_as(entry))
    lines += [f"also here: {_build_text(rec)}" for rec in others]
    _print([[name, status_word(entry), state_word(row), amount(row)]], [lines])
    return _failed([row])


def _status_declared(root: Path, as_json: bool) -> int:
    places = artifacts.places()
    rows = artifacts.status(root=root, where=places)
    for place in places:
        if place.why is not None:       # a content package that is installed and not loaded
            _say(f"{place.why}. The data its content declares is not shown")
    for row in rows:
        row["days"] = days_present(row["entry"], artifacts.read_manifest(row["manifest"]), row["present"]) \
            if row["resolved"] not in (None, "local-build") and row["entry"] else {}
    if as_json:
        print(json.dumps([_json_row(r, entry=r["label"], file=r["file"], also=r["also"], artifact=r["artifact"],
                                    status=r["entry"].get("status") if r["entry"] else None) for r in rows], indent=1))
        return _failed(rows)
    print(f"RGYM_DATA_ROOT {root}")
    if not rows:
        print("no environment, task or grader that rgym finds from this folder declares data")
        return 0
    cells, details = [], []
    for r in rows:
        artifact = "-" if r["env"] is None else r["artifact"] or "(no artifact: its variable only)"
        cells.append([r["label"], artifact, status_word(r["entry"]), state_word(r), amount(r)])
        hint = artifacts.fix_hint(r["entry"] if r["entry"] else r["artifact"], r["var"], beside=r["spec"].parent,
                                  manifest=r["manifest"]) if r["state"] in ("missing", "not available") else None
        also = [f"declared in {r['file']}"] + [f"also declared as {a['label']} ({a['file']})" for a in r["also"]] \
            if r["also"] else []
        others = [a for a in r["also"] if a["var"] != r["var"]]
        if hint and others:             # the hint names the first entry's variable; each entry has its own
            hint += "; each entry has its own variable: " + ", ".join(f"{a['var']} for {a['label']}" for a in others)
        details.append(also + _details(r, hint, _fetched_as(r["entry"])))
    _print(cells, details)
    return _failed(rows)


# -------------------------------------------------------- status of a task

def _count(n: int) -> str:
    return f"{n} file{'' if n == 1 else 's'}"


def _part_lines(g: Any) -> list[str]:
    """For an entry given by day: one line per part of the environment's fetch block, with the days of which
    every file of the part is here; a part this run is not given says so."""
    try:
        parts = selection.part_days(g.manifest, g.entry["layout"], g.fetch)
    except selection.SelectionError:
        return []
    here = g.row["present"] if g.row["resolved"] in ("override", "link", "root") else ()
    width = max(len(part) for part in parts)
    out = []
    for part, by_day in parts.items():
        runs = _runs([day for day, rows in by_day.items() if all(r["path"] in here for r in rows)])
        text = ", ".join(f"{a}" if a == b else f"{a} → {b}" for a, b in runs) or "none"
        off = "" if part in g.selection["parts"] else " (off by default)"
        out.append(f"{part:<{width}}   {text}{off}")
    return out


def _given_line(g: Any) -> str:
    """What this run is given of the entry, and how much of it is not on this machine."""
    from rgym.driver import rundata
    if g.problem is not None or g.selection is None:
        return f"this run cannot be given it: {g.problem or g.why}"
    sel = g.selection
    what = "the whole artifact" if sel["whole"] else rundata.given_text(g)
    # an entry that a run builds: the sizes are the registered copy's, not those of the window the run builds
    of = "the registered copy is " if g.route in (rundata.BUILD, rundata.WITH) else ""
    line = f"this run is given {what}: {of}{_count(sel['count'])}, {datafetch.size_text(sel['bytes'])}"
    if not g.lacking:
        return line + ", all on this machine"
    if len(g.lacking) == sel["count"]:
        return line + "; none of it is on this machine"
    line += f"; not on this machine: {_count(len(g.lacking))}, {datafetch.size_text(g.lacking_bytes)}"
    if g.by_day and g.entry is not None:
        line += f" ({datafetch.lacking_text(rundata.want_of(g), [r['path'] for r in g.lacking])})"
    return line


def _route_line(g: Any, fetch: str, run: Any = None) -> str | None:
    """What puts the entry in place for this run; None when nothing is to be done or said. `fetch` is the
    command that fetches the data of this run; `run` is the plan the entry is of, which knows the window a run
    builds an entry for."""
    from rgym.driver import needs, rundata
    d = g.declared
    truth = " --truth" if d.truth else ""
    hosted = g.entry is not None and g.entry.get("remotes")
    if g.problem is not None:
        return None
    if g.why is not None:               # nothing a run does puts it in place: the plan's reason
        return str(g.why)
    if g.route == rundata.FETCH:
        when = "a graded run fetches it when it is graded" if d.truth else "a run fetches them before it starts"
        held = f". {g.entry['availability']}" if g.entry.get("availability") else ""     # what the remote holds
        return f"`{fetch}{truth}` fetches {'it' if len(g.lacking) == 1 else 'them'}; {when}{held}"
    if g.route == rundata.LOCAL:
        other = f"; `{fetch}{truth}` fetches the registered copy" if hosted else ""
        return f"a run starts on this local build, and its scores are not the benchmark's{other}"
    if g.route in (rundata.BUILD, rundata.WITH):
        with_it = f" with {g.via}" if g.route == rundata.WITH else " from its source"
        tb = next((x for x in getattr(run, "builds", ()) if d.artifact in x.plan.names), None)
        span = f", for {needs._window(tb.plan)}," if tb is not None and tb.plan.window is not None else ""
        other = f"; `{fetch}{truth}` fetches the registered copy" if hosted else \
            f"; `{rundata.build_command(g, run)}` builds it now"
        return f"a run builds it{with_it}{span} before it starts{other}"
    return None


def _task_days(g: Any) -> dict[str, list[tuple[date, date]]]:
    """The days present by stream, as the other forms of the command give them."""
    if g.manifest is None or g.row["resolved"] in (None, "local-build"):
        return {}
    return days_present(g.entry, g.manifest, g.row["present"])


def given_rows(given: Sequence[Any]) -> list[dict[str, Any]]:
    """The rows of `rgym data status TASK --json`, one per entry of `given` (rundata.Given items, as
    rundata.of_task gives them for a run): what `--json` prints of an artifact (state, verified, path, resolved,
    files, bytes, present_files, present_bytes, problems, build, days) with `entry` (`<environment>.<entry>`, a
    truth entry `grader.<entry>`), `artifact`, `status`, `truth`, `optional` and `route` (rundata.ROUTES: what
    stands between the run and the entry); `given`, what the run is given of it, {whole, parts, files, bytes}
    (`parts`: the first and last day of each part), or None with `problem`, why it cannot be given it; and
    `missing`, {files, bytes}: how much of that is not here."""
    out = []
    for g in given:
        sel = g.selection
        row = {**g.row, "days": _task_days(g)}
        out.append(_json_row(
            row, entry=g.label, artifact=g.declared.artifact, status=g.entry.get("status") if g.entry else None,
            truth=g.declared.truth, optional=g.optional, route=g.route, problem=g.problem,
            given=None if sel is None else {"whole": sel["whole"], "parts": dict(sel["parts"]),
                                            "files": sel["count"], "bytes": sel["bytes"]},
            missing={"files": len(g.lacking), "bytes": g.lacking_bytes}))
    return out


def _status_task(ref: str, variant: str | None, config: str | None, root: Path, as_json: bool,
                 why_no_artifact: str | None) -> int:
    """`rgym data status TASK`: the module docstring. `why_no_artifact`: what the registry said of `ref` when it
    was tried as an artifact's name first; None when its shape is not an artifact's name."""
    from rgym import manifest
    from rgym.driver import rundata
    try:
        file = manifest.find_task(ref)
    except manifest.ManifestError as e:
        if ref.startswith(("./", "../", "/")):      # a path: the loader's words
            raise
        _say(f"{ref} is neither a registered artifact nor a task (`rgym data status` lists the artifacts, "
             "`rgym tasks list` the tasks)")
        for line in (*([why_no_artifact] if why_no_artifact else []), *str(e).splitlines()):
            print(f"  {line}", file=sys.stderr)
        return 2
    task = manifest.load_task(file, models=False)
    run = rundata.of_task(task, variant=variant, config=config, root=root)
    if as_json:
        print(json.dumps(given_rows(run.given), indent=1))
        return _failed([g.row for g in run.given])
    fetch = (f"rgym data fetch --task {ref}" + (f" --variant {variant}" if variant is not None else "")
             + (f" --config {config}" if config is not None else ""))
    start, end = run.window
    print(f"RGYM_DATA_ROOT {root}")
    print(f"{task.public_name}, variant {run.variant}: "
          f"{manifest.format_time(start) if start else 'no start'} → {manifest.format_time(end) if end else 'no end'}"
          + (f", config {run.config}" + ("" if config is not None else " (the task's default)")
             if run.config is not None else ""))
    if not run.given:
        print("a run of it is given no data")
    cells, details = [], []
    for g in run.given:
        d = g.declared
        artifact = d.artifact or "(no artifact: its variable only)"
        cells.append([g.label, artifact, status_word(g.entry), state_word(g.row), amount(g.row)])
        by_part = g.by_day and g.entry is not None and g.entry.get("layout")
        lines = _details({**g.row, "var": d.var, "days": {} if by_part else _task_days(g)}, None)
        if by_part:
            lines += _part_lines(g)
        if g.manifest is not None:
            if g.fetch is not None and not by_part and g.problem is None:
                lines.append("its artifact has no layout, so it is given whole")
            lines.append(_given_line(g))
            hint = _route_line(g, fetch, run)
            if hint:
                lines.append(hint)
        details.append(lines)
    _print(cells, details)
    if run.left_out:
        print(f"not given to this run (config {run.config} leaves {'it' if len(run.left_out) == 1 else 'them'} "
              f"out): {', '.join(run.left_out)}")
    return _failed([g.row for g in run.given])


# ------------------------------------------------------------------ verify

def _verify(directory: Path, m: Mapping[str, Any], required: set[str] | None,
            entry: Mapping[str, Any] | None, fetch: str | None = None) -> int:
    """Hash every file of `directory` that is there, against `m`; `required`: the paths that must be there (None:
    every one). Stamp the folder when every file that is there is right, whether or not required files are absent
    (they are listed, and the exit code is 1; `fetch`: the name `rgym data fetch` brings them by). Remove its
    stamp when a file is wrong. A link is hashed and never stamped."""
    link = directory.is_symlink()
    target = directory.resolve()
    if not target.is_dir():
        _say(f"{directory} is a link to {target}, which is not a folder" if link else f"{directory} is not a folder")
        return 1
    try:
        wrong = artifacts.verify(target, m, ())         # every file that is there; no file has to be
        absent = [line for line in artifacts.check(target, m, required) if line not in wrong]
        if wrong and not link:
            artifacts.clear_stamp(directory)
        elif not wrong and not link:
            artifacts.write_stamp(directory, m["digest"])
    except (artifacts.ArtifactError, OSError) as e:
        _say(str(e))
        return 1
    problems = wrong + absent
    if wrong:
        _say(f"{directory} does not match the manifest ({len(problems)} problem{'' if len(problems) == 1 else 's'})"
             + ("" if link else "; its stamp is removed") + ":")
        for line in problems:
            print(f"  - {line}", file=sys.stderr)
        return 1
    present = [r for r in m["files"] if (target / r["path"]).is_file()]
    if absent:
        _say(f"{directory} lacks {len(absent)} file{'' if len(absent) == 1 else 's'} of the artifact; what is "
             f"there ({len(present)} file{'' if len(present) == 1 else 's'}) was hashed"
             + ("" if link else ", and the folder is stamped over it") + ":")
        for line in absent[:SHOWN]:
            print(f"  - {line}", file=sys.stderr)
        if len(absent) > SHOWN:
            print(f"  - and {len(absent) - SHOWN} more", file=sys.stderr)
        if fetch and not link:
            _say(f"`rgym data fetch {fetch}` brings them")
        return 1
    print(f"ok: {len(present)} file{'' if len(present) == 1 else 's'}, "
          f"{datafetch.size_text(sum(r['size'] for r in present))} hashed")
    for line in _days_lines(days_present(entry, m, {r["path"] for r in present})):
        print(f"    {line}")
    if link:
        _say(f"{directory} is a link to {target}, which rgym does not own: it is not stamped, and a run records "
             "it as not verified")
    return 0


def _known(m: Mapping[str, Any], beside: Path) -> Mapping[str, Any] | None:
    """The registry entry whose digest is the manifest's, among the registries read from `beside`; None if none."""
    try:
        return next((e for e in registry_mod.merged(beside=beside).values() if e.get("digest") == m["digest"]), None)
    except registry_mod.RegistryError:
        return None


def verify_command(what: str, manifest: str | None = None) -> int:
    """`rgym data verify NAME` (the registered artifact's folder in the data folder) or `rgym data verify DIR
    MANIFEST` (any folder against a manifest file). Every file that is there is hashed. A whole artifact must have
    every file; one whose entry has a layout, its base files (for DIR MANIFEST: when a registry holds the manifest's
    digest). Prints `ok: <files> files, <size> hashed` and, for a layout, the days; stamps the folder, or removes
    its stamp when a file that is there is wrong; files that are only absent are listed, and the folder is stamped
    over what it holds. Exit 0; 1 problems (listed) or not on this machine; 2 a name no registry holds."""
    if manifest is not None:
        try:
            m = artifacts.read_manifest(manifest)
        except artifacts.ArtifactError as e:
            _say(str(e))
            return 1
        entry = _known(m, Path(manifest).resolve().parent)
        return _verify(Path(what), m, registry_mod.base_files(entry, m) if entry else None, entry)
    try:
        entry = registry_mod.lookup(what)
    except registry_mod.RegistryError as e:
        _say(str(e))
        return 2
    try:
        entry, m = artifacts.registered(what)
    except artifacts.ArtifactError as e:
        _say(str(e))
        return 1
    root = artifacts.data_root()
    folder = root / artifacts.dir_name(what, m["digest"])
    if not (folder.exists() or folder.is_symlink()):
        _say(f"{what} is not on this machine: {folder} is not there")
        builds = artifacts.local_builds(what, root)
        for rec in builds:
            d = root / artifacts.dir_name(what, rec["digest"])
            _say(f"  a local build of it is here ({rec['build_id']}): rgym data verify {d} "
                 f"{d.parent / (d.name + artifacts.MANIFEST_SUFFIX)}")
        if not builds:
            _say(f"  {artifacts.fix_hint(entry)}")
        return 1
    return _verify(folder, m, registry_mod.base_files(entry, m), entry, _fetched_as(entry))


# ------------------------------------------------------------ link, unlink

def link_command(name: str, directory: str, manifest: str | None = None) -> int:
    """`rgym debug data link NAME DIR [--manifest FILE]`: artifacts.link(). Prints `<link> -> <folder>`."""
    try:
        registry_mod.lookup(name)
    except registry_mod.RegistryError as e:
        _say(str(e))
        return 2
    try:
        at = artifacts.link(name, directory, root=artifacts.data_root(),
                            manifest=Path(manifest) if manifest else None)
    except (artifacts.ArtifactError, OSError) as e:
        _say(str(e))
        return 1
    print(f"{at} -> {at.resolve()}")
    return 0


def unlink_command(name: str) -> int:
    """`rgym debug data unlink NAME`: artifacts.unlink(). Prints what was removed and what stays."""
    try:
        registry_mod.lookup(name)
    except registry_mod.RegistryError as e:
        _say(str(e))
        return 2
    try:
        at, target = artifacts.unlink(name, root=artifacts.data_root())
    except (artifacts.ArtifactError, OSError) as e:
        _say(str(e))
        return 1
    print(f"removed the link {at}; {target} stays as it was")
    return 0
