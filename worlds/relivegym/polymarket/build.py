"""Builds the `polymarket` world: one SQLite store of the Polymarket markets the three ReLiveGym question tasks
read, with bnpm's minute price series, whole span, untrimmed. The world has no environment of its own: bnpm's
markets desk, the forecast task's board and the resolution task's board mount it and apply their own window and
leak rules at request time, through a byte-for-byte copy of store.py.

    python worlds/relivegym/polymarket/build.py --date 2026-10-15 [--source ROOT] [--out DIR]

ROOT is a checkout of the ReLiveGym paper's code, which is not published (default: the folder that holds this
checkout); DIR the artifact tree (default ~/.cache/rgym/build/relivegym-polymarket-2026h1-v3/). The build reads
three sources (data built by that code) and writes DIR/polymarket.sqlite and DIR/README.txt:

- tasks/breakout_news_pm/data/built/markets.jsonl (350 rows) and data/built/prices/<market_id>.json (the
  minute change series, {"grid_hours", "points": [[t, p], ...]});
- tasks/forecast_portfolio/data/built/questions.jsonl (300 rows: an "agent" block and a "scorer" block);
- tasks/resolution_detect/data/built/questions.jsonl (609 rows, the same shape).

The `markets` table is the union of the three by market_id, agent-visible fields only (question, criteria,
outcomes, category, event, tags, open and scheduled-end dates, volume, grid) plus the two world facts
closed_time and resolution_answer, which are public from closed_time; whether a board serves them is the
board's rule. Nothing scorer-side enters the store: not t_det, easy, winnable, trap, gap_s, scored, ta_*,
t_res, the sampling strata, the forecast task's hourly prices, breakpoints or attribution labels (the leak
boundary is the build, checked by tests/unit/world_polymarket).

Precedence. The forecast and resolution boards serve their question file's agent block verbatim (the tasks
promise the verbatim resolution criteria); bnpm's markets.jsonl is a derived copy whose build stripped every
description and cut it at 2,000 characters with " [...truncated]" (the breakout news task's data build in the
paper's code). So where several sources carry a field the first in the order forecast,
resolution, bnpm wins, except volume_usd, where bnpm's unrounded float wins over the question files' rounded
dollars. A board that serves bnpm's text applies `bnpm_cut` itself (README.md). README.txt lists every
disagreement with its kind: bnpm's cut, whitespace, or edited (the text changed between the crawls). A
disagreement on closed_time or resolution_answer, or between the two question files on an agent-block
field, stops the build: one column cannot hold two truths, nor two verbatim texts.

Times are ISO 8601 UTC with `Z` at second precision (the sources mix three renderings); a fraction is
rounded up to the next second, so a stored instant is never earlier than the source's: a board's
activation or publication from it lags the original's by under a second and never leads it.

Provenance: the three inputs were never committed to the paper's code, so a commit of it pins only the code
that wrote them; the build records the sha256 of every file it reads (meta `source_*_sha256`, README.txt).

Deterministic: the same sources and --date give the same bytes on any host with the same SQLite library
(the file header carries the library's version number): fixed row order, page size 4096, no journal,
VACUUM at the end, the build date only in `meta`. A refused build leaves no file behind. Standard library
only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

NAME = "relivegym-polymarket-2026h1-v3"
SCHEMA_VERSION = 1
SOURCE_COMMIT = "not published"                         # the paper's code; its built data was never committed
DEFAULT_SOURCE = Path(__file__).resolve().parents[4]
DEFAULT_OUT = Path("~/.cache/rgym/build") / NAME
BNPM_MARKETS = Path("tasks/breakout_news_pm/data/built/markets.jsonl")
BNPM_PRICES = Path("tasks/breakout_news_pm/data/built/prices")
FORECAST = Path("tasks/forecast_portfolio/data/built/questions.jsonl")
RESOLUTION = Path("tasks/resolution_detect/data/built/questions.jsonl")
SOURCES = ("bnpm", "forecast", "resolution")             # the order of sources_json
# what the meta table and README.txt call each input: the paths above are inside the paper's code, which is not
# published, so the store names each file by what it is
SOURCE_NAMES = {
    "bnpm_markets": "markets.jsonl of the breakout news task's data build in the ReLiveGym paper's code (not published)",
    "bnpm_prices": "prices/<market_id>.json of the breakout news task's data build in the ReLiveGym paper's code "
                   "(not published)",
    "forecast": "questions.jsonl of the forecast portfolio task's data build in the ReLiveGym paper's code "
                "(not published)",
    "resolution": "questions.jsonl of the resolution detection task's data build in the ReLiveGym paper's code "
                  "(not published)"}
PRECEDENCE = ("forecast", "resolution", "bnpm")          # whose value the store keeps (module docstring)
FIRST = {"volume_usd": ("bnpm", "forecast", "resolution")}   # bnpm's float over the question files' rounded dollars
QUESTION_FILES = ("forecast", "resolution")
DB, README = "polymarket.sqlite", "README.txt"
TMP = DB + ".tmp"
PAGE_SIZE = 4096

# Agent-visible fields and the two world facts; every other key of a source row is left behind.
FIELDS = ("question", "description", "outcomes", "category", "event_id", "event_title", "tags", "open_date",
          "scheduled_end", "closed_time", "resolution_answer", "volume_usd", "grid_minutes")
TIMES = ("open_date", "scheduled_end", "closed_time")
FACTS = ("closed_time", "resolution_answer")             # a disagreement here stops the build
AGENT_FIELDS = ("question", "description", "outcomes", "open_date", "scheduled_end")   # the question files' agent block

# bnpm's description rule, as the breakout news task's data build in the paper's code applies it.
BNPM_CUT_CHARS, BNPM_CUT_MARK = 2000, " [...truncated]"

SCHEMA = f"""
CREATE TABLE markets (
  market_id TEXT PRIMARY KEY,
  question TEXT NOT NULL,
  description TEXT NOT NULL,
  outcomes_json TEXT,
  category TEXT,
  event_id TEXT,
  event_title TEXT,
  tags_json TEXT,
  open_date TEXT NOT NULL,
  scheduled_end TEXT NOT NULL,
  closed_time TEXT,
  resolution_answer TEXT,
  volume_usd REAL,
  grid_minutes INTEGER,
  sources_json TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE prices (
  market_id TEXT NOT NULL,
  t INTEGER NOT NULL,
  p REAL NOT NULL,
  PRIMARY KEY (market_id, t)
) WITHOUT ROWID;
CREATE TABLE meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
) WITHOUT ROWID;
"""


def canon_time(s: str | None) -> str | None:
    """`2026-05-04 20:31:20+00`, `2025-12-23T21:01:15.499Z`, `2026-06-29 21:43:11.983249+00` -> ISO 8601 UTC,
    seconds, `Z`. A fraction rounds up (21:01:15.499 -> 21:01:16): never earlier than the source instant."""
    if s is None:
        return None
    s = s.strip().replace(" ", "T").replace("Z", "+00:00")
    if s.endswith("+00"):
        s += ":00"
    dt = datetime.fromisoformat(s)
    dt = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    if dt.microsecond:
        dt = dt.replace(microsecond=0) + timedelta(seconds=1)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def bnpm_cut(text: str) -> str:
    """bnpm's description as its markets.jsonl holds it: stripped, cut at 2,000 characters with a mark.
    Idempotent, so a desk may apply it to any stored description, bnpm-only ones included."""
    text = text.strip()
    return text[:BNPM_CUT_CHARS] + BNPM_CUT_MARK if len(text) > BNPM_CUT_CHARS else text


def iso(t: int) -> str:
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def read_jsonl(path: Path):
    with path.open(encoding="utf-8") as f:
        for line in f:
            if line.strip():
                yield json.loads(line)


# ---- the three sources, each as {market_id: {field: value}} over FIELDS only

def from_bnpm(row: dict) -> dict:
    """markets.jsonl: flat; `volume` is the crawl's float, `start_date`/`end_date` the open and scheduled end."""
    return {"question": row["question"], "description": row["description"], "category": row["category"],
            "event_title": row["event_title"], "open_date": row["start_date"], "scheduled_end": row["end_date"],
            "closed_time": row.get("closed_time"), "volume_usd": row.get("volume"),
            "grid_minutes": row.get("grid_minutes")}


