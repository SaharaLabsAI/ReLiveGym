"""Data artifacts: a directory of files that an
environment declares in its env.yaml (`data: [{name, mount, manifest}]`), lives outside the
repository, reaches the environment's container as a read-only bind, and is pinned by a committed
manifest `<name>.rgym-artifact.json`.

    pack(dir, note="")      -> manifest   hash every file, streamed
    pack_to(dir, out, note="") -> manifest   pack() and write it to `out`, its mtime set to the pack's start
                                          less PACK_MARGIN_NS (`rgym data pack`; the threshold packed() uses)
    packed(dir, manifest)   -> manifest   the manifest pack_to wrote, without a second hash (`rgym data push
                                          --manifest`)
    write_manifest(path, m)
    read_manifest(path)     -> manifest   shape-checked (ArtifactError names the path)
    check(dir, manifest, required=None)  -> problems   no file outside the manifest, every file at its size,
                                          every required file there; no content hash (Episode.create: a 31 GB
                                          tree is not re-hashed per episode)
    verify(dir, manifest, required=None) -> problems   check() plus the sha256 of every file that is there
                                          (`rgym data verify`)
    write_stamp / read_stamp / clear_stamp / is_verified / counts   the verification stamp (below)

Whole, or in part. `required` is the set of manifest paths that must be in the folder; None means every one. An
artifact whose registry entry has a layout (one file per stream and day) may be on a machine in part: a run needs
its base files and the days of its window, and the folder is checked with those paths as `required`. An absent
file that is not required is accepted. A file the manifest does not list, a file at another size than the
manifest's, a link and a socket are problems either way, so a folder never holds a byte the manifest does not
describe.

Where the bytes are: one directory per artifact under
`$RGYM_DATA_ROOT` (default ~/.cache/rgym/data), named `<registry name>-<digest12>`: a copy placed there, or a
symlink laid by `rgym debug data link` to a copy already on the host. The `RGYM_DATA_<ENV>_<NAME>` variable stays the
per-artifact override. `locate()` is the one resolution order (override, link, root directory, local build);
Episode.create records which one found the bytes.

    data_root()                 -> Path          $RGYM_DATA_ROOT or the default, expanded
    dir_name(name, digest)      -> str           "<name>-<digest12>"
    locate(name, manifest, override, root, build=None) -> Located | None
                                                 Located: path, how (override | link | root | local-build),
                                                 manifest (what to check the folder against), build (a local
                                                 build's record)
    local_builds(name, root)    -> [record]      the local builds of an artifact on this machine, the newest first
    fix_hint(artifact, var)     -> text          what makes a missing artifact resolvable, by its entry's routes
    registered(name)            -> (entry, manifest)   a registry entry and its committed manifest
    state(name, manifest, root) -> row           what of an artifact is on this machine (`rgym data status`)
    declared(where=None)        -> Found         the one reader of declared data: every data entry of every
                                                 env.yaml, task.yaml (its world's entries and its grader's truth)
                                                 and world file of the places content is found in (content_roots:
                                                 the current folder, the installed content packages, rgym's own
                                                 content), read through their loaders
    places(where=None)          -> [Place]       those places, each with the folders whose files are read
    declared_in(path, truth=True) -> [Declared]  the data entries of one such file (truth=False: not the grader's)
    task_declared(task, truth=True) -> [Declared]  the same, of a task already loaded (rgym.manifest.load_task)
    link / unlink / fetch / push / status / gc   the `rgym data` and `rgym debug data` verbs; the fetch itself is
                                                 src/rgym/driver/datafetch.py, the commands' words
                                                 src/rgym/driver/datacommands.py

A local build is what a recipe made on this machine when its bytes are not the registry's: an artifact with a
digest of its own that stands for the registered name here. Under the data folder it is the folder
`<name>-<own digest12>` with two files beside it: its manifest `<name>-<own digest12>.rgym-artifact.json` (a
registered artifact's manifest is the committed one) and its record `<name>-<own digest12>.rgym-build.json`:
{"schema": "rgym/local-build/v1", "artifact", "registered_digest", "digest", "bytes", "files", "build_id",
"artifacts", "window", "recipe", "recipe_sha256", "rgym", "built_wall_iso", "report"}. `build_id` names one run of
a recipe; every artifact that run built carries it. A registered copy wins over a local build, and locate()
looks for a local build only when the caller names the build: which build a run takes is one choice for all the
artifacts of a recipe, and a later command binds the build the run recorded, never a newer one.

`gc` lists only `<name>-<digest12>`-shaped entries of the root (nothing else there is its to remove), keeps
what a declared entry names (declared(): the content of the current folder, of the installed content packages and
of rgym itself) and what an unfinished episode under runs/ recorded at create (episode.json's
`data.*.path`: the stack binds it, a resume re-renders it), and refuses to list anything while a content file
does not load, a declared manifest cannot be read or an installed content package is not loaded, since it then
cannot tell what the content wants. It judges by these places and this runs directory only: a data folder shared
with another clone needs that clone's `rgym debug data gc --dry-run` first.

The manifest: {"version": 1, "files": [{"path", "size", "sha256"}, …] sorted by path, "bytes",
"count", "digest", "note"}; `digest` is the sha256 over the lines "<path> <size> <sha256>\\n" in
path order, so it pins the tree without the manifest's own text. Paths are POSIX, relative to the
directory.

The stamp, `<dir>.rgym-verified.json` next to the directory: {"version": 2, "path", "digest", "host",
"verified_wall_iso", "files", "bytes", "remotes"}. It says that every file now in the folder was hashed against
the manifest of `digest`: by `rgym data verify`, or on arrival by a fetch, which rewrites the stamp after each
batch it moves in. `files` and `bytes` are what the folder held when the stamp was written. The stamp counts
(is_verified) when its path and digest are this folder's and this manifest's, its host name is this one's, and its
`files` and `bytes` equal what is in the folder now: a stamp copied with the tree to another host or path says
nothing there, and a file added by hand stops it counting until the next `rgym data verify`. A verify that finds
a file with other bytes, or one the manifest does not list, removes it; files that are only absent do not.
`remotes` lists where the folder's files were fetched from, one line per remote, [{"url", "commit",
"files", "bytes", "last_wall_iso"}]; it is [] for a folder nothing was fetched into. One folder may hold files of
several fetches, which is why it is a list: the digest is the artifact's identity, a remote only says where bytes
came from. A stamp of version 1 has no counts; it is still read, and counts for a folder used whole. The stamp
pins nothing: the check before a run still runs; it only records that the bytes were hashed at that digest.

A linked folder is never stamped. rgym does not own the folder a link points to: other programs may change it, and
the link may later point elsewhere. So write_stamp() refuses a link, is_verified() is False for one, and a run that
finds its data through a link records it as not verified, whatever stamp lies beside the folder the link points to.

What a tree holds: regular files only, hidden ones included (a search index keeps dot-files it
needs); directories only as the paths of the files in them (an empty directory is not recorded);
a symlink anywhere in the tree is refused with an error and nothing is followed, so the same
manifest means the same bytes on every host. A path containing a newline is refused: it would
break the digest's line format.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import socket
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, NamedTuple

from rgym import roots as roots_mod
from rgym.driver import registry as registry_mod
from rgym.roots import first_party

__all__ = ["ArtifactError", "pack", "pack_to", "write_manifest", "read_manifest", "manifest_problems", "check", "verify",
           "digest_of",
           "stamp_path", "write_stamp", "read_stamp", "clear_stamp", "is_verified", "counts",
           "data_root", "dir_name", "Located", "locate", "local_builds", "fix_hint", "state",
           "Declared", "Refused", "Found", "Place", "declared", "declared_in", "task_declared", "content_roots",
           "places",
           "registered", "link", "unlink", "fetch", "push",
           "packed",
           "status", "gc", "remove"]

VERSION = 1                                # of the manifest
STAMP_VERSION = 2                          # of the stamp; a stamp of version 1 is still read (read_stamp)
STAMP_SUFFIX = ".rgym-verified.json"
BUILD_SUFFIX = ".rgym-build.json"          # a local build's record, beside its folder
BUILD_SCHEMA = "rgym/local-build/v1"
ROOT_VAR = "RGYM_DATA_ROOT"
DEFAULT_ROOT = "~/.cache/rgym/data"
TREE = first_party()            # rgym's own content, one of the places declared() reads (content_roots)
GRADER_ENV = "grader"                      # their "environment" in the override variable: RGYM_DATA_GRADER_<NAME> (grade.py)
RUNS_DIR = Path("runs")                    # where episodes live by default (Episode.open, `rgym --runs-dir`)
_RE_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_RE_DIR = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)+-[0-9a-f]{12}$")   # dir_name(): registry.RE_NAME + "-" + digest12
_ROW_KEYS = ("path", "size", "sha256")
MANIFEST_SUFFIX = registry_mod.MANIFEST_SUFFIX


class ArtifactError(ValueError):
    """A tree that cannot be packed, or a manifest that cannot be read."""


def _walk(root: Path) -> list[str]:
    """Every regular file under `root` as a POSIX path relative to it, sorted. A symlink (file or
    directory) is an error."""
    out: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        here = Path(dirpath)
        for name in sorted(dirnames):
            if (here / name).is_symlink():
                raise ArtifactError(f"{(here / name).relative_to(root).as_posix()}: a symlink (refused)")
        for name in filenames:
            p = here / name
            rel = p.relative_to(root).as_posix()
            if p.is_symlink():
                raise ArtifactError(f"{rel}: a symlink (refused)")
            if not p.is_file():          # a socket or a fifo: not a file the bind can serve
                raise ArtifactError(f"{rel}: not a regular file")
            if "\n" in rel:
                raise ArtifactError(f"{rel!r}: a newline in a path")
            out.append(rel)
    return sorted(out)


def _sha256(path: Path) -> str:
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def digest_of(files: list[Mapping[str, Any]]) -> str:
    """The manifest digest of its rows, in the order given."""
    h = hashlib.sha256()
    for row in files:
        h.update(f"{row['path']} {row['size']} {row['sha256']}\n".encode("utf-8"))
    return h.hexdigest()


def pack(directory: str | os.PathLike, note: str = "") -> dict[str, Any]:
    """Hash every file of `directory` into a manifest (reads the whole tree once)."""
    root = Path(directory)
    if not root.is_dir():
        raise ArtifactError(f"{root}: not a directory")
    files = []
    for rel in _walk(root):
        p = root / rel
        files.append({"path": rel, "size": p.stat().st_size, "sha256": _sha256(p)})
    return {"version": VERSION, "files": files, "bytes": sum(r["size"] for r in files), "count": len(files),
            "digest": digest_of(files), "note": note}


PACK_MARGIN_NS = 2 * 10**9   # file systems stamp times from a coarse clock that can lag time.time_ns() by a tick


def pack_to(directory: str | os.PathLike, out: str | os.PathLike, note: str = "") -> dict[str, Any]:
    """`rgym data pack`: pack() `directory` and write the manifest to `out`, then set the manifest file's mtime to the
    moment the pack started, less PACK_MARGIN_NS. packed() hashes again every file whose ctime is at or after that
    time, so a file changed while the pack was running (after its own hash) is caught as well as one changed after."""
    start = time.time_ns()
    m = pack(directory, note=note)
    write_manifest(out, m)
    t = start - PACK_MARGIN_NS
    os.utime(out, ns=(t, t))
    return m


def write_manifest(path: str | os.PathLike, manifest: Mapping[str, Any]) -> None:
    Path(path).write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8")


def _shape_problems(manifest: Any) -> list[str]:
    """What is wrong with a manifest's own content: the shape, the order, the sums, the digest."""
    if not isinstance(manifest, dict):
        return ["manifest: not a JSON object"]
    if manifest.get("version") != VERSION:
        return [f"manifest: version {manifest.get('version')!r} is not {VERSION}"]
    files = manifest.get("files")
    if not isinstance(files, list):
        return ["manifest: files is not a list"]
    out: list[str] = []
    for i, row in enumerate(files):
        if not (isinstance(row, dict) and all(k in row for k in _ROW_KEYS)
                and isinstance(row["path"], str) and row["path"] and not row["path"].startswith("/")
                and ".." not in row["path"].split("/") and "\n" not in row["path"]
                and isinstance(row["size"], int) and not isinstance(row["size"], bool) and row["size"] >= 0
                and isinstance(row["sha256"], str) and _RE_SHA256.fullmatch(row["sha256"])):
            out.append(f"manifest: files[{i}] is not {{path, size, sha256}}")
    if out:
        return out
    paths = [r["path"] for r in files]
    if paths != sorted(paths) or len(set(paths)) != len(paths):
        out.append("manifest: files are not sorted by path, or a path is listed twice")
    if manifest.get("count") != len(files):
        out.append(f"manifest: count {manifest.get('count')!r} is not the number of files ({len(files)})")
    if manifest.get("bytes") != sum(r["size"] for r in files):
        out.append(f"manifest: bytes {manifest.get('bytes')!r} is not the sum of the sizes")
    if manifest.get("digest") != digest_of(files):
        out.append("manifest: digest does not recompute from its own rows")
    return out


