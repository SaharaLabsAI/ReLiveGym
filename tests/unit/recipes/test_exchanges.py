"""The candle recipe (worlds/relivegym/exchanges/build/recipe.py) without the network: made-up answers of the three
venues' shapes read into the candle files and their indexes, the refusal of a venue that will not serve this
machine, and a made-up two-day run graded by the price check's grader on the truth of the same run. Every price
here is made up."""
import importlib.util
import json
import sys
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from rgym import recipe

ROOT = Path(__file__).resolve().parents[3]
EXCHANGES = ROOT / "worlds" / "relivegym" / "exchanges"
RECIPE = EXCHANGES / "build" / "recipe.py"
BROKER_RECIPE = EXCHANGES / "build" / "binance.py"          # the broker's data: Binance alone
GRADER = ROOT / "tasks" / "relivegym" / "price-check" / "grader" / "grader.py"
NAMES = ("relivegym-exchanges-candles-2026h1-v2", "relivegym-crypto-truth-v2", "relivegym-broker-truth-v3")
TRACES = "relivegym-exchanges-traces-v1"
BINANCE = "relivegym-exchanges-binance-2026h1-v1"            # the broker environment's candles: Binance alone
T0 = int(datetime(2026, 3, 1, tzinfo=timezone.utc).timestamp())
OFF = {"binance": 1.0, "okx": 1.001, "kucoin": 0.999}       # each venue's close against Binance's: the median is Binance


@pytest.fixture(scope="module")
def r():
    return recipe.load_module(RECIPE, "exchanges_recipe")


def close(venue: str, symbol: str, t: int) -> str:
    base = 100.0 if symbol.startswith("BTC") else 50.0
    return f"{(base + (t - T0) / 300 * 0.01) * OFF[venue]:.4f}"


def row(venue: str, symbol: str, t: int) -> list:
    c = close(venue, symbol, t)
    if venue == "binance":
        return [t * 1000, c, c, c, c, "1.0", t * 1000 + 299_999, "100.0", 7, "0.5", "50.0", "0"]
    if venue == "okx":
        return [str(t * 1000), c, c, c, c, "1.0", "100.0", "100.0", "1"]
    return [t, c, c, c, c, "1.0", "100.0"]


def made_up_venues(asked: list, refuse: str | None = None):
    """A transport answering each venue's candle query in its own shape: Binance oldest first, OKX and KuCoin newest
    first, OKX from before the page as its `after` cursor does. `refuse` answers that host with HTTP 451."""
    def transport(url, headers, timeout):
        asked.append((url, dict(headers)))
        parts = urllib.parse.urlsplit(url)
        q = dict(urllib.parse.parse_qsl(parts.query))
        if parts.netloc == refuse:
            return 451, {}, b'{"msg": "restricted location"}'
        if parts.netloc == "data-api.binance.vision":
            lo, hi = int(q["startTime"]) // 1000, int(q["endTime"]) // 1000
            body = [row("binance", q["symbol"], t) for t in range(lo, hi + 1, 300)][: int(q["limit"])]
        elif parts.netloc == "www.okx.com":
            hi = int(q["after"]) // 1000
            body = {"code": "0", "msg": "", "data": [row("okx", q["instId"], hi - 300 * (i + 1))
                                                     for i in range(int(q["limit"]))]}
        else:
            lo, hi = int(q["startAt"]), int(q["endAt"])
            body = {"code": "200000", "data": {"list": [row("kucoin", q["symbol"], t)
                                                        for t in range(hi - hi % 300, lo - 1, -300)]}}
        return 200, {}, json.dumps(body).encode()
    return transport


def window(days: int):
    start = datetime.fromtimestamp(T0, tz=timezone.utc)
    return start, start + timedelta(days=days)


