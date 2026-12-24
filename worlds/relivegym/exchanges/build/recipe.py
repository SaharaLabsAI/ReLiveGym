"""The recipe of the `exchanges` environment's data (market price check): 5-minute BTC and ETH spot candles of
Binance, OKX and KuCoin from their public market-data endpoints, the incident traces from the generator beside this
file, and the price check's truth, all from one run. The code also serves binance.py beside it, the recipe of the
broker environment's data (web broker ops): Binance's candles alone and the broker truth, from a run that asks
Binance and no other venue (`serves`, below).

    python worlds/relivegym/exchanges/build/recipe.py --out DIR --work DIR \\
        --artifact relivegym-exchanges-candles-2026h1-v2 --artifact relivegym-exchanges-traces-v1 \\
        --artifact relivegym-crypto-truth-v2 --artifact relivegym-broker-truth-v2 \\
        [--window 2026-03-01T00:00:00Z 2026-03-03T00:00:00Z]

`rgym data build relivegym-exchanges-candles-2026h1-v2` starts it this way (src/rgym/recipe.py describes the
interface); `rgym data build relivegym-exchanges-binance-2026h1-v1` starts binance.py with that artifact and the
broker truth. Without --window it builds the whole span, 2026-03-01 to 2026-08-01 (6 series of 44,064 candles, about
450 requests); with one, the whole UTC days that cover it inside that span. The quick start's window, 2026-03-01 to
2026-03-03, is 8 requests and 6 series of 576 candles. No key and no variable is needed. When the broker truth is
asked for and the window ends inside one of the broker task's windows (its quick start runs two days of a two-week
window), the build goes on to that window's end: the broker environment and its truth read the candles of the whole
window.

    https://data-api.binance.vision/api/v3/klines              pages of 1,000 candles
    https://www.okx.com/api/v5/market/history-candles          pages of 300
    https://api.kucoin.com/api/ua/v1/market/kline              pages of 1,500

The venues asked are the ones the artifacts of the run need: all three for the three-venue candles or the price
check's truth, Binance alone for the Binance candles and the broker truth. If one venue asked refuses this machine or
cannot be reached, nothing is built: the price check compares all three.

An artifact is known by its name's stem, so the recipe builds what the registry names, whatever its version:

    relivegym-exchanges-candles-*  candles/<venue>/<SYMBOL>.jsonl   every candle as the venue served it, one compact
                                                                    JSON row a line, one row per open time, ascending
                                   candles/<venue>/<SYMBOL>.idx.json  the offset index the replay seeks by open time
                                                                    (../replay.py): {version, unit, stride, rows,
                                                                    first, last, entries: [[open_s, offset], ...]}
                                   meta.json                        the built span and the counts per series
    relivegym-exchanges-binance-*  candles/binance/<SYMBOL>.jsonl,   the same files of Binance alone, and its
                                   .idx.json, meta.json             meta.json; never the traces
    relivegym-exchanges-traces-*   traces/<trace>.jsonl, traces/manifest.json, limiters.yaml, limiters.json,
                                   generator_params_v1.json         the incident traces (generate_traces.py) and the
                                                                    replay's rate-limiter settings; no network. When
                                                                    the run is not asked for a traces artifact, these
                                                                    files go into the candles artifact instead
    relivegym-crypto-truth-*       <SYMBOL>/<venue>.csv, meta.json  open_time_ms,close of every candle of the same run:
                                                                    what the price check's grader takes its median of
    relivegym-broker-truth-*       truth.json                       the broker's fixed schedule and duty roster for
                                                                    every window the task's variants give, computed
                                                                    by the environment's own module (broker_world.py)
                                                                    from the same run's Binance candles; built only
                                                                    when the run holds those days, else skipped

Rows are the venues' own: Binance [open_ms, open, high, low, close, volume, close_ms, quote volume, trades, taker
base, taker quote, ignore], OKX [open_ms, open, high, low, close, volume, volume in currency, quote volume, confirm],
KuCoin [open_s, open, high, low, close, volume, turnover]. Candles fetched on another day can differ from an earlier
copy where a venue corrected its history, so a build is compared with the registered artifact row by row, not
trusted to have its bytes.
"""
from __future__ import annotations

import hashlib
import json
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml

from rgym import recipe

HERE = Path(__file__).resolve().parent
CANDLES, BINANCE, TRACES, PRICE_TRUTH, BROKER_TRUTH = ("candles", "Binance candles", "traces", "price truth",
                                                       "broker truth")