def manifest_problems(manifest: Any) -> list[str]:
    """What is wrong with a manifest's own content (shape, order, sums, digest); empty: nothing."""
    return _shape_problems(manifest)


def read_manifest(path: str | os.PathLike) -> dict[str, Any]:
    """A manifest file, shape-checked (its digest must recompute from its rows)."""
    p = Path(path)
    try:
        manifest = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as e:
        raise ArtifactError(f"{p}: cannot read the manifest: {e}") from None
    problems = _shape_problems(manifest)
    if problems:
        raise ArtifactError(f"{p}: " + "; ".join(problems))
    return manifest


def check(directory: str | os.PathLike, manifest: Mapping[str, Any],
          required: Iterable[str] | None = None) -> list[str]:
    """The check before a run: the directory exists, no file lies outside the manifest, every file that is there
    has its exact manifest size, every required file is there, and the manifest's digest recomputes from its rows.
    `required` is the set of manifest paths that must be present; None: every one (a whole artifact). An absent
    file that is not required is accepted (the module docstring: an artifact on a machine in part). Contents are
    not hashed. Each problem is one line naming the path; empty means ok."""
    root = Path(directory)
    problems = _shape_problems(manifest)
    if problems:
        return problems
    if not root.is_dir():
        return [f"{root}: not a directory"]
    known = {row["path"] for row in manifest["files"]}
    need = known if required is None else set(required)
    problems += [f"{path}: required, and not in the manifest" for path in sorted(need - known)]
    for row in manifest["files"]:
        problem = _row_problem(root, row, row["path"] in need)
        if problem:
            problems.append(problem)
    try:
        present = _walk(root)
    except ArtifactError as e:
        return problems + [str(e)]
    problems += [f"{rel}: not in the manifest" for rel in present if rel not in known]
    return problems


