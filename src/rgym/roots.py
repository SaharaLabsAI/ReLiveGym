"""Where rgym finds its own files, and the folders it looks in for content by name.

rgym ships content beside its code: the utility environments (envs/), the environment families (worlds/), the
tasks and probes (tasks/), the example worlds (examples/), the image recipes with the agent's seccomp profile
(images/), the time library's source (shim/) and the data registry (datasets/). Both kinds of install see them in
the layout of the source tree:

- a checkout with an editable install (`pip install -e .`): the source tree itself, the folder whose src/ holds
  this package;
- an install from the git repository (`pip install "git+<url>"`): a copy inside the installed package, under
  SHIPPED_DIR, which the build step in setup.py makes with copy_shipped.

Content also comes from the current folder, laid out as the source tree, and from installed content packages:
distributions that register folders of tasks, of environments and of a data registry through entry points, each
under a prefix of its own (packages). A package's code runs only when something asks for the package: a name
under its prefix, a folder inside it, a listing, the data registries.

    first_party()            -> Path          the root of rgym's own content, laid out as the source tree
    source_tree()            -> Path | None   the source tree this package is imported from; None once installed
    trees()                  -> [Root]        the current folder and rgym's own content
    search()                 -> [Root | Package]  where content is looked for by name, in order: for a listing
    search_for(prefix)       -> [Root | Package]  where one name is looked for: only its prefix's package is loaded
    packages(group=None)     -> (Package, …)  the installed content packages; its docstring is what a package declares
    package(prefix)          -> Package | None  the one that registers a prefix
    registering(group, dir)  -> Package | None  the one whose tasks or environments folder `dir` is
    refused()                -> (Refused, …)  the prefixes that are not loaded, each with the reason
    why_refused(prefix)      -> str | None    the reason for one prefix
    own_prefixes()           -> {prefix}      the prefixes rgym uses itself, which no package may register
    in_first_party(dir)      -> bool          whether a folder is rgym's own named content, which no package may register
    version()                -> str | None    the installed rgym's version
    in_range(version, range) -> bool          whether a version lies in a range such as ">=0.1.0,<0.2.0"
    copy_shipped(tree, dest)                  the build step: what a wheel carries, copied from `tree` to `dest`

A run's output is not kept here: it goes to ./runs of the current folder (`rgym --runs-dir`). Loading this module
imports nothing but the standard library, because setup.py loads it while the package is being built; the check of
a content package's data registry imports rgym.driver.registry when a package is loaded. The names content has in
these places are rgym.discovery's.
"""

from __future__ import annotations

import contextlib
import importlib.util
import os
import re
import shutil
import sys
import types
from importlib import metadata
from pathlib import Path
from typing import Iterable, NamedTuple

__all__ = ["Root", "Package", "Refused", "first_party", "source_tree", "trees", "search", "search_for", "packages",
           "package", "registering", "refused", "why_refused", "own_prefixes", "in_first_party", "forget_packages",
           "version", "in_range", "copy_shipped", "SHIPPED_DIR", "FOLDERS", "FILES", "PACKAGE_SOURCE", "NAMED",
           "GROUPS", "RE_PREFIX", "OWN_PREFIXES", "VERSIONS_ATTR", "DATASETS_DIR", "REGISTRY_FILE"]

