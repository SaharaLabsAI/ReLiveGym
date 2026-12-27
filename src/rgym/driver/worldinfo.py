"""What the listings and the cards of `rgym tasks`, `rgym envs` and `rgym harnesses` show, and a task's lock
file (`rgym debug lock`). The cards are plain values that a command prints or writes as JSON
(src/rgym/driver/listing.py): a task that was loaded, an environment and a harness, each found by name
(rgym.discovery). The data entries one task declares are rgym.driver.artifacts.task_declared's to give, as every
reader of declared data takes them, and where they stand on this machine is rgym.driver.rundata's. The lock
takes a task.yaml (or its folder), or a world.yaml of schema rgym/world/v1.

    describe_task(task)               -> dict        a task's card: its name and where it comes from, environments,
                                                     providers, assets, commitments, variants, defaults, the
                                                     shipped configs with the command that runs each, the grader
    describe_environment(found)       -> dict        an environment's name, where it comes from, its env.yaml as
                                                     loaded
    describe_harness(name)            -> dict        what a harness runs, the providers it can call, its
                                                     features, its instruction file and its run command
    lock(world_path)                  -> dict        the lock: one sha256 per item a run can see or reach; the data
                                                     entries come from the reader of declared data
                                                     (rgym.driver.artifacts.declared_in)
    write_lock(path, lock)                           indent 2, sorted keys, final newline, no timestamp
    read_lock(path)                   -> dict        a lock file (WorldInfoError when missing or unreadable)
    diff(old, new)                    -> [str]       the item paths whose values differ, sorted
    check_lock(world_path, lock_path) -> [str]       diff(the lock on disk, a fresh lock); [] when equal
    default_lock_path(world_path)     -> Path        <world>.lock.json beside the world file (task.lock.json)

None of them needs the data bytes, a model key or Docker: each data artifact's digest comes from the
environment's committed manifest (`artifacts/*.rgym-artifact.json`).

The lock's items (canonical JSON is json.dumps(sort_keys=True, separators=(",", ":"), ensure_ascii=False) in
UTF-8, so a comment-only or formatting-only YAML edit changes nothing):
- `world`: the world file (or task.yaml) as parsed by yaml.safe_load;
- `services.<name>`: `env`, the environment's env.yaml as parsed by yaml.safe_load with the world entry's overrides
  applied (`hosts`, `config` deep-merged, `writes.policy`, `budget_usd`, the world's own `data` entries in place of
  env.yaml's of the same name, `span`); no loader default is added, so a change to rgym's code alone
  leaves the lock as it was; `hosts`, the hosts it claims; `data.<name>`, each artifact's registry name and digest,
  of the entries in effect: the world entry's where it names one (rgym.manifest._world_data),
  else env.yaml's;
- `seeds.<path>`: every regular file of every seed folder, merged in the world's order (a later folder's path
  replaces an earlier one's), dot-files included, .DS_Store, *.pyc and __pycache__ left out (left_out), as
  they are left out of the copy the agent's container is seeded from (src/rgym/driver/episode.py);
- `agent_files`: the world's instruction and wake message files (`instruction`, `wake_messages/<name>`), the
  instruction a task gives one harness (`instructions/<harness>`), and the instruction files that the wakes of
  the task's default schedule name (`wake_instructions/<wake>`, and `wake_instructions/<wake>/<harness>` for one
  harness's own);
- `variants.<name>`: for a task, the files a variant names in place of the task's (`instruction`,
  `instructions/<harness>`, `wake_messages/<name>`, `seeds/<path>`) and the wake instruction files of its own
  default schedule (`wake_instructions/<wake>[/<harness>]`); a variant that names none has no item;
- `agent_image.agent/<path>`: the files of the task's agent build context (`<task>/agent/`), when it has a
  Dockerfile.
An item path names one value: `world`, `services/market/env`, `services/market/hosts`, `services/market/data/world`,
`seeds/<path>`, `agent_files/instruction`, `variants/quickstart/instructions/codex`, `agent_image/agent/Dockerfile`.

Limits: a symlink in a seed folder or the agent build context is refused (WorldInfoError), since the boot copy
keeps it and the lock would not see where it points; file modes are not in the lock. A variant's settings (its
window, its environments' config, its default schedule) are inside `world`, the file as parsed, and the files it
names are under `variants`: whichever variant and harness a run of the task takes, the instruction, wake message
and file tree files it is given by the task are in the lock. A run config shipped in the task's `configs/` folder
is a run config of its own, and neither it nor the files it names are in the task's lock.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Iterator, Mapping

import yaml

from rgym import discovery, harness
from rgym.driver import artifacts, images

__all__ = ["WorldInfoError", "lock", "write_lock", "read_lock", "diff", "check_lock",
           "default_lock_path", "LOCK_VERSION", "describe_task", "describe_environment", "describe_harness",
           "left_out", "seed_ignore"]

LOCK_VERSION = 1
# What a seed folder holds that is no part of it: files a desktop and an interpreter leave behind. Python's byte
# code is written by an install or an import and holds the path of the folder it was written in.
SKIP_FILES = (".DS_Store",)
SKIP_SUFFIXES = (".pyc",)
SKIP_DIRS = ("__pycache__",)


def left_out(name: str, is_dir: bool) -> bool:
    """Whether a file or a folder called `name` is left out of a seed folder: of the lock and of the copy the
    agent's container is seeded from alike."""
    return name in SKIP_DIRS if is_dir else (name in SKIP_FILES or name.endswith(SKIP_SUFFIXES))


