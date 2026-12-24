# worlds/relivegym/polymarket: the Polymarket world

The shared store of Polymarket questions and prices: one world for three tasks, each with its own roster as
configuration. It is a **data world with no
environment of its own**: three task environments mount the artifact and serve it under their own
window and leak rules, each through its own copy of `store.py`. The store holds more than any one of
them may serve; what each serves is a whitelist in its own code:

| task | environment | what it serves from here | what it must never serve (its spec) |
|---|---|---|---|
| `relivegym/breakout-news` | `envs/markets` (`markets.example`) | the watchlist fields only: `question`, `category`, `event_title`, `description` through bnpm's cut (below), `grid_minutes`; minute prices clipped to `now − price_delay` | every other column: `open_date`, `scheduled_end`, `closed_time` (when a market settles), `resolution_answer` (the final outcome, which gives away the direction of late breakouts), `volume_usd`, `outcomes`, `event_id`, `tags`, `sources` |
| `relivegym/forecast-portfolio` | the forecasts board (`forecasts.example`) | questions from their activation, with the verbatim text; `status`, `outcome`, `resolved_at` from `closed_time` | prices of any kind (the task has no price surface); a resolution before `closed_time` |
| `relivegym/resolution-detection` | the questions board (`questions.example`) | questions from their activation: id, question, verbatim criteria, outcomes, `added_at` | `scheduled_end`, `closed_time`, `resolution_answer`, any status |

The window, the roster and what is hidden are the board's rules, applied in code at request time, not
smaller artifacts. The resolution task's rule "the environment never holds `scheduled_end`" is therefore a
property of the board's code, not of its data: that board drops the columns before a row leaves its
process, and its unit tests pin that. A board never returns `store.market(id)` whole.

Below, bnpm is short for the breakout news task (`relivegym/breakout-news`; `breakout_news_pm` in the paper's
code).

**bnpm's cut.** The question files' text is what the forecast and resolution boards served verbatim;
bnpm's `markets.jsonl` held a derived copy, stripped and cut at 2,000 characters with
`" [...truncated]"` (`release/tasks/breakout_news_pm/data/build.py`, `build_markets`). The store keeps
the verbatim text, so bnpm's desk serves `description` as

```python
def bnpm_cut(text):            # build.py's, verbatim; idempotent, so it is safe on bnpm-only rows
    text = text.strip()
    return text[:2000] + " [...truncated]" if len(text) > 2000 else text
```

which gives back bnpm's text for 344 of its 350 markets. The other six are bnpm markets the
resolution task also carries, whose text changed between the crawls: the titles of 1163699 (bnpm's
lacks "(H.R.3633)"), 1316930 and 1345724 (a trailing space) and the descriptions of 562802, 562803
and 907690. bnpm's desk serves the resolution task's text for them. None is on w10, w13 or w17.

## Files

| file | what |
|---|---|
| `build.py` | sources → `<out>/polymarket.sqlite` + `<out>/README.txt` (input hashes, counts, disagreements); stdlib; deterministic |
| `store.py` | the reference reader (stdlib `sqlite3`, read-only immutable URI, mmap); the API below |
| `artifacts/relivegym-polymarket-2026h1-v3.rgym-artifact.json` | the committed manifest of the built artifact (`rgym data pack`) |
| `README.md` | this file |

No `env.yaml`, no `Dockerfile`: nothing runs here. The bytes live outside git
(`~/.cache/rgym/build/relivegym-polymarket-2026h1-v3/`, linked under `$RGYM_DATA_ROOT`), the manifest and
the registry entry (`datasets/registry.yaml`) are committed.

## The three sources (the paper's code)

All three are gitignored in the paper's code base, so its commit (`meta` `source_commit`) pins only the
code that wrote them. The build records the sha256 of every file it reads in `meta`
(`source_*_sha256`) and in `README.txt`: a rebuild that reads other bytes says so.