STEMS = {"relivegym-exchanges-candles-": CANDLES, "relivegym-exchanges-binance-": BINANCE,
         "relivegym-exchanges-traces-": TRACES, "relivegym-crypto-truth-": PRICE_TRUTH,
         "relivegym-broker-truth-": BROKER_TRUTH}

SPAN = (datetime(2026, 3, 1, tzinfo=timezone.utc), datetime(2026, 8, 1, tzinfo=timezone.utc))
CANDLE_SECONDS = 300
STRIDE = 256                                    # rows between two entries of the offset index
SYMBOLS = ("BTC", "ETH")                        # the price check's roster
PER_SECOND = 4                                  # requests a second to each venue: under each one's public limit

# venue: the endpoint, its page size in candles, the unit of the open time in its rows (ms or s), the symbol's spelling
VENUES = {
    "binance": {"name": "Binance", "url": "https://data-api.binance.vision/api/v3/klines", "page": 1000,
                "unit": 1000, "symbol": "{sym}USDT"},
    "okx": {"name": "OKX", "url": "https://www.okx.com/api/v5/market/history-candles", "page": 300,
            "unit": 1000, "symbol": "{sym}-USDT"},
    "kucoin": {"name": "KuCoin", "url": "https://api.kucoin.com/api/ua/v1/market/kline", "page": 1500,
               "unit": 1, "symbol": "{sym}-USDT"},
}
DEPENDS = ("the data cannot be built from here: the price check needs candles of all three exchanges, the broker "
           "task Binance's; the Data page of the rgym documentation (docs/data.md in the repository) lists the hosts "
           "the recipe calls")

BROKER_TASK = Path("tasks/relivegym/broker-ops")
BROKER_ENV = BROKER_TASK / "envs" / "broker"


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ------------------------------------------------------------------------------------------------- the venues

def params_of(venue: str, symbol: str, page_start: int, page_end: int) -> dict[str, Any]:
    """The query of one page: the candles that open in [page_start, page_end), both in epoch seconds."""
    if venue == "binance":
        return {"symbol": symbol, "interval": "5m", "startTime": page_start * 1000,
                "endTime": page_end * 1000 - 1, "limit": 1000}
    if venue == "okx":                          # rows older than `after`, newest first
        return {"instId": symbol, "bar": "5m", "after": page_end * 1000, "limit": 300}
    return {"tradeType": "SPOT", "symbol": symbol, "interval": "5min", "startAt": page_start,
            "endAt": page_end - 1}


def rows_of(venue: str, payload: Any) -> list[list]:
    """The candle rows of one answer, as the venue wrote them. An answer in the venue's error shape ends the recipe."""
    if venue == "binance":
        if isinstance(payload, list):
            return payload
    elif venue == "okx":
        if isinstance(payload, dict) and payload.get("code") == "0" and isinstance(payload.get("data"), list):
            return payload["data"]
    elif isinstance(payload, dict) and payload.get("code") == "200000":
        data = payload.get("data")
        rows = data.get("list") if isinstance(data, dict) else data
        if isinstance(rows, list):
            return rows
    shown = json.dumps(payload)[:200] if not isinstance(payload, (bytes, str)) else str(payload)[:200]
    raise recipe.RecipeExit(f"{VENUES[venue]['name']} answered with an error or an unknown shape: {shown}")


def pages(venue: str, start: int, end: int) -> list[tuple[int, int]]:
    """[page_start, page_end) in epoch seconds, covering [start, end)."""
    width = VENUES[venue]["page"] * CANDLE_SECONDS
    return [(t, min(t + width, end)) for t in range(start, end, width)]


def series(venue: str, answers: list[Any], start: int, end: int) -> dict[str, Any]:
    """One venue's rows for one symbol from its answers in page order: every row that opens in [start, end), one per
    open time (a later page wins), ascending by open time."""
    unit = VENUES[venue]["unit"]
    by_open: dict[int, list] = {}
    seen = 0
    for payload in answers:
        for row in rows_of(venue, payload):
            t = int(row[0]) // unit
            if start <= t < end:
                by_open[t] = row
                seen += 1
    rows = sorted(by_open.items())
    return {"unit": unit, "rows": rows, "pages": len(answers), "duplicates": seen - len(rows)}