def _row_problem(root: Path, row: Mapping[str, Any], required: bool = True) -> str | None:
    """What is wrong with one manifest row in the folder `root`; an absent file is a problem only when it is
    `required`."""
    p = root / row["path"]
    if p.is_symlink():
        return f"{row['path']}: a symlink (refused)"
    if not p.is_file():
        return f"{row['path']}: missing" if required else None
    size = p.stat().st_size
    if size != row["size"]:
        return f"{row['path']}: size {size}, the manifest says {row['size']}"
    return None


def verify(directory: str | os.PathLike, manifest: Mapping[str, Any],
           required: Iterable[str] | None = None) -> list[str]:
    """check() and then the sha256 of every file that is there at its manifest size (reads every file of the
    folder). `required` as in check()."""
    problems = check(directory, manifest, required)
    root = Path(directory)
    if not root.is_dir() or any(line.startswith("manifest:") for line in problems):
        return problems
    for row in manifest["files"]:
        p = root / row["path"]
        if p.is_file() and not p.is_symlink() and p.stat().st_size == row["size"] and _sha256(p) != row["sha256"]:
            problems.append(f"{row['path']}: sha256 differs from the manifest")
    return problems


def stamp_path(directory: str | os.PathLike) -> Path:
    """Where a tree's verification stamp lives: next to it, `<dir>.rgym-verified.json`."""
    root = Path(directory).resolve()
    return root.parent / (root.name + STAMP_SUFFIX)


def counts(directory: str | os.PathLike) -> tuple[int, int] | None:
    """(files, bytes) of what is in the folder `directory` now; None when it holds a link or a socket. A stamp
    keeps these two numbers, and counts while they are still the folder's (is_verified)."""
    root = Path(directory)
    try:
        paths = _walk(root)
        return len(paths), sum((root / rel).stat().st_size for rel in paths)
    except (ArtifactError, OSError):
        return None


