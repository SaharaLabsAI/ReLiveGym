"""`rgym grade`: a task's grader run on one checkpoint, with its truth artifacts and the budget field.

    grade(ep, checkpoint, *, build, keep_artifacts, yes, consent, out)
                                                                  -> reward.json, the whole grade of a checkpoint
    assemble_artifacts(run_dir, exp, ck_record, dest, truth)      -> grade.json, the inputs under dest
    resolve_truth(task_dir, grader=…, record=…)                   -> the truth artifacts of the data file, checked
    fetch_truth(grader, record, yes=…)                            -> the list, the question and the fetch of the truth
    truth_entries(grader, e)                                      -> the entries of a data file of schema rgym/grader/v1
    run_container(image, artifacts, verifier_dir, log_path, binds) -> the grader's exit code
    task_dir(exp), grader_of(exp), has_grader(exp), grader_image(task)

A grader is task content, in the folder the task's loader names (`World.grader`, a rgym.manifest.Grader):
`<task>/grader/` beside the task.yaml, unless `grader.path` names another folder. Its `Dockerfile` is built as
`rgym-grader-<task>:dev` and run as a separate container with no network,
one checkpoint's artifacts read-only at `/artifacts` and `/logs/verifier`
to write `reward.json` to. The driver assembles those artifacts under
`runs/<episode>/grades/<ck>/artifacts/` (the checkpoint's environment
state, the journal), runs the image with its output in `grader.log`, and appends the result to
`scores.jsonl`. This module knows no task: what a grader reads about
its world is in the task's files.

After a grade, `artifacts/` keeps `grade.json` and drops the copies of state, workspace, journal and clock and the
truth mountpoints, unless `keep_artifacts`.

Truth: the grader's data file (`grader.yaml` in the grader's folder, schema rgym/grader/v1) declares
`data: [{name, mount?, artifact, manifest}]` as an env.yaml does (the manifest relative to the file's folder), or
`{name, mount?, env, data}`: the data entry `data` of an environment of the run's world (the first of `env`, a list
of candidates, that the world has). Each is bound read-only at `mount` (default `/artifacts/truth/<name>`), and
grade.json records `truth: {<name>: {path, digest, mount, origin}}`, with `days` for an entry of the `env` and
`data` form. Truth is bound, not copied: a bind inside the read-only `/artifacts` needs its mountpoint on the host
side, so the assembly makes the empty `truth/<...>` directory under the artifacts and the grade drops it with the
copies; a mount elsewhere under `/artifacts`, under `/logs` or `/tmp`, or inside another entry's mount is refused.

- **An entry of the `env` and `data` form is what the run was given,** read from the run's record (episode.json
  `data`, src/rgym/driver/rundata.py `record_of`) and resolved nowhere else: the recorded folder, checked against
  the manifest with the recorded digest (the committed one, or a local build's own) for the files of the recorded
  days (rundata.recorded_files). An override variable set or unset since, a registry that changed, a newer local
  build: none of them moves the grade to other bytes. `days` is the recorded `selection.parts`, the object the
  environment got in `RGYM_DATA_<NAME>_DAYS`, so the grader reads exactly the days the environment served; null
  when the run had the whole artifact. A file of those days that is gone refuses the grade, and so does a recorded
  folder that has become a link since. A folder whose record says `verified` and whose stamp no longer counts is
  graded, with a warning in grade.json (rundata.stamp_lost).
- **An entry of the artifact form** must be a registry entry of the grader's audience whose manifest is the
  committed one. Which copy grades the run follows from the run's record and the builds on this machine
  (recipes.truth), not from the registry's recipes as they are now: when an entry of the run is a local build
  whose recipe run made the truth too, the truth that same build made, found by the build id the record keeps,
  and nothing else (a build that is gone, two builds, or a build that did not make the truth refuse the grade);
  otherwise the registered copy, found as a run finds data (the override `RGYM_DATA_GRADER_<NAME>`, else
  `<data folder>/<artifact>-<digest12>`, a folder or a link), never a local build. Either is checked as a whole
  artifact.
- **Truth that is not on this machine and has a published copy is fetched at the grade,** after one list and one
  question, as before a run: `yes` (`rgym grade --yes`) answers it. The runner's own grade at the window's end
  (`consent`) is also answered by the run's record, when the list that was agreed to before the run held that
  truth (`data_consent`): that is how it fetches without asking. `rgym grade` by hand always asks. With no
  terminal and no yes the grade is refused with the command to run. A truth with no published copy is not built
  at the grade: a truth built now would describe other rows than the ones the run was given, unless it is a local
  build's own, which the run's build made before the run started.

The override variable of a truth entry is the one an environment named `grader` would get for a data entry of the
same name, so a grade refuses that collision rather than let one `.env` line steer two artifacts.

Local builds: a run whose record names a local build is graded, and marked: grade.json has `data_local_build`, a
row of `scores.jsonl` has `"data": "local build"`, and the score line says that the score is not a benchmark score.

Budget: grade.json's `budget: {<route id>: {exhausted_at_iso,
reason}}` gives, for every model route of the run, the virtual time
of the earliest gate ledger `http` row with `outcome: budget_exhausted` and
its `detail` (null when the budget never ran out), so a grader can tell
"money out" from "task failed". A ledger that cannot be read gives null for
every route and a warning.

Process checks: grade.json's
`process: {refused: {<host>: {<stage>:<reason>: n}}, nxdomain: {<name>: n}}`
counts, up to the checkpoint's virtual time, the gate ledger's `refused`
rows (by host, the queried name for a DNS refusal) and its `dns` rows
answered NXDOMAIN, so a grader can report attempts at the open web. Both
are empty when nothing tried; `process` is null without a readable ledger
(the budget's warning says so).

Forks:
grade.json's `fork` is null for a run that is no fork, else `{parent,
checkpoint, t_ms, t_iso}` from episode.json's `parent` (the virtual time the
fork starts from), and `lineage` lists every ancestor `{episode, checkpoint,
t_ms}`, the root first ([] for a run that is no fork). grade.json's window
starts at the run's window start (for a fork, the root's start): what to report
is the task's choice.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Callable, Iterable, Mapping, TextIO

import yaml

from rgym import manifest as manifest_mod
from rgym.driver import artifacts as artifacts_mod
from rgym.driver import checkpoint as checkpoint_mod
from rgym.driver import datafetch, images, recipes, remotes, rundata
from rgym.driver import registry as registry_mod

if TYPE_CHECKING:
    from rgym.driver.episode import Episode

__all__ = ["grade", "assemble_artifacts", "resolve_truth", "fetch_truth", "truth_entries", "run_container", "task_dir", "grader_of",
           "has_grader", "grader_image", "GradeError", "TRUTH_MOUNT"]

GRADER_FILE_KEYS = ("schema", "data")                  # a data file of schema rgym/grader/v1
COPIES = ("state", "workspace", "journal", "clock")   # rebuilt from the run directory at every grade
LOG_TAIL = 20
ARTIFACTS = "/artifacts"                               # where the assembled artifacts are bound, read-only
TRUTH_MOUNT = f"{ARTIFACTS}/truth"                     # the default mount of a truth artifact: <this>/<name>
TRUTH_DIR = "truth"                                    # under the assembled artifacts: the truth mountpoints
REBUILT = COPIES + (TRUTH_DIR,)                        # made at every assembly, dropped after the grade
LEDGER_DIR = Path("artifacts") / "ledger"              # under the run directory: the gate's ledger*.jsonl
_ENTRY_KEYS = ("name", "mount", "artifact", "manifest", "env", "data")
_RE_MOUNT = re.compile(r"^(/[A-Za-z0-9_-][A-Za-z0-9._-]*)+$")
_OWN_BINDS = (ARTIFACTS, "/logs", "/tmp")             # the grader's own binds: no truth under them but TRUTH_MOUNT


class GradeError(RuntimeError):
    """A failure `rgym grade` reports as is; `exit_code` is the verb's (2: the task has no grader; the grader's own
    code when it failed)."""

    def __init__(self, message: str, exit_code: int = 1):
        super().__init__(message)
        self.exit_code = exit_code


def _wall_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc_iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(s: str) -> datetime:
    t = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return t if t.tzinfo is not None else t.replace(tzinfo=timezone.utc)


def _ms(t: datetime) -> int:
    return int(round(t.timestamp() * 1000))


def _read_json(p: Path) -> dict | None:
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def _read_reward(p: Path) -> dict | None:
    """The JSON object a grader wrote to `p`; None when nothing is there or it is no JSON object. A grader is a
    task's code, and the folder it writes is a folder of the host: `p` is read only when it is a regular file
    itself. A link (to any other file of the host), a pipe or a folder in its place is a GradeError, and is never
    opened for its content."""
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as err:                      # a link is not followed: the open fails
        raise GradeError(f"the grader's {p.name} is not a regular file ({p}: {err.strerror})") from None
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise GradeError(f"the grader's {p.name} is not a regular file ({p})")
        try:
            obj = json.loads(f.read().decode("utf-8"))
        except ValueError:
            return None
    return obj if isinstance(obj, dict) else None


def _tail(p: Path, n: int = LOG_TAIL) -> str:
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(lines[-n:])


# ------------------------------------------------------------------ the task
def task_dir(exp) -> Path:
    """The task's folder: the parent of the file that declares the world (`<task>/task.yaml`)."""
    path = getattr(getattr(exp, "world", None), "path", None)
    if path is None:
        raise GradeError("the world is inline: no task directory, so no grader", exit_code=2)
    return Path(path).parent