def fetch(run: recipe.Run, start: int, end: int, venues: tuple[str, ...] = tuple(VENUES)
          ) -> dict[tuple[str, str], dict[str, Any]]:
    """(venue, SYMBOL) -> series(), for the venues asked (by default all three) and both symbols."""
    out: dict[tuple[str, str], dict[str, Any]] = {}
    try:
        for venue in venues:
            v = VENUES[venue]
            client = run.client(v["name"], v["url"], per_second=PER_SECOND, headers={"Accept": "application/json"})
            for sym in SYMBOLS:
                symbol = v["symbol"].format(sym=sym)
                answers = [client.get_json(v["url"], params_of(venue, symbol, a, b),
                                           check=lambda payload, venue=venue: rows_of(venue, payload))
                           for a, b in pages(venue, start, end)]
                s = series(venue, answers, start, end)
                if not s["rows"]:
                    raise recipe.Gone(f"{v['name']} served no {symbol} candles between {iso(start)} and {iso(end)}")
                expected = (end - start) // CANDLE_SECONDS
                run.say(f"{v['name']} {symbol}: {len(s['rows'])} of {expected} candles, {s['pages']} pages")
                if len(s["rows"]) < expected:
                    have = {t for t, _ in s["rows"]}
                    first = next(t for t in range(start, end, CANDLE_SECONDS) if t not in have)
                    raise recipe.Gone(f"{v['name']} served {len(s['rows'])} of the {expected} {symbol} candles "
                                      f"between {iso(start)} and {iso(end)}; the first one missing opens at "
                                      f"{iso(first)}")
                out[(venue, symbol)] = s
    except recipe.Unreachable as e:
        raise recipe.Unreachable(f"{e}\n{DEPENDS}") from None
    return out


# ------------------------------------------------------------------------------------------------ the writers

def write_series(path: Path, s: dict[str, Any]) -> dict[str, Any]:
    """The rows as JSON lines and the offset index beside them; returns the series' counts for meta.json."""
    rows = s["rows"]
    entries = []
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as f:
        for i, (t, row) in enumerate(rows):
            if i % STRIDE == 0:
                entries.append([t, f.tell()])
            f.write(json.dumps(row, separators=(",", ":")).encode() + b"\n")
        size = f.tell()
    index = {"version": 1, "unit": s["unit"], "stride": STRIDE, "rows": len(rows),
             "first": rows[0][0], "last": rows[-1][0], "entries": entries}
    path.with_name(path.stem + ".idx.json").write_text(json.dumps(index, separators=(",", ":")) + "\n")
    return {"rows": len(rows), "pages": s["pages"], "duplicates": s["duplicates"], "bytes": size,
            "first_open": iso(rows[0][0]), "last_open": iso(rows[-1][0])}


def write_candles(out: Path, got: dict[tuple[str, str], dict[str, Any]], name: str | None,
                  span: tuple[int, int]) -> dict[str, Any]:
    """candles/<venue>/<SYMBOL>.jsonl with their indexes, and meta.json; returns meta.json's content."""
    shutil.rmtree(out / "candles", ignore_errors=True)
    counts: dict[str, dict[str, Any]] = {}
    for (venue, symbol), s in sorted(got.items()):
        counts.setdefault(venue, {})[symbol] = write_series(out / "candles" / venue / f"{symbol}.jsonl", s)
    meta = {"artifact": name, "version": 1, "candle_seconds": CANDLE_SECONDS, "stride": STRIDE,
            "span": {"start": iso(span[0]), "end": iso(span[1])}, "candles": counts,
            "sources": {venue: VENUES[venue]["url"] for venue in sorted({venue for venue, _ in got})}}
    recipe.write_json(out / "meta.json", meta)
    return meta


def write_traces(out: Path) -> dict[str, Any]:
    """traces/, limiters.yaml, limiters.json and generator_params_v1.json; returns the generator's manifest."""
    generator = recipe.load_module(HERE / "generate_traces.py", "rgym_exchanges_generate_traces")
    shutil.rmtree(out / "traces", ignore_errors=True)
    manifest = generator.generate(out / "traces")
    shutil.copyfile(HERE / "limiters.yaml", out / "limiters.yaml")
    recipe.write_json(out / "limiters.json", yaml.safe_load((HERE / "limiters.yaml").read_text(encoding="utf-8")))
    shutil.copyfile(HERE / "generator_params_v1.json", out / "generator_params_v1.json")
    return manifest