def _is_count(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def read_stamp(directory: str | os.PathLike, digest: str) -> dict[str, Any] | None:
    """The stamp of `directory` when it is this folder's (its resolved path), this host's and of the manifest with
    `digest`, whether or not its counts still hold (is_verified asks that); None otherwise. `remotes` is always a
    list; a stamp of version 1, which keeps no counts, gives `files` and `bytes` as None."""
    root = Path(directory).resolve()
    try:
        stamp = json.loads(stamp_path(root).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not (isinstance(stamp, dict) and stamp.get("path") == str(root) and stamp.get("digest") == digest
            and stamp.get("host") == socket.gethostname()):
        return None
    if stamp.get("version") == 1:
        files = size = None
    elif stamp.get("version") == STAMP_VERSION and _is_count(stamp.get("files")) and _is_count(stamp.get("bytes")):
        files, size = stamp["files"], stamp["bytes"]
    else:
        return None
    remotes = stamp.get("remotes")
    remotes = [dict(r) for r in remotes if isinstance(r, dict) and isinstance(r.get("url"), str)] \
        if isinstance(remotes, list) else []
    return {**stamp, "files": files, "bytes": size, "remotes": remotes}


def write_stamp(directory: str | os.PathLike, digest: str, *, fetched: Mapping[str, Any] | None = None) -> Path:
    """Record that every file now in `directory` was hashed against the manifest with `digest`, on this host: by a
    verify() that passed, or on arrival by a fetch. The stamp keeps how many files and bytes the folder holds now
    (is_verified compares them with the folder later) and where its files were fetched from: the `remotes` of the
    stamp it replaces, when that one is of this folder and this digest, with `fetched` added.
    `fetched`: what a fetch has just moved in from one remote, {"url", "commit", "files", "bytes"} (the counts of
    the batch); they are added to the line of that url, or start one.
    The caller answers for the hashing: a fetch that adds files to a folder whose stamp no longer counts must not
    stamp it. A link is refused (the module docstring: a linked folder is never stamped)."""
    if Path(directory).is_symlink():
        raise ArtifactError(f"{directory} is a link: rgym does not stamp a folder it does not own")
    root = Path(directory).resolve()
    t = datetime.now(timezone.utc)
    earlier = read_stamp(root, digest)
    remotes = earlier["remotes"] if earlier else []
    if fetched:
        line = next((r for r in remotes if r["url"] == fetched["url"]), None)
        if line is None:
            line = {"url": fetched["url"], "commit": fetched.get("commit"), "files": 0, "bytes": 0}
            remotes.append(line)
        for key in ("files", "bytes"):
            line[key] = (line[key] if _is_count(line.get(key)) else 0) + int(fetched.get(key) or 0)
        line["last_wall_iso"] = t.strftime("%Y-%m-%dT%H:%M:%SZ")
    held = counts(root)
    if held is None:
        raise ArtifactError(f"{root}: holds a link or a file that is not a regular file, so it cannot be stamped")
    stamp = {"version": STAMP_VERSION, "path": str(root), "digest": digest, "host": socket.gethostname(),
             "verified_wall_iso": t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond:06d}Z",
             "files": held[0], "bytes": held[1], "remotes": remotes}
    p = stamp_path(root)
    part = p.with_name(p.name + ".part")           # replaced in one step: a killed writer leaves the old stamp whole
    part.write_text(json.dumps(stamp, indent=1) + "\n", encoding="utf-8")
    os.replace(part, p)
    return p


def clear_stamp(directory: str | os.PathLike) -> None:
    stamp_path(directory).unlink(missing_ok=True)


def is_verified(directory: str | os.PathLike, digest: str, *, whole: bool = True) -> bool:
    """Whether the stamp of this folder counts: it is of this path, this host and the manifest with `digest`, and
    the folder holds now exactly the files and bytes it held when the stamp was written. A stamp of version 1
    keeps no counts: it counts only for a folder used as a whole artifact (`whole`: the caller's check() ran with
    no `required`). False for a link: a linked folder is never stamped."""
    if Path(directory).is_symlink():
        return False
    stamp = read_stamp(directory, digest)
    if stamp is None:
        return False
    if stamp["files"] is None:
        return whole
    return counts(Path(directory).resolve()) == (stamp["files"], stamp["bytes"])


# ---------------------------------------------------------------- resolution

def data_root(env: Mapping[str, str] | None = None) -> Path:
    """`$RGYM_DATA_ROOT` (the process environment, or .env through the CLI's dotenv.load) or the default."""
    env = os.environ if env is None else env
    return Path(os.path.expanduser(env.get(ROOT_VAR) or DEFAULT_ROOT))


def dir_name(name: str, digest: str) -> str:
    """The directory of an artifact under the root: `<name>-<digest12>`."""
    return f"{name}-{digest[:12]}"


class Located(NamedTuple):
    """Where locate() found the bytes of a data entry."""
    path: Path                              # the folder, resolved
    how: str                                # override | link | root | local-build
    manifest: Mapping[str, Any]             # what to check the folder against: the committed manifest, or a local
                                            # build's own
    build: Mapping[str, Any] | None         # a local build's record (local_builds); None for any other folder


def local_builds(name: str, root: Path) -> list[dict[str, Any]]:
    """The records of the local builds of the artifact `name` under the data folder `root`, the newest first (by
    `built_wall_iso`). The module docstring says what a local build is on disk. A record counts when it reads as
    one (the schema, this artifact, a digest, a build id), its file is named after its own digest, and its folder
    is there."""
    out = []
    for p in sorted(root.glob(f"{name}-*{BUILD_SUFFIX}")) if root.is_dir() else []:
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        if not (isinstance(rec, dict) and rec.get("schema") == BUILD_SCHEMA and rec.get("artifact") == name
                and isinstance(rec.get("digest"), str) and _RE_SHA256.fullmatch(rec["digest"])
                and isinstance(rec.get("build_id"), str)):
            continue
        folder = root / dir_name(name, rec["digest"])
        if p.name == folder.name + BUILD_SUFFIX and folder.is_dir():
            out.append(rec)
    return sorted(out, key=lambda r: (str(r.get("built_wall_iso") or ""), r["build_id"]), reverse=True)


def locate(name: str | None, manifest: Mapping[str, Any], override: str | None, root: Path, *,
           build: str | None = None) -> Located | None:
    """Where the bytes of a data entry are on this host, in the one order:

    1. the directory the override variable names, if it is set                              "override"
    2. `<root>/<name>-<digest12>`, a symlink to a directory (`rgym debug data link` laid it; the
       top-level link is followed here, check() still refuses links inside the tree)       "link"
    3. the same path, a directory                                                           "root"
    4. the local build `build` of `name` (a build id; the module docstring)                 "local-build"

    `manifest` is the entry's committed manifest: `<digest12>` is its digest's, and the first three are folders to
    check against it. A local build has other bytes: its own manifest is returned in its place, with its record.
    It is looked for only when the caller names the build, and only when no registered copy is there.
    None: nowhere, or the entry names no registry artifact (`name` None) and the override is unset. The path
    returned is resolved; a folder found by "link" counts as not verified whatever its stamp says (the module
    docstring), which the caller asks of `how`.
    ArtifactError: the local build is there and its own manifest cannot be read or is not the record's."""
    if override:
        return Located(Path(os.path.expanduser(override)).resolve(), "override", manifest, None)
    if name is None:
        return None
    d = root / dir_name(name, manifest["digest"])
    if d.is_symlink():
        if d.resolve().is_dir():
            return Located(d.resolve(), "link", manifest, None)
    elif d.is_dir():
        return Located(d.resolve(), "root", manifest, None)
    if build is None:
        return None
    rec = next((r for r in local_builds(name, root) if r["build_id"] == build), None)
    if rec is None:
        return None
    d = root / dir_name(name, rec["digest"])
    own = read_manifest(d.parent / (d.name + MANIFEST_SUFFIX))
    if own["digest"] != rec["digest"]:
        raise ArtifactError(f"{d}: the manifest beside this local build has the digest {own['digest'][:12]}…, its "
                            f"record says {rec['digest'][:12]}…")
    return Located(d.resolve(), "local-build", own, rec)


def fix_hint(artifact: str | Mapping[str, Any] | None, var: str | None = None, *,
             beside: str | os.PathLike | None = None, manifest: str | os.PathLike | None = None) -> str:
    """What makes a missing artifact resolvable, by the routes its registry entry has: fetched when the entry has
    a remote, built when it has a recipe; with neither, what its `availability` says can be had. Every form
    gives the two ways to stand a folder that is already on this machine in for it: the link, and the override
    variable. An entry with a remote and an `availability` sentence ends with that sentence: what of it the
    remote holds now.
    `artifact`: the registry entry, or the registered name (looked up in the registries read from `beside`:
    rgym.driver.registry.files), or None for a data entry that names no registry artifact, which only the variable
    finds. `var`: the entry's override variable. `manifest`: the manifest file the caller read; it is named in
    the commands when the search by the artifact's name (registry.manifest_path) would not find it."""
    var = var or "RGYM_DATA_<ENV>_<NAME>"
    if artifact is None:
        return f"set {var} to its directory (the entry names no registry artifact, so rgym cannot fetch or build it)"
    name = artifact if isinstance(artifact, str) else artifact["name"]
    flag = f" --manifest {manifest}" if manifest is not None and Path(manifest).name != name + MANIFEST_SUFFIX else ""
    put = f"`rgym debug data link {name} DIR{flag}`, or set {var} to the folder"
    entry: Mapping[str, Any] | None = None
    if isinstance(artifact, str):
        try:
            entry = registry_mod.lookup(name, beside=beside)
        except registry_mod.RegistryError:
            pass
    else:
        entry = artifact
    if entry is None:
        return f"set {var} to its directory ({name} is in no registry read here, so rgym cannot fetch, build or link it)"
    if entry.get("remotes"):
        build = f", or build it from its source: `rgym data build {name}`" if entry.get("build") else ""
        held = f". {entry['availability']}" if entry.get("availability") else ""
        return f"`rgym data fetch {name}{flag}`{build}; when its files are already on this machine, {put}{held}"
    if entry.get("build"):
        return (f"{name} has no published copy (status build-only): `rgym data build {name}`; when its files are "
                f"already on this machine, {put}")
    if entry.get("availability"):
        return f"not available: {entry['availability']} To use a folder you hold: {put}"
    return f"{name} has no published copy and no recipe: put its folder in place with {put}"


# ---------------------------------------------------------- declared data

@dataclass(frozen=True)
class Declared:
    """One data entry that content declares: an environment's (its env.yaml's, or a world entry's that replaces it
    in a task or a world file) or a grader's truth entry. `spec` is the file that was read to find it: the env.yaml
    for an environment read on its own, the task.yaml or world file for every environment entry of a task or a
    world (whether the entry is the environment's own or the world's), the grader's data file for a truth entry.
    `manifest` is absolute: an entry's manifest is written relative to its environment's folder (the grader's, for
    a truth entry), whichever file the entry was read from."""
    env: str                    # the environment's name, or GRADER_ENV: the override is RGYM_DATA_<ENV>_<NAME>
    name: str                   # the entry's name
    artifact: str | None        # the registry name, when the entry cites one
    manifest: Path              # absolute
    spec: Path                  # the file it came from (env.yaml, task.yaml, a world file, grader.yaml), absolute
    truth: bool = False         # a grader's truth entry

    @property
    def var(self) -> str:
        return f"RGYM_DATA_{self.env}_{self.name}".upper().replace("-", "_")    # rgym.manifest.data_var


class Refused(NamedTuple):
    """A content file its loader refused: what it declares cannot be told until it loads."""
    spec: Path
    problem: str


class Found(NamedTuple):
    """What declared() found: every entry once, in the order found; the files that did not load; and, for each
    installed content package that is not loaded, the reason (Place.why): its content was not read."""
    entries: list[Declared]
    refused: list[Refused]
    not_loaded: tuple[str, ...] = ()


CONTENT = ("envs", "worlds", "tasks", "examples")   # the folders of a tree that hold environments, tasks and
                                                    # worlds (rgym.roots: where a name is looked for)
CONTENT_FILES = ("env.yaml", "task.yaml", "world.yaml")


class Place(NamedTuple):
    """One place content files are read from, of the places a name is looked for in (rgym.roots.search): a tree
    laid out as rgym's source (the current folder, rgym's own content, a folder a caller names), with the folders
    CONTENT in it; or an installed content package, with the folders it registers. A content package that is
    installed and not loaded (rgym.roots.refused) is a place with no folder and the reason as `why`: what its
    content declares cannot be told."""
    origin: str | None              # ".", "rgym", a content package's distribution; None: a folder a caller named
    root: Path | None               # the folder its files are shown from, resolved
    folders: tuple[Path, ...]       # the folders whose content files are read (_content_files)
    package: bool = False           # an installed content package's
    why: str | None = None          # why a content package's files are not read

    def shown(self, file: Path) -> str | None:
        """`file` as a row of `rgym data status` names it, when it lies in one of this place's folders: its path
        from the place's own folder, followed by ` of <distribution>` for a content package's file and by
        ` of rgym` for one of rgym's own content, so that a file of the current folder never reads like the
        file of the same path that it hides. None for a file of another place: a file of a package that is
        installed inside the current folder (a project's own environment) is the package's, not the current
        folder's."""
        if self.root is None or not any(file.is_relative_to(folder) for folder in self.folders):
            return None
        rel = file.relative_to(self.root).as_posix()
        return f"{rel} of {self.origin}" if self.package or self.origin == "rgym" else rel


def _place(where: Any) -> Place:
    """A place of rgym.roots.search(), or a folder laid out as a tree, as a Place."""
    if isinstance(where, Place):
        return where
    if isinstance(where, roots_mod.Package):
        # environments before tasks, as in a tree: an entry is listed under its environment's own file
        folders = tuple(f.resolve() for f in (where.envs, where.tasks) if f is not None)
        root = Path(os.path.commonpath([f.parent for f in folders])) if folders else None
        return Place(where.origin, root, folders, package=True)
    origin, path = (where.origin, where.path) if isinstance(where, roots_mod.Root) else (None, where)
    path = Path(path).resolve()
    return Place(origin, path, tuple(path / sub for sub in CONTENT))


def content_roots() -> list[Place]:
    """The places declared() reads, in the order a name is looked for (rgym.roots.search): the current folder,
    each installed content package, rgym's own content; then each content package that is installed and not
    loaded, with the reason. Every installed content package is loaded for this, as for a listing."""
    return [*(_place(r) for r in roots_mod.search()),
            *(Place(" and ".join(r.origins), None, (), package=True, why=r.why) for r in roots_mod.refused())]


def places(where: Iterable[Place | str | os.PathLike] | None = None) -> list[Place]:
    """`where` as places: content_roots() for None; else each item a Place, or a folder laid out as a tree."""
    return [_place(x) for x in (content_roots() if where is None else where)]


def _env_entries(name: str, folder: Path, data: Iterable[Mapping[str, Any]], spec: Path) -> list[Declared]:
    """An environment's loaded data entries (rgym.manifest._data: each with its manifest, relative to `folder`)."""
    return [Declared(env=name, name=x["name"], artifact=x.get("artifact"), manifest=(folder / x["manifest"]).resolve(),
                     spec=spec) for x in data]


def _content_files(base: Path) -> list[Path]:
    """The content files under `base`, in path order: a CONTENT_FILES file at the top of the folder it names. The
    walk does not enter an environment's folder below its env.yaml, nor a task's or world's folder below its
    task.yaml or world.yaml except through its envs/: what lies further down (assets/, tests/, a recipe's build/)
    is the agent's files, test fixtures or build input, where a file of the same name is not content."""
    out: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(base):
        here = Path(dirpath)
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
        found = [name for name in CONTENT_FILES if name in filenames]
        out += [here / name for name in found]
        if "env.yaml" in found:
            dirnames[:] = []
        elif found:
            dirnames[:] = [d for d in dirnames if d == "envs"]
    return sorted(out)


def _truth(grader: Any, entries: Iterable[Mapping[str, Any]]) -> list[Declared]:
    """A grader's truth entries that name an artifact; one that names an environment's data is that entry."""
    return [Declared(env=GRADER_ENV, name=x["name"], artifact=x["artifact"],
                     manifest=(grader.dir / x["manifest"]).resolve(), spec=grader.data_file.resolve(), truth=True)
            for x in entries if x.get("artifact")]


def task_declared(task: Any, *, truth: bool = True) -> list[Declared]:
    """The data entries of a task already loaded (a rgym.manifest.Task): each environment's entries as the task's
    world sets them, in the world's order, then, with `truth`, its grader's truth entries that name an artifact of
    their own (one that names an environment's data is that environment's entry)."""
    out = [x for d in task.definition.envs for x in _env_entries(d.name, d.dir, d.spec["data"], task.path.resolve())]
    return out + (_truth(task.grader, task.truth) if truth and task.grader is not None else [])


def declared_in(path: str | os.PathLike, *, truth: bool = True) -> list[Declared]:
    """The data entries one content file declares, read through the loader of its kind (with `truth` False, a
    grader's truth entries are not read: a lock covers what a run can see, and a broken grader does not stop it):

        env.yaml                        the environment's own entries (rgym.manifest._env_spec)
        task.yaml, or a task's folder   each environment's entries as the task's world sets them, and the truth
                                        entries of its grader's grader.yaml (rgym.manifest.load_task)
        world.yaml of schema rgym/world/v1   each environment's entries as the world sets them (load_world_file)

    Any other file declares nothing. The loader's error (ManifestError, ArtifactError, GradeError, OSError) goes
    through: a file that does not load declares what cannot be told."""
    from rgym import manifest           # here, not at the top: the manifest imports this module
    p = Path(path)
    p = (p / manifest.TASK_FILE if p.is_dir() else p).resolve()
    if p.name == manifest.TASK_FILE:
        return task_declared(manifest.load_task(p, models=False), truth=truth)
    raw, _ = manifest._read_yaml(p)
    if p.name == "env.yaml":
        e = manifest._Errors(p)
        spec = manifest._env_spec(raw, "", p.parent, "nginx", e)
        e.check()
        return _env_entries(p.parent.name, p.parent, spec["data"], p)
    if p.name != "world.yaml" or not isinstance(raw, dict) or "schema" not in raw:
        return []
    wd = manifest.load_world_file(p, models=False).definition
    return [x for d in wd.envs for x in _env_entries(d.name, d.dir, d.spec["data"], p)]


def declared(where: Iterable[Place | str | os.PathLike] | None = None) -> Found:
    """Every data entry that the content of the places `where` declares, each once, read from loaded files
    (declared_in). `where`: Place items or folders laid out as a tree; by default content_roots(), the current
    folder, the installed content packages and rgym's own content. In a tree the env.yaml, task.yaml and
    world.yaml files of envs/, worlds/, tasks/ and examples/ are read; in a content package those of the envs and
    tasks folders it registers; each time the files _content_files finds, in path order. An entry two files
    declare alike (an environment's env.yaml and a task that uses it unchanged) is listed once, under the file
    read first. A file whose loader refuses it is in `refused` with the loader's words, and a content package
    that is not loaded in `not_loaded` with the reason: `rgym data status` shows both, and `rgym debug data gc`
    removes nothing while there is one, since it cannot tell what that content wants kept."""
    from rgym.driver import grade
    entries: dict[tuple[str, str, str | None, Path], Declared] = {}
    refused: list[Refused] = []
    seen: set[Path] = set()
    found_in = places(where)
    for place in found_in:
        for base in place.folders:
            for p in _content_files(base) if base.is_dir() else []:
                if p.resolve() in seen:
                    continue
                seen.add(p.resolve())
                try:
                    found = declared_in(p)
                except (ValueError, OSError, grade.GradeError) as e:
                    refused.append(Refused(p.resolve(), str(e)))
                    continue
                for d in found:
                    entries.setdefault((d.env, d.name, d.artifact, d.manifest), d)
    return Found(list(entries.values()), refused, tuple(p.why for p in found_in if p.why is not None))


# ------------------------------------------------------------------ verbs

def registered(name: str, manifest: str | os.PathLike | None = None, *, registry: Path | None = None,
               beside: str | os.PathLike | None = None) -> tuple[registry_mod.Entry, dict[str, Any]]:
    """(registry entry, its manifest) for `name`, the two agreeing on the digest. The entry is looked up in the
    file `registry` when one is given, else in the merged registries (`beside`: the folder of the content that
    names it; rgym.driver.registry.files); the manifest is `manifest`, else the committed one that
    registry.manifest_path finds under the entry's content root. ArtifactError for a name that is not registered or
    is retired, for a manifest that is not found, and for one that is not the registry's."""
    try:
        entry = registry_mod.lookup(name, registry, beside=beside)
    except registry_mod.RegistryError as e:
        raise ArtifactError(str(e)) from None
    if entry.get("retired"):
        raise ArtifactError(f"{name} was retired on {entry['retired']} ({entry.file}): its bytes may be gone; "
                            "use the artifact that replaced it")
    try:
        m = read_manifest(manifest if manifest is not None else registry_mod.manifest_path(entry))
    except registry_mod.RegistryError as e:
        raise ArtifactError(str(e)) from None
    problems = registry_mod.check(entry, m)
    if problems:
        raise ArtifactError(f"the manifest of {name} is not the registry's: " + "; ".join(problems))
    return entry, m


def link(name: str, directory: str | os.PathLike, *, root: Path, manifest: Path | None = None,
         registry: Path | None = None) -> Path:
    """`rgym debug data link`: check() `directory` against the registered manifest of `name`, then lay the symlink
    `<root>/<name>-<digest12>` -> directory (resolved). Refuses when that path exists. For an entry with a layout
    the folder may hold the artifact in part: no file outside the manifest, every file at its manifest size, every
    base file present, absent day files accepted. rgym never writes into a linked folder, so a run that needs days
    it lacks is refused."""
    entry, m = registered(name, manifest, registry=registry)
    target = Path(directory).resolve()
    problems = check(target, m, registry_mod.base_files(entry, m))
    if problems:
        raise ArtifactError(f"{target} does not match the manifest of {name}:\n  - " + "\n  - ".join(problems))
    at = root / dir_name(name, entry["digest"])
    if at.is_symlink():
        raise ArtifactError(f"{at} exists already (a link to {os.path.realpath(at)}); remove it first with "
                            f"rgym debug data unlink {name}")
    if at.exists():
        raise ArtifactError(f"{at} exists already (a folder rgym fetched or built); remove it first")
    root.mkdir(parents=True, exist_ok=True)
    at.symlink_to(target, target_is_directory=True)
    return at


def unlink(name: str, *, root: Path, registry: Path | None = None) -> tuple[Path, Path]:
    """`rgym debug data unlink`: remove the link `<root>/<name>-<digest12>` that link() laid, and leave the folder
    it points to as it is. Returns (the link, the folder it pointed to). ArtifactError for a name no registry holds,
    for nothing at that path, and for a folder there that is not a link: rgym fetched or built that one, and
    unlink removes only a link."""
    try:
        entry = registry_mod.lookup(name, registry)
    except registry_mod.RegistryError as e:
        raise ArtifactError(str(e)) from None
    at = root / dir_name(name, entry["digest"])
    if not at.is_symlink():
        if at.exists():
            raise ArtifactError(f"{at} is a folder rgym fetched or built, not a link: unlink removes only a link")
        raise ArtifactError(f"{name} is not linked: there is nothing at {at}")
    target = Path(os.path.realpath(at))
    at.unlink()
    return at, target


def fetch(name: str, *, root: Path, manifest: Path | None = None, registry: Path | None = None,
          **options: Any) -> Path:
    """The registered artifact `name` into `<root>/<name>-<digest12>`, from the first of the entry's `remotes`
    that holds its files; returns that folder. The fetch itself is rgym.driver.datafetch.fetch_artifact, which
    takes `options` (days, jobs, say) and says what it refuses: its FetchError is an ArtifactError."""
    from rgym.driver import datafetch           # here, not at the top: datafetch imports this module
    return datafetch.fetch_artifact(name, root=root, manifest=manifest, registry=registry, **options).path


def packed(directory: str | os.PathLike, manifest: str | os.PathLike) -> dict[str, Any]:
    """The manifest `rgym data pack` wrote for `directory`, taken without hashing the tree again (`rgym data push
    --manifest`; otherwise a member's push would hash the whole member a second time). The tree must check() against it
    (every file at its size, nothing else), and every file whose inode changed (st_ctime_ns) at or after the manifest
    file's mtime is hashed and must match it. pack_to() sets that mtime to the pack's start (less a margin), so a
    change made during the pack or after it is caught. ctime, not mtime: tools that keep or set back a file's mtime
    (cp -p, rsync -t, tar x, touch -r, os.utime) cannot set back its ctime; a new hard link or a chmod moves it, which
    only costs a hash. The files untouched since (the hard links carried before the pack included) are taken at their
    recorded hashes. A manifest written by plain write_manifest() has its write time as the threshold, which still
    catches every change after it. ArtifactError otherwise."""
    root, mp = Path(directory), Path(manifest)
    m = read_manifest(mp)
    problems = check(root, m)
    if problems:
        raise ArtifactError(f"{root} does not match its manifest {mp}:\n  - " + "\n  - ".join(problems))
    written = mp.stat().st_mtime_ns
    for row in m["files"]:
        p = root / row["path"]
        if p.stat().st_ctime_ns >= written and _sha256(p) != row["sha256"]:
            raise ArtifactError(f"{row['path']}: changed after its manifest {mp} was written; pack it again")
    return m


def push(directory: str | os.PathLike, name: str, *, out: str | os.PathLike, note: str = "",
         registry: Path | None = None,
         manifest: str | os.PathLike | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """`rgym data push`: pack() `directory` into the manifest `out` and return (manifest, the registry entry to
    paste). Nothing is uploaded: the bytes reach a host by hand (`rgym debug data link` there). A name the registry
    (the file `registry`, else the merged registries) holds under another digest, or retired, is refused before
    anything is written (`out` stays as it was: a registry never changes a digest under a name, and the committed
    manifest must keep the registered digest).
    `manifest`: the tree's manifest from `rgym data pack`, used in place of hashing the tree again (packed(); its
    note is kept unless `note` is given). The entry to paste has no status, so it loads as an artifact with no
    route until its licence, sources and routes are written; its audience is the registered entry's, "agent" for a
    new name."""
    if not registry_mod.RE_NAME.fullmatch(name):
        raise ArtifactError(f"{name!r} is not an artifact name (<family>-<content>-<version>, lower case)")
    if manifest is not None:
        m = packed(directory, manifest)
        if note:
            m = {**m, "note": note}
        note = m["note"]
    else:
        m = pack(directory, note=note)
    try:
        reg = registry_mod.load(registry) if registry is not None else registry_mod.merged()
    except registry_mod.RegistryError as e:
        raise ArtifactError(str(e)) from None
    entry = reg.get(name)
    if entry is not None and entry.get("retired"):
        raise ArtifactError(f"{name} was retired on {entry['retired']}: a retired name is never pushed again")
    if entry is not None:
        problems = registry_mod.check(entry, m)
        if problems:
            raise ArtifactError(f"{name} is registered with other bytes (" + "; ".join(problems) +
                                "): a rebuild is a new name")
    write_manifest(out, m)              # only now: a refused push leaves the checkout as it was
    new = {"name": name, "digest": m["digest"], "bytes": m["bytes"], "files": m["count"],
           "audience": entry["audience"] if entry is not None else "agent", "licence": "check", "note": note}
    return m, new


def state(name: str | None, manifest: Mapping[str, Any], root: Path, *, entry: Mapping[str, Any] | None = None,
          override: str | None = None) -> dict[str, Any]:
    """What of the artifact `name` (with its committed `manifest` and its registry `entry`, None when no registry
    holds it) is on this machine, found as locate() finds it; `override`: the data entry's variable, when there is
    one. When no registered copy is here, the newest local build stands for it, as one would for a run that asks
    for no window. Keys:

        state          verified       every file is there, and the stamp counts
                       present        every file is there, and no stamp counts (a folder found by a link never has
                                      one that counts)
                       partly present the folder holds a part of the artifact and nothing else: the base files and
                                      some days, for an entry with a layout; or files that must be there are
                                      absent, as a fetch that was stopped leaves them (`problems` lists those).
                                      `verified` then says whether the stamp counts
                       local build    a local build of `name` stands for it; checked against its own manifest
                       mismatch       the folder holds what is not the artifact's (a file the manifest does not
                                      list, a file at another size, a link), or a local build lacks files:
                                      `problems` says why
                       missing        not here, and the entry has a route (a remote or a recipe) or no entry
                       not available  not here, and the entry has no route
        verified       the stamp counts
        path, resolved the folder and how locate() found it (override | link | root | local-build); None when absent
        build          the local build's record, else None
        files, bytes   of the manifest the folder is checked against (a local build's own)
        present        the paths of that manifest that are there at their manifest size
        present_files, present_bytes   their count and sum
        problems       check()'s lines: what is wrong, for mismatch; for partly present, the files that must be
                       there and are absent; else empty

    The check is check()'s: no content is hashed. For an entry with a layout only the base files are required."""
    row: dict[str, Any] = {"state": "missing", "verified": False, "path": None, "resolved": None, "build": None,
                           "files": manifest["count"], "bytes": manifest["bytes"], "present": set(),
                           "present_files": 0, "present_bytes": 0, "problems": []}
    found = locate(name, manifest, override, root)
    if found is None and name is not None:
        builds = local_builds(name, root)
        if builds:
            try:
                found = locate(name, manifest, None, root, build=builds[0]["build_id"])
            except ArtifactError as e:
                return {**row, "state": "mismatch", "problems": [str(e)], "build": builds[0]}
    if found is None:
        if entry is not None and not entry.get("remotes") and not entry.get("build"):
            row["state"] = "not available"
        return row
    m = found.manifest
    local = found.how == "local-build"
    required = registry_mod.base_files(entry, m) if entry is not None and not local else None
    problems = check(found.path, m, required)
    # nothing is wrong but that files are absent: check() with no file required finds no problem
    in_part = bool(problems) and not local and not check(found.path, m, ())
    present = [r for r in m["files"] if _row_problem(found.path, r) is None]
    whole = len(present) == m["count"]
    verified = (not problems or in_part) and found.how != "link" and is_verified(found.path, m["digest"],
                                                                                  whole=whole)
    row.update(path=str(found.path), resolved=found.how, build=found.build, files=m["count"], bytes=m["bytes"],
               present={r["path"] for r in present}, present_files=len(present),
               present_bytes=sum(r["size"] for r in present), problems=problems, verified=verified,
               state="partly present" if in_part else "mismatch" if problems else "local build" if local else
               ("verified" if verified else "present") if whole else "partly present")
    return row


def _status_row(**keys: Any) -> dict[str, Any]:
    row: dict[str, Any] = {"label": None, "env": None, "name": None, "also": [], "artifact": None, "var": None,
                           "spec": None, "file": None, "manifest": None, "digest12": None, "entry": None,
                           "state": "missing",
                           "verified": False, "path": None, "resolved": None, "build": None, "files": 0, "bytes": 0,
                           "present": set(), "present_files": 0, "present_bytes": 0, "problems": []}
    row.update(keys)
    return row


def status(*, root: Path, where: Iterable[Place | str | os.PathLike] | None = None,
           env: Mapping[str, str] | None = None) -> list[dict[str, Any]]:
    """`rgym data status` with no argument: one row per artifact that declared(where) finds, however many entries
    declare it, and one per entry that names no artifact (only its variable finds its folder). A row has `label`
    (the first entry that declares it, `<environment>.<entry>`), `also` (the other entries, each {"label",
    "file", "var"}: an entry's own variable stands in for that entry alone), env, name, artifact, var, spec, `file`
    (spec as Place.shown gives it for the place it was found in: its path from the tree's folder, a content
    package's file followed by ` of <distribution>`, one of rgym's own by ` of rgym`), manifest, digest12, the registry entry (`entry`, None when
    no registry read from the entry's folder holds the artifact) and what state() says of it. An entry whose
    variable is set is a row of its own, since the variable stands in for its folder alone. State "manifest
    error" when its manifest cannot be read, and for a content file that does not load (refused by declared()):
    its row has the file as `spec`, `file` and `label`, and the loader's words as `problems`. A content package
    that is not loaded has no row: its reason is the `why` of its place in `where`."""
    env = os.environ if env is None else env
    found_in = places(where)

    def shown(spec: Path) -> str:
        """`spec` as the first place that holds it shows it (the path as given when none does)."""
        return next((text for text in (place.shown(spec) for place in found_in) if text is not None), str(spec))

    found = declared(found_in)
    rows: list[dict[str, Any]] = []
    shared: dict[tuple[str, str], dict[str, Any]] = {}
    for d in found.entries:
        label = f"{d.env}.{d.name}"
        row = _status_row(label=label, env=d.env, name=d.name, also=[], artifact=d.artifact, var=d.var, spec=d.spec,
                          file=shown(d.spec), manifest=d.manifest)
        try:
            m = read_manifest(d.manifest)
        except ArtifactError as e:
            row.update(state="manifest error", problems=[str(e)])
            rows.append(row)
            continue
        override = env.get(d.var)
        key = (d.artifact, m["digest"]) if d.artifact is not None and not override else None
        if key in shared:
            shared[key]["also"].append({"label": label, "file": row["file"], "var": d.var})
            continue
        if d.artifact is not None:
            try:
                row["entry"] = registry_mod.lookup(d.artifact, beside=d.spec.parent)
            except registry_mod.RegistryError:
                pass
        row.update(digest12=m["digest"][:12])
        row.update(state(d.artifact, m, root, entry=row["entry"], override=override))
        if key is not None:
            shared[key] = row
        rows.append(row)
    rows += [_status_row(label=shown(r.spec), spec=r.spec, file=shown(r.spec), state="manifest error",
                         problems=[r.problem]) for r in found.refused]
    return rows


def _episode_paths(runs_dir: Path, *, finished: bool = False) -> dict[Path, str]:
    """Resolved host directory -> episode, for every data artifact an unfinished episode under `runs_dir`
    recorded at create (episode.json `data.*.path`: the compose file binds it and a resume re-renders it).
    An episode is finished once it has end.json and a collected_wall_iso; its stack serves nothing more.
    With `finished`, finished episodes count too (a later grade or fork of one needs its local build).
    An episode.json that cannot be read is skipped."""
    out: dict[Path, str] = {}
    if not runs_dir.is_dir():
        return out
    for d in sorted(runs_dir.iterdir()):
        try:
            meta = json.loads((d / "episode.json").read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        if not isinstance(meta, dict) or (not finished and (d / "end.json").exists() and meta.get("collected_wall_iso")):
            continue
        for v in (meta.get("data") or {}).values():
            if isinstance(v, dict) and isinstance(v.get("path"), str):
                out.setdefault(Path(v["path"]).resolve(), str(meta.get("episode") or d.name))
    return out


def gc(*, root: Path, where: Iterable[Place | str | os.PathLike] | None = None,
       runs_dir: Path = RUNS_DIR) -> list[Path]:
    """`rgym debug data gc`: the `<name>-<digest12>`-shaped directories and links under `root` that nothing references:
    not an artifact a declared entry names (declared(where): every env.yaml, task.yaml with its grader's truth, and
    world file of the current folder, of the installed content packages and of rgym's own content), not an
    unfinished episode under `runs_dir` (a directory it recorded is kept; a link to one is listed, since unlinking
    keeps the target). A local build (a directory with its build record beside it) is kept while any episode under
    `runs_dir` recorded it, finished ones included, since a later grade or fork of that run needs the same bytes.
    Anything else under the root is not gc's. A content file that does not load, a declared entry whose manifest
    cannot be read and an installed content package that is not loaded are an ArtifactError: gc cannot tell which
    directory they want. Nothing is removed here (remove() does that)."""
    found = declared(where)
    if found.not_loaded:
        more = f" (and {len(found.not_loaded) - 1} more)" if len(found.not_loaded) > 1 else ""
        raise ArtifactError(f"{found.not_loaded[0]}{more}. rgym cannot tell which data that package's content wants "
                            "kept, so nothing is listed; uninstall the package, or install a release of it that "
                            "loads, first")
    if found.refused:
        r = found.refused[0]
        more = f" (and {len(found.refused) - 1} more files)" if len(found.refused) > 1 else ""
        raise ArtifactError(f"{r.spec}{more} does not load, so rgym cannot tell which data it wants kept and nothing "
                            f"is listed; fix it first:\n{r.problem}")
    wanted = set()
    for d in found.entries:
        if d.artifact is None:
            continue
        try:
            wanted.add(dir_name(d.artifact, read_manifest(d.manifest)["digest"]))
        except ArtifactError as e:
            raise ArtifactError(f"cannot tell which directory {d.env}.{d.name} ({d.artifact}) wants, so nothing is "
                                f"listed; fix its manifest first: {e}") from None
    if not root.is_dir():
        return []
    bound = _episode_paths(runs_dir)
    ever = _episode_paths(runs_dir, finished=True)
    out: list[Path] = []
    for p in sorted(root.iterdir()):
        if not _RE_DIR.fullmatch(p.name) or not (p.is_dir() or p.is_symlink()) or p.name in wanted:
            continue
        if not p.is_symlink() and p.resolve() in bound:
            continue
        if not p.is_symlink() and (p.parent / (p.name + BUILD_SUFFIX)).exists() and p.resolve() in ever:
            continue
        out.append(p)
    return out


def remove(paths: Iterable[Path]) -> None:
    """Remove what gc() listed: a link is unlinked (its target stays), a directory is deleted with the files
    beside it that describe it (its stamp and, for a local build, its manifest and build record)."""
    for p in paths:
        if p.is_symlink():
            p.unlink()
        else:
            shutil.rmtree(p)
            for suffix in (STAMP_SUFFIX, MANIFEST_SUFFIX, BUILD_SUFFIX):
                (p.parent / (p.name + suffix)).unlink(missing_ok=True)