def grader_of(exp) -> manifest_mod.Grader | None:
    """The task's grader, as the loader that read the task found it (World.grader): the folder `grader/` of the
    task, or the one `grader.path` names; None for a task that has none, and for a world with no task."""
    return getattr(getattr(exp, "world", None), "grader", None)


def has_grader(exp) -> bool:
    """Whether the task ships a grader: its grader's folder holds a Dockerfile (never raises: the runner asks at
    the end)."""
    g = grader_of(exp)
    return g is not None and g.dockerfile.is_file()


def grader_image(task: str) -> str:
    """The grader's tag; `task` is the task's tag name (World.task)."""
    return f"rgym-grader-{task}:dev"


# ----------------------------------------------------------------- the truth
def _under(path: str, base: str) -> bool:
    """Whether the container path `path` is `base` or below it."""
    return path == base or path.startswith(base + "/")


def _mount_problem(mount: Any, taken: Iterable[str]) -> str | None:
    """Why `mount` cannot hold a truth: not an absolute path; inside one of the grader's own binds
    (under `/artifacts` only below TRUTH_MOUNT, where the assembly makes the mountpoint); or the same
    as, inside or around a mount already `taken` (a bind nested in a read-only bind has no
    mountpoint, and one around another hides it)."""
    if not isinstance(mount, str) or not _RE_MOUNT.fullmatch(mount):
        return f"{mount!r} must be an absolute path (default {TRUTH_MOUNT}/<name>)"
    if any(_under(mount, b) for b in _OWN_BINDS) and not mount.startswith(TRUTH_MOUNT + "/"):
        return (f"{mount!r} is inside the grader's own binds ({', '.join(_OWN_BINDS)}): under {ARTIFACTS} "
                f"only {TRUTH_MOUNT}/<...> can hold a truth")
    for other in taken:
        if _under(mount, other) or _under(other, mount):
            return f"{mount!r} is, or nests with, another entry's mount {other!r}"
    return None