def write_price_truth(out: Path, got: dict[tuple[str, str], dict[str, Any]], name: str, candles: str | None,
                      span: tuple[int, int]) -> int:
    """<SYMBOL>/<venue>.csv with `open_time_ms,close` of every candle, the close spelled as the venue served it, and
    meta.json. Returns the number of rows."""
    series_meta: dict[str, dict[str, Any]] = {}
    total = 0
    for sym in SYMBOLS:
        for venue, v in VENUES.items():
            s = got[(venue, v["symbol"].format(sym=sym))]
            path = out / sym / f"{venue}.csv"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("open_time_ms,close\n" + "".join(f"{t * 1000},{row[4]}\n" for t, row in s["rows"]),
                            encoding="utf-8")
            series_meta.setdefault(sym, {})[venue] = {"rows": len(s["rows"]), "first_open": iso(s["rows"][0][0]),
                                                      "last_open": iso(s["rows"][-1][0]), "sha256": sha256(path)}
            total += len(s["rows"])
    recipe.write_json(out / "meta.json", {"artifact": name, "version": 1, "candle_seconds": CANDLE_SECONDS,
                                          "candles_artifact": candles,
                                          "span": {"start": iso(span[0]), "end": iso(span[1])},
                                          "symbols": list(SYMBOLS), "venues": list(VENUES), "series": series_meta})
    return total


def broker_windows(root: Path) -> list[tuple[str, str, str]]:
    """(cell, start, end) of every window a variant of the broker task gives its `broker` environment, without
    repeats, in (start, end) order."""
    task = yaml.safe_load((root / BROKER_TASK / "task.yaml").read_text(encoding="utf-8"))
    env_cfg = yaml.safe_load((root / BROKER_ENV / "env.yaml").read_text(encoding="utf-8")).get("config") or {}
    out = set()
    for v in (task.get("variants") or {}).values():
        cfg = dict(env_cfg)
        cfg.update((((v or {}).get("environments") or {}).get("broker") or {}).get("config") or {})
        win = cfg.get("window")
        if win:
            out.add((cfg.get("cell") or env_cfg.get("cell"), win["start"], win["end"]))
    return sorted(out, key=lambda x: (x[1], x[2], x[0]))


def broker_truth(run: recipe.Run, candles_dir: Path, candles: str | None,
                 wins: list[tuple[str, str, str]]) -> dict[str, Any]:
    """The broker task's truth for every window, by broker_world.canonical_schedule and roster_of."""
    bw = run.module(BROKER_ENV / "broker_world.py")
    cells = sorted({c for c, _, _ in wins})
    if len(cells) != 1:
        raise recipe.RecipeExit(f"the broker task's variants name {len(cells)} cells ({', '.join(cells)}); one expected")
    raw_cell = json.loads((run.root / BROKER_ENV / "cells" / f"{cells[0]}.json").read_text(encoding="utf-8"))
    cell = bw.Cell.from_dict(raw_cell)
    store = bw.CandleStore(candles_dir, cell.symbols, cell.venue)
    rows = []
    for _, start, end in wins:
        t0, t1 = bw.parse_iso(start), bw.parse_iso(end)
        schedule, final = bw.canonical_schedule(cell, store, t0, t1)
        rows.append({"start": bw.iso(t0), "end": bw.iso(t1), "roster": bw.roster_of(schedule),
                     "schedule": [e.to_dict() for e in schedule], "final": final})
    return {"artifact": None, "cell": cells[0],
            "cell_params": {k: v for k, v in raw_cell.items() if not k.startswith("_") and k != "password"},
            "candles_artifact": candles, "windows": rows}


# ---------------------------------------------------------------------------------------------------- the run

PRICE_ROLES = (CANDLES, TRACES, PRICE_TRUTH)     # what this script builds: the price check's data
BROKER_ROLES = (BINANCE, BROKER_TRUTH)           # what binance.py builds: the broker's, from Binance alone


def roles(run: recipe.Run, serves: tuple[str, ...] = PRICE_ROLES) -> dict[str, str]:
    """role -> the artifact name asked for it; a name of no known stem, or of a role the script does not serve,
    is skipped."""
    out: dict[str, str] = {}
    for name in run.artifacts:
        role = next((r for stem, r in STEMS.items() if name.startswith(stem)), None)
        role = role if role in serves else None
        if role is None or role in out:
            run.skip(name, "not an artifact of this recipe" if role is None else f"a second {role} artifact")
        else:
            out[role] = name
    return out


def span_of(run: recipe.Run) -> tuple[datetime, datetime] | None:
    """The days to build, inside SPAN: the whole span without a window, else the window's UTC days cut to it."""
    if run.window is None:
        return SPAN
    start, end = run.day_window()
    start, end = max(start, SPAN[0]), min(end, SPAN[1])
    return (start, end) if start < end else None


