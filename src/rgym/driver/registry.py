"""The artifact registry: `datasets/registry.yaml` files, one entry per data artifact. Identity is the manifest's
tree digest; an entry gives that digest a name (`<family>-<content>-<version>`), a licence, its sources and its
routes: where a published copy is fetched from (`remotes`) and the script that builds it from its public source
(`build`). A rebuild with other bytes is a new digest, a new name and a new entry: a registry never changes a digest
under a name.

    files(beside=None)                      -> [(label, path)]  the registry files, in the order they are read
    merged(beside=None)                     -> {name: entry}    every entry of those files
    lookup(name, path=None, *, beside=None) -> entry            one entry, of `path` or of the merged files
    where(beside=None)                      -> text             those files, for a message
    load(path=None)                         -> {name: entry}    one file, shape-checked (RegistryError names the
                                                                entry and the key)
    check(entry, manifest, *, audience=None) -> problems        the manifest must be the entry's
    manifest_path(entry)                    -> Path             the committed manifest of an entry
    recipe_path(entry)                      -> Path             the script that builds it
    base_files(entry, manifest)             -> {path} | None    the files every run needs of an artifact with a layout

**Where entries are found** (`files`). In this order:
1. `./datasets/registry.yaml` of the current folder: a project's own data, and its additions to a known artifact;
2. the registry beside the content being loaded: walking up from `beside` (the folder of an env.yaml or a
   grader.yaml) to the file-system root, the first folder that holds `datasets/registry.yaml`. A clone runs with no
   install this way, and a task copied into a scratch folder brings its own registry;
3. the registries of installed content packages (`_installed`);
4. rgym's own (`DEFAULT`).
A file that two rules reach is read once. The same name in two files: with the same digest, the first file in the
order gives the whole entry (so a project may repeat an entry to add a remote), and the two must agree on the
audience and the layout, which describe the bytes; with another digest it is an error that names both files.
Artifact names are global: nothing prefixes them.

**The content root** of an entry is the folder that holds the `datasets/` folder of its file (for a registry file
kept elsewhere, the file's own folder). The entry's manifest and its recipe are found against it, and every entry
carries its file and its content root (`Entry.file`, `Entry.root`). A project that repeats an entry to add a remote
has no copy of the manifest or of the recipe, which stay beside the content that mounts the artifact. So a merged
entry also carries the content roots of the later files that register its name (`Entry.roots`, its own first), and
the manifest and the recipe are looked for under each of them in that order. rgym's own content root is the source
tree of a checkout, or the copy an installed package carries (rgym.roots).

**An entry.** name, digest, bytes, files, audience and licence are required.

    name          <family>-<content>-<version>; the family is the first dash part
    digest        the manifest's digest (64 hex)
    bytes, files  the manifest's sums
    audience      agent (an environment mounts it) | grader (a grader's truth)
    status        public | gated | build-only, or absent (below)
    licence       the terms the bytes carry; for a build-only entry, the source's terms that the person who builds
                  accepts
    sources       [{name, …}]: where the rows come from; further keys are free text (url, what, days)
    remotes       an ordered list of URLs (below)
    build         {recipe, source, time, size, window, needs, checked}: the recipe. `recipe` is the script's path
                  relative to the content root; `source` completes "built from …"; `time` and `size` say how long it
                  takes and how much it downloads; `window: true` when it can build a part of the span; `needs`
                  lists the variables it refuses to start without; `checked` is the maintainers' last successful run
    layout        {base, day_files}: only for an artifact a run may hold in part (below)
    availability  one sentence: what of the artifact can be had now
    note          what the artifact holds
    retired       a date: the entry stays as history, `lookup` still returns it and `check` refuses it

`family` is accepted when it equals the name's first dash part and is not kept. Any other key is an error.

**What each status requires.**

    public      anyone may fetch: at least one remote; a licence that is a real statement, not `check`; at least one
                source; `availability` when the entry has a layout. `build` is optional (a second route)
    gated       fetched after accepting terms: as public, and `availability` always (it names the page where the
                terms are accepted)
    build-only  nothing is hosted: no remotes; `build` is required; at least one source
    absent      no route: no remotes and no build. A test's made-up artifact, or data that cannot be had in this
                version (its `availability` says so). Its folder is put in place by hand

**Remotes.** `hf://datasets/<org>/<repo>@<commit>/<folder>` (the commit is 40 hex characters, never a branch),
`https://host/path` (no query), `file:///absolute/path`. A URL of any other scheme (`s3://bucket/prefix`) loads;
whether something can fetch from it is the fetch's question.

**Layout.** `base` is a list of patterns over manifest paths, matched as `fnmatch.fnmatchcase` does (`*` also
matches `/`): the files every run needs. `day_files` is a list of templates, each with exactly one `<stream>` (one
path segment) and exactly one day token, `<YYYYMMDD>` or `<YYYY-MM-DD>`: a path that matches belongs to that stream
and that day. The rule: every manifest path is a base file or a day file, never both and never neither; `check`
reports the paths that break it. rgym.driver.selection reads a layout (template_regex, classify); this module asks
it.
"""

