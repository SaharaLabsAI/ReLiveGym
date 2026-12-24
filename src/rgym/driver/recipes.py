"""Recipes and local builds: a data artifact built from its public source on this machine.

A registry entry may name a recipe (`build.recipe`): a script of the entry's content root that builds the artifact
from its source. src/rgym/recipe.py is what a recipe imports, and says how it is called. `rgym data build NAME` runs
it with the interpreter rgym runs under, with no container. Entries that name the same recipe are built by one run
of it, so a truth set is made from the same rows as the data it describes.

What a run of a recipe leaves under the data folder (artifacts.data_root()):

    <name>-<digest12>/                      one built artifact, under the digest of its own bytes
    <name>-<digest12>.rgym-artifact.json    its manifest
    <name>-<digest12>.rgym-verified.json    the stamp: every file was hashed when the folder was packed
    <name>-<digest12>.rgym-build.json       its build record (below)
    .staging/build-<id>/                    the recipe's --out while it runs; removed when the run is over
    .build/<recipe key>/                    the recipe's --work, kept so that a second run resumes; `.lock` beside
                                            it is held while one process builds with that recipe

- **When the bytes have the registry's digest,** the folder is the registered artifact: it is moved to the
  registered folder and stamped, and gets no manifest and no record (its manifest is the committed one).
- **Otherwise it is a local build:** an artifact with a digest of its own that stands for the registered name on
  this machine. A score made on it is not the benchmark's, and a run that uses it says so in its record.
- **A build id** (`b-<YYYYMMDD>-<HHMMSS>-<4 hex>`) names one run of a recipe. Every record that run writes carries
  it and the digest of every artifact the run built (`artifacts`), so "the truth of build B" is the folder of the
  digest that B gives for the truth's name.
- **Nothing here removes a local build.** A newer build leaves every older one in place: a run that used one is
  graded, continued and forked on the same bytes, found again by the build id in its record (bound()).
- **Bytes built twice** keep their first folder and record. The later build still lists them in `artifacts`.

The build record:

    {"schema": "rgym/local-build/v1", "artifact": <name>, "registered_digest": <the registry's>, "digest": <its own>,
     "bytes", "files", "build_id", "artifacts": {<name>: <digest>, ...}, "window": {"start", "end"} | null,
     "recipe": <the registry's build.recipe>, "recipe_sha256", "rgym": <version>, "built_wall_iso",
     "report": <the recipe's recipe.json>}

    plan(name, window)          what building `name` runs: the recipe, the artifacts it builds, what it needs
    run(plan) / build(name)     run the recipe, pack what it wrote, register every artifact; -> Result
    builds(root)                every build on this machine, the newest first
    get(build_id), bound(build_id, name)    one build by its id; bound() refuses a build that is gone
    choose(names, start, end)   the build a new run takes for the artifacts of one recipe
    run_entry(build, name)      what a run's record keeps for a data entry that resolved to that build
    check_end(build, name, end) refuses an end outside the build's window
    truth(name, data)           which copy of a truth set grades a run
    command(...)                `rgym data build`
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

import rgym
from rgym import recipe as recipe_mod
from rgym.driver import artifacts, dotenv, terminal
from rgym.driver import registry as registry_mod

__all__ = ["RecipeError", "Plan", "Result", "Built", "Build", "plan", "run", "build", "builds", "get", "bound",
           "choose", "holds", "run_window", "run_entry", "notice", "check_end", "truth", "command",
           "registered", "recipe_file", "stamp", "counted", "SCHEMA", "RECORD_SUFFIX", "NOTHING_BUILT"]

SCHEMA = artifacts.BUILD_SCHEMA             # of a build record; artifacts.locate() reads the records written here
RECORD_SUFFIX = artifacts.BUILD_SUFFIX
STAGING = ".staging"                        # <data folder>/.staging/build-<id>/: a recipe's --out while it runs
WORK = ".build"                             # <data folder>/.build/<recipe key>/: a recipe's --work, kept
LOCAL, REGISTERED = "local build", "registered"     # a data entry's `origin` in a run's record
NOTHING_BUILT = "nothing was built"                 # the last line of a RecipeError for a recipe run that failed
# What to tell the person when a variable a recipe needs is not set; any other variable gets the plain sentence.
NEEDS = {"SEC_USER_AGENT": "the SEC asks every client for a name and a contact address: set "
                           "SEC_USER_AGENT=\"<your name> <your address>\" and run again"}

Say = Callable[[str], None]


class RecipeError(Exception):
    """Why a build, or the use of one, is refused: `lines` are the messages, `code` the command's exit code
    (1 it could not be done, 2 the input is wrong)."""

    def __init__(self, *lines: str, code: int = 1):
        super().__init__("\n".join(lines))
        self.lines, self.code = list(lines), code


def _say(line: str) -> None:
    print(f"rgym: {line}", file=sys.stderr, flush=True)


# ------------------------------------------------------------------ the seam
# Everything this module takes from the registry's loader and from the stamp is in these five functions.

def registered(beside: str | os.PathLike | None = None) -> dict[str, dict[str, Any]]:
    """Every registered artifact by name, over every registry file rgym reads."""
    try:
        return registry_mod.merged(beside=beside)
    except registry_mod.RegistryError as e:
        raise RecipeError(str(e), code=2) from None


def recipe_file(entry: Mapping[str, Any]) -> Path:
    """The recipe script of an entry that has one: `build.recipe` under the entry's content root."""
    try:
        return Path(registry_mod.recipe_path(entry))
    except registry_mod.RegistryError as e:
        raise RecipeError(str(e)) from None