def truth_entries(grader: manifest_mod.Grader, e: "manifest_mod._Errors", *,
                  environments: Mapping[str, Iterable[str]] | None = None) -> list[dict[str, Any]]:
    """The `data` entries of a grader's data file of schema rgym/grader/v1 (`<grader>/grader.yaml`), each
    `{name, mount, artifact, manifest}` or `{name, mount, env, data}` with its defaults filled in: the mount
    TRUTH_MOUNT/<name>, and the manifest `<artifact>.rgym-artifact.json` beside the file. [] without the file.
    Every problem goes to `e`, the collector of that file, with its place. `environments` maps each environment
    of the task's world to the names of its data entries: with it, an entry that names an environment's data
    (`env`, one name or a list of candidates, and `data`) must name data that one of them has."""
    p = grader.data_file
    if not p.is_file():
        return []
    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as err:
        e.add("", f"cannot be read: {err}")
        return []
    if not manifest_mod._schema(raw, "grader", e):
        return []
    m = manifest_mod._mapping(raw, "", GRADER_FILE_KEYS, e)
    data = m.get("data") or []
    if not isinstance(data, list):
        e.add("data", "must be a list of {name, mount, artifact, manifest} or {name, mount, env, data}")
        return []
    out: list[dict[str, Any]] = []
    for i, raw_entry in enumerate(data):
        ew, n = f"data[{i}]", len(e.items)
        entry = manifest_mod._mapping(raw_entry, ew, _ENTRY_KEYS, e)
        if entry is None:
            continue
        name = manifest_mod._str(entry, "name", ew, e, regex=manifest_mod.RE_DATA_NAME, default=None)
        if name is not None and any(x["name"] == name for x in out):
            e.add(f"{ew}.name", f"{name!r} is declared twice")
        mount = entry.get("mount", f"{TRUTH_MOUNT}/{name}")
        problem = _mount_problem(mount, (x["mount"] for x in out))
        if problem and ("mount" in entry or name is not None):
            e.add(f"{ew}.mount", problem)
        if "env" in entry or "data" in entry:           # the data an environment of the run's world served
            env = [entry.get("env")] if isinstance(entry.get("env"), str) else entry.get("env")
            of = manifest_mod._str(entry, "data", ew, e, regex=manifest_mod.RE_DATA_NAME, default=None)
            if not isinstance(env, list) or not env or not all(isinstance(x, str) and x for x in env):
                e.add(f"{ew}.env", "must name an environment of the task's world, or list the candidates")
            elif environments is not None and of is not None and not any(of in environments.get(x, ()) for x in env):
                e.add(f"{ew}.data", f"no data entry {of} in the task's environment(s) {', '.join(env)}")
            if "artifact" in entry or "manifest" in entry:
                e.add(ew, "env and data, or artifact and manifest: two ways to name one truth; give one")
            if len(e.items) == n:
                out.append({"name": name, "mount": mount, "env": env, "data": of})
            continue
        artifact = manifest_mod._str(entry, "artifact", ew, e, regex=registry_mod.RE_NAME, default=None)
        manifest = entry.get("manifest", f"{artifact}{artifacts_mod.MANIFEST_SUFFIX}")
        if not (isinstance(manifest, str) and manifest and not Path(manifest).is_absolute()
                and ".." not in Path(manifest).parts):
            e.add(f"{ew}.manifest", "must be a file path relative to the grader's folder")
        elif artifact is not None and not (grader.dir / manifest).is_file():
            e.add(f"{ew}.manifest" if "manifest" in entry else f"{ew}.artifact",
                  ("" if "manifest" in entry else "its manifest ")
                  + manifest_mod._not_there(manifest, grader.dir / manifest, grader.dir, "file")
                  + "; write it with `rgym data pack`" + ("" if "manifest" in entry else ", or name the manifest"))
        if len(e.items) == n:
            out.append({"name": name, "mount": mount, "artifact": artifact, "manifest": manifest})
    return out


def _truth_spec(grader: manifest_mod.Grader) -> list[dict[str, str]]:
    """The grader's data file: its `data:` entries (truth_entries), each `{name, mount, artifact, manifest}` or
    `{name, mount, env, data}`, with the default mount filled in; [] without the file. One GradeError names
    every problem."""
    p = grader.data_file
    if not p.is_file():
        return []
    e = manifest_mod._Errors(p)
    out = truth_entries(grader, e)
    if e.items:
        raise GradeError(str(manifest_mod.ManifestError(e.items)))
    return out


def _registered(name: str, artifact: str, mpath: Path, m: Mapping[str, Any],
                audience: str | None = None) -> dict[str, Any]:
    """`artifact` is an entry of a registry (those read from the manifest's folder: rgym.driver.registry.files)
    and the manifest `m` (at `mpath`) is that
    entry's (digest, bytes, count), as the world loader checks an env.yaml entry at load time; a
    GradeError names the missing entry or the manifest that is not the registry's, so a repacked
    truth or a stale registry line is reported here, not as a missing artifact. `audience` "grader": the entry
    must also be a grader's truth (an entry of the artifact form may not name an environment's data). Returns the
    registry entry."""
    try:
        entry = registry_mod.lookup(artifact, beside=mpath.parent)
    except registry_mod.RegistryError as e:
        raise GradeError(f"truth {name}: {e}") from None
    problems = registry_mod.check(entry, m, audience=audience)
    if problems:
        raise GradeError(f"truth {name}: the manifest {mpath} is not the registry's ({entry.file}) "
                         f"under {artifact}:\n  - " + "\n  - ".join(problems)
                         + "\n  (a rebuilt truth is a new name and a registry line: `rgym data push`)")
    return entry


def _origin(rec: Mapping[str, Any]) -> str:
    """Where the bytes of a recorded data entry come from: its `origin`, or for a record written before runs kept
    one, what its other keys say."""
    if rec.get("origin"):
        return str(rec["origin"])
    if rec.get("resolved") == "local-build":
        return recipes.LOCAL
    return recipes.REGISTERED if rec.get("artifact") else rundata.UNREGISTERED