from __future__ import annotations

import json
import os
import re
from datetime import date
from pathlib import Path
from typing import Any, Mapping

import yaml

from rgym import roots
from rgym.driver import selection

__all__ = ["RegistryError", "Entry", "files", "merged", "lookup", "where", "load", "check", "manifest_path",
           "recipe_path", "base_files", "content_root", "remote_problem", "family_of", "DEFAULT",
           "RE_NAME", "KEYS", "REQUIRED", "STATUSES", "MANIFEST_SUFFIX"]

ROOT = roots.first_party()                              # rgym's own content: the source tree, or the installed copy
DEFAULT = ROOT / "datasets" / "registry.yaml"           # rgym's own; read at call time: tests point it elsewhere
REGISTRY = Path("datasets") / "registry.yaml"           # where a project, a clone or a package keeps its registry
MANIFEST_SUFFIX = ".rgym-artifact.json"                 # an entry's committed manifest is <name> + this

KEYS = ("name", "digest", "bytes", "files", "audience", "status", "licence", "sources", "remotes", "build", "layout",
        "availability", "note", "retired")
REQUIRED = ("name", "digest", "bytes", "files", "audience", "licence")
AUDIENCES = ("agent", "grader")
STATUSES = ("public", "gated", "build-only")
BUILD_KEYS = ("recipe", "source", "time", "size", "window", "needs", "checked")
LAYOUT_KEYS = ("base", "day_files")
CONTENT_DIRS = ("worlds", "tasks", "envs")              # where content keeps its manifests: searched first
SKIPPED_DIRS = ("__pycache__", "node_modules")          # never searched for a manifest, like hidden folders
SHOWN = 5                                               # paths outside a layout that one check lists

RE_NAME = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)+$")       # at least <family>-<rest>
RE_SHA256 = re.compile(r"^[0-9a-f]{64}$")
RE_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
RE_VAR = re.compile(r"^[A-Z][A-Z0-9_]*$")
RE_HF = re.compile(r"^hf://datasets/[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*@[0-9a-f]{40}(/[^\s]+)?$")
RE_HF_REPO = re.compile(r"^hf://datasets/[^/\s@]+/[^/\s@]+(@[^/\s]*)?(/\S*)?$")     # a repository, whatever follows it
RE_HTTPS = re.compile(r"^https://[^\s?#]+$")
RE_FILE = re.compile(r"^file:///[^\s]+$")
RE_URL = re.compile(r"^[a-z][a-z0-9+.-]*://\S+$")


class RegistryError(ValueError):
    """A registry file that cannot be read or does not have the shape, a name no file holds, a name two files hold
    with two digests, or an entry whose manifest or recipe is not where it says."""