def stamp(directory: Path, manifest: Mapping[str, Any]) -> None:
    """Record that every file of `directory` was hashed against `manifest` (pack() has just hashed them)."""
    artifacts.write_stamp(directory, manifest["digest"])


def counted(directory: Path, manifest: Mapping[str, Any], *, whole: bool = True) -> bool:
    """Whether the stamp beside `directory` counts for `manifest`: every file there now was hashed against it.
    `whole`: the folder holds every file of the manifest (a stamp that keeps no counts vouches only for that)."""
    return artifacts.is_verified(directory, manifest["digest"], whole=whole)


def check(directory: Path, manifest: Mapping[str, Any]) -> list[str]:
    """What keeps `directory` from being the whole artifact of `manifest`, one line per path; empty: nothing."""
    return artifacts.check(directory, manifest)


# ------------------------------------------------------------------- helpers

def recipe_of(entry: Mapping[str, Any]) -> str | None:
    """The entry's `build.recipe`, None for an entry that is not built."""
    b = entry.get("build")
    return b.get("recipe") if isinstance(b, Mapping) and b.get("recipe") else None


def key_of(recipe: str) -> str:
    """A recipe's work-folder name: its path under the content root with dashes, `worlds-<family>-<env>-build-recipe`."""
    return re.sub(r"[^A-Za-z0-9]+", "-", recipe.removesuffix(".py")).strip("-")


def new_id(now: datetime | None = None) -> str:
    """A build id: `b-<YYYYMMDD>-<HHMMSS>-<4 hex>` (UTC)."""
    now = now or datetime.now(timezone.utc)
    return f"b-{now.astimezone(timezone.utc):%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"


def _instant(text: str) -> datetime:
    return recipe_mod.parse_instant(text)


def _span(window: Mapping[str, str] | None) -> str:
    """A window for a message: `2026-03-01 → 2026-03-03` when both ends are midnights, else the instants."""
    if window is None:
        return "the whole span"
    ends = [window["start"], window["end"]]
    if all(e.endswith("T00:00:00Z") for e in ends):
        ends = [e[:10] for e in ends]
    return f"{ends[0]} → {ends[1]}"


def _size(n: int) -> str:
    for unit, factor in (("GB", 10**9), ("MB", 10**6), ("kB", 10**3)):
        if n >= factor / 10:
            return f"{n / factor:.1f} {unit}"
    return f"{n} bytes"


def _who(run_name: str | None) -> tuple[str, str]:
    """How a message names a run: ("run R", "R"), or ("the run", "it") when it has no name to give."""
    return (f"run {run_name}", run_name) if run_name else ("the run", "it")


def _wall(now: datetime | None = None) -> str:
    """A wall time with its microseconds, so that two builds of one second still have an order."""
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def holds(window: Mapping[str, str] | None, start: datetime | None, end: datetime | None) -> bool:
    """Whether a build's window covers [start, end]; a build with no window covers everything, and an end of None
    (or a start of None) is not looked at."""
    if window is None:
        return True
    return (start is None or _instant(window["start"]) <= start) and (end is None or end <= _instant(window["end"]))