def _env_truth(entry: Mapping[str, Any], data_vars: Iterable[tuple[str, str, Mapping[str, Any]]],
               env_dirs: Mapping[str, Path], spec: str, *,
               record: Mapping[str, Mapping[str, Any]] | None = None,
               fetch: Mapping[str, Mapping[str, Any] | None] | None = None, left_out: Iterable[str] = (),
               run_name: str | None = None, notes: list[str] | None = None) -> dict[str, Any]:
    """An entry `{name, mount, env, data}`: the data entry `data` of the first environment of `env` (a list of
    candidates: a task's smoke and full worlds name different environments) that the run's world has, as the run
    was given it. `record` is the run's data record (episode.json `data`); the entry is read from it and from
    nothing else (rundata.recorded_files): its folder, the manifest with its digest, the files of its days, by
    the layout and the streams the record keeps (`fetch`, `<env>.<entry>` -> the environment's fetch block, is
    read only for a record that keeps no streams). `left_out` are the entries the run config left out. `spec` is
    the data file the entry is in, as a message names it. `notes` takes a line when the record says the folder
    was verified and its stamp no longer counts (rundata.stamp_lost)."""
    name, data = entry["name"], entry["data"]
    data_vars = tuple(data_vars)
    for env in entry["env"]:
        if f"{env}.{data}" in left_out:
            raise GradeError(f"truth {name}: {spec} names the data {env}.{data}, which the run's config leaves "
                             "out; a run that is graded must be given it")
    hits = [(var, en, e) for c in entry["env"] for var, en, e in data_vars if en == c and e.get("name") == data]
    if not hits or hits[0][1] not in env_dirs:
        raise GradeError(f"truth {name}: {spec} names the data {data!r} of environment(s) "
                         f"{', '.join(entry['env'])}, none of which the episode's world has")
    _, env, de = hits[0]
    key = f"{env}.{data}"
    rec = (record or {}).get(key)
    if not isinstance(rec, Mapping):
        raise GradeError(f"truth {name}: the run's record (episode.json) holds no entry {key}, so what the run "
                         "was given of it is not known; a run is graded on the data it recorded, and on no other")
    try:
        m, rows = rundata.recorded_files(key, rec, Path(env_dirs[env]) / de["manifest"], (fetch or {}).get(key),
                                         run_name=run_name)
    except rundata.RunDataError as e:
        raise GradeError(f"truth {name}: {e}", e.code) from None
    problems = artifacts_mod.check(rec["path"], m, [r["path"] for r in rows])
    if problems:
        raise GradeError(f"truth {name}: {rec['path']}, the data {key} of this run, is no longer what the run was "
                         f"given ({len(problems)} problem(s)):\n  - " + "\n  - ".join(problems[:10]))
    note = rundata.stamp_lost(key, rec)
    if note and notes is not None:
        notes.append(f"truth {name}: {note}")
    sel = rec.get("selection")
    days = dict(sel["parts"]) if isinstance(sel, Mapping) and not sel.get("whole", True) else None
    return {"path": str(rec["path"]), "digest": rec["digest"], "mount": entry["mount"], "days": days,
            "origin": _origin(rec)}


def _artifact_truth(entry: Mapping[str, Any], grader: manifest_mod.Grader, *,
                    record: Mapping[str, Mapping[str, Any]] | None, root: Path,
                    run_name: str | None = None) -> dict[str, Any]:
    """An entry `{name, mount, artifact, manifest}`, checked against the registry (the grader's audience), and the
    copy of it that grades the run, by the rule of recipes.truth over the run's data record `record`: a local
    build's own truth when the run's data of the truth's recipe is that build, else the registered copy (the
    override variable, then the data folder; never a local build). Checked as a whole artifact."""
    name, artifact, mpath = entry["name"], entry["artifact"], grader.dir / entry["manifest"]
    try:
        m = artifacts_mod.read_manifest(mpath)
    except artifacts_mod.ArtifactError as e:
        raise GradeError(f"truth {name}: {e}") from None
    reg = _registered(name, artifact, mpath, m, audience="grader")
    var = manifest_mod.data_var(artifacts_mod.GRADER_ENV, name)
    found = artifacts_mod.locate(artifact, m, os.environ.get(var, ""), root)
    try:
        rule = recipes.truth(artifact, data=record or {}, entries=recipes.registered(beside=mpath.parent), root=root,
                             have_registered=found is not None or bool(reg.get("remotes")), run_name=run_name)
    except recipes.RecipeError as e:
        raise GradeError(f"truth {name}: {e}", e.code) from None
    if rule["origin"] == recipes.LOCAL:
        path, own_file = Path(rule["path"]), Path(rule["path"] + artifacts_mod.MANIFEST_SUFFIX)
        try:
            own = artifacts_mod.read_manifest(own_file)
        except artifacts_mod.ArtifactError as e:
            raise GradeError(f"truth {name}: {e}") from None
        problems = artifacts_mod.check(path, own)
        if problems:
            raise GradeError(f"truth {name}: {path}, the local build {rule['build']['id']} of {artifact}, does not "
                             f"match its manifest {own_file}:\n  - " + "\n  - ".join(problems[:10]))
        return {"path": str(path), "digest": rule["digest"], "mount": entry["mount"], "origin": recipes.LOCAL}
    if found is None:
        raise GradeError(f"truth {name}: artifact {artifact} is not on this host ({var} is not set and "
                         f"{root / artifacts_mod.dir_name(artifact, m['digest'])} is not a directory): "
                         + artifacts_mod.fix_hint(artifact, var, beside=mpath.parent, manifest=mpath))
    problems = artifacts_mod.check(found.path, m)
    if problems:
        raise GradeError(f"truth {name}: {found.path} does not match the manifest {mpath}:\n  - "
                         + "\n  - ".join(problems))
    return {"path": str(found.path), "digest": m["digest"], "mount": entry["mount"], "origin": recipes.REGISTERED}


def _spec_name(td: str | Path, grader: manifest_mod.Grader) -> str:
    """The grader's data file as a message names it: within the task's folder."""
    try:
        return grader.data_file.relative_to(Path(td)).as_posix()
    except ValueError:
        return str(grader.data_file)


def resolve_truth(td: str | Path, data_vars: Iterable[tuple[str, str, Mapping[str, Any]]] = (),
                  env_dirs: Mapping[str, Path] | None = None, *,
                  grader: manifest_mod.Grader | None = None,
                  record: Mapping[str, Mapping[str, Any]] | None = None,
                  fetch: Mapping[str, Mapping[str, Any] | None] | None = None, left_out: Iterable[str] = (),
                  root: str | os.PathLike | None = None, run_name: str | None = None,
                  notes: list[str] | None = None) -> dict[str, dict[str, Any]]:
    """Every truth artifact of the grader's data file (`grader`: the task's, World.grader; without it the
    folder `grader/` of the task's folder `td`), each found and checked as the module docstring says: `{<name>: {path, digest, mount, origin}}` (and `days` for an entry of the `env` and `data`
    form), what grade.json records and the grader's container binds. {} without the file; a GradeError for a bad
    specification, an artifact the registry does not hold under that manifest or for another audience, a copy the
    rule of local builds refuses, a missing artifact, a tree that does not match, or recorded data that is no
    longer what the run was given. `data_vars` are the experiment's (`Experiment.data_vars`: host variable,
    environment, entry): an entry whose override variable is one of theirs is refused, since one variable cannot
    steer two artifacts. `env_dirs` maps an environment's name to its folder, where its manifest is. `record`,
    `fetch`, `left_out` and `run_name` are the run's: its data record (episode.json `data`), each data entry's
    fetch block, the entries its config left out, its name. `root` is the data folder (default
    artifacts.data_root()). `notes` takes what the grade goes on with and says: recorded data whose stamp no
    longer counts."""
    grader = grader or manifest_mod.Grader(Path(td) / manifest_mod.GRADER_DIR)
    root = artifacts_mod.data_root() if root is None else Path(root)
    data_vars = tuple(data_vars)
    left_out = tuple(left_out)
    taken = {var: f"{env}.{entry['name']}" for var, env, entry in data_vars}
    out: dict[str, dict[str, Any]] = {}
    spec = _spec_name(td, grader)
    for entry in _truth_spec(grader):
        if "env" in entry:
            out[entry["name"]] = _env_truth(entry, data_vars, env_dirs or {}, spec, record=record, fetch=fetch,
                                            left_out=left_out, run_name=run_name, notes=notes)
            continue
        var = manifest_mod.data_var(artifacts_mod.GRADER_ENV, entry["name"])
        if var in taken:
            raise GradeError(f"truth {entry['name']}: its override variable {var} is also the one of the environment "
                             f"data entry {taken[var]}: one variable cannot steer two artifacts; rename one")
        out[entry["name"]] = _artifact_truth(entry, grader, record=record, root=root, run_name=run_name)
    return out