PACKAGE = Path(__file__).resolve().parent       # src/rgym in a checkout; <site-packages>/rgym once installed
SHIPPED_DIR = "_content"                        # the copy inside an installed package
# The folders at the top of the source tree that a wheel carries. A folder rgym ships later (the provider presets
# if they get one) is added here, and to MANIFEST.in for a source archive.
FOLDERS = ("envs", "worlds", "tasks", "examples", "images", "shim", "datasets")
# those of them whose folders give names a content package could also give (rgym.discovery); examples/ gives the
# example worlds, under rgym's own prefix `examples`, which no package gives
NAMED = ("tasks", "envs", "worlds")
# Beside them: .dockerignore keeps caches and key files out of a build context, and pyproject.toml with the
# package's source (PACKAGE_SOURCE) lets images/core/Dockerfile install rgym into the core image from an installed
# copy exactly as it does from a checkout, both being its build root. LICENSE and NOTICE go into the core image and
# the agent base image (/usr/share/licenses/rgym/), from either build root.
FILES = ("pyproject.toml", ".dockerignore", "LICENSE", "NOTICE")
PACKAGE_SOURCE = "src/rgym"
# Never copied, wherever they are: caches, key files and the output of a run or of packaging.
IGNORED = ("__pycache__", "*.pyc", "*.egg-info", ".pytest_cache", ".DS_Store", "dist", "runs", ".env", "*.env",
           SHIPPED_DIR)
# Build output, never copied either, by its path from the root of the tree: .dockerignore keeps the same two out of
# a build context. A folder named build anywhere else is content: a data recipe lives in
# worlds/<family>/<source>/build/, with the files it reads beside it.
BUILD_OUTPUT = ("build", "shim/build")


# What an installed content package registers (packages): a field of Package -> the entry-point group that gives it.
GROUPS = {"tasks": "rgym.tasks", "envs": "rgym.envs", "datasets": "rgym.datasets"}
DATASETS_DIR = "datasets"                       # the name of the folder a data registry is kept in
REGISTRY_FILE = "registry.yaml"                 # the registry in it: what a package's rgym.datasets folder holds
VERSIONS_ATTR = "RGYM_VERSIONS"                 # where a package's module states the rgym versions it works with
RE_PREFIX = re.compile(r"^[a-z][a-z0-9]{0,19}$")    # the first part of a name: a group, a family, a package's prefix
# The prefixes no package may register, beside the names of the folders in rgym's own tasks/, envs/ and worlds/.
OWN_PREFIXES = ("rgym", "relivegym", "probes", "examples")
_RE_CLAUSE = re.compile(r"^(>=|<=|==|!=|>|<)\s*([0-9]+(?:\.[0-9]+){0,3})$")
_RE_RELEASE = re.compile(r"^[0-9]+(?:\.[0-9]+)*")


class Root(NamedTuple):
    """A folder laid out as rgym's source tree (tasks/, envs/, worlds/, datasets/), which content is looked for in:
    `origin` is "." for the current folder and "rgym" for rgym's own."""
    origin: str
    path: Path


class Package(NamedTuple):
    """An installed content package under one prefix (packages): the folders one distribution registered. A group
    the distribution has no entry point in is None."""
    origin: str                 # the distribution's name, as a listing shows it
    version: str                # the distribution's version
    prefix: str                 # the entry points' name: every name from the package is <prefix>/<name>
    tasks: Path | None          # <name>/task.yaml is the task <prefix>/<name>
    envs: Path | None           # <name>/env.yaml is the environment <prefix>/<name>
    datasets: Path | None       # holds registry.yaml, the package's data registry


class Refused(NamedTuple):
    """A prefix that installed distributions registered and that is not loaded (packages): nothing is found
    under it, and `why` is the sentence a lookup of one of its names reports."""
    prefix: str
    origins: tuple[str, ...]    # the distributions that registered it
    why: str


def source_tree() -> Path | None:
    """The source tree this package is imported from: the folder whose src/ holds it, with pyproject.toml beside
    src/ (a checkout with an editable install, or src/ on the module path). None for an installed copy."""
    src = PACKAGE.parent
    if src.name == "src" and (src.parent / "pyproject.toml").is_file():
        return src.parent
    return None


def first_party() -> Path:
    """The root of rgym's own content, laid out as the source tree (FOLDERS, FILES): the copy the installed package
    carries, else the source tree it is imported from. An install made without the copy (the core image's, whose
    services read none of it) gets the copy's path all the same, and a reader finds nothing there."""
    shipped = PACKAGE / SHIPPED_DIR
    if shipped.is_dir():
        return shipped
    return source_tree() or shipped