def run_window(span_start: datetime, end: datetime) -> tuple[datetime, datetime]:
    """The window of a build that a run starts: from the start of the environment's span to the run's end, rounded
    up to the next UTC midnight. The history the agent can ask for is then the registered artifact's, and only the
    days after the run's end are missing."""
    end = end.astimezone(timezone.utc)
    midnight = end.replace(hour=0, minute=0, second=0, microsecond=0)
    return span_start.astimezone(timezone.utc), midnight if midnight == end else midnight + timedelta(days=1)


# --------------------------------------------------------------------- plan

@dataclass(frozen=True)
class Plan:
    """What building one artifact runs."""
    name: str                               # the artifact asked for
    names: tuple[str, ...]                  # every artifact the same recipe builds, in the registry's order
    digests: Mapping[str, str]              # their registered digests
    recipe: str                             # build.recipe as the registry gives it
    script: Path
    window: tuple[datetime, datetime] | None
    needs: tuple[str, ...]
    source: str                             # build.source of the artifact asked for
    about: Mapping[str, str]                # each artifact of `names` -> "<source> (<time>; <size>)"
    hosted: bool                            # the entry has a published copy too: building is the second route


def _not_built(name: str, entry: Mapping[str, Any]) -> list[str]:
    """Why an entry with no recipe cannot be built, and what to do in its place."""
    if entry.get("remotes"):
        return [f"{name} has no recipe: it is fetched (rgym data fetch {name})"]
    place = f"put its folder in place with rgym debug data link {name} DIR, or set RGYM_DATA_<ENV>_<NAME>"
    if entry.get("availability"):
        return [f"not available: {entry['availability']}", f"to use a copy of your own, {place}"]
    return [f"{name} has no published copy and no recipe: {place}"]


def _about(build: Mapping[str, Any]) -> str:
    """What one entry's `build` says of its artifact: "<source> (<time>; <size>)"."""
    took = "; ".join(str(build[k]) for k in ("time", "size") if build.get(k))
    return str(build.get("source") or "its source") + (f" ({took})" if took else "")


def _script(entry: Mapping[str, Any]) -> Path | None:
    """The entry's recipe script, resolved; None for an entry with no recipe, or with one that is not there."""
    if recipe_of(entry) is None:
        return None
    try:
        return recipe_file(entry).resolve()
    except RecipeError:
        return None


def plan(name: str, *, window: Sequence[str | datetime] | None = None,
         entries: Mapping[str, Mapping[str, Any]] | None = None) -> Plan:
    """What `rgym data build NAME` will run, or the RecipeError that says why it cannot: an unknown name, an entry
    with no recipe, a window for a recipe that takes none, a variable the recipe needs that is not set. `window` is
    two instants with an offset (text or datetimes), the end exclusive."""
    entries = registered() if entries is None else entries
    if name not in entries:
        raise RecipeError(f"{name} is not a registered artifact (rgym data status lists them)", code=2)
    entry = entries[name]
    if entry.get("retired"):
        raise RecipeError(f"{name} was retired on {entry['retired']}: build the artifact that replaced it")
    recipe = recipe_of(entry)
    if recipe is None:
        raise RecipeError(*_not_built(name, entry))
    script = recipe_file(entry).resolve()
    if not script.is_file():
        raise RecipeError(f"the recipe of {name} is not there: {script}")
    b = entry["build"]
    if window is not None:
        if not b.get("window"):
            raise RecipeError(f"the recipe of {name} builds its whole span: run it without --window", code=2)
        try:
            start, end = ((w if isinstance(w, datetime) else _instant(w)).replace(microsecond=0) for w in window)
        except ValueError as e:
            raise RecipeError(f"--window: {e}", code=2) from None
        if not start < end:
            raise RecipeError("--window: START must lie before END", code=2)
        window = (start, end)
    group = [n for n, e in entries.items() if not e.get("retired") and _script(e) == script]
    needs = tuple(dict.fromkeys(v for n in group for v in (entries[n]["build"].get("needs") or ())))
    for var in needs:
        if not dotenv.key(var):
            raise RecipeError(NEEDS.get(var, f"the recipe of {name} needs the variable {var}: set it (in the shell, "
                                             "or in .env of this folder) and run again"))
    return Plan(name=name, names=tuple(group), digests={n: entries[n]["digest"] for n in group}, recipe=recipe,
                script=script, window=window, needs=needs, source=str(b.get("source") or "its source"),
                about={n: _about(entries[n]["build"]) for n in group}, hosted=bool(entry.get("remotes")))


# ---------------------------------------------------------------------- run

