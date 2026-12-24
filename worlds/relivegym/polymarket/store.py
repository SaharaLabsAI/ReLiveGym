"""The reference reader of the `polymarket` world (worlds/relivegym/polymarket/README.md): the SQLite
store that build.py writes, opened read-only, served by time. Standard library only (sqlite3), so an
environment container needs nothing beyond the core image.

    store = Store("/data/polymarket/polymarket.sqlite")
    store.meta()                        -> {key: value}          build date, sources, counts, schema version
    store.market_ids()                  -> [market_id, ...]      every market, in id order
    store.market(market_id)             -> row | None            one market (below)
    store.markets(ids=None)             -> {market_id: row}      the given ids that exist, in the given order; all when None
    store.price_span(market_id)         -> (t_min, t_max) | None the stored series' bounds (None: no series)
    store.prices(market_id, start, end, until, grid_minutes=1) -> the price reply (below)
    store.close()

A row: {market_id, question, description, outcomes (list | None), category, event_id, event_title, tags
(list | None), open_date, scheduled_end, closed_time, resolution_answer, volume_usd, grid_minutes, sources
(list)}; the JSON columns decoded, times ISO 8601 UTC `Z` as stored. The store holds every field for every
market; which of them a board serves, and from when, is that board's rule: a board that
must not show scheduled_end or a resolution drops them before the row leaves its process.

`prices` keeps the semantics and output shape of the paper's `PriceStore.query` (the price API that the
breakout news task's `markets` environment serves), with the visibility bound passed in rather than computed from now and a delay:
the visible span is (start, hi] with hi = min(end, until); `level_at_start` is the last stored price at or
before min(start, hi) (forward-fill: between two points the price is the earlier point's value); `changes`
the points with start < t <= hi; `grid_minutes` > 1 keeps the last change per N-minute bucket anchored at
start, at its actual timestamp, dropping a bucket whose value equals the previous one under forward-fill
(seeded with level_at_start); hi < start gives `level_at_start` and `visible_until` None and no changes.
Times in the reply are rendered as the original did (seconds, `Z`). An unknown market raises KeyError, a
grid that is not a number >= 1 raises ValueError, as the original.

This file is the reference: a task environment copies it into its own directory byte for byte (a
container mounts only its directory) and a unit test of the task compares the copy with this file.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

__all__ = ["Store", "SCHEMA_VERSION", "COLUMNS"]

SCHEMA_VERSION = 1
COLUMNS = ("market_id", "question", "description", "outcomes_json", "category", "event_id", "event_title",
           "tags_json", "open_date", "scheduled_end", "closed_time", "resolution_answer", "volume_usd",
           "grid_minutes", "sources_json")
MMAP_BYTES = 1 << 30                 # a read-only, immutable file: let the OS page it in


def _iso(t: float) -> str:
    """The price API's rendering, as the original `iso`: seconds, UTC, `Z`."""
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _row(r: tuple) -> dict[str, Any]:
    d = dict(zip(COLUMNS, r))
    for k in ("outcomes", "tags", "sources"):
        v = d.pop(f"{k}_json")
        d[k] = None if v is None else json.loads(v)
    return d


class Store:
    """One open store. Read-only and immutable (`mode=ro&immutable=1`: no locks, no journal lookups, so a
    read-only bind mount serves it), mmap-friendly, usable from one asyncio loop."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        if not self.path.is_file():
            raise FileNotFoundError(f"{self.path}: no such store")
        self._con = sqlite3.connect(self.path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True,
                                    check_same_thread=False)
        self._con.execute(f"PRAGMA mmap_size = {MMAP_BYTES}")
        self._con.execute("PRAGMA query_only = 1")
        version = self._con.execute("PRAGMA user_version").fetchone()[0]
        if version != SCHEMA_VERSION:
            raise ValueError(f"{self.path}: schema version {version}, this reader wants {SCHEMA_VERSION}")

    def close(self) -> None:
        self._con.close()

    # ---- markets

    def meta(self) -> dict[str, str]:
        return dict(self._con.execute("SELECT key, value FROM meta ORDER BY key"))

    def market_ids(self) -> list[str]:
        return [r[0] for r in self._con.execute("SELECT market_id FROM markets ORDER BY market_id")]

    def market(self, market_id: str) -> dict[str, Any] | None:
        r = self._con.execute(f"SELECT {', '.join(COLUMNS)} FROM markets WHERE market_id = ?",
                              (market_id,)).fetchone()
        return None if r is None else _row(r)

    def markets(self, ids: Iterable[str] | None = None) -> dict[str, dict[str, Any]]:
        if ids is None:
            rows = self._con.execute(f"SELECT {', '.join(COLUMNS)} FROM markets ORDER BY market_id")
            return {r[0]: _row(r) for r in rows}
        out = {}
        for mid in ids:
            row = self.market(mid)
            if row is not None:
                out[mid] = row
        return out

    # ---- prices

    def price_span(self, market_id: str) -> tuple[int, int] | None:
        lo, hi = self._con.execute("SELECT MIN(t), MAX(t) FROM prices WHERE market_id = ?", (market_id,)).fetchone()
        return None if lo is None else (lo, hi)

    def prices(self, market_id: str, start: float, end: float, until: float, grid_minutes: int = 1) -> dict:
        if isinstance(grid_minutes, bool) \
                or not isinstance(grid_minutes, (int, float)) \
                or grid_minutes < 1:
            raise ValueError(
                "grid_minutes must be a number >= 1 (coarser replies are "
                "smaller; finer than the stored 1-minute grid is not "
                "offered)")
        if self.price_span(market_id) is None:
            raise KeyError(market_id)
        lo = start
        hi = min(end, until)
        level = self._con.execute("SELECT p FROM prices WHERE market_id = ? AND t <= ? ORDER BY t DESC LIMIT 1",
                                  (market_id, min(lo, hi))).fetchone()
        level = None if level is None else level[0]
        changes = [[t, p] for t, p in self._con.execute(
            "SELECT t, p FROM prices WHERE market_id = ? AND t > ? AND t <= ? ORDER BY t", (market_id, lo, hi))]
        if grid_minutes > 1:
            # last visible change per N-minute bucket anchored at `start`,
            # kept at its actual timestamp; consecutive equal values under
            # forward-fill collapse (dedupe seeded with level_at_start)
            step = grid_minutes * 60
            last: dict[int, list[float]] = {}
            for tt, p in changes:  # sorted, so last in bucket wins
                last[int((tt - lo) // step)] = [tt, p]
            changes, prev = [], level
            for k in sorted(last):
                tt, p = last[k]
                if p != prev:
                    changes.append([tt, p])
                    prev = p
        return {
            "market_id": market_id,
            "grid_minutes": grid_minutes,
            "sparse": "changes",  # forward-fill between points
            "level_at_start": level if hi >= lo else None,
            "changes": {"time": [_iso(t) for t, _ in changes],
                        "p": [p for _, p in changes]},
            "visible_until": _iso(hi) if hi >= lo else None,
        }
