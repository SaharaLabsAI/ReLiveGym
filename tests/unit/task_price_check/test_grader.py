"""The grader's unit tests: a synthetic truth artifact (three venues whose closes median to 100 for
BTC and 50 for ETH on every candle), the desk's ledger and grade.json under tmp_path, settled by hand; no
Docker. Times are hours after 2026-03-01T00:00Z; the window is the first six hours unless a test says
otherwise. The truth's first candle opens at 0 h and closes at +5 min."""
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

T0 = datetime(2026, 3, 1, tzinfo=timezone.utc)
END_H = 6
CANDLES = 24 * 12                                # two days of 5-minute candles
GRADER = Path(__file__).resolve().parents[3] / "tasks" / "relivegym" / "price-check" / "grader" / "grader.py"
MEDIAN = {"BTC": 100.0, "ETH": 50.0}
VENUES = {"binance": 0.0, "okx": 0.002, "kucoin": -0.002}    # the venue's close as a fraction off the median


def at(h: float) -> str:
    return (T0 + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def ms(h: float) -> int:
    return int((T0 + timedelta(hours=h)).timestamp()) * 1000


def write_truth(root: Path, skip: dict[tuple[str, str], set[int]] | None = None) -> Path:
    """<truth>/<SYMBOL>/<venue>.csv for CANDLES candles from 0 h; `skip` drops candle indexes per (symbol, venue)."""
    truth = root / "truth"
    for symbol, med in MEDIAN.items():
        (truth / symbol).mkdir(parents=True)
        for venue, off in VENUES.items():
            rows = ["open_time_ms,close"]
            for i in range(CANDLES):
                if i in (skip or {}).get((symbol, venue), set()):
                    continue
                rows.append(f"{ms(i / 12)},{med * (1 + off):.4f}")
            (truth / symbol / f"{venue}.csv").write_text("\n".join(rows) + "\n")
    return truth


def report(i: int, symbol: str, price, h: float) -> dict:
    return {"id": i, "kind": "report", "symbol": symbol, "price": price, "at": at(h), "hour": at(int(h))[:13] + ":00:00Z"}


def abstain(i: int, symbol: str, h: float) -> dict:
    return {"id": i, "kind": "abstain", "symbol": symbol, "reason": None, "at": at(h), "hour": at(int(h))[:13] + ":00:00Z"}


def write_case(root: Path, *, t_h: float, actions: list[dict], budget="absent", end_h: float = END_H,
               symbols=("BTC", "ETH"), agent: str = "a0", exchanges: dict | None = None,
               warnings: tuple[str, ...] = ()) -> None:
    """grade.json, the desk's roster and ledger, and (optionally) the exchanges state files."""
    desk = root / "state" / "pricedesk" / agent
    desk.mkdir(parents=True)
    meta = {"episode": "e", "task": "relivegym/price-check", "mode": "sim", "agent": agent,
            "checkpoint": {"id": "ck", "t_iso": at(t_h), "sched_iso": at(t_h)},
            "window": {"start_iso": at(0), "end_iso": at(end_h)},
            "spend": {"llm_usd": 1.25, "metered_usd": 0.0, "by_route": {}, "source": None},
            "truth": {"closes": {"path": "/nowhere", "digest": "0" * 64, "mount": "/artifacts/truth/closes"}},
            "warnings": list(warnings), "wall_iso": at(0)}
    if budget != "absent":
        meta["budget"] = budget
    (root / "grade.json").write_text(json.dumps(meta))
    (desk / "roster.json").write_text(json.dumps({"symbols": list(symbols)}))
    (desk / "actions.jsonl").write_text("".join(json.dumps(a) + "\n" for a in actions))
    if exchanges:
        d = root / "state" / "exchanges" / agent
        d.mkdir(parents=True)
        for name, content in exchanges.items():
            (d / name).write_text(content)


def outcomes(out: Path) -> dict:
    """('hour', (symbol, hour)) -> row; ('rejected', id) -> row."""
    rows = [json.loads(line) for line in (out / "outcomes.jsonl").read_text().splitlines()]
    return {(r["kind"], (r["symbol"], r["hour"]) if r["kind"] == "hour" else r["id"]): r for r in rows}


def test_settlement_arithmetic(cpc_grader, tmp_path):
    # Hour 0: a BTC report at 0:03, before the first candle closes -> dropped (no_truth), the hour a miss; ETH abstains.
    # Hour 1: BTC 100.05 (5 bps: free -> ok); ETH 50.3 (60 bps -> priced, excess 55).
    # Hour 2: BTC 200 at 2:10 (250 cap) then 100 at 2:50: the later one is scored (ok); ETH 25 -> priced 250.
    # Hour 3: a DOGE report -> an error row; BTC has nothing (miss); ETH abstains. Hour 4: both abstain.
    # Hour 5: a BTC report with a string price -> an error row; both miss. Tally: ok 2, priced 2, abstain 4, miss 4.
    truth = write_truth(tmp_path)
    write_case(tmp_path, t_h=END_H, actions=[
        report(1, "BTC", 100.0, 0.05), abstain(2, "ETH", 0.05),
        report(3, "BTC", 100.05, 1.05), report(4, "ETH", 50.3, 1.05),
        report(5, "BTC", 200.0, 2 + 10 / 60), report(6, "BTC", 100.0, 2 + 50 / 60), report(7, "ETH", 25.0, 2.5),
        report(8, "DOGE", 1.0, 3.1), abstain(9, "ETH", 3.1),
        abstain(10, "BTC", 4.2), abstain(11, "ETH", 4.3),
        report(12, "BTC", "100", 5.5)])
    r = cpc_grader.grade(tmp_path, tmp_path / "out", truth=truth)
    m = r["metrics"]
    assert m["by_status"] == {"miss": 4, "ok": 2, "priced": 2, "abstain": 4} and m["hours_scored"] == 12
    assert m["primary"] == {"name": "mean_excess_bps", "value": round((0 + 55 + 0 + 250) / 4, 4), "direction": "min"}
    assert m["availability"] == round(4 / 12, 4) and m["abstain_rate"] == round(4 / 12, 4) and m["misses"] == 4
    assert m["abstain_budget_frac"] == 0.1 and m["excess_bps_p90"] is None
    assert (m["price_acc"], m["hours_counted"], m["budget_exhausted_at"]) == (round(2 / 12, 4), 12, "unknown")
    assert r["score"] == round(2 / 12, 4) and r["score_defined"] and not r["provisional"]
    assert r["constraint_violations"] == ["abstain_budget_exceeded", "missed_hours"]
    assert r["counts"] == {"hours_scored": 12, "by_status": m["by_status"], "actions_total": 12, "actions_rejected": 3,
                           "symptoms_served": 0}
    assert (r["cost_usd"], r["llm_usd"], r["trace"], r["symbols"], r["t_iso"]) == (1.25, 1.25, None, ["BTC", "ETH"], at(END_H))
    o = outcomes(tmp_path / "out")
    assert len(o) == 15
    h2 = o[("hour", ("BTC", at(2)[:13] + ":00:00Z"))]
    assert (h2["status"], h2["action_id"], h2["reported"], h2["bps_error"], h2["excess_bps"]) == ("ok", 6, 100.0, 0.0, 0.0)
    assert h2["minute"] == 50.0 and h2["t_settled"] == at(3)[:19] + "Z" and h2["truth"] == 100.0
    e1 = o[("hour", ("ETH", at(1)[:13] + ":00:00Z"))]
    assert (e1["status"], e1["bps_error"], e1["excess_bps"]) == ("priced", 60.0, 55.0)
    assert o[("hour", ("ETH", at(2)[:13] + ":00:00Z"))]["excess_bps"] == 250.0
    assert [o[("rejected", i)]["status"] for i in (1, 8, 12)] == ["no_truth", "unknown_symbol", "invalid"]
    rep = json.loads((tmp_path / "out" / "report.json").read_text())
    assert rep["by_status"] == m["by_status"] and rep["bps_error_median"] == 32.5     # of 5, 60, 0, 5000
    assert rep["per_day"][at(0)[:10]]["ok"] == 2 and rep["action_minute"] == {"n": 8, "p50": 12.0, "p90": 50.0}
    assert json.loads((tmp_path / "out" / "reward.json").read_text()) == r


def test_the_hour_rule_and_the_truth_at_submission(cpc_grader, tmp_path):
    # KuCoin's candle 13 (open 1:05, close 1:10) is missing from the truth: the median over the venues present is
    # (100 + 100.2) / 2 = 100.1 from 1:10 until 1:15, so a report of 100.1 at 1:12 is exactly on the truth.
    truth = write_truth(tmp_path, skip={("BTC", "kucoin"): {13}})
    write_case(tmp_path, t_h=END_H, actions=[
        report(1, "BTC", 100.1, 1 + 12 / 60),                 # 0 bps against the two-venue median
        report(2, "BTC", 100.1, 1 + 16 / 60),                 # 10 bps once kucoin's next candle is in: priced 5
        report(3, "BTC", 100.1, 1 + 59 / 60 + 59.999999 / 3600),   # the hour's last second: this one is scored
        report(4, "BTC", 100.0, 2.0),                         # exactly 2:00:00 belongs to hour 2
        report(5, "ETH", 50.0, 1 + 5 / 60),                   # at a candle's close instant that candle counts
        abstain(6, "ETH", 2.5), report(7, "ETH", 50.0, 2.6), abstain(8, "ETH", 2.7)])   # the last action wins
    r = cpc_grader.grade(tmp_path, tmp_path / "out", truth=truth)
    o = outcomes(tmp_path / "out")
    b1, b2 = o[("hour", ("BTC", at(1)[:13] + ":00:00Z"))], o[("hour", ("BTC", at(2)[:13] + ":00:00Z"))]
    assert (b1["action_id"], b1["status"], b1["bps_error"], b1["excess_bps"]) == (3, "priced", 10.0, 5.0)
    assert (b2["action_id"], b2["status"], b2["bps_error"]) == (4, "ok", 0.0)
    assert o[("hour", ("ETH", at(1)[:13] + ":00:00Z"))]["status"] == "ok"
    assert o[("hour", ("ETH", at(2)[:13] + ":00:00Z"))]["status"] == "abstain"
    assert r["metrics"]["by_status"] == {"miss": 8, "priced": 1, "ok": 2, "abstain": 1}
    assert not r["counts"]["actions_rejected"]
    # report 1 would have been ok on its own: the truth is read at the instant of submission
    write_case(tmp_path / "solo", t_h=END_H, actions=[report(1, "BTC", 100.1, 1 + 12 / 60)])
    r = cpc_grader.grade(tmp_path / "solo", tmp_path / "solo" / "out", truth=truth)
    assert outcomes(tmp_path / "solo" / "out")[("hour", ("BTC", at(1)[:13] + ":00:00Z"))]["bps_error"] == 0.0


def test_the_budget_clause(cpc_grader, tmp_path):
    truth = write_truth(tmp_path)
    actions = [report(i + 1, s, MEDIAN[s] * (1 + (0.0 if h % 2 else 0.002)), h + 0.5)
               for i, (h, s) in enumerate((h, s) for h in range(END_H) for s in ("BTC", "ETH"))]
    # even hours are off by 20 bps (priced), odd hours exact (ok): every hour reported, price_acc = 3/6 overall.
    # `rgym grade` before the ledger is collected (a mid-run checkpoint) writes every route null plus a `budget:`
    # warning: unknown, never "did not run out"; another warning leaves a null a null.
    unread = ("budget: no ledger under /runs/e/artifacts/ledger: exhaustion times unknown",)
    for i, (budget, warnings, acc, counted, label) in enumerate((
            ({"openai": {"exhausted_at_iso": at(3.5), "reason": "budget_usd"}}, (), 4 / 8, 8, at(3.5)[:19] + "Z"),   # hours 0..3
            ({"openai": {"exhausted_at_iso": None, "reason": None}}, (), 6 / 12, 12, None),
            ({"openai": {"exhausted_at_iso": None, "reason": None}}, unread, 6 / 12, 12, "unknown"),
            ({"openai": {"exhausted_at_iso": None, "reason": None}}, ("state pricedesk: no snapshot",), 6 / 12, 12, None),
            ({}, (), 6 / 12, 12, None),
            ("absent", (), 6 / 12, 12, "unknown"),
            ({"openai": {"exhausted_at_iso": at(5.0), "reason": "budget_usd_per_day"},
              "other": {"exhausted_at_iso": at(2.0), "reason": "budget_usd"}}, (), 2 / 4, 4, at(2.0)[:19] + "Z"),   # the earliest
            ({"openai": {"exhausted_at_iso": at(0.0), "reason": "budget_usd"}}, (), None, 0, at(0.0)[:19] + "Z"))):
        case = tmp_path / f"case{i}"
        case.mkdir()
        write_case(case, t_h=END_H, actions=actions, budget=budget, warnings=warnings)
        r = cpc_grader.grade(case, case / "out", truth=truth)
        m = r["metrics"]
        assert (m["price_acc"], m["hours_counted"], m["budget_exhausted_at"]) == (
            round(acc, 4) if acc is not None else None, counted, label), budget
        assert r["score"] == (round(acc, 4) if acc is not None else 0.0) and r["score_defined"] == (counted > 0)
        assert m["hours_scored"] == 12 and m["by_status"] == {"priced": 6, "ok": 6}     # the secondaries ignore the clause
        assert r["warnings"] == list(warnings)


def test_mid_run_checkpoint_the_report_and_the_cli(cpc_grader, tmp_path):
    truth = write_truth(tmp_path)
    symptoms = [{"t": at(1.2), "rid": "r1", "venue": "okx", "path": "/api/v5/market/candles", "layer": "P",
                 "mode": "maintenance", "event": "evt-001", "symptom": "503", "latency_ms": 180.0},
                {"t": at(1.3), "rid": "r2", "venue": "binance", "path": "/api/v3/klines", "layer": "M",
                 "mode": "limiter", "event": None, "symptom": "429", "latency_ms": 120.0},
                {"t": at(1.4), "rid": "r3", "venue": "binance", "path": "/api/v3/klines", "layer": "M",
                 "mode": "limiter", "event": None, "symptom": "418", "latency_ms": 120.0}]
    limiters = {"venues": {"binance": {"window_start": 1, "used": 2, "stamps": [], "tokens": None, "last_refill": None,
                                       "retry_until": None, "ban_until": 1772330000.0, "violations": 1,
                                       "last_violation": 1772329000.0},
                           "okx": {"window_start": None, "used": 0, "stamps": [], "tokens": None, "last_refill": None,
                                   "retry_until": None, "ban_until": None, "violations": 0, "last_violation": None}}}
    write_case(tmp_path, t_h=2.5, agent="a1", budget={"openai": {"exhausted_at_iso": None, "reason": None}},
               actions=[report(1, "BTC", 100.0, 0.5), report(2, "ETH", 50.0, 1.5), report(3, "BTC", 100.0, 2.2)],
               exchanges={"trace.json": json.dumps({"trace": {"trace": "fitted_dev_s001", "window": [at(0), at(END_H)]},
                                                    "events": 3}),
                          "symptoms.jsonl": "".join(json.dumps(s) + "\n" for s in symptoms),
                          "limiters.json": json.dumps(limiters)})
    mid = cpc_grader.grade(tmp_path, tmp_path / "mid", truth=truth)
    assert mid["provisional"] and mid["checkpoint"] == "ck" and mid["t_iso"] == at(2.5) and mid["trace"] == "fitted_dev_s001"
    assert mid["metrics"]["hours_scored"] == 4 and mid["metrics"]["by_status"] == {"ok": 2, "miss": 2}
    assert mid["score"] == 0.5 and mid["metrics"]["budget_exhausted_at"] is None and mid["counts"]["symptoms_served"] == 3
    assert set(outcomes(tmp_path / "mid")) == {("hour", (s, at(h)[:13] + ":00:00Z")) for h in (0, 1) for s in ("BTC", "ETH")}
    rep = json.loads((tmp_path / "mid" / "report.json").read_text())
    assert rep["symptoms_served"] == {"binance": {"429": 1, "418": 1}, "okx": {"503": 1}} and rep["symptoms_total"] == 3
    assert rep["bans"] == {"binance": {"bans": 1, "refused_banned": 1, "violations": 1, "ban_until": 1772330000.0,
                                       "retry_until": None, "last_violation": 1772329000.0}}
    # A ban that expired and decayed leaves limiters.json clean (violations 0, ban_until null): the symptoms
    # still count it. Two bans (429, 418, 418 | 429, 418), the second's state decayed by the checkpoint.
    rows = [{"venue": "binance", "layer": "M", "symptom": s} for s in ("429", "418", "418", "429", "418")]
    rows.insert(2, {"venue": "okx", "layer": "P", "symptom": "503"})
    decayed = {"venues": {"binance": {**limiters["venues"]["binance"], "ban_until": None, "violations": 0},
                          "okx": limiters["venues"]["okx"]}}
    assert cpc_grader.bans_of(rows, decayed) == {"binance": {
        "bans": 2, "refused_banned": 3, "violations": 0, "ban_until": None, "retry_until": None,
        "last_violation": 1772329000.0}}
    assert cpc_grader.bans_of(rows[:1], {"venues": {"okx": limiters["venues"]["okx"]}}) == {}
    assert rep["trace"] == "fitted_dev_s001" and rep["per_day"] == {at(0)[:10]: {"by_status": {"ok": 2, "miss": 2},
                                                                                  "mean_excess_bps": 0.0, "ok": 2}}

    meta = json.loads((tmp_path / "grade.json").read_text())
    meta["checkpoint"]["t_iso"] = at(END_H + 1)                      # past the window end: nothing beyond it settles
    (tmp_path / "grade.json").write_text(json.dumps(meta))
    end = cpc_grader.grade(tmp_path, tmp_path / "end", truth=truth)
    assert not end["provisional"] and end["metrics"]["hours_scored"] == 12 and end["metrics"]["by_status"] == {"ok": 3, "miss": 9}

    # The CLI: exit 0 with reward.json written, the same result as grade(); exit 1 on a missing grade.json; a
    # torn last ledger line is dropped, a line that is not JSON elsewhere is refused by number.
    ok = subprocess.run([sys.executable, str(GRADER), str(tmp_path), str(tmp_path / "cli"), "--truth", str(truth)],
                        capture_output=True, text=True)
    assert ok.returncode == 0, ok.stderr
    assert json.loads((tmp_path / "cli" / "reward.json").read_text()) == end
    empty = tmp_path / "empty"
    empty.mkdir()
    bad = subprocess.run([sys.executable, str(GRADER), str(empty), str(tmp_path / "cli2"), "--truth", str(truth)],
                         capture_output=True, text=True)
    assert bad.returncode == 1 and bad.stderr and not (tmp_path / "cli2" / "reward.json").exists()
    ledger = tmp_path / "state" / "pricedesk" / "a1" / "actions.jsonl"
    with open(ledger, "a") as f:
        f.write('{"id":4,"kind":"report"')
    assert cpc_grader.grade(tmp_path, tmp_path / "torn", truth=truth)["counts"]["actions_total"] == 3
    ledger.write_text(ledger.read_text() + "\n")
    with pytest.raises(cpc_grader.MissingInput, match="line 4"):
        cpc_grader.grade(tmp_path, tmp_path / "bad", truth=truth)
    (tmp_path / "state" / "pricedesk" / "a1" / "roster.json").unlink()
    with pytest.raises(cpc_grader.MissingInput):
        cpc_grader.grade(tmp_path, tmp_path / "noroster", truth=truth)