@dataclass(frozen=True)
class Built:
    """One artifact a recipe run built, as it now lies under the data folder."""
    name: str
    path: Path
    digest: str
    registered_digest: str
    files: int
    bytes: int
    window: Mapping[str, str] | None
    build_id: str | None                    # the build whose record names the folder; None: the registered artifact

    @property
    def local(self) -> bool:
        return self.digest != self.registered_digest


@dataclass(frozen=True)
class Result:
    build_id: str                           # this run's id
    built: Mapping[str, Built]
    skipped: Mapping[str, str]              # artifact -> why the recipe did not build it


@contextmanager
def _locked(work: Path) -> Iterator[None]:
    """Hold the recipe's lock while it runs: two runs of one recipe would write into one work folder."""
    work.parent.mkdir(parents=True, exist_ok=True)
    with open(work.parent / (work.name + ".lock"), "w") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RecipeError("another rgym process is building with this recipe; wait for it to end") from None
        yield


def _start(p: Plan, out: Path, work: Path, say: Say) -> None:
    """Run the recipe; its progress lines go to `say`, indented. A recipe that does not end with 0 is a
    RecipeError that carries its reason: the lines it marked as such, else its last line."""
    argv = [sys.executable, str(p.script), "--out", str(out), "--work", str(work)]
    argv += [x for n in p.names for x in ("--artifact", n)]
    if p.window is not None:
        argv += ["--window", recipe_mod.iso(p.window[0]), recipe_mod.iso(p.window[1])]
    env = dict(os.environ)
    for var in p.needs:
        env[var] = dotenv.key(var)
    # the recipe imports rgym.recipe from the package this process runs, however that package got on the path:
    # the folder that holds the package goes first on the recipe's module path
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(Path(rgym.__path__[0]).resolve().parent),
                                                       env.get("PYTHONPATH")]))
    env["PYTHONUNBUFFERED"] = "1"
    proc = subprocess.Popen(argv, cwd=work, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            errors="replace")
    reasons: list[str] = []
    last = ""
    try:
        for line in proc.stdout:
            line = line.rstrip()
            if line.startswith(recipe_mod.ERROR_PREFIX):
                reasons.append(line[len(recipe_mod.ERROR_PREFIX):])
            elif line:
                last = line
                say(f"  {line}")
        code = proc.wait()
    except KeyboardInterrupt:
        if proc.poll() is None:                         # the terminal's Ctrl-C reached it too; make sure of it
            proc.send_signal(signal.SIGINT)
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        raise
    finally:
        proc.stdout.close()
    if code == 0:
        return
    if code == 3:
        why = "; ".join(reasons) or last or "no reason given"
        lines = [f"{p.source} no longer serves the rows this recipe needs ({why}); the artifact cannot be built "
                 "from it now"]
    elif reasons:
        lines = reasons
    else:                                               # no reason marked as one: its last line is shown above
        what = {2: "wrong arguments, or a variable it needs is not set",
                4: "its source cannot be reached or refuses this machine"}.get(code, "it failed")
        lines = [f"the recipe {p.recipe} ended with exit {code}: {what}"]
    raise RecipeError(*lines, NOTHING_BUILT)