def from_question(row: dict) -> dict:
    """questions.jsonl (forecast, resolution): the agent block whole, and from the scorer block only the two
    world facts and the market metadata (event, tags, volume). The rest of the scorer block never leaves here."""
    a, s = row["agent"], row["scorer"]
    return {"question": a["question"], "description": a["description"], "outcomes": a["outcomes"],
            "open_date": a["open_date"], "scheduled_end": a["scheduled_end"],
            "closed_time": s.get("closed_time"), "resolution_answer": s.get("resolution_answer"),
            "event_id": s.get("event_id"), "event_title": s.get("event_title"), "tags": s.get("tags"),
            "volume_usd": s.get("volume_usd")}


def load_sources(source: Path) -> dict[str, dict[str, dict]]:
    out = {"bnpm": {}, "forecast": {}, "resolution": {}}
    for row in read_jsonl(source / BNPM_MARKETS):
        out["bnpm"][str(row["market_id"])] = from_bnpm(row)
    for name, path in (("forecast", FORECAST), ("resolution", RESOLUTION)):
        for row in read_jsonl(source / path):
            out[name][str(row["question_id"])] = from_question(row)
    for name, rows in out.items():
        for mid, r in rows.items():
            for k in TIMES:
                r[k] = canon_time(r.get(k))
    return out