def with_broker_days(days: tuple[datetime, datetime], wins: list[tuple[str, str, str]]) -> tuple[datetime, datetime]:
    """The days to build, carried on to the end of every broker window that starts inside them. The broker
    environment reads the candles of its whole window from the window's first minute, and the broker truth is
    computed over the whole window, so a run that ends inside a window (the two-day quick start of a two-week
    window) needs the candles to that window's end: what the truth sets need after the window's end is built too,
    as the recipe interface allows."""
    end = days[1]
    for _, s, e in wins:
        start, stop = (datetime.fromisoformat(t.replace("Z", "+00:00")) for t in (s, e))
        if days[0] <= start < days[1] and stop > end:
            midnight = stop.replace(hour=0, minute=0, second=0, microsecond=0)
            end = midnight if midnight == stop else midnight + timedelta(days=1)
    return days[0], min(end, SPAN[1])


def build(run: recipe.Run, serves: tuple[str, ...] = PRICE_ROLES) -> None:
    """Builds what the run asks of the roles `serves`: PRICE_ROLES for this script, BROKER_ROLES for binance.py."""
    asked = roles(run, serves)
    days = span_of(run)
    if days is None:
        raise recipe.Usage(f"the window lies outside the candles' span, {SPAN[0]:%Y-%m-%d} to {SPAN[1]:%Y-%m-%d}")
    if BROKER_TRUTH in asked and run.window is not None:
        days = with_broker_days(days, broker_windows(run.root))
    window = None if run.window is None else days      # what the built artifacts report: None is the whole span
    start, end = (int(t.timestamp()) for t in days)
    candles, binance = asked.get(CANDLES), asked.get(BINANCE)

    got = None
    if asked.keys() & {CANDLES, BINANCE, PRICE_TRUTH, BROKER_TRUTH}:
        # all three venues for what compares them; Binance alone for what reads Binance alone
        venues = tuple(VENUES) if asked.keys() & {CANDLES, PRICE_TRUTH} else ("binance",)
        got = fetch(run, start, end, venues)
        if candles or not binance:
            # the candles are written where the broker truth can read them, even when they were not asked for
            candles_dir = run.dir(candles) if candles else run.work / "candles-of-this-run"
            meta = write_candles(candles_dir, got, candles, (start, end))
            rows = {"candles": sum(m["rows"] for by in meta["candles"].values() for m in by.values())}
            if candles and TRACES not in asked:            # the artifact that holds the traces as well
                manifest = write_traces(candles_dir)
                meta.update({"traces": manifest["traces"], "limiters_sha256": sha256(candles_dir / "limiters.yaml"),
                             "generator_params_sha256": sha256(candles_dir / "generator_params_v1.json")})
                recipe.write_json(candles_dir / "meta.json", meta)
                rows["traces"] = len(manifest["traces"])
            if candles:
                run.built(candles, rows=rows, window=window)
        if binance:
            candles_dir = run.dir(binance)                 # the broker truth reads the broker's own candles
            meta = write_candles(candles_dir, {k: v for k, v in got.items() if k[0] == "binance"}, binance,
                                 (start, end))
            run.built(binance, rows={"candles": sum(m["rows"] for m in meta["candles"]["binance"].values())},
                      window=window)

    if TRACES in asked:
        manifest = write_traces(run.dir(asked[TRACES]))
        run.say(f"traces: {len(manifest['traces'])} files from the generator")
        run.built(asked[TRACES], rows={"traces": len(manifest["traces"]),
                                       "events": sum(t["events"] for t in manifest["traces"].values())}, window=None)

    if PRICE_TRUTH in asked:
        n = write_price_truth(run.dir(asked[PRICE_TRUTH]), got, asked[PRICE_TRUTH], candles, (start, end))
        run.built(asked[PRICE_TRUTH], rows={"closes": n}, window=window)

    if BROKER_TRUTH in asked:
        name = asked[BROKER_TRUTH]
        wins = broker_windows(run.root)
        lo = min(datetime.fromisoformat(s.replace("Z", "+00:00")) for _, s, _ in wins)
        hi = max(datetime.fromisoformat(e.replace("Z", "+00:00")) for _, _, e in wins)
        if not (days[0] <= lo and hi <= days[1]):
            run.skip(name, f"the window does not hold the broker task's days, {lo:%Y-%m-%d} to {hi:%Y-%m-%d}")
        else:
            doc = broker_truth(run, candles_dir, binance or candles, wins)
            doc["artifact"] = name
            recipe.write_json(run.dir(name) / "truth.json", doc)
            run.say(f"broker truth: {len(wins)} windows")
            run.built(name, rows={"windows": len(wins)}, window=window)


if __name__ == "__main__":
    raise SystemExit(recipe.main(build, window=True))