def _report(out: Path, p: Plan) -> dict[str, Any]:
    """The recipe's recipe.json, checked: every artifact asked for is built or skipped, and every built one has
    its folder."""
    try:
        report = json.loads((out / recipe_mod.REPORT).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        raise RecipeError(f"the recipe {p.recipe} ended without a readable {recipe_mod.REPORT}",
                          NOTHING_BUILT) from None
    problems = []
    built = report.get("built") if isinstance(report, dict) else None
    skipped = report.get("skipped") if isinstance(report, dict) else None
    if not isinstance(report, dict) or report.get("schema") != recipe_mod.SCHEMA:
        problems.append(f"its schema is not {recipe_mod.SCHEMA}")
    if not isinstance(built, dict) or not isinstance(skipped, dict):
        problems.append("built and skipped must be mappings")
    else:
        for name in sorted({*built, *skipped} - set(p.names)):
            problems.append(f"{name} was not asked for")
        for name in p.names:
            if (name in built) == (name in skipped):
                problems.append(f"{name} must be either built or skipped")
        for name, row in built.items():
            window = row.get("window") if isinstance(row, dict) else "?"
            if not isinstance(row, dict) or not (window is None or isinstance(window, dict)
                                                 and set(window) == {"start", "end"}):
                problems.append(f"built.{name} is not {{window, rows}}")
            elif not (out / name).is_dir():
                problems.append(f"{name} is reported as built and has no folder")
    if problems:
        raise RecipeError(f"the recipe {p.recipe} wrote a {recipe_mod.REPORT} that cannot be used: "
                          + "; ".join(problems), NOTHING_BUILT)
    return report


def _write_json(path: Path, value: Any) -> None:
    part = path.with_name(path.name + ".part")
    part.write_text(json.dumps(value, indent=1) + "\n", encoding="utf-8")
    os.replace(part, path)


def _record_path(folder: Path) -> Path:
    return folder.parent / (folder.name + RECORD_SUFFIX)


def _manifest_path(folder: Path) -> Path:
    return folder.parent / (folder.name + artifacts.MANIFEST_SUFFIX)


def _read_record(path: Path) -> dict[str, Any] | None:
    """A build record, None when the file is absent or is not one."""
    try:
        rec = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    ok = (isinstance(rec, dict) and rec.get("schema") == SCHEMA and isinstance(rec.get("artifact"), str)
          and isinstance(rec.get("digest"), str) and isinstance(rec.get("build_id"), str)
          and isinstance(rec.get("artifacts"), dict) and isinstance(rec.get("built_wall_iso"), str))
    return rec if ok else None


def _fill(src: Path, dest: Path, m: Mapping[str, Any]) -> None:
    """Move into a registered folder that is partly present (a fetch that stopped) the files it lacks. Each one was
    hashed into the registry's digest by the pack, so the folder only gains files that match its manifest; the stamp
    is written again only when it counted before, since only then were the files already there hashed too, and is
    removed otherwise, so that a stamp that keeps no counts cannot vouch for the folder once it is whole."""
    was_counted = counted(dest, m, whole=all((dest / row["path"]).is_file() for row in m["files"]))
    added = 0
    for row in m["files"]:
        target = dest / row["path"]
        if target.exists() or target.is_symlink():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        os.replace(src / row["path"], target)
        added += 1
    if added and was_counted:
        stamp(dest, m)
    elif added:
        artifacts.clear_stamp(dest)


def _register(p: Plan, out: Path, report: Mapping[str, Any], *, root: Path, build_id: str,
              now: datetime | None) -> Result:
    """Pack every folder the recipe built and move it under the data folder: as the registered artifact when its
    digest is the registry's, else as a local build with its manifest, its stamp and its record."""
    now = now or datetime.now(timezone.utc)
    manifests: dict[str, dict[str, Any]] = {}
    for name in p.names:
        if name not in report["built"]:
            continue
        try:
            m = artifacts.pack(out / name, note=f"local build, {now:%Y-%m-%d}")
        except artifacts.ArtifactError as e:
            raise RecipeError(f"{name}: what the recipe wrote cannot be packed: {e}", NOTHING_BUILT) from None
        if not m["files"]:
            raise RecipeError(f"{name}: the recipe reported it as built and wrote no file", NOTHING_BUILT)
        manifests[name] = m
    digests = {name: m["digest"] for name, m in manifests.items()}
    script_sha256, built_wall = hashlib.sha256(p.script.read_bytes()).hexdigest(), _wall(now)
    built: dict[str, Built] = {}
    for name, m in manifests.items():
        dest = root / artifacts.dir_name(name, m["digest"])
        window = report["built"][name].get("window")
        made = dict(name=name, path=dest, digest=m["digest"], registered_digest=p.digests[name], files=m["count"],
                    bytes=m["bytes"], window=window)
        if m["digest"] == p.digests[name]:              # the registry's bytes: the registered artifact itself
            if dest.is_symlink():                       # laid by `rgym debug data link`: rgym never writes into it
                if not dest.is_dir():
                    raise RecipeError(f"{dest} is a link to a folder that is not there: remove it and build again")
                lacking = check(dest, m)
                if lacking:
                    raise RecipeError(f"{dest} is a link to a folder rgym does not write into, and that folder is "
                                      f"not the whole of {name}:", *(f"  {line}" for line in lacking[:5]),
                                      "add the missing files there, or remove the link "
                                      f"(rgym debug data unlink {name}) and build again")
            elif dest.is_dir():                         # partly present: it gains the files it lacks
                _fill(out / name, dest, m)
            else:
                os.replace(out / name, dest)
                stamp(dest, m)
            built[name] = Built(**made, build_id=None)
            continue
        earlier = _read_record(_record_path(dest)) if dest.is_dir() else None
        if earlier is not None:                         # the same bytes as an earlier build: its folder stays
            built[name] = Built(**made, build_id=earlier["build_id"])
            continue
        if dest.exists():                               # a folder with no record: a registration that was stopped
            shutil.rmtree(dest)
        os.replace(out / name, dest)
        artifacts.write_manifest(_manifest_path(dest), m)
        stamp(dest, m)
        _write_json(_record_path(dest), {                # last: the record is what makes the folder a build
            "schema": SCHEMA, "artifact": name, "registered_digest": p.digests[name], "digest": m["digest"],
            "bytes": m["bytes"], "files": m["count"], "build_id": build_id, "artifacts": digests, "window": window,
            "recipe": p.recipe, "recipe_sha256": script_sha256, "rgym": recipe_mod.version(),
            "built_wall_iso": built_wall, "report": report})
        built[name] = Built(**made, build_id=build_id)
    return Result(build_id=build_id, built=built, skipped=dict(report["skipped"]))


def run(p: Plan, *, root: Path | None = None, clean: bool = False, say: Say = _say,
        now: datetime | None = None) -> Result:
    """Run the recipe of `p` into a staging folder under the data folder `root`, then pack and register what it
    built. `clean` empties the recipe's work folder first. RecipeError when the recipe fails or its report cannot
    be used; nothing is registered then, and the work folder stays for the next run."""
    root = artifacts.data_root() if root is None else Path(root)
    build_id = new_id(now)
    work = root / WORK / key_of(p.recipe)
    out = root / STAGING / f"build-{build_id}"
    with _locked(work):
        if clean:
            shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True, exist_ok=True)
        out.mkdir(parents=True)
        try:
            _start(p, out.resolve(), work.resolve(), say)
            return _register(p, out, _report(out, p), root=root, build_id=build_id, now=now)
        finally:
            shutil.rmtree(out, ignore_errors=True)