def trees() -> list[Root]:
    """The folders laid out as the source tree that content is looked for in: the current folder, then rgym's
    own content. The current folder is listed once, as rgym's, when it is the root of rgym's own content (a
    checkout used from its root)."""
    own = Root("rgym", first_party())
    try:
        here = Path.cwd().resolve()
    except OSError:                     # the current folder was removed
        here = None
    return [own] if here is None or here == own.path.resolve() else [Root(".", here), own]


def _between(found: Iterable[Package]) -> list[Root | Package]:
    """trees() with the packages `found` in their place: after the current folder, before rgym's own content."""
    places = trees()
    return [*places[:-1], *found, places[-1]]


def search() -> list[Root | Package]:
    """Where content is looked for by name, the first that has it winning: the current folder, then the installed
    content packages (packages, each under its prefix), then rgym's own (trees). Every package is loaded: this
    is the order of a listing. One name is looked for in search_for."""
    return _between(packages())


def search_for(prefix: str | None) -> list[Root | Package]:
    """Where a name whose first part is `prefix` is looked for (None: a name of one part), in the order of
    search(). Of the content packages only the one that registers the prefix can hold the name, so only that
    one is loaded, and none for a name with no prefix. A prefix that was refused gives no package:
    why_refused(prefix) is the reason."""
    found = package(prefix) if prefix else None
    return _between(() if found is None else (found,))


def version() -> str | None:
    """The installed rgym's version; None when rgym runs from files that were not installed."""
    try:
        return metadata.version("rgym")
    except metadata.PackageNotFoundError:
        return None


def _release(text: str) -> tuple[int, ...] | None:
    """The release number a version starts with, as numbers: `0.1.0`, `0.1.0.dev0` and `0.1.0rc1` all give
    (0, 1, 0). None for a text that starts with no number."""
    m = _RE_RELEASE.match(text.strip())
    return tuple(int(x) for x in m.group(0).split(".")) if m else None


def in_range(version: str, versions: str) -> bool:
    """Whether `version` lies in the range `versions`, written as a content package states the rgym versions it
    works with: clauses joined by commas, all of which must hold, each an operator (`>=`, `>`, `<=`, `<`, `==`,
    `!=`) and a version of one to four numbers (`>=0.1.0,<0.2.0`). Only release numbers are compared, a shorter
    one filled with zeros: a development or pre-release version counts as the release it leads to, so 0.1.0.dev0
    lies in `>=0.1.0`. Raises ValueError for a range or a version that does not read."""
    have = _release(version)
    if have is None:
        raise ValueError(f"{version!r} is not a version")
    clauses = [c.strip() for c in versions.split(",")]
    for clause in clauses:
        m = _RE_CLAUSE.fullmatch(clause)
        if m is None:
            raise ValueError(f"{versions!r} is not a range of versions such as >=0.1.0,<0.2.0")
        want = tuple(int(x) for x in m.group(2).split("."))
        n = max(len(have), len(want))
        a, b = have + (0,) * (n - len(have)), want + (0,) * (n - len(want))
        if not {">=": a >= b, "<=": a <= b, ">": a > b, "<": a < b, "==": a == b, "!=": a != b}[m.group(1)]:
            return False
    return True


class _NotLoaded(Exception):
    """Why one package is refused: the words that follow its name in Refused.why."""


class _Claim(NamedTuple):
    """What one distribution registers under one prefix, as its metadata says: nothing of the package has run."""
    prefix: str
    origin: str                                 # the distribution's name
    version: str                                # the distribution's version
    points: dict[str, metadata.EntryPoint]      # a field of Package -> the entry point that gives its folder

    @property
    def shown(self) -> str:
        return f"{self.origin} {self.version}".strip()