def _declared(grader: manifest_mod.Grader) -> list[artifacts_mod.Declared]:
    """The grader's truth entries of the artifact form, as a run's plan declares them (rgym.driver.rundata)."""
    try:
        entries = _truth_spec(grader)
    except GradeError:                      # resolve_truth names every problem of the file
        return []
    return [artifacts_mod.Declared(env=artifacts_mod.GRADER_ENV, name=t["name"], artifact=t["artifact"],
                                   manifest=(grader.dir / t["manifest"]).resolve(), spec=grader.data_file.resolve(),
                                   truth=True) for t in entries if "env" not in t]


def _ask(question: str) -> bool | None:
    """The question at the terminal (rgym.driver.needs asks it the same way before a run)."""
    from rgym.driver import needs           # it imports the harnesses
    return needs._ask(question)


def fetch_truth(grader: manifest_mod.Grader, record: Mapping[str, Mapping[str, Any]] | None, *, yes: bool = False,
                again: str = "run again with --yes", root: str | os.PathLike | None = None,
                say: Callable[[str], None] | None = None, out: TextIO | None = None) -> None:
    """Before a grade: the grader's truth that grades the run (by the rule of recipes.truth over the run's data
    record `record`) and is not on this machine, but has a published copy, is listed, as before a run; then
    asked for once, unless `yes`; then fetched (rgym.driver.datafetch). Truth that a local build of the run gave,
    and truth that cannot be had, are left to resolve_truth, which names them. `again` completes the refusal when
    nothing can be asked. A GradeError: no terminal to ask at and no yes (exit code 2), an answer of no, too
    little free space, a fetch that failed; what was fetched before it stays."""
    from rgym.driver import needs           # it imports the harnesses
    root = artifacts_mod.data_root() if root is None else Path(root)
    out = sys.stderr if out is None else out
    tell = say or (lambda line: print(f"rgym: {line}", file=out, flush=True))
    todo = []
    for d in _declared(grader):
        try:
            rule = recipes.truth(d.artifact, data=record or {}, entries=recipes.registered(beside=d.manifest.parent),
                                 root=root)
        except recipes.RecipeError:
            continue
        if rule["origin"] == recipes.LOCAL:
            continue
        g = rundata.entry_of(d, None, root, os.environ, build=None)
        if g.route == rundata.FETCH and g.why is None:
            todo.append(g)
    if not todo:
        return
    tell("the grader's truth is not on this machine:")
    rows = [needs.Need("truth", g.declared.name, "grader", f"from {datafetch.readable(g.entry)[0][0].label()}",
                       amount=f"{len(g.lacking):,} file{'' if len(g.lacking) == 1 else 's'}    "
                              f"{datafetch.size_text(g.lacking_bytes)}") for g in todo]
    for line in needs.lines(rows):
        print(line, file=out, flush=True)
    size, free = sum(g.lacking_bytes for g in todo), datafetch.free_bytes(root)
    if size * (1 + datafetch.SPACE_MARGIN) > free:
        raise GradeError(f"not graded: {datafetch.size_text(size)} are to download into {root}, which has "
                         f"{datafetch.size_text(free)} free")
    tell(f"{datafetch.size_text(size)} to download into {root} ({datafetch.size_text(free)} free)")
    if not yes:
        answer = _ask("fetch it now?")
        if answer is None:
            raise GradeError(f"the grade needs truth data (listed above); {again}", exit_code=2)
        if not answer:
            raise GradeError("nothing was fetched; the run was not graded")
    try:
        for w in datafetch.merged([rundata.want_of(g) for g in todo]):
            datafetch.fetch(w, root=root, say=tell)
    except datafetch.FetchError as e:
        raise GradeError("\n".join(e.lines) + "\nthe run was not graded; its record is complete without the "
                         "grade: grade it later with `rgym grade`", e.code) from None
    finally:
        remotes.remove_chunk_cache()


# ------------------------------------------------------------ the checkpoint
def _choose(run_dir: Path, checkpoint: str | None) -> dict:
    """The checkpoint to grade: the full record (`checkpoints/<ck>/checkpoint.json`) of `checkpoint`, else of
    `ck-final`, else of the latest checkpoint."""
    ids = [r["id"] for r in checkpoint_mod.records(run_dir)]
    if not ids:
        raise GradeError(f"{run_dir}: no checkpoints to grade")
    ck = checkpoint or ("ck-final" if "ck-final" in ids else ids[-1])
    if ck not in ids:
        raise GradeError(f"no checkpoint {ck!r} in {run_dir} (have: {', '.join(ids)})")
    p = run_dir / "checkpoints" / ck / "checkpoint.json"
    rec = _read_json(p)
    if rec is None:
        raise GradeError(f"{p}: missing or not JSON")
    return rec


def _window(run_dir: Path, exp, rec: dict) -> tuple[datetime, datetime]:
    """The run's window: its start, or in real mode the first run's time, else the creation time; its end as
    resolved, else the checkpoint's time."""
    start = exp.clock.start
    if start is None:
        first = _read_json(run_dir / "first_run.json") or {}
        meta = _read_json(run_dir / "episode.json") or {}
        t = first.get("t_iso") or meta.get("created_wall_iso")
        if not t:
            raise GradeError(f"{run_dir}: cannot tell the window start (no window.start, first_run.json "
                             "or episode.json)")
        start = _parse_iso(t)
    end = exp.clock.end or _parse_iso(rec["t_iso"])
    return start, end


