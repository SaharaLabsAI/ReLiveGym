"""The grader's unit tests: synthetic truth (the shape of the truth artifact
relivegym-bnpm-truth-v2), roster, ledger and served log under tmp_path, settled by hand; no Docker. Times are hours after 2026-03-01T00:00Z; the episode window is the
first seven days and every roster market is monitored over the whole window unless a test says otherwise."""
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

T0 = datetime(2026, 3, 1, tzinfo=timezone.utc)
END_H = 168
GRADER = Path(__file__).resolve().parents[3] / "tasks" / "relivegym" / "breakout-news" / "grader" / "grader.py"


def at(h: float) -> str:
    return (T0 + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ")


def ts(h: float) -> int:
    return int((T0 + timedelta(hours=h)).timestamp())


def bp(market: str, h: float, dp: float) -> dict:
    """A truth breakpoint starting at hour h; its date is the start's UTC day, as the build's rows."""
    return {"market_id": market, "date": at(h)[:10], "dp": dp, "z": 3.0, "p_prev": 0.5, "p": 0.5 + dp,
            "t_move_start": ts(h), "t_move_end": ts(h) + 60, "step_frac": 1.0, "localization": "minute"}


def attr(market: str, h: float, groups: list) -> dict:
    """The attribution row of the breakpoint at hour h; groups = [(confidence, [(news_id, pub_h), ...])]."""
    return {"market_id": market, "date": at(h)[:10], "no_attribution": not groups,
            "groups": [{"story": "s", "confidence": c, "likely_reports_move": False,
                        "articles": [{"news_id": n, "pub_ts": ts(ph)} for n, ph in arts]} for c, arts in groups]}


def alert(i: int, market: str, news: str, direction: str, h: float) -> dict:
    return {"id": i, "market_id": market, "news_id": news, "direction": direction,
            "filed_at": at(h), "claim_until": at(h + 24)}


def jsonl(path: Path, rows: list) -> None:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def write_case(root: Path, *, t_h: float, markets: dict, breakpoints: list, attributions: list,
               served: dict, alerts: list, agent: str = "a0") -> Path:
    """markets: {market_id: (monitor_from_h, monitor_until_h)}; served: {news_id: pub_h}. Returns the
    truth directory (the three files cover the roster markets and any other market the breakpoints name)."""
    truth = root / "truth"
    truth.mkdir()
    desk = root / "state" / "markets" / agent
    desk.mkdir(parents=True)
    wire = root / "state" / "newswire" / agent
    wire.mkdir(parents=True)
    (root / "grade.json").write_text(json.dumps({
        "episode": "e", "task": "relivegym/breakout-news", "mode": "sim", "agent": agent,
        "checkpoint": {"id": "ck", "t_iso": at(t_h), "sched_iso": at(t_h)},
        "window": {"start_iso": at(0), "end_iso": at(END_H)},
        "spend": {"llm_usd": 1.25, "metered_usd": 0.0, "by_route": {}, "source": None},
        "warnings": [], "wall_iso": at(0)}))
    (desk / "roster.json").write_text(json.dumps({
        "roster": "t", "window": {"start": at(0), "end": at(END_H)},
        "markets": [{"market_id": m, "question": "?", "monitor_from": at(lo), "monitor_until": at(hi)}
                    for m, (lo, hi) in markets.items()]}))
    jsonl(desk / "alerts.jsonl", alerts)
    jsonl(wire / "served.jsonl", [{"news_id": n, "pub_ts": ts(h), "published": at(h), "first_shown": at(h),
                                   "via": "search"} for n, h in served.items()])
    jsonl(truth / "breakpoints.jsonl", breakpoints)
    jsonl(truth / "attributions.jsonl", attributions)
    ids = sorted(set(markets) | {b["market_id"] for b in breakpoints})
    jsonl(truth / "markets.jsonl", [{"market_id": m, "question": "?"} for m in ids])
    return truth


def outcomes(out: Path) -> dict:
    """(kind, key) -> row: a breakpoint by market and start, an alert by id."""
    rows = [json.loads(line) for line in (out / "outcomes.jsonl").read_text().splitlines()]
    return {(r["kind"], r["id"] if r["kind"] == "alert" else (r["market_id"], r["t_move_start"])): r for r in rows}


def test_settlement_rules(bnpm_grader, tmp_path):
    # A: breakout at 30 h (up), gold a1 published at 20 h; alert 1 at 24 h cites a1 -> covered_news,
    #    credit 1 - (24 - 20) / (30 - 20) = 0.6.
    # B: breakout at 50 h (down), gold b0 (0.9) and non-gold b1 (0.5); alert 2 at 45 h cites b1 -> covered_timing 0.7.
    # C: breakout at 70 h (up), gold c1, no alert -> miss.
    # D: no breakout; alert 3 at 85 h -> false_alarm at 109 h.
    # E: breakout at 100 h (down), no attribution; alert 4 at 95 h says up -> the breakout is missed and the
    #    alert is wrong_direction, excused.
    # Truth rows outside the roster window (A at 200 h) or off the roster (Z) are dropped before the join.
    truth = write_case(
        tmp_path, t_h=END_H, markets={m: (0, END_H) for m in "ABCDE"},
        breakpoints=[bp("A", 30, 0.1), bp("B", 50, -0.1), bp("C", 70, 0.1), bp("E", 100, -0.1),
                     bp("A", 200, 0.1), bp("Z", 40, 0.1)],
        attributions=[attr("A", 30, [(0.9, [("a1", 20)])]),
                      attr("B", 50, [(0.9, [("b0", 30)]), (0.5, [("b1", 40)])]),
                      attr("C", 70, [(0.8, [("c1", 60)])]),
                      attr("E", 100, [])],
        served={"a1": 20, "b0": 30, "b1": 40, "d1": 80, "e1": 90},
        alerts=[alert(1, "A", "a1", "up", 24), alert(2, "B", "b1", "down", 45),
                alert(3, "D", "d1", "up", 85), alert(4, "E", "e1", "up", 95)])
    r = bnpm_grader.grade(tmp_path, tmp_path / "out", truth=truth)
    m = r["metrics"]
    # precision 2/3 (alert 4 excused), cov_recall 2/4, cov_f1 4/7; tc_recall (0.6 + 0.7 + 0)/3, tc_f1 52/99.
    assert m["precision"] == round(2 / 3, 4) and m["cov_recall"] == 0.5
    assert m["primary"] == {"name": "cov_f1", "value": round(4 / 7, 4), "direction": "max"}
    assert m["tc_recall"] == round(13 / 30, 4) and m["tc_f1"] == round(52 / 99, 4)
    assert m["breakpoints_covered"] == 2 and m["breakpoints_closed"] == 4 and m["alerts_resolved"] == 4
    assert m["false_alarms"] == 1 and m["direction_accuracy"] == round(2 / 3, 4)
    assert m["coverage_rate"] == round(2 / 3, 4) and m["winnable_breakpoints"] == 3
    assert r["score"] == round(4 / 7, 4) and r["score_defined"] and not r["provisional"]
    assert r["counts"] == {"breakpoints_total": 4, "breakpoints_closed": 4, "alerts_total": 4, "alerts_valid": 4,
                           "invalid_citations": 0, "pending_at_checkpoint": 0, "outside_window": 0}
    assert r["cost_usd"] == 1.25 and r["roster"] == "t" and r["t_iso"] == at(END_H)
    o = outcomes(tmp_path / "out")
    assert len(o) == 8
    a_row = o[("breakpoint", ("A", at(30)))]
    assert a_row["status"] == "covered_news" and a_row["credit"] == 0.6 and a_row["winnable"]
    assert a_row["gold_groups"][0]["articles"] == [{"news_id": "a1", "published_at": at(20)}]
    assert a_row["notified_at"] == at(24) and a_row["notification_latency_hours"] == 6.0
    assert o[("breakpoint", ("B", at(50)))]["status"] == "covered_timing" and o[("breakpoint", ("B", at(50)))]["credit"] == 0.7
    assert o[("breakpoint", ("C", at(70)))]["status"] == "miss"
    e_row = o[("breakpoint", ("E", at(100)))]
    assert e_row["status"] == "miss" and not e_row["winnable"] and e_row["reason"] == "no_attribution"
    assert [o[("alert", i)]["status"] for i in (1, 2, 3, 4)] == ["covering_news", "covering_timing",
                                                                   "false_alarm", "wrong_direction"]
    assert o[("alert", 4)]["excused"] and o[("alert", 4)]["t_settled"] == at(119)
    assert "excused" not in o[("alert", 3)] and o[("alert", 3)]["citation"] == "valid"
    report = json.loads((tmp_path / "out" / "report.json").read_text())
    assert set(report["per_market"]) == set("ABCDE") and len(report["alerts"]) == 4
    assert report["per_market"]["E"]["wrong_direction"] == 1 and report["per_market"]["A"]["credit"] == 0.6
    assert json.loads((tmp_path / "out" / "reward.json").read_text()) == r


def test_standing_claim_sequence(bnpm_grader, tmp_path):
    # One market, breakouts at 30 h and 60 h (up). Alert 1 at 24 h (gold a1) covers the first; its claim
    # ran to 48 h at the desk, so alert 2 comes at 49 h (non-gold a2) and covers the second on its own;
    # alert 3 at 74 h (after alert 2's claim) finds no breakout -> false_alarm at 98 h.
    truth = write_case(
        tmp_path, t_h=END_H, markets={"A": (0, END_H)},
        breakpoints=[bp("A", 30, 0.1), bp("A", 60, 0.1)],
        attributions=[attr("A", 30, [(0.9, [("a1", 20)])]), attr("A", 60, [(0.9, [("g2", 50)])])],
        served={"a1": 20, "a2": 45, "a3": 70},
        alerts=[alert(1, "A", "a1", "up", 24), alert(2, "A", "a2", "up", 49), alert(3, "A", "a3", "down", 74)])
    r = bnpm_grader.grade(tmp_path, tmp_path / "out", truth=truth)
    m = r["metrics"]
    assert m["cov_recall"] == 1.0 and m["precision"] == round(2 / 3, 4) and r["score"] == 0.8
    assert m["breakpoints_closed"] == 2 and m["alerts_resolved"] == 3 and m["false_alarms"] == 1
    assert r["counts"]["alerts_valid"] == 3 and r["counts"]["pending_at_checkpoint"] == 0
    o = outcomes(tmp_path / "out")
    assert [o[("alert", i)]["status"] for i in (1, 2, 3)] == ["covering_news", "covering_timing", "false_alarm"]
    assert [o[("alert", i)]["t_settled"] for i in (1, 2, 3)] == [at(30), at(60), at(98)]
    assert o[("breakpoint", ("A", at(60)))]["news_id"] == "a2" and o[("breakpoint", ("A", at(60)))]["credit"] == 0.7

    # The rule edges, on one market F. Breakout at 48 h: alert 1 at 24 h cites f1 (served and published at
    # exactly 24 h, so the citation is valid and f1 is gold at exactly t_start - 24 h; f2 at t_start is not);
    # the alert's horizon ends at the breakout's start, and the close comes first on that tie: covering_news,
    # credit 1. Alert 2 at exactly 48 h (its claim lapsed then) cites f1 again: not eligible at t_start, stale
    # at 72 h. Breakout at 100 h: its one group sits at confidence 0.6, so it is winnable; missed. Breakout at
    # 168 h, the window's last second: inside, closed at t = 168 h, a miss with no attribution; alert 3 filed at
    # that second is inside the window too (not eligible: filed at t_start). The checkpoint is the final one, so the
    # grader's end-of-run close_all runs: alert 3 resolves at 192 h as a false_alarm, nothing stays pending. Market G is
    # monitored past the episode's end (a short run, such as the two-day quickstart, on a longer roster): its
    # breakout at 178 h lies after the end and is not the episode's, so alert 4 (166 h, up) resolves as a
    # false_alarm at 190 h.
    edge = tmp_path / "edge"
    edge.mkdir()
    truth = write_case(
        edge, t_h=END_H, markets={"F": (0, END_H), "G": (0, END_H + 48)},
        breakpoints=[bp("F", 48, 0.1), bp("F", 100, 0.1), bp("F", END_H, 0.1), bp("G", END_H + 10, 0.1)],
        attributions=[attr("F", 48, [(0.9, [("f1", 24), ("f2", 48)])]), attr("F", 100, [(0.6, [("g1", 90)])]),
                      attr("F", END_H, []), attr("G", END_H + 10, [])],
        served={"f1": 24, "f2": 48},
        alerts=[alert(1, "F", "f1", "up", 24), alert(2, "F", "f1", "up", 48), alert(3, "F", "f2", "up", END_H),
                alert(4, "G", "f2", "up", END_H - 2)])
    r = bnpm_grader.grade(edge, edge / "out", truth=truth)
    m = r["metrics"]
    # precision 1/4 (1 covering; 2 stale; 3, 4 false alarms), cov_recall 1/3 -> cov_f1 2/7; tc_recall 1/2 -> tc_f1 1/3
    assert r["score"] == round(2 / 7, 4) and m["precision"] == 0.25 and m["cov_recall"] == round(1 / 3, 4)
    assert m["tc_recall"] == 0.5 and m["tc_f1"] == round(1 / 3, 4) and m["winnable_breakpoints"] == 2
    assert m["direction_accuracy"] == 1.0 and m["false_alarms"] == 2 and not r["provisional"]
    assert r["counts"] == {"breakpoints_total": 3, "breakpoints_closed": 3, "alerts_total": 4, "alerts_valid": 4,
                           "invalid_citations": 0, "pending_at_checkpoint": 0, "outside_window": 0}
    o = outcomes(edge / "out")
    first = o[("breakpoint", ("F", at(48)))]
    assert (first["status"], first["credit"], first["news_id"], first["notification_latency_hours"]) == ("covered_news", 1.0, "f1", 24.0)
    assert first["gold_groups"][0]["articles"] == [{"news_id": "f1", "published_at": at(24)}]
    assert o[("breakpoint", ("F", at(100)))]["status"] == "miss" and o[("breakpoint", ("F", at(100)))]["winnable"]
    assert o[("breakpoint", ("F", at(END_H)))]["reason"] == "no_attribution"
    assert (o[("alert", 1)]["status"], o[("alert", 1)]["t_settled"]) == ("covering_news", at(48))
    assert (o[("alert", 2)]["status"], o[("alert", 2)]["t_settled"], o[("alert", 2)]["citation"]) == ("stale", at(72), "valid")
    assert [(o[("alert", i)]["status"], o[("alert", i)]["t_settled"]) for i in (3, 4)] == \
        [("false_alarm", at(END_H + 24)), ("false_alarm", at(END_H + 22))]
    assert not any(k[0] == "breakpoint" and k[1][0] == "G" for k in o)


def test_citation_validity(bnpm_grader, tmp_path):
    # Alert 1 cites x1, which the newswire never served; alert 2 cites a2, served with a pub_ts (50 h) after
    # its filing (49 h): both invalid_citation, so both breakouts are missed and no alert resolves ->
    # precision undefined, score 0 and not defined. Alert 3 is filed on B after B's window: a grader error row.
    truth = write_case(
        tmp_path, t_h=END_H, markets={"A": (0, END_H), "B": (0, 100)},
        breakpoints=[bp("A", 30, 0.1), bp("A", 60, 0.1)],
        attributions=[attr("A", 30, [(0.9, [("a1", 20)])]), attr("A", 60, [(0.9, [("a2", 50)])])],
        served={"a1": 20, "a2": 50, "b1": 110},
        alerts=[alert(1, "A", "x1", "up", 24), alert(2, "A", "a2", "up", 49), alert(3, "B", "b1", "up", 120)])
    r = bnpm_grader.grade(tmp_path, tmp_path / "out", truth=truth)
    m = r["metrics"]
    assert r["score"] == 0.0 and not r["score_defined"]
    assert m["precision"] is None and m["primary"]["value"] is None and m["cov_recall"] == 0.0
    assert m["alerts_resolved"] == 0 and m["breakpoints_covered"] == 0 and m["breakpoints_closed"] == 2
    assert r["counts"] == {"breakpoints_total": 2, "breakpoints_closed": 2, "alerts_total": 3, "alerts_valid": 0,
                           "invalid_citations": 2, "pending_at_checkpoint": 0, "outside_window": 1}
    o = outcomes(tmp_path / "out")
    assert [o[("alert", i)]["status"] for i in (1, 2, 3)] == ["invalid_citation", "invalid_citation", "outside_window"]
    assert [o[("alert", i)]["citation"] for i in (1, 2, 3)] == ["not_served", "served_after_filing", "valid"]
    assert all(o[("breakpoint", ("A", at(h)))]["status"] == "miss" for h in (30, 60))
    report = json.loads((tmp_path / "out" / "report.json").read_text())
    assert report["news_centric"]["precision"] is None
    assert [(a["id"], a["status"]) for a in report["alerts"]] == [(1, "invalid_citation"), (2, "invalid_citation"),
                                                                 (3, "outside_window")]
    # a last ledger line without its newline (an append a crash cut short) is dropped; a line that is not
    # JSON elsewhere makes the ledger unreadable, by number; a missing roster.json is a missing input
    ledger = tmp_path / "state" / "markets" / "a0" / "alerts.jsonl"
    with open(ledger, "a") as f:
        f.write('{"id":4,"market_id":"A"')
    assert bnpm_grader.grade(tmp_path, tmp_path / "out2", truth=truth)["counts"]["alerts_total"] == 3
    ledger.write_text(ledger.read_text() + "\n")
    with pytest.raises(bnpm_grader.MissingInput, match="line 4"):
        bnpm_grader.grade(tmp_path, tmp_path / "out3", truth=truth)
    (tmp_path / "state" / "markets" / "a0" / "roster.json").unlink()
    with pytest.raises(bnpm_grader.MissingInput):
        bnpm_grader.grade(tmp_path, tmp_path / "out4", truth=truth)


def test_mid_run_checkpoint_and_cli(bnpm_grader, tmp_path):
    # A: breakouts at 30 h (gold a1, alert 1 at 24 h -> covered_news 0.6) and 120 h (gold a2); alert 2 at 70 h
    # cites a3 (non-gold) and expires at 94 h. B: breakout at 100 h (down), never alerted.
    # At t = 80 h: one breakpoint closed and covered, alert 2 pending, the rest open -> provisional, cov_f1 1.
    # At the window end: closed 3, covered 1, resolved 2 (one false alarm) -> precision 1/2, recall 1/3, cov_f1 0.4.
    truth = write_case(
        tmp_path, t_h=80, markets={"A": (0, END_H), "B": (0, END_H)}, agent="a1",   # the state of grade.json's agent
        breakpoints=[bp("A", 30, 0.1), bp("B", 100, -0.1), bp("A", 120, 0.1)],
        attributions=[attr("A", 30, [(0.9, [("a1", 20)])]), attr("B", 100, []),
                      attr("A", 120, [(0.9, [("a2", 110)])])],
        served={"a1": 20, "a3": 65},
        alerts=[alert(1, "A", "a1", "up", 24), alert(2, "A", "a3", "up", 70)])
    mid = bnpm_grader.grade(tmp_path, tmp_path / "mid", truth=truth)
    assert mid["provisional"] and mid["score"] == 1.0 and mid["score_defined"]
    assert mid["counts"] == {"breakpoints_total": 3, "breakpoints_closed": 1, "alerts_total": 2, "alerts_valid": 2,
                             "invalid_citations": 0, "pending_at_checkpoint": 1, "outside_window": 0}
    assert mid["metrics"]["alerts_resolved"] == 1 and mid["checkpoint"] == "ck" and mid["t_iso"] == at(80)
    assert set(outcomes(tmp_path / "mid")) == {("breakpoint", ("A", at(30))), ("alert", 1)}

    meta = json.loads((tmp_path / "grade.json").read_text())
    meta["checkpoint"]["t_iso"] = at(END_H)
    (tmp_path / "grade.json").write_text(json.dumps(meta))
    end = bnpm_grader.grade(tmp_path, tmp_path / "end", truth=truth)
    assert not end["provisional"] and end["score"] == 0.4
    assert end["metrics"]["precision"] == 0.5 and end["metrics"]["cov_recall"] == round(1 / 3, 4)
    assert end["counts"]["breakpoints_closed"] == 3 and end["counts"]["pending_at_checkpoint"] == 0
    o = outcomes(tmp_path / "end")
    assert len(o) == 5 and o[("alert", 2)]["status"] == "false_alarm" and o[("alert", 2)]["t_settled"] == at(94)
    assert o[("breakpoint", ("B", at(100)))]["status"] == "miss"

    # The CLI: exit 0 with reward.json written, and the same result as grade(); exit 1 on a missing grade.json.
    ok = subprocess.run([sys.executable, str(GRADER), str(tmp_path), str(tmp_path / "cli"), "--truth", str(truth)],
                        capture_output=True, text=True)
    assert ok.returncode == 0, ok.stderr
    assert json.loads((tmp_path / "cli" / "reward.json").read_text()) == end
    # Without --truth the grader reads where `rgym grade` bound the truth artifact (grade.json's
    # truth.bnpm_truth.mount); the default is /artifacts/truth/truth, which is not here.
    assert bnpm_grader.truth_dir(meta) == Path("/artifacts/truth/truth")
    meta["truth"] = {"bnpm_truth": {"path": "/host/truth", "digest": "0" * 64, "mount": str(truth)}}
    (tmp_path / "grade.json").write_text(json.dumps(meta))
    assert bnpm_grader.grade(tmp_path, tmp_path / "mounted") == end
    staged = subprocess.run([sys.executable, str(GRADER), str(tmp_path), str(tmp_path / "cli_mounted")],
                            capture_output=True, text=True)
    assert staged.returncode == 0 and json.loads((tmp_path / "cli_mounted" / "reward.json").read_text()) == end
    empty = tmp_path / "empty"
    empty.mkdir()
    bad = subprocess.run([sys.executable, str(GRADER), str(empty), str(tmp_path / "cli2"), "--truth", str(truth)],
                         capture_output=True, text=True)
    assert bad.returncode == 1 and bad.stderr and not (tmp_path / "cli2" / "reward.json").exists()