class _Installed:
    """The installed content packages, as far as they were asked for."""

    def __init__(self, key: tuple[str, ...], claims: dict[str, _Claim], refused: dict[str, Refused]) -> None:
        self.key = key                          # the module search path the distributions were read for
        self.claims = claims                    # prefix -> its claim, for each prefix whose metadata is in order
        # prefix -> what it is: the prefixes their metadata refuses, then each one a caller asked for (_settle)
        self.settled: dict[str, Package | Refused] = dict(refused)
        self.homes: dict[str, tuple[Path, ...]] = {}    # a module -> _home of it

    def home(self, module: str) -> tuple[Path, ...]:
        if module not in self.homes:
            self.homes[module] = _home(module)
        return self.homes[module]

    def together(self, claim: _Claim) -> list[_Claim]:
        """The claims that are loaded with `claim`, itself included, in the order of their prefixes: those of
        its distribution, those of a distribution whose package folder is, holds or lies in the folder of one of
        them (single-file modules side by side, the parts of a namespace package), and so on. Two prefixes can
        give one folder only inside such a set, so the set is where that is looked for (_settle)."""
        def homes(c: _Claim) -> list[Path]:
            return [place for point in c.points.values() for place in self.home(point.module)]

        def linked(a: _Claim, b: _Claim) -> bool:
            return (a.origin, a.version) == (b.origin, b.version) or any(
                _within(x, [y]) or _within(y, [x]) for x in homes(a) for y in homes(b))

        found, rest = [claim], [c for c in self.claims.values() if c is not claim]
        while True:
            more = [c for c in rest if any(linked(c, f) for f in found)]
            if not more:
                return sorted(found, key=lambda c: c.prefix)
            found += more
            rest = [c for c in rest if c not in more]


def own_prefixes() -> frozenset[str]:
    """The prefixes rgym uses itself, which no content package may register: OWN_PREFIXES, and the name of
    every folder of its own tasks/, envs/ and worlds/ (a task's group, a utility environment, a family)."""
    own = set(OWN_PREFIXES)
    for part in NAMED:
        try:
            own.update(p.name for p in (first_party() / part).iterdir() if p.is_dir())
        except OSError:
            pass
    return frozenset(own)


def _own_named() -> list[Path]:
    """rgym's own tasks/, envs/ and worlds/: the folders whose content has rgym's names."""
    return [(first_party() / part).resolve() for part in NAMED]


def in_first_party(folder: str | os.PathLike) -> bool:
    """Whether `folder`, links followed, lies in rgym's own tasks/, envs/ or worlds/. Such a folder has the
    name rgym gives it: no content package can register it (packages)."""
    return _within(Path(folder).resolve(), _own_named())


def _home(module: str) -> tuple[Path, ...]:
    """Where the top-level package of `module` is kept, found without running it (a top-level name is only
    located): the package's folder, several for a namespace package, or the folder a single-file module lies in.
    () when it is not found as files on disk."""
    try:
        spec = importlib.util.find_spec(module.partition(".")[0])
    except Exception:               # a module made by hand with no spec, a finder that fails
        return ()
    if spec is None:
        return ()
    if spec.submodule_search_locations is not None:
        places = list(spec.submodule_search_locations)
    else:
        places = [os.path.dirname(spec.origin)] if spec.has_location and spec.origin else []
    return tuple(Path(place).resolve() for place in places)


def _within(folder: Path, places: Iterable[Path]) -> bool:
    """Whether `folder` is one of `places` or lies inside one."""
    return any(folder == place or place in folder.parents for place in places)


def _namespace_folders(module: types.ModuleType) -> list[str] | None:
    """The folders of a namespace module, its __path__, or None for a module of any other kind. Python makes a
    folder that holds no __init__.py such a module when something imports it, and sets the attribute of its
    parent package that has the folder's name to it: an entry point's attribute `tasks` for the folder `tasks/`
    then gives the module instead of the path the package's code set."""
    spec = getattr(module, "__spec__", None)
    if getattr(module, "__file__", None) is not None or spec is None or spec.origin not in (None, "namespace"):
        return None
    path = getattr(module, "__path__", None)
    return None if path is None else [str(place) for place in path]