def same(field: str, a, b) -> bool:
    """Whether two sources agree on a field: volumes at the dollar (the question files round the crawl's
    float), everything else exactly."""
    if field == "volume_usd":
        return round(a) == round(b)
    return a == b


def kind(field: str, kept, other, other_source: str) -> str:
    """What a disagreement is: bnpm's cut of the kept text (its build's strip and 2,000-character cut),
    whitespace only, or an edit between the crawls (`differs` for a non-text field)."""
    if not (isinstance(kept, str) and isinstance(other, str)):
        return "differs"
    if field == "description" and other_source == "bnpm" and other == bnpm_cut(kept):
        return "bnpm's cut"
    return "whitespace" if kept.strip() == other.strip() else "edited"


def merge(sources: dict[str, dict[str, dict]]) -> tuple[list[dict], list[tuple[str, str, str, str, str]]]:
    """The union by market_id in id order: for each field the first source in PRECEDENCE (FIRST for
    volume_usd) that carries it gives the value. Returns the rows and the disagreements (market_id, field,
    winner, loser, kind); a fact disagreement, or two question files disagreeing on their agent block, exits."""
    ids = sorted(set().union(*(set(s) for s in sources.values())))
    rows, conflicts = [], []
    for mid in ids:
        row: dict = {"market_id": mid, "sources": [n for n in SOURCES if mid in sources[n]]}
        for f in FIELDS:
            carried = [(n, sources[n][mid][f]) for n in FIRST.get(f, PRECEDENCE)
                       if mid in sources[n] and sources[n][mid].get(f) is not None]
            winner, value = carried[0] if carried else (None, None)
            for n, v in carried[1:]:
                if same(f, value, v):
                    continue
                if f in FACTS or (f in AGENT_FIELDS and winner in QUESTION_FILES and n in QUESTION_FILES):
                    sys.exit(f"market {mid}: {f} differs between {winner} ({value!r}) and {n} ({v!r})")
                conflicts.append((mid, f, winner, n, kind(f, value, v, n)))
            row[f] = value
        rows.append(row)
    return rows, conflicts


# ---- the store

def market_values(row: dict) -> tuple:
    return (row["market_id"], row["question"], row["description"],
            None if row["outcomes"] is None else json.dumps(row["outcomes"], ensure_ascii=False),
            row["category"], None if row["event_id"] is None else str(row["event_id"]), row["event_title"],
            None if row["tags"] is None else json.dumps(row["tags"], ensure_ascii=False),
            row["open_date"], row["scheduled_end"], row["closed_time"], row["resolution_answer"],
            None if row["volume_usd"] is None else float(row["volume_usd"]),
            None if row["grid_minutes"] is None else int(row["grid_minutes"]),
            json.dumps(row["sources"]))


def load_points(path: Path) -> tuple[list[tuple[int, float]], str]:
    """One market's change series, as stored: whole, sorted by t, every point, and the sha256 of the bytes
    read. Ties and unsorted input are refused rather than silently reordered (the sources are clean today)."""
    raw = path.read_bytes()
    pts = [(int(t), float(p)) for t, p in json.loads(raw.decode("utf-8"))["points"]]
    if any(b[0] <= a[0] for a, b in zip(pts, pts[1:])):
        sys.exit(f"{path}: points are not strictly increasing in t")
    return pts, hashlib.sha256(raw).hexdigest()


