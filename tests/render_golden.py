#!/usr/bin/env python3
"""Render the golden files the unit tests compare against, from this tree's own code.

    .venv/bin/python tests/render_golden.py            write every golden file that differs, and name it
    .venv/bin/python tests/render_golden.py --check    write nothing; exit 1 when a file differs

Run it from the checkout's root after a change that is meant to alter what a golden file holds (an image tag, a
key of the gate file, a line of a seeded config), read the diff, and commit the files with the change. The
files, and the test that reads each:

    tests/unit/driver/golden/seeds/<group>.<task>__<config>.config.toml, .crontab
        the Codex home file and the crontab of a shipped config of one of rgym's own tasks
        (tests/unit/driver/test_wakes.py); <config> is tests.<name> for a config of the task's tests/configs/
    tests/unit/task_resolution_detection/golden/seeds/relivegym.resolution-detection__<config>.config.toml, .crontab
        the same for two configs of that task (its test_arms.py)
    tests/unit/driver/golden/run_configs/<group>.<task>/<config>/run.yaml, gate.yaml, docker-compose.yaml,
                                                          schedule.json, instruction.md
        (<config> is tests/<name> for a config of the task's tests/configs/)
        what a run of each config of a task in RUN_TASKS is built from (tests/unit/driver/test_run_golden.py)

A seed file is rendered for every `<name>.config.toml` that exists in a seeds folder, so a new config is added by
creating its (empty) file and running this script. The script makes the same calls as the tests: it takes the
wall clock from the tests' own module, which it loads by path.

A run config's files are rendered for every config of a task named in RUN_TASKS: each `configs/<name>.yaml` (or
`configs/<name>/run.yaml`) and each `tests/configs/<name>.yaml`. A task is added by naming its folder there; a
config is added by adding it to its task. See run_files for the fixed inputs.
"""
from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import re
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from rgym import discovery, manifest                        # noqa: E402
from rgym.config import providers                           # noqa: E402
from rgym.driver import compose                             # noqa: E402
from rgym.driver import episode                             # noqa: E402
from rgym.harness import codex                              # noqa: E402

DRIVER = ROOT / "tests" / "unit" / "driver"
SEED_FOLDERS = (DRIVER / "golden" / "seeds", ROOT / "tests" / "unit" / "task_resolution_detection" / "golden" / "seeds")

# The tasks whose run configs have golden files, as folders below the checkout's root. The example task's configs
# render every harness, a `command` program with its own start command and crontab line, the instant-model-call
# and scaled clocks, a first-run wake, a wake with a cadence that is also the restart wake, a restart command and a
# wake message with {{window.start}} and {{window.end}} (tests/configs/scheduled.yaml); its environments have no
# real mode. The time-smoke probe's two test configs render a task's own environment and service, a provider with
# no key, and a run in each mode.
RUN_TASKS = ("tests/unit/driver/fixtures/example/tasks/relivegym/price-check", "tasks/probes/time-smoke")
RUN_GOLDEN = DRIVER / "golden" / "run_configs"   # not runs/: .gitignore keeps every runs/ folder out
# The fixed inputs of a run config's render: the key variable of every provider rgym ships, read from the packaged
# presets so that no provider a task names is left out of a config that keeps every provider with a key (the values
# are made up and reach no rendered file); the wall clock that stamps the run's name; and the compose project
# name. The clock is in 2100 so that a rendered name (price-check-21000101-0000) cannot be taken for the name of a
# run someone made. A real-mode config needs a relative window.end (+2d) to be rendered: an absolute end is, sooner
# or later, earlier than any fixed clock, and the load refuses it.
RUN_KEYS = {env: f"sk-{i}" for i, env in enumerate(sorted({
    ((yaml.safe_load((providers.PRESETS / f"{name}.yaml").read_text()) or {}).get("key") or {}).get("env")
    for name in providers.packaged()} - {None}), 1)}
