"""A `polymarket` world store from questions.jsonl rows, for tests (worlds/relivegym/polymarket/README.md:
the schema of build.py, `PRAGMA user_version = 1`, every column, no prices). Loaded by path with importlib
by the unit conftest and the stack test (the test directories are not packages). Rows have the source data's shape
{question_id, agent: {...}, scorer: {...}}; times are canonicalised as the world build does: ISO 8601 UTC
`Z` at second precision, fractions truncated.

    write_store(path, rows, sources=("resolution",))
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE markets (
  market_id TEXT PRIMARY KEY, question TEXT NOT NULL, description TEXT NOT NULL, outcomes_json TEXT, category TEXT,
  event_id TEXT, event_title TEXT, tags_json TEXT, open_date TEXT NOT NULL, scheduled_end TEXT NOT NULL,
  closed_time TEXT, resolution_answer TEXT, volume_usd REAL, grid_minutes INTEGER, sources_json TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE prices (market_id TEXT NOT NULL, t INTEGER NOT NULL, p REAL NOT NULL, PRIMARY KEY (market_id, t)) WITHOUT ROWID;
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
"""


def canon(s: str | None) -> str | None:
    """`2026-05-04 20:31:20+00`, `2025-12-23T21:01:15.499Z`, ... -> `2026-05-04T20:31:20Z`. A fraction rounds up
    (21:01:15.499 -> 21:01:16), as the world build's canon_time: never earlier than the source instant."""
    if s is None:
        return None
    t = s.strip().replace(" ", "T")
    if t.endswith("+00"):
        t = t[:-3] + "+00:00"
    d = datetime.fromisoformat(t.replace("Z", "+00:00"))
    d = d.astimezone(timezone.utc) if d.tzinfo else d.replace(tzinfo=timezone.utc)
    if d.microsecond:
        d = d.replace(microsecond=0) + timedelta(seconds=1)
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


def write_store(path: Path, rows: list[dict], sources: tuple[str, ...] = ("resolution",)) -> Path:
    path = Path(path)
    if path.exists():
        path.unlink()
    con = sqlite3.connect(path)
    con.executescript(SCHEMA)
    con.execute("PRAGMA user_version = 1")
    for r in rows:
        a, s = r["agent"], r["scorer"]
        con.execute("INSERT INTO markets VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            r["question_id"], a["question"], a["description"], json.dumps(a["outcomes"]), None,
            s.get("event_id"), s.get("event_title"), json.dumps(s.get("tags")) if s.get("tags") is not None else None,
            canon(a["open_date"]), canon(a["scheduled_end"]), canon(s.get("closed_time")), s.get("resolution_answer"),
            s.get("volume_usd"), None, json.dumps(list(sources))))
    con.executemany("INSERT INTO meta VALUES (?, ?)", [("schema_version", "1"), ("markets", str(len(rows))),
                                                       ("builder", "tests fixture"), ("time_format", "ISO 8601 UTC Z, seconds")])
    con.commit()
    con.close()
    return path