def build_db(path: Path, rows: list[dict], source: Path, meta: dict[str, str]) -> dict[str, str]:
    """Writes the store at `path` (replaced if present) and returns `meta` with the counts and the prices'
    input digest it recorded: sha256 over the lines "<market_id>.json <sha256>\\n" in market_id order."""
    if path.exists():
        path.unlink()
    con = sqlite3.connect(str(path), isolation_level=None)
    try:
        con.execute(f"PRAGMA page_size = {PAGE_SIZE}")
        con.execute("PRAGMA journal_mode = OFF")
        con.execute("PRAGMA synchronous = OFF")
        con.executescript(SCHEMA)
        con.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        con.execute("BEGIN")
        con.executemany("INSERT INTO markets VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", map(market_values, rows))
        n_points, n_series, t_min, t_max = 0, 0, None, None
        read = hashlib.sha256()
        for row in rows:
            f = source / BNPM_PRICES / f"{row['market_id']}.json"
            if "bnpm" not in row["sources"]:
                continue                                    # the forecast task's hourly series are never read
            if not f.is_file():
                sys.exit(f"{row['market_id']}: in markets.jsonl but no {f}")
            pts, digest = load_points(f)
            read.update(f"{f.name} {digest}\n".encode())
            con.executemany("INSERT INTO prices VALUES (?,?,?)", ((row["market_id"], t, p) for t, p in pts))
            n_series += 1
            n_points += len(pts)
            if pts:
                t_min = pts[0][0] if t_min is None else min(t_min, pts[0][0])
                t_max = pts[-1][0] if t_max is None else max(t_max, pts[-1][0])
        counts = {"markets": str(len(rows)),
                  **{f"markets_{n}": str(sum(n in r["sources"] for r in rows)) for n in SOURCES},
                  "markets_in_several_sources": str(sum(len(r["sources"]) > 1 for r in rows)),
                  "prices_markets": str(n_series), "prices_points": str(n_points),
                  "prices_t_min": "" if t_min is None else f"{t_min} {iso(t_min)}",
                  "prices_t_max": "" if t_max is None else f"{t_max} {iso(t_max)}",
                  "source_bnpm_prices_sha256": read.hexdigest()}
        meta = {**meta, **counts}
        con.executemany("INSERT INTO meta VALUES (?,?)", sorted(meta.items()))
        con.execute("COMMIT")
        con.execute("VACUUM")
    finally:
        con.close()
    return meta


def readme(meta: dict[str, str], conflicts: list[tuple[str, str, str, str, str]]) -> str:
    lines = [f"{NAME}: the market store of the Polymarket environment (worlds/relivegym/polymarket),",
             "which the ReLiveGym breakout news, forecast portfolio and resolution detection tasks read.",
             "", "Where the rows come from: Polymarket's public APIs (the market rows of gamma-api.polymarket.com, the minute",
             "price history of clob.polymarket.com), as the data builds of the ReLiveGym paper's code saved them for its",
             f"three question tasks. The store was built on {meta['build_date']} by {meta['builder']} from those",
             "builds' output files, which are not published; the sha256 of each one identifies the bytes read:",
             f"  markets.jsonl of the breakout news task             {meta['source_bnpm_markets_sha256']}",
             f"  prices/<market_id>.json of the breakout news task   {meta['source_bnpm_prices_sha256']}",
             "    (sha256 over the lines \"<market_id>.json <sha256>\" of the series read, in market_id order)",
             f"  questions.jsonl of the forecast portfolio task      {meta['source_forecast_sha256']}",
             f"  questions.jsonl of the resolution detection task    {meta['source_resolution_sha256']}",
             "The meta table repeats them (source_*_sha256), with each file's name (source_bnpm_markets, source_bnpm_prices,",
             "source_forecast, source_resolution). bnpm is the breakout news task.", "",
             f"{DB}: markets(market_id, question, description, outcomes_json, category, event_id, event_title, tags_json,",
             "  open_date, scheduled_end, closed_time, resolution_answer, volume_usd, grid_minutes, sources_json),",
             f"  prices(market_id, t, p), meta(key, value); schema version {meta['schema_version']}; read it with "
             "worlds/relivegym/polymarket/store.py.",
             f"Times: {meta['time_format']}.", "", "Counts:"]
    for k in ("markets", "markets_bnpm", "markets_forecast", "markets_resolution", "markets_in_several_sources",
              "prices_markets", "prices_points", "prices_t_min", "prices_t_max"):
        lines.append(f"  {k}: {meta[k]}")
    kinds = sorted({k for *_, k in conflicts})
    by_kind = ", ".join(f"{k} {sum(c[4] == k for c in conflicts)}" for k in kinds)
    lines += ["", f"Precedence: {meta['precedence']}.",
              f"Disagreements between sources ({len(conflicts)}{'; ' + by_kind if by_kind else ''}; the first named "
              "source's value is stored):"]
    lines += [f"  {mid} {field}: {winner} over {loser} ({k})" for mid, field, winner, loser, k in conflicts] or ["  none"]
    lines += ["bnpm's cut: the breakout news build stripped the text and cut it at 2,000 characters with \" [...truncated]\"; a",
              "desk serving that task's text applies the cut to the stored description and gets its text back.",
              "whitespace: the texts differ only in leading or trailing whitespace.",
              "edited: the text changed on Polymarket between the crawls.",
              "", "Not in the store: anything scorer-side of the three tasks (t_det, easy, winnable, trap, gap_s, scored,",
              "ta_*, t_res, the sampling strata, the forecast task's hourly prices, breakpoints, attribution labels).",
              "closed_time and resolution_answer are world facts, public from closed_time: each board decides", "whether to serve them.", ""]
    return "\n".join(lines)