def _load(claim: _Claim, installed: _Installed) -> Package:
    """The package of `claim`, checked as packages() says: its modules are imported here. Raises _NotLoaded."""
    folders: dict[str, Path | None] = dict.fromkeys(GROUPS)
    ranges: dict[str, object] = {}
    own = _own_named()
    for field, point in claim.points.items():
        said = f"its entry point {point.name} = {point.value!r} of {point.group}"
        home = installed.home(point.module)
        if not home:
            raise _NotLoaded(f"{said} does not load (the module {point.module.partition('.')[0]} is not found "
                             "as files on disk)")
        try:
            # what the package's code prints on import is no part of a command's output (`--json`): it goes to
            # standard error, where messages go
            with contextlib.redirect_stdout(sys.stderr):
                value = point.load()
        except BaseException as err:    # the package's own code runs here: whatever it raises is its problem,
            if isinstance(err, (KeyboardInterrupt, GeneratorExit)):     # a call of sys.exit included
                raise
            raise _NotLoaded(f"{said} does not load ({type(err).__name__}: {err})") from None
        if isinstance(value, types.ModuleType):
            places = _namespace_folders(value)
            if places is None:
                raise _NotLoaded(f"{said} gives the module {value.__name__}, not the path of a folder")
            if len(places) != 1:
                raise _NotLoaded(f"{said} gives the namespace module {value.__name__}, which spans {len(places)} "
                                 f"folders ({', '.join(places) or 'none'}), not one folder")
            value = places[0]
        if not isinstance(value, (str, os.PathLike)):
            raise _NotLoaded(f"{said} gives a {type(value).__name__}, not the path of a folder")
        folder = Path(value)
        if not folder.is_absolute() or not folder.is_dir():
            raise _NotLoaded(f"{said} gives {folder}, which is not the absolute path of a folder that exists")
        folder = folder.resolve()
        if _within(folder, own) or any(_within(place, [folder]) for place in own):
            raise _NotLoaded(f"{said} gives {folder}, which is rgym's own content ({first_party()}): a package "
                             "registers folders of its own")
        if not _within(folder, home):
            raise _NotLoaded(f"{said} gives {folder}, which is not inside the package "
                             f"({' or '.join(str(h) for h in home)}): a package registers folders of its own")
        if field == "datasets" and (folder.name != DATASETS_DIR or not (folder / REGISTRY_FILE).is_file()):
            raise _NotLoaded(f"{said} gives {folder}: a data registry is the file {REGISTRY_FILE} of a folder named "
                             f"{DATASETS_DIR}")
        folders[field] = folder
        stated = getattr(sys.modules.get(point.module), VERSIONS_ATTR, None)
        if stated is not None:
            ranges[point.module] = stated
    have = version()
    for module, stated in ranges.items():
        if not isinstance(stated, str):
            raise _NotLoaded(f"{VERSIONS_ATTR} of its module {module} is a {type(stated).__name__}, not text such "
                             "as \">=0.1.0,<0.2.0\"")
        try:
            fits = in_range(have or "0", stated)        # a range that does not read is refused whatever rgym this is
        except ValueError as err:
            raise _NotLoaded(f"{VERSIONS_ATTR} of its module {module} does not read: {err}") from None
        if have is not None and not fits:
            raise _NotLoaded(f"it works with rgym {stated} and this is rgym {have}: install the {claim.origin} "
                             f"release made for rgym {have}, or an rgym in that range")
    if folders["datasets"] is not None:
        # Every lookup of an artifact reads the registries of all loaded packages, so a file that does not read
        # must not come with a loaded package: it would stop the data of every other origin. After the versions,
        # which are the better reason for a file this rgym cannot read.
        from rgym.driver import registry
        try:
            registry.load(folders["datasets"] / REGISTRY_FILE)
        except registry.RegistryError as err:
            raise _NotLoaded(f"its data registry does not load: {err}") from None
    return Package(claim.origin, claim.version, claim.prefix, **folders)