| source | rows | what the build takes | what it leaves behind |
|---|---|---|---|
| `tasks/breakout_news_pm/data/built/markets.jsonl` | 350 | question, description (bnpm's cut), category, event_title, start_date → `open_date`, end_date → `scheduled_end`, closed_time, volume → `volume_usd`, grid_minutes | nothing; of these only question, category, event_title, description and grid_minutes are on bnpm's watchlist |
| `tasks/breakout_news_pm/data/built/prices/<market_id>.json` | 350 series, 2,735,648 points | the whole minute change series `{"grid_hours": 1/60, "points": [[t, p], …]}`, untrimmed (2026-02-01 … 07-24) | — |
| `tasks/forecast_portfolio/data/built/questions.jsonl` | 300 | the `agent` block whole (question, description, outcomes, open_date, scheduled_end); from `scorer` only closed_time, resolution_answer, event_id, event_title, tags, volume_usd | `scored`, `t_res`, `answer_status`, `resolved_in_window`, `easy`, `ta_bss_market`, `family`, `sched_end_bucket`; the hourly `data/built/prices/` (the scorer's anchor; never read) |
| `tasks/resolution_detect/data/built/questions.jsonl` | 609 | the same | the same plus `t_det`, `gap_s`, `winnable`, `trap`, `news_lead_flag`, `open_bucket` |

bnpm's `breakpoints.jsonl` and `attributions.jsonl` (its truth) are not sources. The leak boundary is
the build: the build's unit test scans every table, column, meta key and
JSON key of a built store for the scorer-side names and fails on any.

**Union** by `market_id`, 1,126 markets (bnpm 350, forecast 300, resolution 609; 129 in two or
three sources; B∩F 27, B∩R 67, F∩R 43, all three 4). Where several sources carry a field, the first
in the order **forecast, resolution, bnpm** wins, so the two question boards serve their agent block
verbatim; `volume_usd` alone takes bnpm's unrounded float first (the question files round it to the
dollar, and volumes are compared at the dollar). `README.txt` of the artifact lists every
disagreement with its kind; 21 today, all between bnpm and a question file:

| kind | count | what |
|---|---|---|
| bnpm's cut | 15 | descriptions: 10 cut at 2,000 characters (1162139, 1184762, 1503862, 1509640, 1509658, 1961522, 2299955, 929492, 929497, 929499), 5 stripped of a trailing newline or space |
| whitespace | 2 | titles of 1316930, 1345724 (a trailing space in the resolution task's) |
| edited | 4 | the title of 1163699 and the descriptions of 562802, 562803, 907690: changed on Polymarket between the crawls |

A disagreement on `closed_time` or `resolution_answer`, or between the forecast and resolution files on
an agent-block field (question, description, outcomes, open_date, scheduled_end), stops the build (none
today): one column cannot hold two truths, nor two verbatim texts. `sources_json` records which
sources carried the market, in the order bnpm, forecast, resolution.

**Times** are ISO 8601 UTC with `Z` at second precision (the sources mix `2026-05-04 20:31:20+00`,
`2025-12-23T21:01:15.499Z` and `2026-06-29 21:43:11.983249+00`). A fraction is **rounded up** to the
next second (908 of the 909 question-file open dates carry one): a stored instant is never earlier
than the source's, so a board's activation (`max(open_date, window.start)`) or publication from it
lags the original's by under a second and never leads it. Compare them as instants, as the boards do.

## Schema (`polymarket.sqlite`, `PRAGMA user_version = 1`)

```sql
CREATE TABLE markets (
  market_id TEXT PRIMARY KEY,
  question TEXT NOT NULL,
  description TEXT NOT NULL,          -- the verbatim resolution criteria (bnpm-only markets: bnpm's cut copy, the only one)
  outcomes_json TEXT,                 -- ["Yes", "No"]; NULL for a bnpm-only market (markets.jsonl has none)
  category TEXT,                      -- bnpm's seven domains; NULL off bnpm
  event_id TEXT,                      -- NULL off forecast/resolution
  event_title TEXT,
  tags_json TEXT,                     -- NULL off forecast/resolution
  open_date TEXT NOT NULL,            -- ISO 8601 UTC Z, seconds, fractions rounded up
  scheduled_end TEXT NOT NULL,
  closed_time TEXT,                   -- a world fact, public from this instant; NULL: not closed at the crawl
  resolution_answer TEXT,             -- "Yes" | "No" | an outcome name; NULL: unresolved, or bnpm-only (no answer there)
  volume_usd REAL,
  grid_minutes INTEGER,               -- 1 for the 350 markets with a price series; NULL otherwise
  sources_json TEXT NOT NULL          -- ["bnpm", "forecast", "resolution"] subset, in that order
) WITHOUT ROWID;
CREATE TABLE prices (
  market_id TEXT NOT NULL,
  t INTEGER NOT NULL,                 -- unix seconds
  p REAL NOT NULL,
  PRIMARY KEY (market_id, t)
) WITHOUT ROWID;
CREATE TABLE meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
) WITHOUT ROWID;
```

`meta` keys: `schema_version`, `build_date`, `builder`, `source_project`, `source_commit`,
`source_bnpm_markets`, `source_bnpm_prices`, `source_forecast`, `source_resolution`,
`source_bnpm_markets_sha256`, `source_bnpm_prices_sha256` (sha256 over the lines
`"<market_id>.json <sha256>\n"` of the series read, in market_id order), `source_forecast_sha256`,
`source_resolution_sha256`, `precedence`, `markets`, `markets_bnpm`, `markets_forecast`,
`markets_resolution`, `markets_in_several_sources`, `prices_markets`, `prices_points`,
`prices_t_min`, `prices_t_max`, `field_conflicts`, `sqlite_version`, `time_format`.

Page size 4096, no journal, `VACUUM`ed, 74,133,504 bytes. Deterministic: the same sources and
`--date` give the same bytes on any host with the same SQLite library (the file header carries the
library's version number, 3.45.3 here; a host with another library builds a different digest, which
is why the built bytes are fetched, not rebuilt, on other hosts). A refused build leaves no file
behind and the last good build in place.

## The reader (`store.py`)

```python
from store import Store
store = Store("/data/polymarket/polymarket.sqlite")
store.meta()                        # {key: value}
store.market_ids()                  # every market_id, sorted
store.market(market_id)             # row | None
store.markets(ids=None)             # {market_id: row} for the ids that exist, in the given order; all when None
store.price_span(market_id)         # (t_min, t_max) | None when the market has no series
store.prices(market_id, start, end, until, grid_minutes=1)
store.close()
```

A row is the `markets` columns with `outcomes_json`, `tags_json` and `sources_json` decoded as
`outcomes`, `tags` and `sources`. `prices` keeps bnpm's `PriceStore.query` semantics and output shape
exactly (`{market_id, grid_minutes, sparse: "changes", level_at_start, changes: {time, p},
visible_until}`), with the visibility bound `until` passed in (bnpm's desk passes `now −
price_delay`): `hi = min(end, until)`, `level_at_start` = the last price at or before `min(start,
hi)` (forward-fill), `changes` = the points with `start < t ≤ hi`, grid coarsening per N-minute
bucket anchored at `start` with equal consecutive values collapsed; `KeyError` for a market without a
series, `ValueError` for a grid that is not a number ≥ 1. Verified against the as-built `PriceStore`
on 4,800 random queries (2026-10-15).

**`store.py` is the reference reader.** A task environment's container mounts only its own
directory, so each of the three environments keeps a copy of this file next to its module, byte for
byte, and a unit test in each task compares the copy with `worlds/relivegym/polymarket/store.py`
(`assert copy.read_bytes() == reference.read_bytes()`). Change the reader here, then refresh the
copies; never edit a copy.

## Rebuild, pack, register, link

```sh
cd rgym
.venv/bin/python worlds/relivegym/polymarket/build.py --date 2026-10-15 \
    --source <a checkout of the paper's code base, with its built data> \
    --out ~/.cache/rgym/build/relivegym-polymarket-2026h1-v3            # 4 s; refuses a directory with other files
.venv/bin/python -m rgym.driver.cli data pack ~/.cache/rgym/build/relivegym-polymarket-2026h1-v3 \
    --out worlds/relivegym/polymarket/artifacts/relivegym-polymarket-2026h1-v3.rgym-artifact.json --note "…"
# a changed digest is a new artifact: a new name (…-v3), a new manifest and a new registry entry;
# `rgym data link` reads the registry, so the entry goes into datasets/registry.yaml before the link
.venv/bin/python -m rgym.driver.cli data link relivegym-polymarket-2026h1-v3 ~/.cache/rgym/build/relivegym-polymarket-2026h1-v3 \
    --manifest worlds/relivegym/polymarket/artifacts/relivegym-polymarket-2026h1-v3.rgym-artifact.json
.venv/bin/python -m rgym.driver.cli data verify ~/.cache/rgym/build/relivegym-polymarket-2026h1-v3 \
    worlds/relivegym/polymarket/artifacts/relivegym-polymarket-2026h1-v3.rgym-artifact.json   # hashes once, stamps
```

`rgym data fetch relivegym-polymarket-2026h1-v3` replaces the link on a host without the paper's code
base once the artifact is hosted for download.

## How a task environment mounts it

The env.yaml loader takes a manifest path relative to the environment's directory and refuses `..`
(`src/rgym/manifest.py`), so the environment keeps a **byte-for-byte copy of the manifest** next to its
`env.yaml`, as it keeps one of `store.py`, and a unit test of the task compares both copies with this
world's files. In the environment's directory:

```sh
cp worlds/relivegym/polymarket/artifacts/relivegym-polymarket-2026h1-v3.rgym-artifact.json tasks/<task>/envs/<env>/
cp worlds/relivegym/polymarket/store.py tasks/<task>/envs/<env>/
```

```yaml
data:
  - name: polymarket
    mount: /data/polymarket
    manifest: relivegym-polymarket-2026h1-v3.rgym-artifact.json   # the copy, next to env.yaml
    artifact: relivegym-polymarket-2026h1-v3
```

```python
# the task's unit test (the override variable is RGYM_DATA_<ENV>_<NAME>, e.g. RGYM_DATA_MARKETS_POLYMARKET)
WORLD = ROOT / "worlds/relivegym/polymarket"
assert (ENV / "store.py").read_bytes() == (WORLD / "store.py").read_bytes()
assert (ENV / f"{NAME}.rgym-artifact.json").read_bytes() == (WORLD / "artifacts" / f"{NAME}.rgym-artifact.json").read_bytes()
```

The environment opens `/data/polymarket/polymarket.sqlite` with its copy of `store.py` at start-up
(`rgym data status` lists the artifact once an env.yaml cites it; this world has none of its own).
Its roster, window and delay are variant config (`environments.<env>.config`); it looks up the roster's ids with
`store.markets(ids)` and refuses a missing one or, for bnpm, one without a series (`price_span`).