class Entry(dict):
    """A registry entry: the mapping of its keys (every key of KEYS, absent ones as None, [] or ""), and where it
    was read: `file`, the registry file; `root`, that file's content root; and `roots`, the content roots its
    manifest is looked for under: its own, then those of the later files that register the same name (merged()
    adds them). A copy made with dict() keeps the keys and loses the three."""

    def __init__(self, mapping: Mapping[str, Any], file: Path | None = None, root: Path | None = None) -> None:
        super().__init__(mapping)
        self.file = file
        self.root = root
        self.roots: list[Path] = [] if root is None else [root]


def family_of(name: str) -> str:
    """The family a registered name belongs to: its first dash part."""
    return name.split("-", 1)[0]


def content_root(path: str | os.PathLike) -> Path:
    """The content root of the registry file `path`: the folder that holds its `datasets/` folder; for a file that
    is not in a folder of that name, the file's own folder."""
    p = Path(path).absolute()
    return p.parent.parent if p.parent.name == REGISTRY.parent.name else p.parent


def remote_problem(url: Any) -> str | None:
    """What is wrong with one `remotes` URL; None: it has the form of its scheme."""
    if not isinstance(url, str):
        return "must be a URL"
    if url.startswith("hf://"):
        if RE_HF.fullmatch(url):
            folder = url.split("@", 1)[1][41:].strip("/")
            if folder and any(part in ("", ".", "..") for part in folder.split("/")):
                return f"{folder}: the folder must be a path inside the repository, with no empty, . or .. part"
            return None
        if RE_HF_REPO.fullmatch(url):
            return "name a commit (40 hex characters), not a branch"
        return "must be hf://datasets/<org>/<repo>@<commit>/<folder>"
    if url.startswith("https://"):
        return None if RE_HTTPS.fullmatch(url) else "must be https://host/path, with no query"
    if url.startswith("file:"):
        return None if RE_FILE.fullmatch(url) else "must be file:///absolute/path"
    return None if RE_URL.fullmatch(url) else "must be a URL (hf://…, https://…, file:///…, or another scheme://…)"


def base_files(entry: Mapping[str, Any], manifest: Mapping[str, Any]) -> set[str] | None:
    """The paths every run needs of the artifact `entry` registers: its base files. None for an entry with no
    layout: the artifact is whole or wrong."""
    if not entry.get("layout"):
        return None
    return {row["path"] for row in selection.classify(manifest, entry["layout"])[0]}


_LAYOUT_SEEN: dict[tuple, tuple[str, ...]] = {}         # (digest, layout) -> problems: a manifest is classified once


def _layout_problems(layout: Mapping[str, Any], manifest: Mapping[str, Any]) -> tuple[str, ...]:
    """The paths of `manifest` that `layout` does not cover as exactly one of a base file and a day file."""
    key = (manifest.get("digest"), tuple(layout["base"]), tuple(layout["day_files"]))
    if key not in _LAYOUT_SEEN:
        _LAYOUT_SEEN[key] = tuple(selection.classify(manifest, layout)[2])
    return _LAYOUT_SEEN[key]


def _int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _text(v: Any) -> bool:
    return isinstance(v, str) and bool(v.strip())


def _build_problems(build: Any) -> list[tuple[str, str]]:
    """What is wrong with a `build` mapping, as (key, message)."""
    if not isinstance(build, dict):
        return [("build", "must be a mapping {recipe, source, time[, size, window, needs, checked]}")]
    out = [("build", f"unknown key {k!r}") for k in build if k not in BUILD_KEYS]
    recipe = build.get("recipe")
    if not _text(recipe) or Path(recipe).is_absolute() or ".." in Path(recipe).parts:
        out.append(("build.recipe", "must be the recipe script's path, relative to the folder that holds datasets/ "
                                    "(no '..')"))
    for k, what in (("source", "the words that complete 'built from …'"), ("time", "how long the build takes")):
        if not _text(build.get(k)):
            out.append((f"build.{k}", f"is required: {what}"))
    for k in ("size", "checked"):
        if build.get(k) is not None and not isinstance(build[k], str):
            out.append((f"build.{k}", "must be text"))
    if build.get("window") is not None and not isinstance(build["window"], bool):
        out.append(("build.window", "must be true or false"))
    needs = build.get("needs")
    if needs is not None and not (isinstance(needs, list) and all(isinstance(v, str) and RE_VAR.fullmatch(v)
                                                                   for v in needs)):
        out.append(("build.needs", "must be a list of variable names (such as [SEC_USER_AGENT])"))
    return out


