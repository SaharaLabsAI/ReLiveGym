"""The files a run is given of a data artifact (src/rgym/driver/selection.py), on made-up manifests."""

from datetime import date, datetime

import pytest

from rgym.driver import selection
from rgym.driver.selection import SelectionError, classify, day_range, day_words, files_of, select

LAYOUT = {"base": ["meta.json", "build.json", "README.txt", "api/*", "settings/*", "history/*"],
          "day_files": ["<stream>/<YYYYMMDD>.jsonl.zst", "<stream>/<YYYYMMDD>.idx.json"]}
CORE = ["book", "mids", "trades", "ctx", "marks", "marks_t", "mids_t", "ctx_t"]
FETCH = {"core": {"streams": CORE, "from": "start day - 1", "to": "end day", "default": True},
         "candles": {"streams": ["candles_1m"], "from": "first day", "to": "last day", "default": True},
         "accounts": {"streams": ["user_fills", "trade_users"], "from": "start day - 7", "to": "last day",
                      "default": False}}


def _utc(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _manifest(paths) -> dict:
    return {"files": sorted(({"path": p, "size": 1, "sha256": "0" * 64} for p in paths), key=lambda r: r["path"])}


def _day_files(streams, days):
    return [f"{s}/{d}.{x}" for s in streams for d in days for x in ("idx.json", "jsonl.zst")]


def test_the_days_a_window_gives_by_part():
    apr, may = [f"202604{d:02d}" for d in range(20, 31)], [f"202605{d:02d}" for d in range(1, 8)]
    m = _manifest(["build.json", "api/a.json"] + _day_files(("book", "trades", "candles_1m", "user_fills"), apr + may))
    fetch = {"core": {"streams": ["book", "trades"], "from": "start day - 1", "to": "end day", "default": True},
             "candles": {"streams": ["candles_1m"], "from": "first day", "to": "last day", "default": True},
             "accounts": {"streams": ["user_fills"], "from": "start day - 7", "to": "last day", "default": False}}
    w = (_utc("2026-04-27T00:00:00Z"), _utc("2026-05-04T00:00:00Z"))
    assert day_words(*w) == {"start day": date(2026, 4, 27), "last day": date(2026, 5, 3), "end day": date(2026, 5, 4)}
    got = select(m, LAYOUT, fetch, w)
    assert got["parts"] == {"core": {"first": "2026-04-26", "last": "2026-05-04"},
                            "candles": {"first": "2026-04-20", "last": "2026-05-03"}}
    assert got["count"] == 2 + 2 * 2 * 9 + 2 * 14 and not got["whole"]
    # the switch: a part that is off by default, its range clipped to the artifact's first day
    on = select(m, LAYOUT, fetch, w, {"accounts": True})
    assert on["parts"]["accounts"] == {"first": "2026-04-20", "last": "2026-05-03"}
    assert on["count"] == got["count"] + 2 * 14 and on["digest"] != got["digest"]
    for switches in ({"core": False}, {"acounts": True}):               # a part every run gets; a part not declared
        with pytest.raises(SelectionError):
            select(m, LAYOUT, fetch, w, switches)
    # a stray file fails the layout; a day expression has one spelling
    stray = {"files": m["files"] + [{"path": "trades/.x.unchecked", "size": 1, "sha256": "0" * 64}]}
    assert classify(stray, LAYOUT)[2]
    for expr in ("start day-1", "the artifact's first day", "end day + 1.5"):
        with pytest.raises(ValueError):
            day_range(expr, "end day", day_words(*w), date(2026, 1, 1), date(2026, 12, 1))

    # an artifact with fewer streams than the fetch block names: the streams it lacks give no file
    small = _manifest(["build.json"] + _day_files(("book", "trades", "ctx", "mids", "marks", "candles_1m"),
                                                  ["20260412", "20260413", "20260414"]))
    w3 = (_utc("2026-04-13T00:00:00Z"), _utc("2026-04-14T06:00:00Z"))
    got = select(small, LAYOUT, FETCH, w3)
    assert got["parts"] == {"core": {"first": "2026-04-12", "last": "2026-04-14"},
                            "candles": {"first": "2026-04-12", "last": "2026-04-14"}}
    assert got["count"] == 1 + 2 * 6 * 3
    with pytest.raises(SelectionError) as none_held:                    # a part switched on with none of its streams
        select(small, LAYOUT, FETCH, w3, {"accounts": True})
    assert none_held.value.part == "accounts" and none_held.value.streams == ("user_fills", "trade_users")
    # a stream the artifact holds and no part names (a misspelt name in fetch) is refused, by its name
    typo = dict(FETCH, core=dict(FETCH["core"], streams=[s if s != "marks" else "mark" for s in CORE]))
    with pytest.raises(SelectionError) as unnamed:
        select(small, LAYOUT, typo, w3)
    assert unnamed.value.streams == ("marks",)
    # a part that is on and has no day in its range refuses the run; a stream in two parts fails the shape check
    with pytest.raises(SelectionError) as no_day:
        select(small, LAYOUT, FETCH, (_utc("2026-06-01T00:00:00Z"), _utc("2026-06-02T00:00:00Z")))
    assert no_day.value.part == "core"
    assert selection.fetch_problems({"a": {"streams": ["x"], "from": "start day", "to": "end day"},
                                     "b": {"streams": ["x"], "from": "start day", "to": "end day"}})
    assert selection.fetch_problems({"a": {"streams": "*", "from": "start day", "to": "end day", "defualt": False}})
    assert not selection.fetch_problems(FETCH)
    # an extended build's dated settings and history packs are base files, never day files
    ext = _manifest(["build.json", "settings/20261201/meta.json", "history/20261201/candles_1h.jsonl.zst",
                     "history/20261201/candles_1h.idx.json"] + _day_files(("book",), ["20261201"]))
    base, days, problems = classify(ext, LAYOUT)
    assert not problems and len(base) == 4 and set(days) == {"book"}
    # the rows of the recorded days are the selection's rows
    assert selection.selection_digest(files_of(small, LAYOUT, FETCH, got["parts"])) == got["digest"]
    assert selection.selection_digest(files_of(m, LAYOUT, fetch, on["parts"])) == on["digest"]
    assert selection.record_of(on) == {"whole": False, "parts": on["parts"], "streams": on["streams"],
                                       "files": on["count"], "bytes": on["bytes"], "digest": on["digest"]}
    # with the streams a record keeps, the rows follow from the record alone: no fetch block is read
    assert files_of(m, LAYOUT, None, on["parts"], on["streams"]) == files_of(m, LAYOUT, fetch, on["parts"])
    # the files a remote lacks, grouped by part as day ranges
    have = {r["path"] for r in got["files"] if "/20260414." not in r["path"]}
    n, lacking, n_base = selection.missing_by_part(got, have)
    assert (n, n_base) == (12, 0)
    assert lacking == {"core": [(date(2026, 4, 14),) * 2], "candles": [(date(2026, 4, 14),) * 2]}


def test_a_window_that_ends_inside_a_day_and_an_entry_given_whole():
    m = _manifest(["meta.json"] + _day_files(("book", "candles_1m"), [f"202605{d:02d}" for d in range(1, 8)]))
    # the end day is the last day when the window does not end at midnight, so `to: end day` asks for no day more
    w = (_utc("2026-05-02T00:00:00Z"), _utc("2026-05-03T06:00:00Z"))
    assert day_words(*w)["end day"] == day_words(*w)["last day"] == date(2026, 5, 3)
    assert select(m, LAYOUT, FETCH, w)["parts"]["core"] == {"first": "2026-05-01", "last": "2026-05-03"}
    # an offset other than UTC is read in UTC: 06:00+08:00 is still the day before
    east = (_utc("2026-05-02T00:00:00Z"), datetime.fromisoformat("2026-05-04T06:00:00+08:00"))
    assert day_words(*east)["end day"] == date(2026, 5, 3)
    with pytest.raises(ValueError):
        day_words(datetime(2026, 5, 2), datetime(2026, 5, 3))           # no offset
    # a selection by day needs an end
    with pytest.raises(SelectionError):
        select(m, LAYOUT, FETCH, (w[0], None))
    # no layout, or no fetch block: the whole artifact, no days, and the manifest's own digest rule
    for layout, fetch in ((None, FETCH), (LAYOUT, None)):
        whole = select(m, layout, fetch)
        assert whole["whole"] and whole["parts"] == {} and whole["count"] == len(m["files"])
        assert whole["digest"] == selection.selection_digest(m["files"])
        assert files_of(m, layout, fetch, {}) == m["files"]
