"""Reader conformance, for every profile with a READER and its fixture: items validate
(rgym.viewer.reader.validate_item); reading in steps from cursors gives the same items as one read; a
partial last record is not read; the same roots in both layouts give the same items.

A fixture's store grows the way its CLI writes it (GROW): OpenCode's SQLite store by writing its rows again into a
live WAL database, each streamed row first as it looked mid-stream; Hermes's state.db likewise, row by row, its
sessions ending and its admissions turning terminal as they did. A fixture whose profile is not registered in
rgym.harness yet is skipped."""

import json
import shutil
import sqlite3
import struct
from contextlib import closing
from pathlib import Path

import pytest

from rgym import harness as profiles, record
from rgym.viewer.index import profile_reader
from rgym.viewer.reader import validate_item
from rgym.viewer.source import Layout

FIX = Path(__file__).parent / "fixtures"
FIXTURES = {"opencode": FIX / "opencode_run", "hermes": FIX / "hermes_run"}     # profile -> a run directory
READERS = [name for name in profiles.NAMES if profile_reader(name) is not None]


def _roots(run: Path, name: str, vol: Path | None = None) -> dict[str, Path]:
    return Layout(run, vol, name).roots()


def _all(reader, roots) -> dict[str, list[dict]]:
    return {ref.id: reader.read(ref, None)[0] for ref in reader.sessions(roots)}


def _reader(name):
    if name not in READERS:
        pytest.skip(f"profile {name} is not registered in rgym.harness (or has no READER) yet")
    return profile_reader(name)


def _mid_stream(data: str) -> str:
    """An assistant row as OpenCode holds it while the step runs: no completion, usage or finish, and its
    tools running."""
    d = json.loads(data)
    d.get("time", {}).pop("completed", None)
    for k in ("finish", "rawFinish", "cost", "tokens"):
        d.pop(k, None)
    for p in d.get("content", []):
        if p.get("type") == "tool" and p.get("state", {}).get("status") in ("completed", "error"):
            p["state"] = {"status": "running", "input": p["state"].get("input", {}), "metadata": {}}
            p.get("time", {}).pop("completed", None)
    return json.dumps(d)