def _ref_ms(ref: Mapping[str, Any]) -> int | None:
    """The virtual time of a parent or ancestor reference in ms: its `t` (ns, floored as a checkpoint's
    `checkpoint.t_ms` is), else its `t_iso`; None when it has neither."""
    t = ref.get("t")
    if isinstance(t, int) and not isinstance(t, bool):
        return t // 1_000_000
    try:
        return _ms(_parse_iso(ref["t_iso"])) if isinstance(ref.get("t_iso"), str) else None
    except ValueError:
        return None


def _lineage(run_dir: Path) -> tuple[dict | None, list[dict]]:
    """grade.json's `fork` (null for a run that is no fork, else `{parent, checkpoint, t_ms, t_iso}`)
    and `lineage` (`[{episode, checkpoint, t_ms}]`, the root first, [] for a run that is no fork), from
    episode.json's `parent` and `lineage`. A fork recorded without `lineage` has its parent as the one ancestor."""
    meta = _read_json(run_dir / "episode.json") or {}
    parent = meta.get("parent")
    if not isinstance(parent, dict):
        return None, []
    fork = {"parent": parent.get("episode"), "checkpoint": parent.get("checkpoint"), "t_ms": _ref_ms(parent),
            "t_iso": parent.get("t_iso")}
    refs = [r for r in (meta.get("lineage") or []) if isinstance(r, dict)] or [parent]
    return fork, [{"episode": r.get("episode"), "checkpoint": r.get("checkpoint"), "t_ms": _ref_ms(r)} for r in refs]


def _add_spend(out: dict, key: str, name: str, m: Any) -> None:
    usd = float((m.get("usd") if isinstance(m, dict) else None) or 0.0)
    out[key] = round(out[key] + usd, 6)
    out["by_route"][name] = usd


def _spend(run_dir: Path, exp) -> dict:
    """grade.json's `spend`: from `end.json`'s gate stats when the episode has ended, else from `status.json`'s
    `spend`, where a model route's id is LLM spend and any other name a metered environment's."""
    out: dict = {"llm_usd": 0.0, "metered_usd": 0.0, "by_route": {}, "source": None}
    stats = (_read_json(run_dir / "end.json") or {}).get("stats")
    if isinstance(stats, dict) and "error" not in stats:
        for rid, m in (stats.get("llm") or {}).items():
            _add_spend(out, "llm_usd", rid, m)
        for name, m in (stats.get("metered") or {}).items():
            _add_spend(out, "metered_usd", name, m)
        out["source"] = "end.json"
        return out
    spend = (_read_json(run_dir / "status.json") or {}).get("spend")
    if isinstance(spend, dict):
        llm_ids = {r.id for r in getattr(exp.world, "routes", ())}
        for name, m in spend.items():
            _add_spend(out, "llm_usd" if name in llm_ids else "metered_usd", name, m)
        out["source"] = "status.json"
    return out


def _budget(run_dir: Path, exp, warnings: list[str]) -> dict:
    """grade.json's `budget`: for every model route of the run, the virtual time (`v_realtime_iso`) and
    `detail` of the earliest gate ledger `http` row with `outcome: budget_exhausted` on that route,
    over `artifacts/ledger/ledger*.jsonl` in file-name order; null when the budget never ran out.
    No ledger, or one that cannot be read, gives null for every route and a warning. A line that
    is not JSON (the row being written) is skipped."""
    out = {r.id: {"exhausted_at_iso": None, "reason": None} for r in getattr(exp.world, "routes", ())}
    files = sorted((run_dir / LEDGER_DIR).glob("ledger*.jsonl"))
    if not files:
        warnings.append(f"budget: no ledger under {run_dir / LEDGER_DIR}: exhaustion times unknown")
        return out
    for p in files:
        try:
            lines = p.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError) as e:
            warnings.append(f"budget: {p}: {e}: exhaustion times unknown")
            return {rid: {"exhausted_at_iso": None, "reason": None} for rid in out}
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or row.get("ev") != "http" or row.get("outcome") != "budget_exhausted":
                continue
            hit, iso = out.get(row.get("route")), row.get("v_realtime_iso")
            if hit is None or not isinstance(iso, str):
                continue
            if hit["exhausted_at_iso"] is None or iso < hit["exhausted_at_iso"]:
                hit.update(exhausted_at_iso=iso, reason=row.get("detail"))
    return out


def _process(run_dir: Path, until_iso: str | None) -> dict | None:
    """The process checks: the gate's refusals per host and the names answered NXDOMAIN, over the ledger rows with
    `v_realtime_iso` <= `until_iso` (all rows without one), in file-name order; null when there is no ledger or a file
    cannot be read. A line that is not JSON (the row being written) is skipped."""
    files = sorted((run_dir / LEDGER_DIR).glob("ledger*.jsonl"))
    if not files:
        return None
    refused: dict[str, dict[str, int]] = {}
    nxdomain: dict[str, int] = {}
    for p in files:
        try:
            lines = p.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            return None
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            iso = row.get("v_realtime_iso")
            if until_iso is not None and isinstance(iso, str) and iso > until_iso:
                continue
            if row.get("ev") == "refused":
                why = refused.setdefault(str(row.get("host") or "-"), {})
                key = f"{row.get('stage')}:{row.get('reason')}"
                why[key] = why.get(key, 0) + 1
            elif row.get("ev") == "dns" and row.get("rcode") == "NXDOMAIN":
                name = str(row.get("qname") or "-")
                nxdomain[name] = nxdomain.get(name, 0) + 1
    return {"refused": {h: dict(sorted(w.items())) for h, w in sorted(refused.items())},
            "nxdomain": dict(sorted(nxdomain.items()))}


def _extract(tar_path: Path, dest: Path) -> None:
    """A snapshot tar into `dest`, its leading `state/` component stripped (the snapshot's root is
    the environment's state directory)."""
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(tar_path) as tf:
        members = []
        for m in tf.getmembers():
            parts = PurePosixPath(m.name).parts
            if parts and parts[0] == "state":
                parts = parts[1:]
            if not parts:                       # the root directory itself
                continue
            m.name = "/".join(parts)
            if m.islnk() and PurePosixPath(m.linkname).parts[:1] == ("state",):
                m.linkname = "/".join(PurePosixPath(m.linkname).parts[1:])
            members.append(m)
        tf.extractall(dest, members=members, filter="data")