def _layout_shape(layout: Any) -> list[tuple[str, str]]:
    """What is wrong with a `layout` mapping, as (key, message)."""
    if not isinstance(layout, dict) or set(layout) != set(LAYOUT_KEYS):
        return [("layout", "must be a mapping {base, day_files}")]
    out = []
    if not (isinstance(layout["base"], list) and all(_text(p) for p in layout["base"])):
        out.append(("layout.base", "must be a list of patterns over manifest paths"))
    templates = layout["day_files"]
    if not (isinstance(templates, list) and templates):
        out.append(("layout.day_files", "must be a list of at least one template such as "
                                        "\"<stream>/<YYYYMMDD>.jsonl.zst\""))
    else:
        for t in templates:
            try:
                if not isinstance(t, str):
                    raise ValueError(f"{t!r} is not a template")
                selection.template_regex(t)
            except ValueError as e:
                out.append(("layout.day_files", str(e)))
    return out


def _iso_date(text: str) -> bool:
    """`text` is a date that exists, written YYYY-MM-DD."""
    try:
        return bool(RE_DATE.fullmatch(text)) and bool(date.fromisoformat(text))
    except ValueError:
        return False


def _entry_problems(raw: Any, label: str) -> list[str]:
    """What is wrong with one entry; each line starts with the entry's label and the key."""
    if not isinstance(raw, dict):
        return [f"entry {label}: not a mapping"]
    out = [f"entry {label}: unknown key {k!r}" for k in raw if k not in KEYS and k != "family"]
    out += [f"entry {label}: {k}: is required" for k in REQUIRED if raw.get(k) is None]
    if out:
        return out

    def bad(key: str, message: str) -> None:
        out.append(f"entry {label}: {key}: {message}")

    name, family = raw["name"], raw.get("family")
    if not (isinstance(name, str) and RE_NAME.fullmatch(name)):
        bad("name", f"must match {RE_NAME.pattern}")
    if family is not None and not (isinstance(name, str) and family == family_of(name)):
        bad("family", f"{family!r} is not the first dash part of the name (the key may be left out)")
    if not (isinstance(raw["digest"], str) and RE_SHA256.fullmatch(raw["digest"])):
        bad("digest", "must be 64 hex characters (the manifest's digest)")
    for k in ("bytes", "files"):
        if not _int(raw[k]):
            bad(k, "must be an integer >= 0")
    if raw["audience"] not in AUDIENCES:
        bad("audience", f"must be one of {' | '.join(AUDIENCES)}")
    status = raw.get("status")
    known = status is None or status in STATUSES        # the rules per status need a status that reads
    if not known:
        bad("status", f"must be one of {' | '.join(STATUSES)}, or absent for an entry with no route")
    hosted = known and status in ("public", "gated")
    if not _text(raw["licence"]):
        bad("licence", "must be a non-empty string")
    elif hosted and raw["licence"].strip().lower() == "check":
        bad("licence", f"status {status} needs the terms the bytes carry, not 'check'")
    sources = [] if raw.get("sources") is None else raw["sources"]
    if not (isinstance(sources, list) and all(isinstance(s, dict) and _text(s.get("name"))
                                              and all(isinstance(v, str) for v in s.values()) for s in sources)):
        bad("sources", "must be a list of {name, …}, every value a string")
    elif known and status is not None and not sources:
        bad("sources", f"status {status} needs at least one source")
    remotes = [] if raw.get("remotes") is None else raw["remotes"]
    if not isinstance(remotes, list):
        bad("remotes", "must be a list of URLs")
    else:
        for i, url in enumerate(remotes):
            problem = remote_problem(url)
            if problem:
                bad(f"remotes[{i}]", problem)
        if hosted and not remotes:
            bad("remotes", f"status {status} needs at least one remote")
        elif status == "build-only" and remotes:
            bad("remotes", "a build-only artifact is not hosted; remove remotes, or set status public or gated")
        elif status is None and remotes:
            bad("remotes", "an entry with remotes needs a status (public or gated)")
    build = raw.get("build")
    if build is not None:
        for key, message in _build_problems(build):
            bad(key, message)
        if status is None:
            bad("build", "an entry with a recipe needs a status (build-only; or public or gated, with remotes)")
    elif status == "build-only":
        bad("build", "status build-only needs the recipe that builds the artifact: {recipe, source, time}")
    layout = raw.get("layout")
    if layout is not None:
        for key, message in _layout_shape(layout):
            bad(key, message)
    availability = raw.get("availability")
    if availability is not None and not _text(availability):
        bad("availability", "must be one sentence")
    elif availability is None and status == "gated":
        bad("availability", "status gated needs the sentence that names the page where the terms are accepted")
    elif availability is None and status == "public" and layout is not None:
        bad("availability", "a public entry with a layout needs the sentence that says which days are published")
    if not (raw.get("note") is None or isinstance(raw["note"], str)):
        bad("note", "must be a string")
    retired = raw.get("retired")
    if retired is not None and not (isinstance(retired, date) or isinstance(retired, str) and _iso_date(retired)):
        bad("retired", "must be absent or a date (YYYY-MM-DD)")
    return out