def seed_ignore(folder: str, names: list[str]) -> set[str]:
    """left_out as shutil.copytree's `ignore`: the names in `folder` that a copy of a seed folder leaves out. A
    link to a folder counts as a folder, as the lock's walk counts it."""
    return {n for n in names if left_out(n, os.path.isdir(os.path.join(folder, n)))}


class WorldInfoError(ValueError):
    pass


def _canon(obj: Any) -> bytes:
    """Canonical JSON; a YAML value JSON lacks (a date) is written as its str()."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")


def _sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _rel(p: Path) -> str:
    """Repo-relative POSIX when `p` lies under the rgym tree, else absolute."""
    from rgym.manifest import ROOT
    p = Path(p).resolve()
    try:
        return p.relative_to(ROOT).as_posix()
    except ValueError:
        return p.as_posix()


def _lock_source(path: str | os.PathLike) -> tuple[Any, Any, Mapping[str, Any], Any]:
    """(the world, the file as parsed, its environment entries, the task or None) of what lock() takes. A task's
    world is read with no variant applied, as a world file's is; the task gives its variants, its instructions
    harness by harness and its default schedule. A file that is not valid YAML is a ManifestError."""
    from rgym import manifest
    p = Path(path)
    if p.is_dir() or p.name == manifest.TASK_FILE:
        task = manifest.load_task(p, models=False)
        e = manifest._Errors(task.path)
        world = manifest._effective(task.definition, e, mode=None)
        e.check()
        raw = yaml.safe_load(task.path.read_text(encoding="utf-8"))
        return world, raw, (raw.get("world") or {}).get("environments") or {}, task
    world = manifest.load_world_file(p, models=False).world()
    raw = yaml.safe_load(world.path.read_text(encoding="utf-8"))
    return world, raw, raw.get("environments") or {}, None


def _manifest(env_dir: Path, rel: str, cache: dict[Path, dict]) -> dict:
    p = (env_dir / rel).resolve()
    if p not in cache:
        cache[p] = artifacts.read_manifest(p)
    return cache[p]


def _window_seconds(window: Mapping[str, Any]) -> int | None:
    """The length of a variant's window {start, end} in seconds, `end` a time or a length from the start (`+2d`);
    None for a window with no end."""
    from rgym.manifest import parse_duration, parse_time
    start, end = window.get("start"), window.get("end")
    if not isinstance(start, str) or not isinstance(end, str):
        return None
    if end.startswith("+"):
        return int(parse_duration(end[1:]).total_seconds())
    return int((parse_time(end) - parse_time(start)).total_seconds())


def describe_task(task: Any) -> dict[str, Any]:
    """The card of the task `task` (a rgym.manifest.Task, as load_task gives it for the folder that
    rgym.discovery.find names), in plain values:

        name, origin, version   the public name; where it comes from (rgym.discovery.Found.origin: ".", "rgym", a
                                content package's distribution, None for a folder that is in none of the places
                                names are looked for); the package's version
        path, tag, summary      its folder; its tag name in image tags; its summary
        environments            per environment of its world: name (the key), environment (the name it has by
                                itself: web, relivegym/newswire), origin, dir, hosts, summary, default, modes, span,
                                feeds, image (the tag of its own image, None on the core image), data (name, mount,
                                artifact, optional, manifest: the manifest's file)
        providers               per model provider: name, hosts, models (the priced ones)
        assets                  instructions (`default` or a harness -> file), files, wake_messages, features (per
                                harness), run_file, tools
        commitments             id, file, env, kinds
        variants                name -> window ({start, end}) and seconds, the window's length
        default_variant, defaults   the variant of a run that names none; the task's defaults as written
        configs                 the shipped run configs: name, path, the command that runs each, and harness,
                                model and variant as the file writes them (None for a key it leaves to the task
                                or to a flag; a file that does not read as YAML gives all three as None)
        grader                  dir, image, data (the grader's data entries); None for a task that is not graded
    """
    from rgym import manifest
    from rgym.driver import grade
    named = discovery.name_of(discovery.TASK, task.dir)
    target = task.public_name if named.origin is not None else str(task.dir)
    environments = []
    for d in task.definition.envs:
        of = discovery.name_of(discovery.ENVIRONMENT, d.dir)
        environments.append({
            "name": d.name, "environment": of.name, "origin": of.origin, "dir": str(d.dir),
            "hosts": list(d.spec["hosts"]), "summary": d.spec.get("summary") or None, "default": d.spec["default"],
            "modes": dict(d.spec["modes"]), "span": d.spec.get("span"), "feeds": list(d.spec.get("feeds") or ()),
            "image": manifest.env_image(d.dir, task.tag) if d.spec["image"] else None,
            "data": [{"name": x["name"], "mount": x["mount"], "artifact": x.get("artifact"),
                      "optional": bool(x.get("optional")), "manifest": str(d.dir / x["manifest"])}
                     for x in d.spec["data"]]})
    routes = {r.id: r for r in task.definition.routes}
    providers = [{"name": n, "hosts": list(routes[n].hosts) if n in routes else [],
                  "models": sorted(routes[n].llm.prices) if n in routes else []} for n in task.models]
    agent = task.definition.agent
    d = task.defaults
    return {
        "name": task.public_name, "origin": named.origin, "version": named.version, "path": str(task.dir),
        "tag": task.tag, "summary": task.summary, "environments": environments, "providers": providers,
        "assets": {"instructions": {k: str(f) for k, (f, _) in agent.instructions.items()},
                   "files": [str(f) for f in agent.seed],
                   "wake_messages": {k: str(f) for k, (f, _) in agent.wake_messages.items()},
                   "features": {k: list(v) for k, v in agent.features.items()},
                   "run_file": agent.run_file.path if agent.run_file is not None else None,
                   "tools": sorted((agent.tools or {}).get("mcp_servers", {}))},
        "commitments": [{"id": c.id, "file": c.file, "env": c.env, "kinds": list(c.kinds)} for c in task.commitments],
        "variants": {name: {"window": dict(v.window or {}), "seconds": _window_seconds(v.window or {})}
                     for name, v in task.variants.items()},
        "default_variant": task.default_variant,
        "defaults": {"variant": d.variant, "run_config": d.run_config, "schedule": d.schedule,
                     "budget_usd": d.budget_usd, "budget_usd_per_day": d.budget_usd_per_day, "clock": dict(d.clock),
                     "checkpoints": dict(d.checkpoints) if d.checkpoints else None,
                     "limits": dict(d.limits) if d.limits else None},
        "configs": [{"name": n, "path": str(f), "command": f"rgym run {target} --config {n}", **_config_says(f)}
                    for n, f in manifest.task_configs(task.dir).items()],
        "grader": {"dir": str(task.grader.dir), "image": grade.grader_image(task.tag),
                   "data": [dict(t) for t in task.truth]} if task.grader is not None else None}


def _config_says(file: Path) -> dict[str, Any]:
    """The harness, the model and the variant a shipped run config writes, read as YAML and not loaded as a run:
    a config is checked when a run names it, and a card lists every config whether or not it would load now."""
    try:
        raw = yaml.safe_load(file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        raw = None
    raw = raw if isinstance(raw, dict) else {}
    agent = raw.get("agent") if isinstance(raw.get("agent"), dict) else {}
    said = {"harness": agent.get("harness"), "model": agent.get("model"), "variant": raw.get("variant")}
    return {k: v if isinstance(v, str) else None for k, v in said.items()}


def describe_environment(found: discovery.Found) -> dict[str, Any]:
    """The environment `found` (what rgym.discovery.find or .environments gives, or .name_of for a folder): its
    name, origin and version, its folder, the tag of its own image (None when it runs on the core image, or when
    the tag depends on the task that uses it), and `spec`, its env.yaml as loaded, every default filled in.
    Raises rgym.manifest.ManifestError when the file does not load."""
    from rgym import manifest
    file = found.path / discovery.FILES[discovery.ENVIRONMENT]
    e = manifest._Errors(file)
    raw, _ = manifest._read_yaml(file)
    spec = manifest._env_spec(raw, "", found.path, "nginx", e)
    e.check()
    return {"name": found.name, "origin": found.origin, "version": found.version, "dir": str(found.path),
            "image": manifest.env_image(found.path, "") if spec["image"] and found.prefix else None, "spec": spec}


def describe_harness(name: str) -> dict[str, Any]:
    """The harness `name` (one of rgym.discovery.harness_names): `summary`, what it runs, in a few words;
    `providers`, the model providers it can call as
    host -> the provider's name in the harness (None: any provider, the `command` harness); its `features`; its
    `instruction_file`; `run_command` and `resume_command`, the shell prefixes a task's text gets for
    {{run}} and {{resume}} (None under `command`: the run config's own); its `image`; `version`, the
    release rgym is tested with, for a harness `rgym build` can install at another one, else None; and `wakes`,
    whether its schedule takes wakes (`command` takes the base form only). Raises ValueError for another name."""
    if name not in discovery.harness_names():
        raise ValueError(f"no harness {name} (the harnesses: {', '.join(discovery.harness_names())})")
    p = harness.get(name)
    own = name == harness.COMMAND               # {{run}} and {{resume}} are the run config's own commands
    return {"name": name, "origin": "rgym", "summary": harness.summary(name),
            "providers": None if harness.any_provider(name) else dict(p.PROVIDERS),
            "features": list(p.FEATURES), "instruction_file": p.INSTRUCTION_FILE,
            "run_command": None if own else p.run_command(),
            "resume_command": None if own else p.run_command(resume=True),
            "image": harness.image(name) or images.AGENT_BASE_IMAGE, "version": images.tested_version(name),
            "wakes": harness.takes_wakes(name)}


def _files(root: Path) -> Iterator[tuple[str, Path]]:
    """Every regular file under `root`, as (POSIX path relative to root, path), in path order; a symlink (to a file
    or a folder) raises WorldInfoError."""
    for d, dirs, files in os.walk(root):
        dirs[:] = sorted(x for x in dirs if not left_out(x, True))
        for name in sorted(files) + dirs:
            if (Path(d) / name).is_symlink():
                raise WorldInfoError(f"{Path(d) / name}: a symlink; the lock covers regular files only")
        for name in sorted(files):
            p = Path(d) / name
            if left_out(name, False) or not p.is_file():
                continue
            yield p.relative_to(root).as_posix(), p


def _file_sha(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return "sha256:" + h.hexdigest()


def _env_value(env_dir: Path, entry: Mapping[str, Any]) -> Any:
    """env.yaml as parsed, with the world entry's overrides applied the way the loader applies them (`hosts`,
    `config` deep-merged, `writes.policy`, `budget_usd`, `data` entries replacing env.yaml's of the same name in
    env.yaml's order, `span`), and no loader default added. A world entry without `data` leaves `data` as
    env.yaml has it, so such a lock is what it was before worlds could name data."""
    from rgym.manifest import _deep_merge
    spec = yaml.safe_load((env_dir / "env.yaml").read_text(encoding="utf-8"))
    if not isinstance(spec, dict):
        return spec
    if "hosts" in entry:
        spec["hosts"] = entry["hosts"]
    if isinstance(entry.get("config"), dict):
        spec["config"] = _deep_merge(spec.get("config") or {}, entry["config"])
    if isinstance(entry.get("writes"), dict) and "policy" in entry["writes"]:
        spec["writes"] = {**(spec.get("writes") or {}), "policy": entry["writes"]["policy"]}
    if entry.get("budget_usd") is not None:
        spec["budget_usd"] = entry["budget_usd"]
    if isinstance(entry.get("data"), list) and isinstance(spec.get("data"), list):
        own = {x["name"]: x for x in entry["data"] if isinstance(x, dict) and "name" in x}
        spec["data"] = [own.get(x.get("name"), x) if isinstance(x, dict) else x for x in spec["data"]]
    if entry.get("span") is not None:
        spec["span"] = entry["span"]
    return spec


def _wake_instructions(schedule: Any, task_dir: Path) -> dict[str, str]:
    """The digests of the instruction files that the wakes of a task's default schedule name (the block as
    written, rgym.manifest.Defaults.schedule), read against the task's folder as a run reads them:
    `wake_instructions/<wake>` for the file every harness gets (a map's `default`), and
    `wake_instructions/<wake>/<harness>` for the file one harness gets in its place."""
    from rgym import manifest
    out: dict[str, str] = {}
    wakes = schedule.get("wakes") if isinstance(schedule, dict) else None
    for w in wakes if isinstance(wakes, list) else ():
        if not (isinstance(w, dict) and isinstance(w.get("id"), str) and "instruction" in w):
            continue
        # the task's load has reported what is wrong in the block, so a problem here leaves the wake out
        files = manifest._instruction_files(w["instruction"], "instruction", task_dir, manifest._Errors())
        for h, (p, _) in sorted(files.items()):
            key = f"wake_instructions/{w['id']}" + ("" if h == manifest.INSTRUCTION_DEFAULT else f"/{h}")
            out[key] = _file_sha(p)
    return out


def _variant_files(v: Any, task_dir: Path) -> dict[str, str]:
    """The digests of the files a task's variant names in place of the task's (rgym.manifest.Variant): its
    instruction, its instructions harness by harness, its wake messages and its file trees, merged as a run
    merges them, and the wake instructions of its own default schedule."""
    out: dict[str, str] = {}
    if v.instruction is not None:
        out["instruction"] = _file_sha(v.instruction[0])
    for h, (p, _) in sorted((v.instructions or {}).items()):
        if not (h == "default" and v.instruction is not None and p == v.instruction[0]):   # that is `instruction`
            out[f"instructions/{h}"] = _file_sha(p)
    for name, (p, _) in sorted((v.wake_messages or {}).items()):
        out[f"wake_messages/{name}"] = _file_sha(p)
    seeds: dict[str, str] = {}
    for folder in v.seed or ():
        for rel, p in _files(folder):
            seeds[rel] = _file_sha(p)
    out.update({f"seeds/{rel}": sha for rel, sha in sorted(seeds.items())})
    if v.defaults is not None and v.defaults.has_schedule:
        out.update(_wake_instructions(v.defaults.schedule, task_dir))
    return out


def lock(world_path: str | os.PathLike) -> dict[str, Any]:
    """The lock of a world file: {"version", "world", "digest", "items"} (module docstring); the same tree gives the
    same value."""
    world, raw, entries, task = _lock_source(world_path)
    cache: dict[Path, dict] = {}
    declared = artifacts.declared_in(world.path, truth=False)
    services = {}
    for env in world.environments:
        data = {}
        for d in declared:
            if d.env == env.name:
                m = _manifest(d.manifest.parent, d.manifest.name, cache)
                data[d.name] = {"artifact": d.artifact, "digest": m["digest"]}
        env_value = _env_value(env.dir, entries.get(env.name) or {})
        services[env.name] = {"env": _sha(_canon(env_value)), "hosts": list(env.claims), "data": data}
    seeds: dict[str, str] = {}
    for folder in world.agent.seed:
        for rel, p in _files(folder):
            seeds[rel] = _file_sha(p)
    agent_files = {}
    if world.agent.instruction is not None:
        agent_files["instruction"] = _file_sha(world.agent.instruction)
    for name, (p, _) in world.agent.wake_messages.items():
        agent_files[f"wake_messages/{name}"] = _file_sha(p)
    variants = {}
    if task is not None:
        for h, (p, _) in sorted(task.definition.agent.instructions.items()):
            if h != "default":                  # the default is `instruction`
                agent_files[f"instructions/{h}"] = _file_sha(p)
        agent_files.update(_wake_instructions(task.defaults.schedule, task.dir))
        variants = {name: own for name, v in sorted(task.definition.variants.items())
                    if (own := _variant_files(v, task.dir))}
    agent_dir = world.path.parent / "agent"
    agent_image = {}
    if (agent_dir / "Dockerfile").is_file():
        agent_image = {f"agent/{rel}": _file_sha(p) for rel, p in _files(agent_dir)}
    items = {"world": _sha(_canon(raw)), "services": services, "seeds": dict(sorted(seeds.items())),
             "agent_files": agent_files, "agent_image": agent_image}
    if variants:
        items["variants"] = variants
    return {"version": LOCK_VERSION, "world": _rel(world.path), "digest": _sha(_canon(items)), "items": items}


def default_lock_path(world_path: str | os.PathLike) -> Path:
    """<name>.lock.json beside the file (a task's folder: task.lock.json in it)."""
    p = Path(world_path)
    if p.is_dir():
        p = p / "task.yaml"
    return p.with_name(p.name[:-len(".yaml")] + ".lock.json") if p.name.endswith(".yaml") else \
        p.with_name(p.name + ".lock.json")


def write_lock(path: str | os.PathLike, lock_value: Mapping[str, Any]) -> None:
    """Write a lock: indent 2, sorted keys, a final newline; written beside and renamed into place."""
    p = Path(path)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(lock_value, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(p)


def read_lock(path: str | os.PathLike) -> dict[str, Any]:
    p = Path(path)
    try:
        value = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise WorldInfoError(f"{p}: no lock file (write it with `rgym debug lock`)") from None
    except (OSError, UnicodeDecodeError, ValueError) as e:
        raise WorldInfoError(f"{p}: cannot read the lock: {e}") from None
    if not isinstance(value, dict) or not isinstance(value.get("items"), dict):
        raise WorldInfoError(f"{p}: not a lock file (no items)")
    return value


def _is_leaf(path: tuple[str, ...]) -> bool:
    return len(path) == 4 and path[0] == "services" and path[2] == "data"


def _flat(node: Any, path: tuple[str, ...], out: dict[str, Any]) -> None:
    """The leaves of a lock's items by item path; a data entry ({artifact, digest}) is one leaf."""
    if isinstance(node, dict) and not _is_leaf(path):
        for k, v in node.items():
            _flat(v, path + (str(k),), out)
    else:
        out["/".join(path)] = node


_MISSING = object()


def diff(old: Mapping[str, Any], new: Mapping[str, Any]) -> list[str]:
    """The item paths whose values differ between two locks, sorted; `version` when only the versions differ, and
    `digest` when the items agree but a stored digest does not (an edited lock)."""
    a: dict[str, Any] = {}
    b: dict[str, Any] = {}
    _flat(old.get("items", {}), (), a)
    _flat(new.get("items", {}), (), b)
    out = sorted(k for k in a.keys() | b.keys() if a.get(k, _MISSING) != b.get(k, _MISSING))
    if not out and old.get("version") != new.get("version"):
        out = ["version"]
    if not out and old.get("digest") != new.get("digest"):
        out = ["digest"]
    return out


def check_lock(world_path: str | os.PathLike, lock_path: str | os.PathLike) -> list[str]:
    """The item paths where the lock on disk and a fresh lock of the world differ; [] when they agree."""
    return diff(read_lock(lock_path), lock(world_path))
