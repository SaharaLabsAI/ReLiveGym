"""Content found by name: tasks, environments, example worlds and harnesses.

A name is looked for in the places rgym.roots.search() lists, the first that has it winning: the current folder,
then the installed content packages, then rgym's own content. A content package's code runs only when the package
is needed: a lookup loads the package of the name's prefix and no other, a folder's name (name_of) loads only a
package the folder lies inside, and only a listing loads them all. How a place gives names:

    place                               layout                                  name
    a tree: the current folder,         tasks/<group>/<name>/task.yaml          <group>/<name>
    rgym's own content                  tasks/<name>/task.yaml                  <name>
                                        envs/<name>/env.yaml                    <name>
                                        worlds/<family>/<name>/env.yaml         <family>/<name>
    a content package with prefix p     <its tasks folder>/<name>/task.yaml     p/<name>
                                        <its envs folder>/<name>/env.yaml       p/<name>
    a tree only                         examples/<name>/world.yaml              examples/<name>

The first part of a name is its prefix: a task's group, an environment's family, a content package's prefix. A name
may have none (`web`). A task's own environments (`tasks/<group>/<task>/envs/<name>/`) are not names: the task
reaches them by a path. An example world is a world.yaml with no task, which `rgym bash --world` opens by its name;
content packages give none, so a world name is looked for in the current folder and in rgym's own content only.
The harnesses are the ones rgym carries (rgym.harness).

    tasks(), environments(), worlds(), harnesses()   -> [Found]   every name, once, with the places it hides
    find(kind, name)                       -> Found | None    the first place that has the name
    places(kind, name)                     -> [Found]         every place the name is looked for, there or not
    name_of(kind, folder)                  -> Found           the name a folder has, wherever it was reached from
    refusal(name)                          -> str | None      why nothing is found under the name's prefix: a
                                                              content package that was refused (rgym.roots.refused)
    harness_names()                        -> (name, …)       the harnesses a run config may name

Every answer carries the public name and its prefix together (Found): an image tag is made from both. This module
reads no file's content: it says where a task.yaml or an env.yaml is, and rgym.manifest loads it.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterator, NamedTuple

from rgym import harness, roots

__all__ = ["Found", "TASK", "ENVIRONMENT", "WORLD", "HARNESS", "FILES", "TASKS_DIR", "ENVS_DIR", "WORLDS_DIR",
           "EXAMPLES_DIR", "tasks", "environments", "worlds", "harnesses", "harness_names", "find", "places",
           "listing", "name_of", "refusal"]

TASK, ENVIRONMENT, WORLD, HARNESS = "task", "environment", "world", "harness"
# the file whose folder is a task, an environment, an example world
FILES = {TASK: "task.yaml", ENVIRONMENT: "env.yaml", WORLD: "world.yaml"}
TASKS_DIR = "tasks"         # a tree's tasks/<group>/<name>/ is the task <group>/<name>; tasks/<name>/ the task <name>
ENVS_DIR = "envs"           # a tree's envs/<name>/ is the environment <name>
WORLDS_DIR = "worlds"       # a tree's worlds/<family>/<name>/ is the environment <family>/<name>
EXAMPLES_DIR = "examples"   # a tree's examples/<name>/ is the world examples/<name>; the prefix is rgym's own


class Found(NamedTuple):
    """One name in one place."""
    kind: str                       # TASK | ENVIRONMENT | WORLD | HARNESS
    name: str                       # the public name: relivegym/price-check, web
    prefix: str | None              # its first part: a group, a family, a content package's prefix; None: it has none
    own: str                        # its last part, which is the folder's name: price-check
    path: Path                      # the folder of the task or of the environment; a harness's module file
    # Whose the place is: "." the current folder, "rgym", or the distribution of a content package. None for a
    # folder that was reached by a path and lies in none of the places names are looked for (name_of).
    origin: str | None
    version: str | None = None      # the version of the content package it comes from
    hides: tuple["Found", ...] = () # the same name in the places after this one, which this one wins over

    @property
    def file(self) -> Path:
        """The task.yaml, the env.yaml or the world.yaml of the folder."""
        return self.path / FILES[self.kind]


def _folder(root: roots.Root | roots.Package, kind: str, prefix: str | None, own: str) -> Path | None:
    """The folder the name `<prefix>/<own>` (or `<own>`) of `kind` has in the place `root`, whether it exists or
    not; None when the place gives no such name (a content package gives names under its own prefix only, and
    no world)."""
    if kind == WORLD:
        return root.path / EXAMPLES_DIR / own if isinstance(root, roots.Root) and prefix == EXAMPLES_DIR else None
    if isinstance(root, roots.Package):
        base = root.tasks if kind == TASK else root.envs
        return base / own if base is not None and prefix == root.prefix else None
    if kind == TASK:
        return root.path / TASKS_DIR / prefix / own if prefix else root.path / TASKS_DIR / own
    return root.path / WORLDS_DIR / prefix / own if prefix else root.path / ENVS_DIR / own


def _children(folder: Path | None) -> list[Path]:
    """The folders directly in `folder`, in name order, without hidden ones and caches; [] when there is none."""
    if folder is None:
        return []
    try:
        return sorted(p for p in folder.iterdir() if p.is_dir() and not p.name.startswith((".", "__")))
    except OSError:
        return []


def _names_in(root: roots.Root | roots.Package, kind: str) -> Iterator[tuple[str | None, str, Path]]:
    """Every (prefix, own name, folder) of `kind` the place `root` has, by the layouts of the module docstring."""
    file = FILES[kind]
    if kind == WORLD:
        for d in _children(root.path / EXAMPLES_DIR) if isinstance(root, roots.Root) else ():
            if (d / file).is_file():
                yield EXAMPLES_DIR, d.name, d
    elif isinstance(root, roots.Package):
        for d in _children(root.tasks if kind == TASK else root.envs):
            if (d / file).is_file():
                yield root.prefix, d.name, d
    elif kind == TASK:
        for d in _children(root.path / TASKS_DIR):
            if (d / file).is_file():
                yield None, d.name, d           # a task with no group: the folders in it are its own
                continue
            for sub in _children(d):
                if (sub / file).is_file():
                    yield d.name, sub.name, sub
    else:
        for d in _children(root.path / ENVS_DIR):
            if (d / file).is_file():
                yield None, d.name, d
        for family in _children(root.path / WORLDS_DIR):
            for d in _children(family):
                if (d / file).is_file():
                    yield family.name, d.name, d


def _join(prefix: str | None, own: str) -> str:
    return f"{prefix}/{own}" if prefix else own


def places(kind: str, name: str) -> list[Found]:
    """Every place the task or the environment `name` is looked for, in the order of the search, whether it is
    there or not: what a message lists when the name is found nowhere. Of the content packages, only the one
    that registers the name's prefix is a place, and only that one is loaded. [] for a text that is no name
    (more than one slash, an empty part)."""
    prefix, _, own = name.rpartition("/")
    if not own or "/" in prefix or (not prefix and "/" in name) or {prefix, own} & {".", ".."}:
        return []
    out: list[Found] = []
    for root in roots.trees() if kind == WORLD else roots.search_for(prefix or None):
        folder = _folder(root, kind, prefix or None, own)
        if folder is not None:
            out.append(Found(kind, name, prefix or None, own, folder, root.origin, getattr(root, "version", None)))
    return out


def _distinct(found: list[Found]) -> list[Found]:
    """`found` without a place that is the same folder as an earlier one (a package kept in the current folder)."""
    seen: set[Path] = set()
    return [f for f in found if not (f.path.resolve() in seen or seen.add(f.path.resolve()))]


def find(kind: str, name: str) -> Found | None:
    """The task, the environment or the harness `name`: the first place of the search that has it, with the later
    places that have it too as `hides`. None when no place has it; refusal(name) then says whether a content
    package that was refused is why."""
    if kind == HARNESS:
        return next((h for h in harnesses() if h.name == name), None)
    there = _distinct([p for p in places(kind, name) if p.file.is_file()])
    return there[0]._replace(hides=tuple(there[1:])) if there else None


def listing(kind: str) -> list[Found]:
    """Every name of `kind`, once, in name order (the harnesses in rgym's own order): for a name that several
    places have, the first place of the search, with the others as `hides`."""
    if kind == HARNESS:
        return harnesses()
    by_name: dict[str, list[Found]] = {}
    for root in roots.trees() if kind == WORLD else roots.search():
        for prefix, own, folder in _names_in(root, kind):
            by_name.setdefault(_join(prefix, own), []).append(
                Found(kind, _join(prefix, own), prefix, own, folder, root.origin, getattr(root, "version", None)))
    out = []
    for name in sorted(by_name):
        there = _distinct(by_name[name])
        out.append(there[0]._replace(hides=tuple(there[1:])))
    return out


def tasks() -> list[Found]:
    """Every task that can be run by name (listing)."""
    return listing(TASK)


def environments() -> list[Found]:
    """Every environment a world can name in `use`: the utility environments, the environments of a family, and
    those of installed content packages (listing)."""
    return listing(ENVIRONMENT)


def worlds() -> list[Found]:
    """Every example world `rgym bash --world` opens by name (listing): those of the current folder and rgym's
    own. No content package is loaded."""
    return listing(WORLD)


def harness_names() -> tuple[str, ...]:
    """The harnesses a run config names in `agent.harness` (rgym.harness.NAMES): the ones that drive a model,
    then `command`, the user's own program."""
    return harness.NAMES


def harnesses() -> list[Found]:
    """The harnesses, in the order of harness_names; each is rgym's own, and its `path` is its module's file."""
    return [Found(HARNESS, n, None, n, Path(harness.get(n).__file__), "rgym") for n in harness_names()]


def name_of(kind: str, folder: str | os.PathLike) -> Found:
    """The name the folder of a task or of an environment has, wherever it was reached from (a name that was
    looked up, a path a file wrote, a folder a run recorded). A folder that an installed content package
    registers has the name the package gives it, `<prefix>/<the folder's name>`. Any other folder is named by
    the shape of its path, as a tree lays content out: `<…>/tasks/<group>/<name>` is the task `<group>/<name>`,
    `<…>/worlds/<family>/<name>` the environment `<family>/<name>`, and any other folder has its own name and no
    prefix. So an environment that a task reaches by a relative path into an installed package is the one the
    package lists, with the same image tag, and a copy of a tree in another folder names its content as the
    original does. Links in the path are followed first. The answer does not depend on the current folder, but
    for `origin`: the place of the search that holds the folder, None when none does.

    Which package registers a folder is asked of the packages the folder lies inside (rgym.roots.registering):
    no other package is loaded, and none at all for a folder of rgym's own content, which no package can
    register."""
    d = Path(folder).resolve()
    if kind == WORLD:                       # no package gives a world
        prefix = EXAMPLES_DIR if d.parent.name == EXAMPLES_DIR else None
        origin = next((r.origin for r in roots.trees() if _folder(r, kind, prefix, d.name) == d), None)
        return Found(kind, _join(prefix, d.name), prefix, d.name, d, origin)
    p = None if roots.in_first_party(d) else roots.registering("tasks" if kind == TASK else "envs", d.parent)
    if p is not None:
        return Found(kind, _join(p.prefix, d.name), p.prefix, d.name, d, p.origin, p.version)
    prefix = d.parent.name if d.parent.parent.name == (TASKS_DIR if kind == TASK else WORLDS_DIR) else None
    origin = next((r.origin for r in roots.trees() if _folder(r, kind, prefix, d.name) == d), None)
    return Found(kind, _join(prefix, d.name), prefix, d.name, d, origin)


def refusal(name: str) -> str | None:
    """Why no content package gives the task or the environment `name`, when the reason is its prefix: an
    installed content package registers the prefix and was refused (rgym.roots.packages says when). None
    otherwise. When the prefix is one of rgym's own (rgym.roots.own_prefixes), the name is still looked for in
    the current folder and in rgym's content, and the refusal is a side note to what was not found there."""
    prefix = name.rpartition("/")[0]
    return roots.why_refused(prefix) if prefix else None