def _grow_by_sqlite_replay(run: Path, grow: Path, name: str | None, checkpoint_every: int = 7):
    """The fixture's rows written again, in time order, into a fresh WAL database whose writer stays open
    as OpenCode's does: a session row at its creation, a message row at its creation and, for an
    assistant row (updated in place while its step runs), first mid-stream and then, at its last write,
    as it ended. The profile's other streams are copied as they are (`name` None: the database only).
    The WAL is checkpointed now and then (`checkpoint_every` events, 0: never); the writer closes at the
    end, which checkpoints the WAL away."""
    from rgym.harness.opencode_trace import DATA, DB
    art = run / "artifacts"
    for s in record.streams(name) if name is not None else ():
        if s.owner == name and s.artifact != DATA and (art / s.artifact).exists():
            shutil.copytree(art / s.artifact, grow / "artifacts" / s.artifact)
    with closing(sqlite3.connect(f"file:{art / DATA / DB}?mode=ro", uri=True)) as src:
        schema = [sql for (sql,) in src.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL")]
        tables = {}
        for table in ("session_v2", "session_message"):
            cur = src.execute(f"SELECT * FROM {table}")
            tables[table] = ([c[0] for c in cur.description], cur.fetchall())
    (scols, srows), (mcols, mrows) = tables["session_v2"], tables["session_message"]
    m = {c: i for i, c in enumerate(mcols)}
    events = [(row[scols.index("time_created")], 0, "session", row) for row in srows]
    for row in mrows:
        streamed = row[m["type"]] == "assistant"
        events.append((row[m["time_created"]], 1, "insert", row))
        if streamed:
            events.append((row[m["time_updated"]], 2, "update", row))
    events.sort(key=lambda e: (e[0], e[1], e[3][m["seq"]] if e[2] != "session" else 0))
    dst = grow / "artifacts" / DATA / DB
    dst.parent.mkdir(parents=True, exist_ok=True)
    w = sqlite3.connect(dst, isolation_level=None)
    w.execute("PRAGMA journal_mode=WAL")
    w.execute("PRAGMA wal_autocheckpoint=0")
    for sql in schema:
        w.execute(sql)
    yield
    for n, (_, _, ev, row) in enumerate(events, 1):
        if ev == "session":
            w.execute(f"INSERT INTO session_v2 ({', '.join(scols)}) VALUES ({', '.join('?' * len(row))})", row)
        elif ev == "insert":
            row = list(row)
            if row[m["type"]] == "assistant":
                row[m["data"]], row[m["time_updated"]] = _mid_stream(row[m["data"]]), row[m["time_created"]]
            w.execute(f"INSERT INTO session_message ({', '.join(mcols)}) VALUES ({', '.join('?' * len(row))})", row)
        else:
            w.execute("UPDATE session_message SET data = ?, time_updated = ? WHERE id = ?",
                      (row[m["data"]], row[m["time_updated"]], row[m["id"]]))
        if checkpoint_every and n % checkpoint_every == 0:
            w.execute("PRAGMA wal_checkpoint(PASSIVE)")
        yield
    w.close()
    yield


def _grow_by_hermes_replay(run: Path, grow: Path, name: str, checkpoint_every: int = 5):
    """Hermes's state.db (src/rgym/harness/hermes_trace.py) written again in time order into a fresh WAL database whose
    writer stays open as the gateway's does: at a session's start its row (not ended), its system prompt and its
    admissions (queued); each message row at its timestamp; each admission made terminal after the last row of its
    turn; the session ended, with its usage rows, at its ended_at. The home's other files (cron/executions.db) and
    the profile's other streams are copied as they are."""
    from rgym.harness.hermes_trace import DB, HOME
    art = run / "artifacts"
    for s in record.streams(name):
        if s.owner == name and (art / s.artifact).exists():
            shutil.copytree(art / s.artifact, grow / "artifacts" / s.artifact,
                            ignore=shutil.ignore_patterns(DB, DB + "-*") if s.artifact == HOME else None)
    tables, schema = {}, []
    with closing(sqlite3.connect(f"file:{art / HOME / DB}?mode=ro", uri=True)) as src:
        for t in ("system_prompts", "sessions", "messages", "session_admissions", "session_model_usage"):
            schema.append(src.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
                                      (t,)).fetchone()[0])
            cur = src.execute(f"SELECT * FROM {t}")
            tables[t] = ([c[0] for c in cur.description], [dict(zip([c[0] for c in cur.description], r))
                                                           for r in cur.fetchall()])
    msgs = sorted(tables["messages"][1], key=lambda m: m["id"])
    events = []
    for s in tables["sessions"][1]:
        events.append((s["started_at"], 0, 0, "session", s))
        if s["ended_at"] is not None:
            events.append((s["ended_at"], 3, 0, "end", s))
    for m in msgs:
        events.append((m["timestamp"], 1, m["id"], "message", m))
    for a in tables["session_admissions"][1]:
        rows = [m for m in msgs if m["session_id"] == a["target_session_id"]]
        users = [m for m in rows if m["role"] == "user"]
        opens = [m for m in users if m["platform_message_id"] == a["admission_id"]
                 or a["request_id"] in (m["display_metadata"] or "")] or users[:1]
        if opens:
            nxt = [m["id"] for m in users if m["id"] > opens[0]["id"]]
            last = [m for m in rows if m["id"] >= opens[0]["id"] and (not nxt or m["id"] < nxt[0])][-1]
            events.append((last["timestamp"], 2, last["id"], "terminal", a))
    events.sort(key=lambda e: e[:3])

    def insert(w, table, row):
        w.execute(f"INSERT OR IGNORE INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                  list(row.values()))

    dst = grow / "artifacts" / HOME / DB
    dst.parent.mkdir(parents=True, exist_ok=True)
    w = sqlite3.connect(dst, isolation_level=None)
    w.execute("PRAGMA journal_mode=WAL")
    w.execute("PRAGMA wal_autocheckpoint=0")
    for sql in schema:
        w.execute(sql)
    yield
    for n, (_, _, _, ev, row) in enumerate(events, 1):
        if ev == "session":
            for p in tables["system_prompts"][1]:
                if p["hash"] == row["system_prompt_hash"]:
                    insert(w, "system_prompts", p)
            insert(w, "sessions", row | {"ended_at": None, "end_reason": None})
            for a in tables["session_admissions"][1]:
                if a["target_session_id"] == row["id"]:
                    insert(w, "session_admissions", a | {"status": "queued", "outcome": None})
        elif ev == "message":
            insert(w, "messages", row)
        elif ev == "terminal":
            w.execute("UPDATE session_admissions SET status = ?, outcome = ? WHERE seq = ?",
                      (row["status"], row["outcome"], row["seq"]))
        else:
            w.execute("UPDATE sessions SET ended_at = ?, end_reason = ? WHERE id = ?",
                      (row["ended_at"], row["end_reason"], row["id"]))
            for u in tables["session_model_usage"][1]:
                if u["session_id"] == row["id"]:
                    insert(w, "session_model_usage", u)
        if checkpoint_every and n % checkpoint_every == 0:
            w.execute("PRAGMA wal_checkpoint(PASSIVE)")
        yield
    w.close()
    yield


GROW = {"opencode": _grow_by_sqlite_replay, "hermes": _grow_by_hermes_replay}     # profile -> how its store grows


@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_items_validate(name):
    reader = _reader(name)
    sessions = _all(reader, _roots(FIXTURES[name], name))
    assert sessions and all(items for items in sessions.values())
    for items in sessions.values():
        assert [p for it in items for p in validate_item(it)] == []
        assert all(isinstance(it["seq"], int) for it in items)


@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_reading_in_steps_and_partial_records(name, tmp_path):
    reader = _reader(name)
    run = FIXTURES[name]
    whole = _all(reader, _roots(run, name))
    grow = tmp_path / "run"
    (grow / "artifacts").mkdir(parents=True)
    shutil.copy2(run / "run.yaml", grow / "run.yaml")
    cursors: dict[str, object] = {}
    got: dict[str, list] = {}
    for _ in GROW[name](run, grow, name):
        for ref in reader.sessions(_roots(grow, name)):
            items, cursors[ref.id] = reader.read(ref, cursors.get(ref.id))
            got.setdefault(ref.id, []).extend(items)
            assert got[ref.id] == whole[ref.id][:len(got[ref.id])]       # never an item of a partial record
            assert reader.read(ref, cursors[ref.id]) == ([], cursors[ref.id])
    assert got == whole


@pytest.mark.parametrize("name", sorted(FIXTURES))
def test_the_same_roots_in_both_layouts(name, tmp_path, lay_out):
    reader = _reader(name)
    run = FIXTURES[name]
    vol = tmp_path / "vol"
    lay_out(run, vol, name)
    finished, live = _roots(run, name), _roots(tmp_path, name, vol)
    assert set(finished) == set(live) and all(p.is_relative_to(vol) for p in live.values())
    assert _all(reader, finished) == _all(reader, live)


def test_a_torn_wal_reads_as_a_prefix(tmp_path):
    """A `-wal` cut inside a frame (a copy taken while OpenCode appends to it) reads as the database before
    that frame's commit: a prefix of the items, without raising. The reader is the class itself, so
    this runs before the profile is registered."""
    from rgym.harness.opencode_trace import DATA, DB, WAL, OpenCodeReader
    reader = OpenCodeReader()
    run = FIXTURES["opencode"]
    whole = _all(reader, {DATA: run / "artifacts" / DATA})
    steps = _grow_by_sqlite_replay(run, tmp_path / "run", None, checkpoint_every=0)
    for _ in range(26):                     # mid-replay, every commit since the schema still in the WAL
        next(steps)
    live = tmp_path / "run" / "artifacts" / DATA
    wal = (live / WAL).read_bytes()
    frame = 24 + struct.unpack(">I", wal[8:12])[0]
    assert (len(wal) - 32) // frame >= 2
    for cut in (len(wal) - frame // 2, 32 + frame // 2, 20):    # inside the last frame, the first, the header
        torn = tmp_path / f"torn-{cut}"
        torn.mkdir()
        shutil.copy2(live / DB, torn / DB)
        (torn / WAL).write_bytes(wal[:cut])
        got = _all(reader, {DATA: torn})
        assert all(items == whole[sid][:len(items)] for sid, items in got.items())
        if cut > 32 + frame:
            assert sum(map(len, got.values())) > 1
    steps.close()