def _entry_points() -> list[metadata.EntryPoint]:
    """Every entry point of the installed distributions, each with its distribution (`dist`); of two
    distributions of one name, only the first on the module search path, which is the one an import finds."""
    return list(metadata.entry_points())


def _read() -> _Installed:
    """The installed distributions' entry points in GROUPS, from their metadata alone: a claim for each prefix
    that may load, and the prefixes the metadata already refuses. No package's code runs."""
    fields = {group: field for field, group in GROUPS.items()}
    by_prefix: dict[str, dict[tuple[str, str], dict[str, metadata.EntryPoint]]] = {}
    for point in _entry_points():
        if point.group in fields:
            dist = getattr(point, "dist", None)     # a distribution whose metadata does not read has no name
            who = (getattr(dist, "name", None) or "an unnamed distribution", getattr(dist, "version", None) or "")
            by_prefix.setdefault(point.name, {}).setdefault(who, {})[fields[point.group]] = point
    own = own_prefixes() if by_prefix else frozenset()
    claims: dict[str, _Claim] = {}
    refused: dict[str, Refused] = {}
    for prefix in sorted(by_prefix):
        by = by_prefix[prefix]
        names = [f"{name} {ver}".strip() for name, ver in sorted(by)]
        if len(by) > 1:
            groups = sorted({point.group for registered in by.values() for point in registered.values()})
            why = (f"content packages {' and '.join(names)} both register the prefix {prefix} (entry points of "
                   f"{', '.join(groups)}): a prefix belongs to one package, so uninstall all but one of them")
        elif not RE_PREFIX.fullmatch(prefix):
            why = (f"content package {names[0]} registers the prefix {prefix!r}, which does not match "
                   f"{RE_PREFIX.pattern}: its entry points need another name")
        elif prefix in own:
            why = (f"content package {names[0]} registers the prefix {prefix}, which rgym uses itself: its entry "
                   "points need another name")
        else:
            (name, ver), registered = next(iter(by.items()))
            claims[prefix] = _Claim(prefix, name, ver, registered)
            continue
        refused[prefix] = Refused(prefix, tuple(name for name, _ in sorted(by)), why)
    return _Installed(tuple(sys.path), claims, refused)


_INSTALLED: _Installed | None = None


def _installed() -> _Installed:
    """_read(), made once for each module search path the process has had last (sys.path: where distributions
    are found)."""
    global _INSTALLED
    if _INSTALLED is None or _INSTALLED.key != tuple(sys.path):
        _INSTALLED = _read()
    return _INSTALLED


def _settle(installed: _Installed, prefix: str) -> None:
    """Load the package that registers `prefix`, once. The prefixes that could give a folder it gives are loaded
    with it (_Installed.together: in practice the other prefixes of its distribution), because one folder under
    two prefixes is refused for both, whichever is asked for first."""
    claim = installed.claims.get(prefix)
    if claim is None or prefix in installed.settled:
        return
    mates = installed.together(claim)
    loaded: dict[str, Package] = {}
    why: dict[str, str] = {}
    for c in mates:
        try:
            loaded[c.prefix] = _load(c, installed)
        except _NotLoaded as err:
            why[c.prefix] = f"content package {c.shown} (prefix {c.prefix}) is not loaded: {err}"
    for field in ("tasks", "envs"):             # the folders that give names: a registry may be shared
        shared: dict[Path, list[str]] = {}
        for found in loaded.values():
            if getattr(found, field) is not None:
                shared.setdefault(getattr(found, field), []).append(found.prefix)
        for folder, prefixes in shared.items():
            who = sorted({c.shown for c in mates if c.prefix in prefixes})
            said = (f"content package {who[0]} registers" if len(who) == 1 else
                    f"content packages {' and '.join(who)} register")
            for p in prefixes if len(prefixes) > 1 else ():
                why.setdefault(p, f"{said} one folder, {folder}, under the prefixes {' and '.join(prefixes)} "
                                  f"(entry points of {GROUPS[field]}): a folder has one prefix")
    for c in mates:
        installed.settled[c.prefix] = (Refused(c.prefix, (c.origin,), why[c.prefix]) if c.prefix in why
                                       else loaded[c.prefix])