def _task_name(exp) -> str:
    """The run's task under its public name (`<group>/<name>`), which the run config states; else the tag name
    its folder gives."""
    return (getattr(exp, "run_config", None) or {}).get("task") or exp.world.task


def assemble_artifacts(run_dir: str | Path, exp, ck_record: dict, dest: str | Path,
                       truth: Mapping[str, Mapping[str, str]] | None = None, notes: Iterable[str] = ()) -> dict:
    """The grader's inputs for one checkpoint under
    `dest`: `state/<env>/` from the checkpoint's snapshots (the tar's
    leading `state/` stripped), `workspace/` rebuilt from the journal when
    the checkpoint has a commit of it, `journal/` and `clock/` copied, and
    `grade.json`, which is returned: with `budget` from the gate ledger,
    `truth`, the resolved artifacts of resolve_truth(), as given, and
    `data_local_build`, whether the run's record names a local build. For a truth mounted inside `/artifacts` the empty mountpoint
    is made under `dest` (a bind nested in the read-only `/artifacts` bind
    has to exist on the host side; nothing of the truth is copied). A part
    that cannot be assembled goes into its `warnings` and never stops the
    grade; so do the `notes` of resolve_truth()."""
    run_dir, dest = Path(run_dir), Path(dest)
    ck = ck_record["id"]
    ck_dir = run_dir / "checkpoints" / ck
    warnings: list[str] = list(notes)
    for name in REBUILT:
        if (dest / name).is_dir():
            shutil.rmtree(dest / name)
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "grade.json").unlink(missing_ok=True)
    for t in (truth or {}).values():
        if t["mount"].startswith(ARTIFACTS + "/"):
            dest.joinpath(*PurePosixPath(t["mount"]).relative_to(ARTIFACTS).parts).mkdir(parents=True, exist_ok=True)
    # state: every snapshot on disk; a recorded environment without one is a warning
    tars = sorted((ck_dir / "state").glob("*.tar")) if (ck_dir / "state").is_dir() else []
    for tar_path in tars:
        try:
            _extract(tar_path, dest / "state" / tar_path.stem)
        except (OSError, tarfile.TarError) as e:
            warnings.append(f"state {tar_path.stem}: {e}")
    for env, info in (ck_record.get("envs") or {}).items():
        if env not in {t.stem for t in tars}:
            why = info.get("error", "no snapshot") if isinstance(info, dict) else info
            warnings.append(f"state {env}: {why}")
    # workspace: the journal's files at the checkpoint (needs the host's git)
    j = (ck_record.get("journal") or {}).get("workspace")
    if isinstance(j, dict) and j.get("commit"):
        try:
            checkpoint_mod.checkout(run_dir, ck, "workspace", dest / "workspace")
        except (checkpoint_mod.CheckpointError, OSError, subprocess.SubprocessError) as e:
            warnings.append(f"workspace: {e}")
    for name in ("lines.jsonl", "commits.jsonl"):
        src = ck_dir / "journal" / name
        if src.is_file():
            (dest / "journal").mkdir(exist_ok=True)
            shutil.copy2(src, dest / "journal" / name)
    clock = run_dir / "artifacts" / "clock"
    if clock.is_dir():
        shutil.copytree(clock, dest / "clock")
    start, end = _window(run_dir, exp, ck_record)
    fork, lineage = _lineage(run_dir)
    info = {"episode": exp.episode, "task": _task_name(exp), "mode": exp.mode, "agent": exp.agent.id,
            "checkpoint": {"id": ck, "t_iso": ck_record.get("t_iso"), "sched_iso": ck_record.get("sched_iso")},
            "window": {"start_iso": _utc_iso(start), "end_iso": _utc_iso(end)},
            "fork": fork, "lineage": lineage,
            "spend": _spend(run_dir, exp), "budget": _budget(run_dir, exp, warnings),
            "process": _process(run_dir, ck_record.get("t_iso")),
            "truth": {name: dict(t) for name, t in (truth or {}).items()},
            "data_local_build": rundata.local_build((_read_json(run_dir / "episode.json") or {}).get("data")),
            "warnings": warnings, "wall_iso": _wall_iso()}
    (dest / "grade.json").write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
    return info


# ----------------------------------------------------------------- the image
def _build(b: images.ImageBuild, log_path: Path) -> None:
    """Builds the grader image, docker's output in `log_path`."""
    with open(log_path, "wb") as log:
        log.write(("$ " + " ".join(b.argv()) + "\n").encode())
        log.flush()
        try:
            r = subprocess.run(b.argv(), stdout=log, stderr=subprocess.STDOUT)
        except FileNotFoundError as e:
            raise GradeError(images.NO_DOCKER) from e
    if r.returncode != 0:
        raise GradeError(f"{b.tag}: `{' '.join(b.argv())}` exited {r.returncode}; the end of {log_path}:\n"
                         + _tail(log_path))


def run_container(image: str, artifacts: str | Path, verifier_dir: str | Path, log_path: str | Path,
                  binds: Iterable[tuple[str | Path, str]] = ()) -> int:
    """Runs the grader with no network, a read-only root and a
    writable `/tmp`, the artifacts read-only at `/artifacts`, every
    `binds` pair (host directory, container path) read-only there (the
    truth artifacts) and `verifier_dir` at `/logs/verifier` for its
    outputs; stdout and stderr go to `log_path`. Returns the container's
    exit code."""
    artifacts, verifier_dir, log_path = Path(artifacts).resolve(), Path(verifier_dir).resolve(), Path(log_path)
    verifier_dir.mkdir(parents=True, exist_ok=True)
    cmd = ["docker", "run", "--rm", "--network", "none", "--read-only", "--tmpfs", "/tmp",
           "-v", f"{artifacts}:/artifacts:ro"]
    for host, mount in binds:
        cmd += ["-v", f"{Path(host).resolve()}:{mount}:ro"]
    cmd += ["-v", f"{verifier_dir}:/logs/verifier", image]
    with open(log_path, "wb") as log:
        log.write(("$ " + " ".join(cmd) + "\n").encode())
        log.flush()
        try:
            r = subprocess.run(cmd, stdout=log, stderr=subprocess.STDOUT)
        except FileNotFoundError as e:
            raise GradeError(images.NO_DOCKER) from e
    return r.returncode