def build(name: str, *, window: Sequence[str | datetime] | None = None, clean: bool = False,
          root: Path | None = None, entries: Mapping[str, Mapping[str, Any]] | None = None, say: Say = _say,
          now: datetime | None = None) -> Result:
    """plan() and run(): build `name` and everything its recipe builds with it."""
    return run(plan(name, window=window, entries=entries), root=root, clean=clean, say=say, now=now)


# ------------------------------------------------------- builds on this machine

@dataclass(frozen=True)
class Build:
    """One run of a recipe, as its records under the data folder describe it."""
    id: str
    built_wall_iso: str
    recipe: str
    recipe_sha256: str
    artifacts: Mapping[str, str]            # artifact -> digest, for every artifact that run built
    report: Mapping[str, Any] = field(repr=False)
    root: Path = field(repr=False)

    def path(self, name: str) -> Path:
        return self.root / artifacts.dir_name(name, self.artifacts[name])

    def has(self, name: str) -> bool:
        """Whether this build made `name` and the folder is on this machine."""
        return name in self.artifacts and self.path(name).is_dir()

    def window(self, name: str) -> Mapping[str, str] | None:
        """What this build's `name` covers; None: its whole span."""
        row = (self.report.get("built") or {}).get(name) or {}
        return row.get("window")

    def record(self, name: str) -> dict[str, Any] | None:
        """The record beside the folder of `name`; None when the bytes are the registered artifact's."""
        return _read_record(_record_path(self.path(name)))

    def manifest(self, name: str) -> Path:
        """The manifest a local build's folder is checked against: its own, beside it."""
        return _manifest_path(self.path(name))


def builds(root: Path | None = None) -> list[Build]:
    """Every build that has an artifact on this machine, the newest first. A record whose folder is gone does not
    count."""
    root = artifacts.data_root() if root is None else Path(root)
    found: dict[str, Build] = {}
    for p in sorted(root.glob("*" + RECORD_SUFFIX)) if root.is_dir() else []:
        rec = _read_record(p)
        if rec is None or p.name != artifacts.dir_name(rec["artifact"], rec["digest"]) + RECORD_SUFFIX \
                or not (root / p.name[:-len(RECORD_SUFFIX)]).is_dir():
            continue
        found.setdefault(rec["build_id"], Build(id=rec["build_id"], built_wall_iso=rec["built_wall_iso"],
                                                recipe=str(rec.get("recipe") or ""),
                                                recipe_sha256=str(rec.get("recipe_sha256") or ""),
                                                artifacts=dict(rec["artifacts"]), report=rec.get("report") or {},
                                                root=root))
    return sorted(found.values(), key=lambda b: (b.built_wall_iso, b.id), reverse=True)