def forget_packages() -> None:
    """Look for installed content packages again at the next call: for a process that installed, removed or
    changed one after it first asked."""
    global _INSTALLED
    _INSTALLED = None


def packages(group: str | None = None) -> tuple[Package, ...]:
    """The installed content packages, in the order of their prefixes; with `group` (a field of Package:
    "tasks", "envs" or "datasets"), those that register a folder of that group, which are then the only ones
    loaded.

    A content package is a Python distribution, installed beside rgym, that carries folders of content and no
    framework code. It registers each folder with an entry point, in its pyproject.toml:

        [project.entry-points."rgym.tasks"]
        acme = "acme_content:TASKS_DIR"
        [project.entry-points."rgym.envs"]
        acme = "acme_content:ENVS_DIR"
        [project.entry-points."rgym.datasets"]
        acme = "acme_content:DATASETS_DIR"

    with, in acme_content/__init__.py, `TASKS_DIR = Path(__file__).resolve().parent / "tasks"` and the like.

    - The group says what the folder holds (GROUPS). `rgym.tasks`: one folder per task, `<name>/task.yaml`.
      `rgym.envs`: one folder per environment, `<name>/env.yaml`. `rgym.datasets`: a folder named `datasets`
      with the package's data registry, `registry.yaml` (rgym.driver.registry); the folder that holds it is the
      registry's content root, under which its manifests and recipes are found. A package registers one, two or
      all three.
    - The entry point's name is the package's prefix (RE_PREFIX): its task `orders` is `acme/orders`, its
      environment `ledger` is `acme/ledger`. Artifact names carry no prefix. One distribution uses one prefix or
      several, each with folders of its own; one prefix belongs to one distribution.
    - The entry point's value is `module:attribute`. rgym imports the module, on the machine rgym runs on, and
      reads the attribute, which must be a `str` or an `os.PathLike`: the absolute path of a folder that exists
      on disk, inside the package (the folder of the module's top-level package; for a single-file module, the
      folder the file lies in). The folders are mounted into containers and used as build contexts, so a package
      that is read from inside an archive cannot serve them. That a package's folders are inside it is what
      lets rgym say, without running any package, which one a folder can belong to (registering).
    - Name the attribute so that it cannot be the name of a folder of the package (TASKS_DIR, not tasks). Python
      imports a folder that holds no __init__.py as a namespace module when any code asks for it, and then sets
      the package's attribute of the folder's name to that module. rgym takes such a module as the folder it
      stands for when its __path__ holds exactly one folder, and refuses any other module.
    - The module may state the rgym versions the package works with, as text in the attribute RGYM_VERSIONS
      (VERSIONS_ATTR): `RGYM_VERSIONS = ">=0.1.0,<0.2.0"`, read by in_range. It is a statement that rgym checks
      when it loads the package, and never a dependency an installer resolves. A module without it is taken to
      work with every version, and nothing is checked when rgym runs from files that were not installed
      (version() is None).

    A prefix is refused, and nothing is found under it, when: it does not match RE_PREFIX; rgym uses it itself
    (own_prefixes); two distributions register it (both are refused, and the reason names both); an entry point
    does not load, whatever its module raises or however it ends, or gives no such folder; a folder is outside
    the package, or is rgym's own content, or gives names under two prefixes (both are refused); the datasets
    folder has another name or holds no registry.yaml, or the registry does not load (so that one package's
    file never stops the data of another origin from being found); or the stated range does not read or does
    not hold this rgym's version (the reason names both versions). refused() lists these prefixes with the
    reason, which a lookup of a name under the prefix reports. A refused package never stops a name of another
    origin from being found.

    When a package's code runs. The prefixes are read from the distributions' metadata, which runs nothing. A
    package is loaded, and its modules imported, when it is first asked for: by a name under its prefix
    (package, search_for), by a folder inside it (registering), by a listing (packages, search, refused), or,
    for a package with a data registry, by a lookup in the merged registries (packages("datasets")). What a
    module prints while it is imported goes to standard error, so that it is no part of a command's output. All
    the prefixes of one distribution are loaded together, and with them those of a distribution that shares its
    folder. The distributions are read once for each module search path (sys.path) the process has;
    forget_packages() makes the next call read them again."""
    return tuple(found for found in _settled(group)
                 if isinstance(found, Package) and (group is None or getattr(found, group) is not None))