RUN_NOW = datetime(2100, 1, 1, tzinfo=timezone.utc)
RUN_PROJECT = "p3f9a1c0b7e"
# What stands for a path that differs between machines and runs: the copy of the task that is rendered, the run's
# own directory (its seed trees, seccomp profile and restore directory) and the data store an artifact is read from.
TASK_DIR, RUN_DIR, DATA_DIR = "<TASK>", Path("<RUN>"), Path("<DATA>")


def _placeholder(text: str, path: str, name: str) -> str:
    """`text` with every whole occurrence of the folder `path` written `name`: one that is neither the end of a
    longer path (/etc/rgym for a checkout at /rgym) nor the start of a longer name (/rgym-old)."""
    return re.sub(rf"(?<![\w.~/-]){re.escape(path)}(?![\w.~-])", lambda _: name, text)


def _module(path: Path):
    """A test module loaded by its path: the test folders are not packages."""
    spec = importlib.util.spec_from_file_location(f"_golden_{path.stem}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def seed_source(name: str) -> Path:
    """The run config the seed files `<name>.config.toml` and `<name>.crontab` are rendered from, for a name
    `<group>.<task>__<config>`: a config of rgym's own task tasks/<group>/<task> (configs/<config>.yaml, or
    tests/configs/<rest>.yaml for a <config> written tests.<rest>)."""
    task, config = name.split("__")
    folder = ROOT / discovery.TASKS_DIR / Path(*task.split(".", 1))
    if config.startswith("tests."):
        return folder / manifest.TEST_CONFIGS_DIR / f"{config.removeprefix('tests.')}.yaml"
    return manifest.task_config(folder, config)


def seed_files() -> dict[Path, str]:
    """The Codex home file, and the crontab of a config with a cron schedule, for every config a seeds folder
    names (seed_source)."""
    now = _module(DRIVER / "conftest.py").NOW
    out: dict[Path, str] = {}
    for folder in SEED_FOLDERS:
        for f in sorted(folder.glob("*.config.toml")):
            name = f.name.removesuffix(".config.toml")
            x = manifest.load_run(seed_source(name), env=RUN_KEYS, now=now, for_create=True)
            files = codex.render_home_files(x.agent, x.world.agent.tools, x.session)
            assert files[0][0] == ".codex/config.toml", files[0][0]
            out[f] = files[0][1]
            if x.session.policy == "cron":
                out[folder / f"{name}.crontab"] = codex.render_crontab(x.session)
    return out


def _run_configs(task: Path) -> dict[str, Path]:
    """Every run config of the task in `task`, by the folder its golden files go in: a shipped config by its name,
    then a config of tests/configs/ as tests/<name>."""
    tests = task / manifest.TEST_CONFIGS_DIR
    return {**manifest.task_configs(task), **{f"tests/{f.stem}": f for f in sorted(tests.glob("*.yaml"))}}


def _make_named_trees(config: Path) -> None:
    """Create, empty, each folder of `agent.assets.files` that a config names and its user is to make (the program
    of a `command` config): the loader refuses a config whose folder is missing, and what the folder holds
    reaches no rendered file, only its path does."""
    files = (((yaml.safe_load(config.read_text()) or {}).get("agent") or {}).get("assets") or {}).get("files") or []
    for rel in files:
        if isinstance(rel, str) and not rel.startswith("/") and not (config.parent / rel).exists():
            (config.parent / rel).mkdir(parents=True)


def _run_files(x: manifest.Experiment) -> dict[str, str]:
    """The files a run is built from, rendered as Episode.create and Episode.render make them, with RUN_DIR and
    DATA_DIR in place of the run's directory and the data store: the effective run config (run.yaml), the gate
    file, the compose file, the resolved schedule and the agent's instruction after its placeholders."""
    data = {f"{env}.{entry['name']}": str(DATA_DIR / (entry.get("artifact") or entry["name"]))
            for _, env, entry in x.data_vars}
    has = {episode.SEED_CLI_DIR: bool(compose.cli_seed_files(x)),
           episode.SECCOMP_FILE: bool(episode.profiles.seccomp_enosys(x.agent.profile)),
           episode.SEED_RUN_DIR: manifest.run_file_payload(x) is not None}
    seed_cli, seccomp, seed_run = (RUN_DIR / n if has[n] else None
                                   for n in (episode.SEED_CLI_DIR, episode.SECCOMP_FILE, episode.SEED_RUN_DIR))
    return {"run.yaml": x.source_text,
            "gate.yaml": manifest.render_gate_yaml(x, 0),
            "docker-compose.yaml": compose.render(x, 0, RUN_PROJECT, data_paths=data, seed_cli=seed_cli,
                                                  seccomp=seccomp, seed_run=seed_run, limits=x.limits,
                                                  restore=RUN_DIR / episode.RESTORE_DIRNAME),
            "schedule.json": json.dumps(manifest.resolve_schedule(x).as_json(), indent=2) + "\n",
            "instruction.md": x.instruction or ""}


class RenderError(Exception):
    """A run config of a task in RUN_TASKS does not load with the fixed inputs."""


def run_files() -> dict[Path, str]:
    """The golden files of every run config of the tasks in RUN_TASKS, under RUN_GOLDEN/<group>.<task>/<config>/.
    Each task is copied to a temporary folder first, where the folders its configs name for their user to make are
    created; the copy's path is written TASK_DIR and the checkout's <ROOT>. Names are looked up from the checkout's
    root, so only rgym's own environments are found, and the run's name takes its minute from RUN_NOW. A config
    that does not load stops the render with an error that names each such config and its problems."""
    out: dict[Path, str] = {}
    refused: list[str] = []
    with tempfile.TemporaryDirectory() as tmp, contextlib.chdir(ROOT):
        for rel in RUN_TASKS:
            src = ROOT / rel
            group = src.parent.name if src.parent.parent.name == discovery.TASKS_DIR else None
            copy = Path(tmp, discovery.TASKS_DIR, *([group] if group else []), src.name)
            shutil.copytree(src, copy)
            folder = RUN_GOLDEN / (f"{group}.{src.name}" if group else src.name)

            def machine_free(text: str) -> str:
                for path in sorted({str(copy), str(copy.resolve())}, key=len, reverse=True):
                    text = _placeholder(text, path, TASK_DIR)
                return _placeholder(text, str(ROOT), "<ROOT>")

            for name, config in _run_configs(copy).items():
                _make_named_trees(config)
                try:
                    x = manifest.load_run(config, env=RUN_KEYS, now=RUN_NOW, for_create=True)
                except manifest.ManifestError as err:
                    refused.append(f"{rel}: config {name} cannot be rendered:\n{machine_free(str(err))}")
                    continue
                for file, text in _run_files(x).items():
                    out[folder / name / file] = machine_free(text)
    if refused:
        raise RenderError("\n".join(refused))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--check", action="store_true", help="write nothing; exit 1 when a golden file differs")
    args = ap.parse_args()
    try:
        files = {**seed_files(), **run_files()}
    except RenderError as err:
        print(err, file=sys.stderr)
        return 2
    different = [p for p, text in sorted(files.items()) if not p.is_file() or p.read_text() != text]
    # a run config's files that nothing renders any more: its config, or its task in RUN_TASKS, was removed
    stale = sorted(p for p in RUN_GOLDEN.rglob("*") if p.is_file() and p not in files)
    for p in different:
        if not args.check:
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(files[p])
        print(("differs: " if args.check else "written: ") + p.relative_to(ROOT).as_posix())
    for p in stale:
        if not args.check:
            p.unlink()
        print(("not rendered: " if args.check else "removed: ") + p.relative_to(ROOT).as_posix())
    if not args.check:
        for d in sorted((d for d in RUN_GOLDEN.rglob("*") if d.is_dir()), reverse=True):
            if not any(d.iterdir()):
                d.rmdir()
    print(f"{len(files)} golden files rendered; {len(different)} "
          + ("differ" if args.check else "written")
          + (f"; {len(stale)} " + ("not rendered" if args.check else "removed") if stale else ""))
    return 1 if args.check and (different or stale) else 0


if __name__ == "__main__":
    sys.exit(main())