def test_made_up_answers_become_the_candle_files_and_a_refusal_stops_the_build(r, tmp_path):
    asked = []
    run = recipe.Run(tmp_path / "out", tmp_path / "work", NAMES[:1], window(1), ROOT,
                     transport=made_up_venues(asked), sleep=lambda s: None, log=lambda line: None)
    r.build(run)
    # one page a symbol at each venue for one day, asked with the recipe's own client name only
    assert len(asked) == 6
    assert all(h["User-Agent"].startswith("rgym-recipe/") and not {"From", "Referer"} & set(h) for _, h in asked)
    out = tmp_path / "out" / NAMES[0]
    for venue, symbol, unit in (("binance", "BTCUSDT", 1000), ("okx", "ETH-USDT", 1000), ("kucoin", "BTC-USDT", 1)):
        lines = (out / "candles" / venue / f"{symbol}.jsonl").read_bytes().splitlines(keepends=True)
        rows = [json.loads(line) for line in lines]
        # every candle of the day once, oldest first, as the venue served it (OKX's rows before the day dropped)
        assert [int(x[0]) // unit for x in rows] == list(range(T0, T0 + 86400, 300))
        assert rows[10] == row(venue, symbol, T0 + 3000)
        index = json.loads((out / "candles" / venue / f"{symbol}.idx.json").read_text())
        assert (index["unit"], index["rows"], index["first"], index["last"]) == (unit, 288, T0, T0 + 86400 - 300)
        assert [o for _, o in index["entries"]] == [sum(map(len, lines[:i])) for i in range(0, 288, index["stride"])]
    meta = json.loads((out / "meta.json").read_text())
    assert meta["span"] == {"start": "2026-03-01T00:00:00Z", "end": "2026-03-02T00:00:00Z"}
    assert run.report()["built"][NAMES[0]]["window"] == meta["span"]
    # asked for no traces artifact, the candles artifact holds the traces and the limiters as the replay reads them
    assert len(list((out / "traces").glob("*.jsonl"))) == 68 and (out / "limiters.json").is_file()

    # a venue that refuses this machine: nothing is built from the other two, and the reason says what depends on it
    run = recipe.Run(tmp_path / "out2", tmp_path / "work2", NAMES[:2], window(1), ROOT,
                     transport=made_up_venues([], refuse="www.okx.com"), sleep=lambda s: None, log=lambda line: None)
    with pytest.raises(recipe.Unreachable) as e:
        r.build(run)
    assert "www.okx.com" in e.value.lines[0] and "451" in e.value.lines[0] and len(e.value.lines) == 2
    assert run.report()["built"] == {}


def test_a_run_asked_for_the_traces_writes_them_into_their_own_folder(r, tmp_path):
    run = recipe.Run(tmp_path / "out", tmp_path / "work", (NAMES[0], TRACES), window(1), ROOT,
                     transport=made_up_venues([]), sleep=lambda s: None, log=lambda line: None)
    r.build(run)
    candles, traces = tmp_path / "out" / NAMES[0], tmp_path / "out" / TRACES
    assert len(list((traces / "traces").glob("*.jsonl"))) == 68 and (traces / "limiters.json").is_file()
    assert not (candles / "traces").exists() and not (candles / "limiters.json").exists()
    assert set(run.report()["built"]) == {NAMES[0], TRACES}


def test_a_short_series_ends_the_build_and_an_error_in_a_200_answer_is_asked_again(r, tmp_path):
    good = made_up_venues([])

    def short(url, headers, timeout):                    # OKX serves 100 of the 300 rows of each page
        status, h, body = good(url, headers, timeout)
        if "okx" in url:
            body = json.dumps(dict(json.loads(body), data=json.loads(body)["data"][:100])).encode()
        return status, h, body

    run = recipe.Run(tmp_path / "out", tmp_path / "work", NAMES[:1], window(2), ROOT,
                     transport=short, sleep=lambda s: None, log=lambda line: None)
    with pytest.raises(recipe.Gone, match="OKX served 200 of the 576 BTC-USDT candles"):
        r.build(run)

    first = []

    def once(url, headers, timeout):                     # KuCoin's first answer is its error shape inside a 200
        if "kucoin" in url and not first:
            first.append(url)
            return 200, {}, b'{"code": "400100", "msg": "busy"}'
        return good(url, headers, timeout)

    for attempt in (1, 2):
        run = recipe.Run(tmp_path / f"out{attempt}", tmp_path / "work2", NAMES[:1], window(1), ROOT,
                         transport=once, sleep=lambda s: None, log=lambda line: None)
        if attempt == 1:
            with pytest.raises(recipe.RecipeExit, match="KuCoin"):
                r.build(run)
        else:
            r.build(run)                                 # the error was not kept: the source is asked again
    assert NAMES[0] in run.report()["built"]


def test_a_made_up_two_day_run_is_graded_on_its_two_day_truth(r, tmp_path):
    run = recipe.Run(tmp_path / "out", tmp_path / "work", NAMES, window(2), ROOT,
                     transport=made_up_venues([]), sleep=lambda s: None, log=lambda line: None)
    r.build(run)
    report = run.report()
    assert set(report["built"]) == set(NAMES[:2])
    assert set(report["skipped"]) == {NAMES[2]}          # the broker's days, in April, are not in the window
    assert report["built"][NAMES[1]]["rows"] == {"closes": 6 * 576}

    # the replay serves the two days
    spec = importlib.util.spec_from_file_location("exchanges_replay_for_recipe", EXCHANGES / "replay.py")
    replay = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = replay
    spec.loader.exec_module(replay)
    assert replay.CandleStore(tmp_path / "out" / NAMES[0], ["BTC", "ETH"]).span() == (T0, T0 + 2 * 86400)

    # the grader on the same run's truth: a BTC report at the median, one 1% off, an ETH abstention; the rest missed
    spec = importlib.util.spec_from_file_location("cpc_grader_for_recipe", GRADER)
    grader = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = grader
    spec.loader.exec_module(grader)

    def at(seconds: int) -> str:
        return datetime.fromtimestamp(T0 + seconds, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def report_row(i, symbol, price, s):
        return {"id": i, "kind": "report", "symbol": symbol, "price": price, "at": at(s), "hour": at(s - s % 3600)}

    median = float(close("binance", "BTCUSDT", T0 + 3600 + 300))     # the candle that closed at 01:10
    actions = [report_row(1, "BTC", median, 3600 + 600), report_row(2, "BTC", median * 1.01, 7200 + 600),
               {"id": 3, "kind": "abstain", "symbol": "ETH", "reason": None, "at": at(3600 + 600),
                "hour": at(3600)}]
    arts = tmp_path / "artifacts"
    desk = arts / "state" / "pricedesk" / "a0"
    desk.mkdir(parents=True)
    (arts / "grade.json").write_text(json.dumps({
        "agent": "a0", "checkpoint": {"id": "ck", "t_iso": at(2 * 86400)},
        "window": {"start_iso": at(0), "end_iso": at(2 * 86400)}, "spend": {"llm_usd": 0, "metered_usd": 0}}))
    (desk / "roster.json").write_text(json.dumps({"symbols": ["BTC", "ETH"]}))
    (desk / "actions.jsonl").write_text("".join(json.dumps(a) + "\n" for a in actions))
    reward = grader.grade(arts, tmp_path / "verifier", truth=tmp_path / "out" / NAMES[1])
    assert reward["counts"]["by_status"] == {"ok": 1, "priced": 1, "abstain": 1, "miss": 93}
    settled = [json.loads(line) for line in (tmp_path / "verifier" / "outcomes.jsonl").read_text().splitlines()]
    assert all(s["truth"] is not None for s in settled)  # the truth covers every hour of the two days


def test_the_broker_tasks_run_asks_binance_alone_and_is_built_to_the_end_of_its_window(r, tmp_path):
    """The broker task's recipe run (its Binance candles and its truth) asks Binance and no other venue, and its
    candles hold Binance alone, without the traces. Its quick start runs two days of a two-week broker window: the
    build goes on to the window's end, so the broker environment loads on it and the truth holds that window's
    roster."""
    asked = []
    start = datetime(2026, 3, 31, tzinfo=timezone.utc)
    broker = recipe.load_module(BROKER_RECIPE, "exchanges_broker_recipe")
    run = recipe.Run(tmp_path / "out", tmp_path / "work", (BINANCE, NAMES[2], NAMES[0]),
                     (start, datetime(2026, 4, 3, tzinfo=timezone.utc)), ROOT, transport=made_up_venues(asked),
                     sleep=lambda s: None, log=lambda line: None)
    broker.build(run)
    report = run.report()
    assert set(report["built"]) == {BINANCE, NAMES[2]} and set(report["skipped"]) == {NAMES[0]}   # not its artifact
    assert {urllib.parse.urlsplit(url).netloc for url, _ in asked} == {"data-api.binance.vision"}
    assert report["built"][BINANCE]["window"] == {"start": "2026-03-31T00:00:00Z", "end": "2026-04-15T00:00:00Z"}
    out = tmp_path / "out" / BINANCE
    assert sorted(str(f.relative_to(out)) for f in out.rglob("*") if f.is_file()) == [
        "candles/binance/BTCUSDT.idx.json", "candles/binance/BTCUSDT.jsonl", "candles/binance/ETHUSDT.idx.json",
        "candles/binance/ETHUSDT.jsonl", "meta.json"]
    meta = json.loads((out / "meta.json").read_text())
    assert (meta["artifact"], list(meta["sources"]), list(meta["candles"])) == (BINANCE, ["binance"], ["binance"])
    truth = json.loads((tmp_path / "out" / NAMES[2] / "truth.json").read_text())
    assert truth["candles_artifact"] == BINANCE
    assert [(w["start"], w["end"]) for w in truth["windows"]] == [
        ("2026-04-01T00:00:00Z", "2026-04-01T06:00:00Z"), ("2026-04-01T00:00:00Z", "2026-04-15T00:00:00Z")]
    bw = recipe.load_module(ROOT / "tasks" / "relivegym" / "broker-ops" / "envs" / "broker" / "broker_world.py",
                            "broker_world_for_recipe")
    cell = bw.Cell.load(ROOT / "tasks" / "relivegym" / "broker-ops" / "envs" / "broker" / "cells" / "bops-2026apr-2w.json")
    store = bw.CandleStore(out, cell.symbols, cell.venue)
    bw.BrokerOpsWorld(cell, store, bw.parse_iso("2026-04-01T00:00:00Z"), bw.parse_iso("2026-04-15T00:00:00Z"), "s")