def _normalise(raw: Mapping[str, Any]) -> dict[str, Any]:
    entry = {k: raw.get(k) for k in KEYS}
    entry["sources"] = [dict(s) for s in (raw.get("sources") or [])]
    entry["remotes"] = list(raw.get("remotes") or [])
    entry["note"] = raw.get("note") or ""
    build = raw.get("build")
    if build is not None:
        entry["build"] = {"recipe": build["recipe"], "source": build["source"], "time": build["time"],
                          "size": build.get("size") or "", "window": bool(build.get("window")),
                          "needs": list(build.get("needs") or []), "checked": build.get("checked") or ""}
    layout = raw.get("layout")
    if layout is not None:
        entry["layout"] = {"base": list(layout["base"]), "day_files": list(layout["day_files"])}
    if isinstance(raw.get("retired"), date):
        entry["retired"] = raw["retired"].isoformat()
    return entry


def load(path: str | os.PathLike | None = None) -> dict[str, Entry]:
    """The registry file `path` (default: rgym's own), name -> entry, shape-checked: one RegistryError lists every
    problem, each naming the entry and the key. Each entry carries the file and its content root."""
    p = Path(path) if path is not None else DEFAULT
    try:
        raw = yaml.safe_load(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as e:
        raise RegistryError(f"{p}: cannot read the registry: {e}") from None
    except yaml.YAMLError as e:
        raise RegistryError(f"{p}: not valid YAML: {e}") from None
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise RegistryError(f"{p}: must be a list of entries")
    problems: list[str] = []
    out: dict[str, Entry] = {}
    root = content_root(p)
    for i, item in enumerate(raw):
        label = repr(item["name"]) if isinstance(item, dict) and isinstance(item.get("name"), str) else f"[{i}]"
        found = _entry_problems(item, label)
        if found:
            problems += found
            continue
        if item["name"] in out:
            problems.append(f"entry {label}: name: is registered twice")
            continue
        out[item["name"]] = Entry(_normalise(item), file=p, root=root)
    if problems:
        raise RegistryError(f"{p}: " + "; ".join(problems))
    return out


def _installed() -> list[tuple[str, Path]]:
    """The registries that installed content packages bring, as (label, path): for each package that registers
    a datasets folder (the entry-point group `rgym.datasets`: rgym.roots.packages), the registry.yaml in that
    folder, labelled with the package's distribution. The folder that holds the datasets folder is the content
    root of its entries, as for any registry file. A package is loaded only with a registry that `load` reads,
    and a package that was refused brings none: so one package's file that does not read stops the names of
    that package, with the reason, and never a lookup of another origin's artifact. Packages that register no
    datasets folder are not loaded for this. `files` reads what this returns after the registry beside the
    content and before rgym's own."""
    return [(p.origin, p.datasets / roots.REGISTRY_FILE) for p in roots.packages("datasets")]


def files(beside: str | os.PathLike | None = None) -> list[tuple[str, Path]]:
    """The registry files in the order they are read (the module docstring), as (label, path): the current
    folder's, the one found walking up from `beside`, those of installed content packages, rgym's own. The first
    two are listed only when they exist; rgym's own always is. A file that two rules reach is listed once."""
    out: list[tuple[str, Path]] = []

    def add(label: str, path: Path) -> None:
        if all(path.resolve() != other.resolve() for _, other in out):
            out.append((label, path))

    try:
        here = Path.cwd() / REGISTRY
    except OSError:                         # the current folder is gone
        here = None
    if here is not None and here.is_file():
        add("the current folder", here)
    if beside is not None:
        start = Path(beside).resolve()
        for folder in (start, *start.parents):
            if (folder / REGISTRY).is_file():
                add("beside the content", folder / REGISTRY)
                break
    for label, path in _installed():
        add(label, path)
    add("rgym", DEFAULT)
    return out


def where(beside: str | os.PathLike | None = None) -> str:
    """The files `merged(beside)` reads, as text for a message."""
    return ", ".join(str(path) for _, path in files(beside))


def merged(beside: str | os.PathLike | None = None) -> dict[str, Entry]:
    """name -> entry over the files of `files(beside)`. A name in two files keeps the first file's entry when the
    digests agree, and that entry gains the later file's content root as one more place to look for its manifest
    and its recipe (`Entry.roots`); two digests under one name are a RegistryError that names both files, and so
    are two audiences or two layouts, since those describe the bytes and not the routes to them."""
    out: dict[str, Entry] = {}
    for _, path in files(beside):
        for name, entry in load(path).items():
            first = out.setdefault(name, entry)
            if first["digest"] != entry["digest"]:
                raise RegistryError(f"{first.file} and {path} both register {name}, with different digests "
                                    f"({first['digest'][:12]}… and {entry['digest'][:12]}…): a name has one digest")
            for key in ("audience", "layout"):
                if first[key] != entry[key]:
                    raise RegistryError(f"{first.file} and {path} both register {name}, with different {key} "
                                        f"({first[key]!r} and {entry[key]!r}): a copy of an entry may add routes, "
                                        f"not change what the bytes are")
            if entry.root not in first.roots:
                first.roots.append(entry.root)
    return out


def lookup(name: str, path: str | os.PathLike | None = None, *, beside: str | os.PathLike | None = None) -> Entry:
    """The entry registered under `name`: in the file `path` when one is given, else in the merged files
    (`beside` as in `files`). RegistryError names the files that were read when there is none."""
    reg = load(path) if path is not None else merged(beside)
    if name not in reg:
        raise RegistryError(f"{name!r} is not in the registry ({path if path is not None else where(beside)}); "
                            f"registered: {', '.join(sorted(reg)) or 'nothing'}")
    return reg[name]


def check(entry: Mapping[str, Any], manifest: Mapping[str, Any], *, audience: str | None = None) -> list[str]:
    """Why `manifest` is not the artifact `entry` registers: retired first, then the audience when the caller says
    who mounts it (`audience`: "agent" for an environment's data entry, "grader" for a grader's truth), then the
    digest, the sums and, for an entry with a layout, every path the layout does not cover as exactly one of a base
    file and a day file. Empty: it is."""
    out = []
    name = entry["name"]
    if entry.get("retired"):
        out.append(f"retired: {name} was retired on {entry['retired']} "
                   f"({getattr(entry, 'file', None) or REGISTRY}); declare the artifact that replaced it")
    if audience is not None and entry["audience"] != audience:
        out.append(f"audience: {name} is registered for the {entry['audience']}: "
                   + ("an environment's data entry cannot name a grader's truth" if audience == "agent" else
                      "a grader's truth entry cannot name an environment's data"))
    if manifest.get("digest") != entry["digest"]:
        out.append(f"digest: the manifest's {str(manifest.get('digest'))[:12]}… is not the registry's "
                   f"{entry['digest'][:12]}… under {name}")
    for key, mkey in (("bytes", "bytes"), ("files", "count")):
        if manifest.get(mkey) != entry[key]:
            out.append(f"{key}: the manifest's {manifest.get(mkey)} is not the registry's {entry[key]} under {name}")
    if entry.get("layout") and manifest.get("digest") == entry["digest"] and isinstance(manifest.get("files"), list):
        stray = _layout_problems(entry["layout"], manifest)
        out += [f"layout: {name}: {problem}" for problem in stray[:SHOWN]]
        if len(stray) > SHOWN:
            out.append(f"layout: {name}: and {len(stray) - SHOWN} more paths the layout does not cover")
    return out


def _root_of(entry: Mapping[str, Any]) -> Path:
    root = getattr(entry, "root", None)
    if root is None:
        raise RegistryError(f"{entry['name']}: this entry was not read from a registry file, so it has no content "
                            "root to search")
    return root


def manifest_path(entry: Mapping[str, Any]) -> Path:
    """The committed manifest of `entry`: the first file named `<name>.rgym-artifact.json` whose digest is the
    entry's, under the entry's content root, then under the content roots of the other registry files that hold
    the name (`Entry.roots`: a project that repeats an entry to add a remote has no copy of the manifest). Folders
    are walked in name order, a content root's worlds/, tasks/ and envs/ before its other folders (a manifest lies
    beside the env.yaml or the grader.yaml that names it, and a clone's other folders can be large); hidden folders
    are skipped. Several copies are fine when they agree. RegistryError when there is none, naming the copies with
    another digest."""
    places = getattr(entry, "roots", None) or [_root_of(entry)]
    wanted = entry["name"] + MANIFEST_SUFFIX
    others: list[str] = []
    for root in places:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d not in SKIPPED_DIRS)
            if Path(dirpath) == root:
                dirnames.sort(key=lambda d: d not in CONTENT_DIRS)
            if wanted not in filenames:
                continue
            p = Path(dirpath) / wanted
            try:
                head = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                others.append(f"{p} (unreadable)")
                continue
            digest = head.get("digest") if isinstance(head, dict) else None
            if digest == entry["digest"]:
                return p
            others.append(f"{p} (digest {str(digest)[:12]}…)")
    raise RegistryError(f"no {wanted} with the registered digest {entry['digest'][:12]}… under "
                        f"{' or '.join(str(root) for root in places)}"
                        + (f"; found {', '.join(others)}" if others else "") + ": pass --manifest")


def recipe_path(entry: Mapping[str, Any]) -> Path:
    """The script that builds `entry`'s artifact: `build.recipe` under the first of the entry's content roots
    (`Entry.roots`) that holds it. RegistryError for an entry with no `build`, or when no root holds the file."""
    if not entry.get("build"):
        raise RegistryError(f"{entry['name']} has no recipe (its entry has no `build`)")
    places = getattr(entry, "roots", None) or [_root_of(entry)]
    for root in places:
        p = root / entry["build"]["recipe"]
        if p.is_file():
            return p
    raise RegistryError(f"{entry['name']}: its recipe {entry['build']['recipe']} is not under "
                        f"{' or '.join(str(root) for root in places)}")
