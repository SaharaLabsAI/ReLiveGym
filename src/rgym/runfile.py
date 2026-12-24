"""The file in which a run directory keeps its run's declaration, read without loading the task.

    RUN_FILE                    its name: run.yaml
    path(run_dir)               the file, when this run directory has it; None otherwise
    read(run_dir) -> Recorded   the agent's id, its harness, model and effort, the mode and the wakes
    wakes(raw)                  the wakes a parsed file declares, each with its model and effort

A run keeps `run.yaml`: the effective run config, in the keys of schema rgym/run/v1 (rgym.manifest.load_run writes
it, and reads it back). Whatever needs a fact of it without loading the task asks read(): the viewer, the run
report, the collection of a run's record, a fork.

Nothing here loads a world or imports the driver, so it works on a run directory copied to another machine.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

import yaml

__all__ = ["RUN_FILE", "Recorded", "path", "read", "wakes"]

RUN_FILE = "run.yaml"               # the effective run config of a run
DEFAULT_AGENT = "a0"                # the agent's id when the file gives none


@dataclass(frozen=True)
class Recorded:
    """What a run directory's file says of its run. Every field has a neutral value when the file is missing,
    is not a mapping, or does not give it."""
    file: Path | None = None                    # the file read; None when the run directory has none
    raw: Mapping[str, Any] = field(default_factory=dict)    # the file as parsed
    agent: str = DEFAULT_AGENT                  # the agent's id
    harness: str | None = None                  # None when the file names none
    model: str | None = None
    effort: str | None = None
    mode: str | None = None
    # each wake the run declares -> its effective {model, effort}: the wake's own, else the agent's
    wakes: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)


def path(run_dir: str | Path) -> Path | None:
    """The file `run_dir` keeps its run's declaration in: run.yaml; None when it has none."""
    file = Path(run_dir) / RUN_FILE
    return file if file.is_file() else None


def _parse(file: Path) -> dict:
    try:
        raw = yaml.safe_load(file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _block(raw: Mapping, key: str) -> Mapping:
    return raw[key] if isinstance(raw.get(key), Mapping) else {}


def wakes(raw: Mapping[str, Any]) -> dict[str, dict]:
    """Each wake the parsed run config `raw` declares under `agent.schedule.wakes` -> its effective model and
    effort: the wake's own, else the agent's; {} for a schedule that names no wake."""
    agent = _block(raw, "agent")
    listed = _block(agent, "schedule").get("wakes")
    return {w["id"]: {"model": w.get("model") or agent.get("model"), "effort": w.get("effort") or agent.get("effort")}
            for w in (listed if isinstance(listed, list) else ())
            if isinstance(w, Mapping) and isinstance(w.get("id"), str)}


def read(run_dir: str | Path) -> Recorded:
    """What `run_dir`'s file says of its run (path). Never raises: a run directory with no file, or with one
    that does not parse, gives the neutral Recorded."""
    file = path(run_dir)
    if file is None:
        return Recorded()
    raw = _parse(file)
    agent = _block(raw, "agent")
    harness, effort = agent.get("harness"), agent.get("effort")
    return Recorded(
        file=file, raw=raw,
        agent=agent["id"] if isinstance(agent.get("id"), str) and agent["id"] else DEFAULT_AGENT,
        harness=harness if isinstance(harness, str) else None,
        model=agent.get("model") if isinstance(agent.get("model"), str) else None,
        effort=effort if isinstance(effort, str) else None,
        mode=raw.get("mode") if isinstance(raw.get("mode"), str) else None,
        wakes=wakes(raw))