def get(build_id: str, *, root: Path | None = None) -> Build | None:
    """The build with this id, None when no record of it is on this machine."""
    return next((b for b in builds(root) if b.id == build_id), None)


def bound(build_id: str, name: str, *, root: Path | None = None, run_name: str | None = None) -> Build:
    """The build a run recorded for the artifact `name`. A later command (grade, continue, fork) takes this one and
    never a newer build; when its folder is gone the command is refused."""
    b = get(build_id, root=root)
    if b is None or not b.has(name):
        long, short = _who(run_name)
        raise RecipeError(f"the local build {build_id} that {long} used is no longer on this machine; another build "
                          f"has other bytes, so {short} cannot be graded or continued on it")
    return b


def choose(names: Iterable[str], *, start: datetime | None = None, end: datetime | None = None,
           root: Path | None = None) -> Build | None:
    """The build a new run takes for `names`, the artifacts of one recipe that are not on this machine as
    registered copies: the newest build that holds all of them, each with a window that covers the run's, from
    `start` to `end`. One build for all of them, so a run's local data never mixes two runs of a recipe. None: no
    build qualifies."""
    names = list(names)
    for b in builds(root):
        if all(b.has(n) and holds(b.window(n), start, end) for n in names):
            return b
    return None


def run_entry(b: Build, name: str) -> dict[str, Any]:
    """What a run's record keeps for a data entry that resolved to `name` of build `b`: the folder, the digest of
    the manifest it is checked against, where the bytes come from, and the build."""
    rec = b.record(name)
    if rec is None:                                     # the recipe's bytes were the registered artifact's
        return {"path": str(b.path(name)), "artifact": name, "digest": b.artifacts[name], "resolved": "root",
                "origin": REGISTERED, "build": None}
    return {"path": str(b.path(name)), "artifact": name, "digest": b.artifacts[name],
            "registered_digest": rec["registered_digest"], "resolved": "local-build", "origin": LOCAL,
            "build": {"id": b.id, "window": b.window(name), "recipe": b.recipe, "recipe_sha256": b.recipe_sha256,
                      "built_wall_iso": b.built_wall_iso}}


def notice(label: str, entry: Mapping[str, Any]) -> str:
    """The line a run prints for a data entry that is a local build (`entry` is run_entry()'s)."""
    built = entry["build"]["built_wall_iso"][:10]
    return (f"{label} is a local build (digest {entry['digest'][:12]}, built {built}): scores on local builds are "
            "not the benchmark's")


def check_end(b: Build, name: str, end: datetime, *, run_name: str | None = None,
              label: str | None = None) -> None:
    """Refuse an end that lies outside the window of the build a run uses: the days after it were never built, and
    another build has other bytes than the ones the run has seen. `label` is the data entry, `<env>.<entry>`."""
    window = b.window(name)
    if not holds(window, None, end):
        long, short = _who(run_name)
        raise RecipeError(f"{long} uses a local build of {label or name} that covers {_span(window)}; an end of "
                          f"{recipe_mod.iso(end)} lies outside it. Another build has other bytes than the ones "
                          f"{short} has seen: start a new run for the longer window")