def build(source: Path, out: Path, date: str) -> dict[str, str]:
    for p in (BNPM_MARKETS, FORECAST, RESOLUTION, BNPM_PRICES):
        if not (source / p).exists():
            sys.exit(f"{source / p}: not found (is --source a checkout of the paper's code?)")
    out.mkdir(parents=True, exist_ok=True)
    extra = sorted(p.name for p in out.iterdir() if p.name not in (DB, README, TMP))
    if extra:
        sys.exit(f"{out} holds files the build does not write ({', '.join(extra)}): `rgym data pack` would ship "
                 "them; move them away")
    rows, conflicts = merge(load_sources(source))
    meta = {"schema_version": str(SCHEMA_VERSION), "build_date": date, "builder": "worlds/relivegym/polymarket/build.py",
            "source_project": "ReLiveGym paper code", "source_commit": SOURCE_COMMIT,
            "source_bnpm_markets": SOURCE_NAMES["bnpm_markets"], "source_bnpm_prices": SOURCE_NAMES["bnpm_prices"],
            "source_forecast": SOURCE_NAMES["forecast"], "source_resolution": SOURCE_NAMES["resolution"],
            "source_bnpm_markets_sha256": sha256_file(source / BNPM_MARKETS),
            "source_forecast_sha256": sha256_file(source / FORECAST),
            "source_resolution_sha256": sha256_file(source / RESOLUTION),
            "precedence": f"{', '.join(PRECEDENCE)}; volume_usd: {', '.join(FIRST['volume_usd'])}",
            "field_conflicts": str(len(conflicts)), "sqlite_version": sqlite3.sqlite_version,
            "time_format": "ISO 8601 UTC, seconds, Z (fractions rounded up)"}
    tmp = out / TMP
    try:
        meta = build_db(tmp, rows, source, meta)
    except BaseException:                                   # sys.exit included: a refused build leaves nothing
        tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp, out / DB)
    (out / README).write_text(readme(meta, conflicts), encoding="utf-8")
    return meta


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--source", type=Path, default=DEFAULT_SOURCE, help="a checkout of the paper's code")
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT, help="the artifact directory to write")
    ap.add_argument("--date", required=True, help="the build date recorded in meta (YYYY-MM-DD); passed, not "
                                                  "read from the clock, so a rerun gives the same bytes")
    a = ap.parse_args(argv)
    meta = build(a.source.expanduser().resolve(), a.out.expanduser().resolve(), a.date)
    print(f"{NAME}: {meta['markets']} markets (bnpm {meta['markets_bnpm']}, forecast {meta['markets_forecast']}, "
          f"resolution {meta['markets_resolution']}; {meta['markets_in_several_sources']} in several), "
          f"{meta['prices_points']} price points over {meta['prices_markets']} markets, "
          f"{meta['field_conflicts']} field disagreements -> {a.out.expanduser()}")


if __name__ == "__main__":
    main()
