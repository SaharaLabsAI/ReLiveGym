"""The clock's time state: what a later clock needs to go on from this one (pause, continue, fork).

Contract:

- ``describe`` builds the answer of ``GET /time_state``: ``{version, mode, v_realtime_ns,
  v_realtime_iso, t_wall_ns, holds, ended, end_iso, nsegments, segments_bytes, segments_sha256}``.
  The last three describe the body of ``GET /time_state/segments`` (``PageWriter.table()``) at the
  moment of the call: every record a reader maps with, ``SEG_SIZE`` bytes each.
- On disk a time state is two files in one folder: ``state.json`` (that answer) and
  ``segments.bin`` (that body). The driver writes the pair into ``<restore directory>/clock/``, and
  ``load`` reads it at the clock's start.
- ``load`` returns None when there is no ``state.json`` (the clock starts as it always did), a
  ``TimeState`` when the pair is usable, and raises ``RestoreError`` when it is there and unusable:
  another version or mode, a table that is missing, not of the stated length or hash, or not a
  table a clock can have written. ``python -m rgym.clock`` then exits with status 2 and one line on
  stderr: starting on a wrong state is worse than not starting.
- Of the state's fields a start uses ``version``, ``mode``, ``v_realtime_ns`` and the three that
  describe the table. ``holds``, ``ended``, ``end_iso`` and ``t_wall_ns`` are information: a clock
  started from a state is held by ``boot`` as a fresh one is, and its window end is RGYM_END.

Pure and synchronous, standard library only (no aiohttp): the driver may import it to check a pair
before it starts a stack on it.
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from .page import SEG_TABLE_MAX, iso
from .protocol import SEG_SIZE, SEG_STRUCT

VERSION = 1
CLOCK_DIR = "clock"                               # the clock's folder in the restore directory
STATE_NAME, SEGMENTS_NAME = "state.json", "segments.bin"
V_LIMIT_NS = 1 << 62                              # instants the page's i64 fields carry with room to spare (the
                                                  # control API's bound, service.MAX_ABS_NS)


class RestoreError(Exception):
    """A time state is present and the clock cannot start from it (exit status 2)."""


@dataclass(frozen=True)
class TimeState:
    """A saved time state that ``load`` found usable: the virtual realtime it was taken at and
    its table (the body of ``segments.bin``). ``path`` is the ``state.json`` it came from."""
    mode: str
    v_realtime_ns: int
    table: bytes
    path: Path

    @property
    def nsegments(self) -> int:
        return len(self.table) // SEG_SIZE


def describe(*, mode: str, v_realtime_ns: int, t_wall_ns: int, holds: Sequence[str], ended: bool,
             end_ns: int | None, table: bytes) -> dict:
    """The answer of ``GET /time_state`` for a clock at virtual realtime ``v_realtime_ns`` whose
    table is ``table`` (``PageWriter.table()``, read in the same step)."""
    return {"version": VERSION, "mode": mode, "v_realtime_ns": v_realtime_ns, "v_realtime_iso": iso(v_realtime_ns),
            "t_wall_ns": t_wall_ns, "holds": list(holds), "ended": bool(ended),
            "end_iso": None if end_ns is None else iso(end_ns),
            "nsegments": len(table) // SEG_SIZE, "segments_bytes": len(table),
            "segments_sha256": hashlib.sha256(table).hexdigest()}


def table_fault(table: bytes) -> str | None:
    """Why ``table`` is not a body a clock gives, or None when it is one. A whole number of
    records, at least one and no more than a table holds; every rate with a denominator (a
    reader divides by it); real and virtual starts in order (a reader searches the real starts,
    and a record never maps past the start of the next)."""
    count, rest = divmod(len(table), SEG_SIZE)
    if rest or not 1 <= count <= SEG_TABLE_MAX:
        return f"{len(table)} bytes are not 1..{SEG_TABLE_MAX} records of {SEG_SIZE} bytes"
    real = virt = 0
    for i, (r, v, _, den, _) in enumerate(SEG_STRUCT.iter_unpack(table)):
        if den == 0:
            return f"record {i} has the rate denominator 0"
        if i and (r < real or v < virt):
            return f"record {i} starts before record {i - 1}"
        real, virt = r, v
    return None


def _int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def load(restore_dir: Path | str, mode: str) -> TimeState | None:
    """The time state in ``<restore_dir>/clock/`` for a clock of ``mode``. None: there is no
    directory or no ``state.json`` in it. ``RestoreError``: there is one, and it or its table
    cannot be started from (the module docstring lists the checks)."""
    folder = Path(restore_dir) / CLOCK_DIR
    path = folder / STATE_NAME
    try:
        raw = path.read_bytes()
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as e:
        raise RestoreError(f"{path}: cannot be read ({type(e).__name__}: {e})") from None

    def bad(why: str) -> RestoreError:
        return RestoreError(f"{path}: {why}")

    try:
        doc = json.loads(raw)
    except ValueError:
        raise bad("not JSON") from None
    if not isinstance(doc, dict):
        raise bad("not a JSON object")
    if not _int(doc.get("version")) or doc["version"] != VERSION:
        raise bad(f"version {doc.get('version')!r}, this clock reads version {VERSION}")
    if doc.get("mode") != mode:
        raise bad(f"a state of mode {doc.get('mode')!r}, this clock runs in {mode!r}")
    v = doc.get("v_realtime_ns")
    if not _int(v) or abs(v) >= V_LIMIT_NS:
        raise bad(f"v_realtime_ns is not an instant: {v!r}")
    size, digest = doc.get("segments_bytes"), doc.get("segments_sha256")
    if not _int(size) or not isinstance(digest, str):
        raise bad("segments_bytes and segments_sha256 do not describe a table")
    name = SEGMENTS_NAME
    try:
        with open(folder / name, "rb") as f:
            on_file = os.fstat(f.fileno()).st_size
            table = f.read() if on_file == size else b""      # a file of another length is not read
    except OSError as e:
        raise bad(f"its table {name} cannot be read ({type(e).__name__}: {e})") from None
    if on_file != size or len(table) != size:
        raise bad(f"{name} has {on_file} bytes, the state says {size}")
    if hashlib.sha256(table).hexdigest() != digest.lower():
        raise bad(f"{name} does not have the sha256 the state says")
    if doc.get("nsegments", size // SEG_SIZE) != size // SEG_SIZE:
        raise bad(f"nsegments is {doc['nsegments']!r}, {name} holds {size // SEG_SIZE} records")
    fault = table_fault(table)
    if fault is not None:
        raise bad(f"{name} is not a table: {fault}")
    return TimeState(mode, v, table, path)


__all__ = ["CLOCK_DIR", "RestoreError", "SEGMENTS_NAME", "STATE_NAME", "TimeState", "VERSION", "describe", "load",
           "table_fault"]