def _settled(group: str | None = None) -> list[Package | Refused]:
    """What every prefix is, in the order of the prefixes, after loading each package that registers a folder
    of `group` (None: each package): the ones loaded now and before, and the prefixes refused."""
    installed = _installed()
    for prefix, claim in installed.claims.items():
        if group is None or group in claim.points:
            _settle(installed, prefix)
    return [found for _, found in sorted(installed.settled.items())]


def package(prefix: str) -> Package | None:
    """The installed content package that registers `prefix`, loaded when it was not; None when no distribution
    registers the prefix or the prefix is refused (why_refused). No other package is loaded."""
    installed = _installed()
    _settle(installed, prefix)
    found = installed.settled.get(prefix)
    return found if isinstance(found, Package) else None


def registering(group: str, folder: str | os.PathLike) -> Package | None:
    """The installed content package whose `group` folder ("tasks" or "envs") is `folder`, links followed; None
    when there is none. Only a package that `folder` lies inside is loaded (the folder of its entry point's
    module: packages), so a folder of no package runs no package's code. The answer is the same whatever was
    loaded before."""
    d = Path(folder).resolve()
    installed = _installed()
    for prefix, claim in installed.claims.items():
        point = claim.points.get(group)
        if point is not None and _within(d, installed.home(point.module)):
            _settle(installed, prefix)
    return next((found for _, found in sorted(installed.settled.items())
                 if isinstance(found, Package) and getattr(found, group) == d), None)


def refused() -> tuple[Refused, ...]:
    """The prefixes that installed distributions register and that are not loaded, each with the reason
    (packages), in the order of the prefixes. Every package is loaded to say so."""
    return tuple(found for found in _settled() if isinstance(found, Refused))


def why_refused(prefix: str) -> str | None:
    """Why nothing is found under `prefix`: the reason its content package is refused (packages), None when
    none registers it or it is loaded. No other package is loaded."""
    installed = _installed()
    _settle(installed, prefix)
    found = installed.settled.get(prefix)
    return found.why if isinstance(found, Refused) else None


def copy_shipped(tree: str | Path, dest: str | Path) -> None:
    """Copy what a wheel carries from the source tree `tree` to `dest`, which is replaced: FOLDERS, FILES and
    PACKAGE_SOURCE at the same paths, with their file modes and hidden files (a seed tree keeps an empty folder by
    its .gitkeep), without IGNORED and BUILD_OUTPUT. Raises FileNotFoundError when `tree` lacks one of them: a wheel
    without its content would install a command that can neither build an image nor load a task."""
    tree, dest = Path(tree), Path(dest)
    parts = (*FOLDERS, *FILES, PACKAGE_SOURCE)
    missing = [p for p in parts if not (tree / p).exists()]
    if missing:
        raise FileNotFoundError(f"{tree} has no {', '.join(missing)}: rgym is built from its source tree")
    if dest.exists():
        shutil.rmtree(dest)
    by_name = shutil.ignore_patterns(*IGNORED)
    output = {tree / p for p in BUILD_OUTPUT}

    def ignore(folder: str, names: list[str]) -> set[str]:
        return set(by_name(folder, names)) | {name for name in names if Path(folder) / name in output}

    for p in parts:
        if (tree / p).is_dir():
            shutil.copytree(tree / p, dest / p, ignore=ignore)
        else:
            (dest / p).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(tree / p, dest / p)
