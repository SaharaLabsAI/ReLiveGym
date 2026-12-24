"""Spend totals carried into a fork.

A fork is a new episode that starts from a checkpoint of another one. Its ledger starts empty, but its budgets
must go on from what the parent had spent. So a checkpoint stores the gate's spend counters, and the fork's
gate starts from them.

The contract:

- **The meters object** (``meters_state``) is the ``meters`` of ``GET /meters``: everything the gate's spend
  counters hold at the ledger position returned with it. The driver stores it and never looks inside::

      {"version": 1,
       "routes": {"<model route id>": {"calls", "input_tokens", "cached_input_tokens", "output_tokens",
                                       "usd", "unpriced_calls", "day", "usd_day"}},
       "environments": {"<metered environment>": {"requests", "usd", "unpriced"}}}

  ``usd`` values are the exact sums (floats, not rounded): they pass through JSON unchanged. ``usd_day`` is the
  spend of UTC day ``day`` on the page clock, and ``day`` is null before the first call.
- **The carry** is ``<restore dir>/gate/carry.json``, written by the driver at a fork (``load``)::

      {"version": 1, "parent": {"episode": "<id>", "checkpoint": "<id>", "t_ns": <int>}, "meters": {...}}

  The gate reads it once, when its ledger holds no row at all, and writes it as the ledger's first row,
  ``{"ev": "fork", "parent": {...}, "meters": {...}}``, before its ``gate_start`` row. From then on the row is
  the record: a later start reads the row and ignores the file.
- **The rebuild** (``restore_meters``) takes a ``fork`` row's meters as the totals to start from; the later
  rows are replayed over them as ever. A route or environment the meters name and this gate does not have is
  ignored; one this gate has and the meters do not name starts at zero.
- **The day's spend travels with its day.** A gate that starts on that same day of the page clock goes on from
  it, so a per-day budget is not handed out twice; on a later day the day starts at zero.
- **An unusable carry stops the gate** (``CarryError``; ``python -m rgym.gate`` exits with status 2 and one line
  on stderr): starting a fork on wrong totals is worse than not starting it. The same holds for a ``fork`` row
  that cannot be read back. A carry that is absent changes nothing.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Any, Mapping

from .llm import RouteMeter
from .meter import EnvMeter

CARRY_VERSION = 1
METERS_VERSION = 1
CARRY_FILE = Path("gate") / "carry.json"        # below the restore directory ($RGYM_RESTORE_DIR)
RESTORE_DIR_ENV = "RGYM_RESTORE_DIR"
RESTORE_DIR = "/etc/rgym/restore"                 # where the compose file binds it

_ROUTE_COUNTS = ("calls", "input_tokens", "cached_input_tokens", "output_tokens", "unpriced_calls")
_ROUTE_USD = ("usd", "usd_day")
_ENV_COUNTS = ("requests", "unpriced")
_ENV_USD = ("usd",)


class CarryError(Exception):
    """A carry file, or a ledger's ``fork`` row, that is present and cannot be used."""


def meters_state(routes: Mapping[str, RouteMeter], envs: Mapping[str, EnvMeter]) -> dict:
    """The meters object of the spend counters as they are now (the module docstring has its shape)."""
    return {"version": METERS_VERSION,
            "routes": {rid: m.state() for rid, m in routes.items()},
            "environments": {name: m.state() for name, m in envs.items()}}


def _count(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _usd(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0


def _check_entries(obj: Any, where: str, counts: tuple[str, ...], usd: tuple[str, ...]) -> None:
    if not isinstance(obj, dict):
        raise CarryError(f"{where} must be an object")
    for name, entry in obj.items():
        w = f"{where}.{name}"
        if not isinstance(entry, dict):
            raise CarryError(f"{w} must be an object")
        for k in counts:
            if not _count(entry.get(k)):
                raise CarryError(f"{w}.{k} must be an integer >= 0")
        for k in usd:
            if not _usd(entry.get(k)):
                raise CarryError(f"{w}.{k} must be a finite number >= 0")


def check_meters(meters: Any, where: str = "meters") -> dict:
    """``meters`` when it is a meters object this gate can start from; ``CarryError`` otherwise. Every entry
    is checked, also those of routes and environments this gate does not have."""
    if not isinstance(meters, dict):
        raise CarryError(f"{where} must be an object")
    if meters.get("version") != METERS_VERSION or isinstance(meters.get("version"), bool):
        raise CarryError(f"{where}.version must be {METERS_VERSION}")
    _check_entries(meters.get("routes"), f"{where}.routes", _ROUTE_COUNTS, _ROUTE_USD)
    _check_entries(meters.get("environments"), f"{where}.environments", _ENV_COUNTS, _ENV_USD)
    for rid, entry in meters["routes"].items():
        day = entry.get("day")
        if day is not None and (not isinstance(day, int) or isinstance(day, bool)):
            raise CarryError(f"{where}.routes.{rid}.day must be null or an integer")
    return meters


def load(restore_dir: str | os.PathLike) -> dict | None:
    """The carry of ``restore_dir`` as ``{"parent": {...}, "meters": {...}}``, checked; None when the directory
    or the file is not there (an ordinary episode). ``CarryError`` when the file is there and unusable."""
    path = Path(restore_dir) / CARRY_FILE
    try:
        raw = path.read_bytes()
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as e:
        raise CarryError(f"{path}: cannot be read ({type(e).__name__})") from None
    try:
        obj = json.loads(raw)
    except (ValueError, RecursionError):
        raise CarryError(f"{path}: not JSON") from None
    try:
        if not isinstance(obj, dict):
            raise CarryError("must be a JSON object")
        if obj.get("version") != CARRY_VERSION or isinstance(obj.get("version"), bool):
            raise CarryError(f"version must be {CARRY_VERSION}")
        parent = obj.get("parent")
        if not isinstance(parent, dict):
            raise CarryError("parent must be an object")
        for k in ("episode", "checkpoint"):
            if not isinstance(parent.get(k), str) or not parent[k]:
                raise CarryError(f"parent.{k} must be a non-empty string")
        if not isinstance(parent.get("t_ns"), int) or isinstance(parent.get("t_ns"), bool):
            raise CarryError("parent.t_ns must be an integer")
        return {"parent": parent, "meters": check_meters(obj.get("meters"))}
    except CarryError as e:
        raise CarryError(f"{path}: {e}") from None


def restore_meters(meters: dict, routes: Mapping[str, RouteMeter], envs: Mapping[str, EnvMeter],
                   now_v: int) -> None:
    """Start this gate's counters from a checked meters object at page time ``now_v``. Names the meters have
    and this gate does not are ignored; counters the meters do not name stay at zero."""
    for rid, m in routes.items():
        if rid in meters["routes"]:
            m.restore(meters["routes"][rid], now_v)
    for name, em in envs.items():
        if name in meters["environments"]:
            em.restore(meters["environments"][name])