def truth(name: str, *, data: Mapping[str, Mapping[str, Any]], entries: Mapping[str, Mapping[str, Any]],
          root: Path | None = None, have_registered: bool = True, run_name: str | None = None) -> dict[str, Any]:
    """Which copy of the truth set `name` grades a run. A truth set describes the rows it was built from, so:

    - no data entry of the run is a local build whose recipe run also made the truth (or was asked for it and
      skipped it): the registered copy. `{"origin": "registered"}`: the caller finds or fetches it. When the
      caller says it can do neither (`have_registered` false) and a local build of the truth is here, that is
      refused: it describes other rows;
    - some are such local builds, all of one build: that build's truth, whatever the other entries are;
    - local builds of two builds: refused;
    - the build, or its truth, is no longer on this machine: refused.

    Which builds count is read from the run's record and from the builds' own records on this machine, so a
    registry that has changed since the run was made (a recipe that moved, a truth that got a published copy)
    never moves a run on local data to the registered truth: a build counts when its own record lists the truth
    among what it built or skipped, or when the recipe the run recorded for it is the one the registry gives the
    truth now. A recorded build of which nothing is left here cannot be asked what it built: unless another build
    of the record made the truth, that is refused too.

    `data` is the `data` mapping of the run's record (run_entry() wrote its local entries). Returns run_entry() of
    the truth, or `{"origin": "registered"}`."""
    root = artifacts.data_root() if root is None else Path(root)
    recipe = recipe_of(entries.get(name) or {})
    here = {b.id: b for b in builds(root)}
    used: dict[str, str] = {}                           # build id -> the recipe the run recorded for it
    gone: list[str] = []
    for d in data.values():
        rec = d.get("build") if d.get("origin") == LOCAL else None
        if not isinstance(rec, Mapping) or not rec.get("id"):
            continue
        made = here.get(rec["id"])
        named = recipe is not None and rec.get("recipe") == recipe
        if made is None and not named:
            gone.append(rec["id"])
        elif named or name in made.artifacts or name in (made.report.get("skipped") or {}):
            used[rec["id"]] = str(rec.get("recipe") or (made.recipe if made is not None else recipe))
    if not used and gone:
        long, short = _who(run_name)
        raise RecipeError(f"{name}: the local build {gone[0]} that {long} used is no longer on this machine, so "
                          f"whether it made this truth cannot be read; {short} cannot be graded without it")
    if not used:
        if not have_registered and any(b.has(name) and b.record(name) is not None for b in here.values()):
            raise RecipeError(f"{name}: the run's data is the registered copy; a locally built truth does not "
                              "describe it")
        return {"origin": REGISTERED}
    if len(used) > 1:
        ids = sorted(used)
        raise RecipeError(f"{name}: the run's data comes from two builds of {used[ids[0]]} ({' and '.join(ids)})")
    [build_id] = used
    b = here.get(build_id)
    if b is not None and name not in b.artifacts:
        why = (b.report.get("skipped") or {}).get(name)
        raise RecipeError(f"{name}: the build {b.id} of the run's data did not build it"
                          + (f" ({why})" if why else ""))
    return run_entry(bound(build_id, name, root=root, run_name=run_name), name)


# ------------------------------------------------------------------ command

def command(name: str, *, window: Sequence[str] | None = None, clean: bool = False, yes: bool = False) -> int:
    """`rgym data build NAME [--window START END] [--clean] [--yes]`: say what will be built, from where, how long
    it takes and how much it downloads, for NAME and for every artifact the same run of the recipe builds; ask; run
    the recipe; print one line for each artifact. Exit 0 when NAME was built, 1 when it failed or the recipe skipped
    it, 2 for a wrong name or flag, 130 on Ctrl-C."""
    try:
        p = plan(name, window=window)
    except RecipeError as e:
        for line in e.lines:
            _say(line)
        return e.code
    _say(f"{name} is built from {p.about[name]}")
    if p.hosted:
        _say(f"{name} has a published copy too (rgym data fetch {name}); a build with other bytes is a local "
             "build, and scores on local builds are not the benchmark's")
    if len(p.names) > 1:                                # each with its own source, time and size: a truth set that
        _say("the same run of the recipe builds:")      # takes seconds may come with data that takes hours
        for other in p.names:
            if other != name:
                _say(f"  {other}, from {p.about[other]}")
    if p.window is not None:
        _say(f"window {recipe_mod.iso(p.window[0])} → {recipe_mod.iso(p.window[1])}")
    try:
        if not yes:
            answer = terminal.ask("build it now?")
            if answer is None:
                again = " ".join(["rgym data build", name, *(["--window", *window] if window else []),
                                  *(["--clean"] if clean else []), "--yes"])
                _say(f"building asks first, and this is not a terminal: run again with --yes: {again}")
                return 2
            if not answer:
                _say("nothing was built")
                return 1
        result = run(p, clean=clean)
    except KeyboardInterrupt:
        _say("stopped; run the same command again to resume")
        return 130
    except RecipeError as e:
        for line in e.lines:
            _say(line)
        return e.code
    except OSError as e:
        _say(f"{e}; what was built before it stays")
        return 1
    for b in result.built.values():
        if not b.local:
            kind = "the registered artifact"
        elif b.build_id != result.build_id:
            kind = f"a local build; the same bytes as build {b.build_id}"
        else:
            kind = f"a local build; the registered artifact is {b.registered_digest[:12]}"
        _say(f"built {b.name}: {b.files} file{'' if b.files == 1 else 's'}, {_size(b.bytes)}, {_span(b.window)}, "
             f"digest {b.digest[:12]} ({kind})")
    for skipped, why in result.skipped.items():
        _say(f"skipped {skipped}: {why}")
    if name not in result.built:
        return 1
    print(result.built[name].path)
    return 0