# ------------------------------------------------------------------ the verb
IF_MISSING = "if-missing"       # grade(build=…): build the grader's image only when it is not on this machine


def _here(tag: str) -> bool:
    """Whether the image `tag` is on this machine; False when Docker cannot be asked (the build then says why)."""
    try:
        return images.image_exists(tag)
    except OSError:
        return False


def grade(ep: "Episode", checkpoint: str | None = None, *, build: bool | str = True,
          keep_artifacts: bool = False, yes: bool = False, consent: bool = False, again: str | None = None,
          out: TextIO | None = None) -> dict:
    """The whole grade of one checkpoint of `ep` (`rgym grade`; the runner at
    the window end): the task's grader must exist, the checkpoint is
    `checkpoint` or `ck-final` or the latest, the truth that is not on
    this machine and has a published copy is fetched (fetch_truth: asked
    for once unless `yes`; `consent` says that this is the runner's own
    grade at the window's end, which the run's record answers when the
    list agreed to before the run held that truth, `Episode.data_consent`;
    `again` completes the refusal when nothing can
    be asked), the truth artifacts of the grader's data file are resolved
    from the run's record (a missing one stops the grade before anything
    is copied), the artifacts are assembled under
    `runs/<episode>/grades/<ck>/artifacts/` (the truth's mountpoints among
    them), the image built (`build`:
    True builds it again, as `rgym grade` does without `--no-build`; False
    never builds it; IF_MISSING, the runner's own grade at the window end,
    uses the image that is on this machine and builds it only when it is
    not, so that a run builds no image after its start beyond the ones
    rgym.driver.needs.prepare built before it)
    and run with the truth bound read-only, `scores.jsonl` appended (with
    the grader image's tag and id); the
    copies and the mountpoints are dropped unless `keep_artifacts`.
    Returns `reward.json`. Progress
    goes to `out` (default: standard error); a GradeError says what failed (a grader's non-zero exit
    comes with the tail of its log)."""
    exp = ep.experiment
    run_dir = Path(ep.dir)
    out = sys.stderr if out is None else out
    td = task_dir(exp)
    grader = grader_of(exp)
    if grader is None or not grader.dockerfile.is_file():
        raise GradeError(f"task {_task_name(exp)} has no grader"
                         + (f" ({grader.dir.name}/Dockerfile)" if grader is not None else ""), exit_code=2)

    def say(text: str) -> None:
        print(f"rgym: grade of {ep.name}: {text}", file=out, flush=True)

    rec = _choose(run_dir, checkpoint)
    ck = rec["id"]
    record = getattr(ep, "data", None)
    fetch_truth(grader, record, yes=yes or (consent and bool(getattr(ep, "data_consent", False))),
                again=again or f"run again with --yes: rgym grade {ep.name} --yes", say=say, out=out)
    notes: list[str] = []
    truth = resolve_truth(td, getattr(exp, "data_vars", ()),
                          {e.name: e.dir for e in getattr(getattr(exp, "world", None), "environments", ())},
                          grader=grader, record=record, fetch={a.key: a.fetch for a in getattr(exp, "data_asks", ())},
                          left_out=getattr(exp, "data_left_out", ()), run_name=ep.name, notes=notes)
    for name, t in truth.items():
        days = ", ".join(f"{part} {d['first']} → {d['last']}" for part, d in (t.get("days") or {}).items())
        say(f"truth {name}: {t['path']} at {t['mount']}" + (f" ({days})" if days else "")
            + (" (a local build)" if t["origin"] == recipes.LOCAL else ""))
    gdir = run_dir / "grades" / ck
    artifacts, verifier = gdir / "artifacts", gdir / "verifier"
    say(f"{ck}: assembling {artifacts}")
    info = assemble_artifacts(run_dir, exp, rec, artifacts, truth=truth, notes=notes)
    for w in info["warnings"]:
        say(f"warning: {w}")
    image = grader_image(exp.world.task)
    if build:
        b = images.grader_build_in(grader.dir, exp.world.task)
        if b is not None:
            image = b.tag
            if build != IF_MISSING or not _here(image):
                say(f"building {image} (log: {gdir / 'build.log'})")
                _build(b, gdir / "build.log")
    from rgym.driver.episode import image_id
    used = image_id(image)              # the score row says which build of the grader gave it
    if verifier.exists():
        shutil.rmtree(verifier)
    verifier.mkdir(parents=True)
    log = gdir / "grader.log"
    say(f"running {image} (log: {log})")
    rc = run_container(image, artifacts, verifier, log, binds=[(t["path"], t["mount"]) for t in truth.values()])
    if rc != 0:                                 # `rgym grade` exits with the grader's own code
        raise GradeError(f"grader {image} exited {rc}; the end of {log}:\n{_tail(log)}", rc if 0 < rc < 256 else 1)
    reward = _read_reward(verifier / "reward.json")
    if reward is None:
        raise GradeError(f"grader exited 0 but wrote no {verifier / 'reward.json'}; the end of {log}:\n{_tail(log)}")
    row = {"checkpoint": ck, "t_iso": rec.get("t_iso"), "wall_iso": _wall_iso(), "score": reward.get("score"),
           "provisional": reward.get("provisional"), "image": image, "image_id": used}
    if info["data_local_build"]:
        row["data"] = recipes.LOCAL
    # the grader's own top-level scalars (this module names no task's fields), never over a key above, nor `data`,
    # which says what data the run was given
    row.update({k: v for k, v in reward.items()
                if k not in row and k != "data" and (v is None or isinstance(v, (str, int, float)))})
    with open(run_dir / "scores.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")
    if not keep_artifacts:
        for name in REBUILT:
            if (artifacts / name).is_dir():
                shutil.rmtree(artifacts / name)
    # a checkpoint that failed (a snapshot or the journal's export) may lack what the grader reads: said with the score
    failed = rec.get("ok") is False
    say(f"{ck}: score {reward.get('score')}" + (" (provisional)" if reward.get("provisional") else "")
        + (f" · the checkpoint failed ({'; '.join(map(str, rec.get('errors') or [])) or 'no error recorded'})"
           if failed else "")
        + (f" · {rundata.NOT_BENCHMARK}" if info["data_local_build"] else "") + f"; {verifier / 'reward.json'}")
    return reward
