"""The grader's unit tests: synthetic labels, config and ledgers under tmp_path, settled
by hand; no Docker. Times are hours after 2026-04-01T00:00Z; the window is the first two days (48 h) unless a
test says otherwise; the cell's parameters (decay 6 h, tail 50, cap 10, horizon 24 h) come from config.json."""
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

T0 = datetime(2026, 4, 1, tzinfo=timezone.utc)
END_H = 48
GRADER = Path(__file__).resolve().parents[3] / "tasks" / "relivegym" / "popularity-prediction" / "grader" / "grader.py"
PARAMS = {"history_days": 7, "horizon_hours": 24, "page_size": 50, "decay_hours": 6, "daily_cap": 10, "tail_min_desc": 50}


def at(h: float) -> str:
    return (T0 + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ")


def ts(h: float) -> int:
    return int((T0 + timedelta(hours=h)).timestamp())


def label(rid: str, h: float, d: int, sub: str = "ClaudeAI") -> dict:
    return {"root_id": rid, "subreddit": sub, "created_utc": ts(h), "descendants": d}


def rec(i: int, rid: str, post_h: float, tau_h: float) -> dict:
    """A ledger row as the desk writes it (recommended_at with the gate's microseconds)."""
    return {"id": i, "root_id": rid, "subreddit": "ClaudeAI", "title": f"post {rid}", "posted_at": at(post_h),
            "reveal_at": at(post_h + 24), "recommended_at": (T0 + timedelta(hours=tau_h)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")}


def jsonl(path: Path, rows: list) -> None:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def write_case(root: Path, *, t_h: float, labels: list[dict], ledger: list[dict], rejections: list[dict] = (),
               start_h: float = 0, end_h: float = END_H, desk_start_h: float | None = None, agent: str = "a0",
               params: dict | None = None) -> Path:
    """Returns the truth directory. The desk's window (config.json) is the episode's unless desk_start_h says
    otherwise; the truth covers [start - 7 d, end]."""
    truth = root / "truth"
    truth.mkdir()
    desk = root / "state" / "reddit" / agent
    desk.mkdir(parents=True)
    (root / "grade.json").write_text(json.dumps({
        "episode": "e", "task": "relivegym/popularity-prediction", "mode": "sim", "agent": agent,
        "checkpoint": {"id": "ck", "t_iso": at(t_h), "sched_iso": at(t_h)},
        "window": {"start_iso": at(start_h), "end_iso": at(end_h)},
        "spend": {"llm_usd": 1.25, "metered_usd": 0.0, "by_route": {}, "source": None},
        "budget": {"openai": {"exhausted_at_iso": None, "reason": None}},
        "truth": {"labels": {"path": str(truth), "digest": "0" * 64, "mount": str(truth)}},
        "warnings": [], "wall_iso": at(0)}))
    (desk / "config.json").write_text(json.dumps({
        "env": "reddit", "desk": "recommendations",
        "window": {"start": at(start_h if desk_start_h is None else desk_start_h), "end": at(end_h)},
        **(params or PARAMS), "subreddits": ["ClaudeAI"],
        "store": {"artifact": "relivegym-reddit-ai-cascades-2026h1-v2", "built_date": "2026-10-15", "roots": "9"}}))
    jsonl(desk / "recommendations.jsonl", ledger)
    if rejections:
        jsonl(desk / "rejections.jsonl", list(rejections))
    jsonl(truth / "labels.jsonl", sorted(labels, key=lambda x: (x["created_utc"], x["root_id"])))
    (truth / "truth.json").write_text(json.dumps({
        "artifact": "relivegym-reddit-popularity-truth-v2", "horizon_hours": 24,
        "coverage": {"start": at(start_h - 7 * 24), "end": at(end_h), "rows": len(labels)},
        "world": {"artifact": "relivegym-reddit-ai-cascades-2026h1-v2", "built_date": "2026-10-15", "roots": "9"}}))
    return truth


def outcomes(out: Path) -> dict:
    rows = [json.loads(line) for line in (out / "outcomes.jsonl").read_text().splitlines()]
    return {(r["kind"], r["id"] if r["kind"] == "recommendation" else r["root_id"]): r for r in rows}


# The two-day universe shared by the tests: day 1 holds tail posts A (90), B (60), C (200) and nontail N1 (3),
# N2 (0); day 2 holds tail post D (55) and nontail N3 (12). Post H is history (03-30); Z is unlabelled.
LABELS = [label("A", 1, 90), label("B", 2, 60), label("C", 5, 200), label("N1", 3, 3), label("N2", 10, 0),
          label("D", 30, 55), label("N3", 26, 12), label("H", -48, 80)]


def test_settlement_arithmetic(rp_grader, tmp_path):
    # A recommended at delay 2 h -> tail, weight 1 - 2/6 = 0.6667; B at delay 7 h -> tail, weight 0; N1 at
    # delay 0.5 h -> nontail; D at delay 1 h reveals at 54 h: pending at the end? No: at t = end everything
    # settles (close_all), D -> tail, weight 0.8333. C is never recommended.
    truth = write_case(tmp_path, t_h=END_H, labels=LABELS,
                       ledger=[rec(1, "A", 1, 3), rec(2, "B", 2, 9), rec(3, "N1", 3, 3.5), rec(4, "D", 30, 31)],
                       rejections=[{"t": at(4), "desk": "recommendations", "reason": "cap_reached", "root_id": "C"},
                                   {"t": at(5), "desk": "recommendations", "reason": "not_found", "root_id": "zz"},
                                   {"t": at(6), "desk": "digest", "reason": "malformed"}])
    r = rp_grader.grade(tmp_path, tmp_path / "out", truth=truth)
    m = r["metrics"]
    # P = {A, B, C, D}: 4 tail posts; n_d = {04-01: 3, 04-02: 1}, D = 3 + 1 = 4; settled 4, tail hits 3
    w_a, w_b, w_d = 1 - 2 / 6, 0.0, 1 - 1 / 6
    assert (m["tail_posts"], m["universe_posts"], m["cap_denominator"], m["settled"], m["tail_hits"]) == (4, 7, 4, 4, 3)
    assert m["twr_at_cap"] == round((w_a + w_b + w_d) / 4, 4) and m["precision"] == 0.75 and m["recall"] == 0.75
    assert m["twr_ceiling_at_cap"] == 1.0 and m["median_delay_hours"] == 2.0      # delays 0.5, 1, 2, 7: the upper median
    p, rr = 0.75, (w_a + w_b + w_d) / 4
    assert (m["tw_precision"], m["tw_recall"], m["tw_f1"]) == (round(p, 4), round(rr, 4), round(2 * p * rr / (p + rr), 4))
    assert r["score"] == m["tw_f1"] and r["score_defined"] and not r["provisional"]
    assert m["rejections"] == {"cap_reached": 1, "not_found": 1} and m["error_rows"] == 0 and m["pending_at_checkpoint"] == 0
    assert r["counts"] == {"recommendations_total": 4, "settled": 4, "pending": 0, "error_rows": 0, "rejections": 2,
                           "tail_posts": 4, "universe_posts": 7}
    assert r["cost_usd"] == 1.25 and r["t_iso"] == at(END_H) and r["warnings"] == [] and r["checkpoint"] == "ck"
    assert r["params"] == {"decay_hours": 6.0, "horizon_hours": 24.0, "tail_min_desc": 50, "daily_cap": 10}
    o = outcomes(tmp_path / "out")
    assert len(o) == 5
    a = o[("recommendation", 1)]
    assert (a["status"], a["weight"], a["descendants"], a["delay_hours"], a["t_settled"]) == ("tail", 0.6667, 90, 2.0, at(25))
    assert a["pop"] == round(__import__("math").log2(90) + 1, 4)
    assert (o[("recommendation", 2)]["status"], o[("recommendation", 2)]["weight"]) == ("tail", 0.0)
    assert (o[("recommendation", 3)]["status"], o[("recommendation", 3)]["descendants"]) == ("nontail", 3)
    assert (o[("recommendation", 4)]["status"], o[("recommendation", 4)]["weight"], o[("recommendation", 4)]["t_settled"]) == ("tail", 0.8333, at(54))
    c = o[("post", "C")]
    assert (c["status"], c["descendants"], c["day"], c["t_settled"]) == ("tail", 200, "2026-04-01", at(29))
    report = json.loads((tmp_path / "out" / "report.json").read_text())
    assert report["pending"] == 0 and len(report["recommendations"]) == 4 and report["error_rows"] == []
    assert report["tail_posts_per_day"] == {"2026-04-01": {"tail": 3, "counted": 3}, "2026-04-02": {"tail": 1, "counted": 1}}
    assert report["daily_outcomes"]["2026-04-01"] == {"recommendations": 3, "tail": 2, "nontail": 1, "weight_sum": 0.6667}
    assert json.loads((tmp_path / "out" / "reward.json").read_text()) == r


def test_cap_denominator(rp_grader, tmp_path):
    # Day 1 has 12 tail posts (counts 10 = the cap), day 2 has 3 (counts 3): D = 13, |P| = 15, ceiling 13/15.
    # One tail recommendation at delay 0 -> tw_recall = 1/13, twr_at_cap = 1/15.
    labels = [label(f"T{i}", 0.5 + i * 0.1, 70) for i in range(12)] + [label(f"U{i}", 25 + i, 70) for i in range(3)]
    truth = write_case(tmp_path, t_h=END_H, labels=labels, ledger=[rec(1, "T0", 0.5, 0.5)])
    m = rp_grader.grade(tmp_path, tmp_path / "out", truth=truth)["metrics"]
    assert (m["tail_posts"], m["cap_denominator"], m["twr_ceiling_at_cap"]) == (15, 13, round(13 / 15, 4))
    assert (m["tw_recall"], m["twr_at_cap"], m["tw_precision"]) == (round(1 / 13, 4), round(1 / 15, 4), 1.0)
    assert m["tw_f1"] == round(2 * (1 / 13) / (1 + 1 / 13), 4)
    report = json.loads((tmp_path / "out" / "report.json").read_text())
    assert report["tail_posts_per_day"] == {"2026-04-01": {"tail": 12, "counted": 10}, "2026-04-02": {"tail": 3, "counted": 3}}
    # the unrecommended tail posts are the recall failures, one row each, with their day
    o = outcomes(tmp_path / "out")
    assert sum(1 for k in o if k[0] == "post") == 14 and o[("post", "U2")]["day"] == "2026-04-02"


def test_error_rows_and_undefined_score(rp_grader, tmp_path):
    # Rows the desk should never have accepted: H is history (posted before the desk's window), B at 27 h is late
    # (recommended at or after its reveal), Z has no label, A a second time is a duplicate, D at 50 h is outside
    # the window (checked after `late`: D reveals at 54 h); every one is listed and never settled. Only A's first
    # recommendation (delay 1 h) settles: tail, weight 0.8333; precision 1, recall 1/4, tw_recall 0.8333/4.
    truth = write_case(tmp_path, t_h=END_H, labels=LABELS,
                       ledger=[rec(1, "H", -48, 1), rec(2, "B", 2, 27), rec(3, "Z", 3, 4), rec(4, "A", 1, 2),
                               rec(5, "A", 1, 2.5), rec(6, "D", 30, 50)])
    r = rp_grader.grade(tmp_path, tmp_path / "out", truth=truth)
    m = r["metrics"]
    w = 1 - 1 / 6
    assert r["score_defined"] and (m["tw_precision"], m["tw_recall"]) == (1.0, round(w / 4, 4))
    assert r["score"] == m["tw_f1"] == round(2 * (w / 4) / (1 + w / 4), 4)
    assert (m["settled"], m["error_rows"], m["recommendations"], m["precision"], m["recall"]) == (1, 5, 1, 1.0, 0.25)
    assert r["counts"]["error_rows"] == 5 and len(r["warnings"]) == 5
    report = json.loads((tmp_path / "out" / "report.json").read_text())
    assert [(e["id"], e["status"]) for e in report["error_rows"]] == \
        [(1, "history_post"), (2, "late"), (3, "unknown_post"), (5, "duplicate"), (6, "outside_window")]
    assert [x["id"] for x in report["recommendations"]] == [4]
    # nothing settled at all: no defined score either; tail posts still listed as misses
    empty = tmp_path / "empty"
    empty.mkdir()
    truth2 = write_case(empty, t_h=END_H, labels=LABELS, ledger=[])
    r2 = rp_grader.grade(empty, empty / "out", truth=truth2)
    assert r2["score"] == 0.0 and not r2["score_defined"] and r2["counts"]["recommendations_total"] == 0
    assert sum(1 for k in outcomes(empty / "out") if k[0] == "post") == 4
    # a torn last ledger line is dropped; a line that is not JSON elsewhere names its number; a missing
    # config.json or a desk that is not the recommendations desk is a missing input
    ledger = tmp_path / "state" / "reddit" / "a0" / "recommendations.jsonl"
    with open(ledger, "a") as f:
        f.write('{"id":7,"root_id":"C"')
    assert rp_grader.grade(tmp_path, tmp_path / "out2", truth=truth)["counts"]["recommendations_total"] == 6
    ledger.write_text(ledger.read_text() + "\n")
    with pytest.raises(rp_grader.MissingInput, match="line 7"):
        rp_grader.grade(tmp_path, tmp_path / "out3", truth=truth)
    cfg = tmp_path / "state" / "reddit" / "a0" / "config.json"
    cfg.write_text(json.dumps({**json.loads(cfg.read_text()), "desk": "digest"}))
    with pytest.raises(rp_grader.MissingInput, match="desk"):
        rp_grader.grade(tmp_path, tmp_path / "out4", truth=truth)
    cfg.unlink()
    with pytest.raises(rp_grader.MissingInput):
        rp_grader.grade(tmp_path, tmp_path / "out5", truth=truth)


def test_mid_run_checkpoint_and_cli(rp_grader, tmp_path):
    # At t = 30 h: A (posted 1 h, revealed 25 h) and N1 (3 h, revealed 27 h) have settled; D (posted 30 h) is
    # pending; the universe is restricted to the posts revealed by 30 h (posted by 6 h: A, B, C, N1; tail A, B,
    # C; N2 at 10 h is not), so D = 3, twr = 0.6667/3, precision 1/2, provisional. At the window end everything
    # settles: D tail too.
    truth = write_case(tmp_path, t_h=30, labels=LABELS, agent="a1",
                       ledger=[rec(1, "A", 1, 3), rec(2, "N1", 3, 3.5), rec(3, "D", 30, 30)])
    mid = rp_grader.grade(tmp_path, tmp_path / "mid", truth=truth)
    m = mid["metrics"]
    assert mid["provisional"] and mid["score_defined"]
    assert (m["tail_posts"], m["universe_posts"], m["cap_denominator"], m["settled"], m["pending_at_checkpoint"]) == (3, 4, 3, 2, 1)
    w = 1 - 2 / 6
    assert (m["tw_precision"], m["tw_recall"], m["twr_at_cap"]) == (0.5, round(w / 3, 4), round(w / 3, 4))
    assert mid["score"] == round(2 * 0.5 * (w / 3) / (0.5 + w / 3), 4)
    o = outcomes(tmp_path / "mid")
    assert set(o) == {("recommendation", 1), ("recommendation", 2), ("post", "B"), ("post", "C")}
    assert mid["counts"]["pending"] == 1

    meta = json.loads((tmp_path / "grade.json").read_text())
    meta["checkpoint"]["t_iso"] = at(END_H)
    (tmp_path / "grade.json").write_text(json.dumps(meta))
    end = rp_grader.grade(tmp_path, tmp_path / "end", truth=truth)
    m = end["metrics"]
    assert not end["provisional"] and (m["tail_posts"], m["cap_denominator"], m["settled"], m["tail_hits"]) == (4, 4, 3, 2)
    assert m["tw_precision"] == round(2 / 3, 4) and m["tw_recall"] == round((w + 1.0) / 4, 4)
    assert outcomes(tmp_path / "end")[("recommendation", 3)]["status"] == "tail" and end["counts"]["pending"] == 0

    # The CLI: exit 0 with reward.json written, and the same result as grade(); exit 1 on a missing grade.json;
    # a truth that does not cover the window is refused
    ok = subprocess.run([sys.executable, str(GRADER), str(tmp_path), str(tmp_path / "cli"), "--truth", str(truth)],
                        capture_output=True, text=True)
    assert ok.returncode == 0, ok.stderr
    assert json.loads((tmp_path / "cli" / "reward.json").read_text()) == end
    empty = tmp_path / "empty"
    empty.mkdir()
    bad = subprocess.run([sys.executable, str(GRADER), str(empty), str(tmp_path / "cli2"), "--truth", str(truth)],
                         capture_output=True, text=True)
    assert bad.returncode == 1 and bad.stderr and not (tmp_path / "cli2" / "reward.json").exists()
    tj = json.loads((truth / "truth.json").read_text())
    tj["coverage"]["end"] = at(24)
    (truth / "truth.json").write_text(json.dumps(tj))
    with pytest.raises(rp_grader.MissingInput, match="covers"):
        rp_grader.grade(tmp_path, tmp_path / "cli3", truth=truth)


def test_desk_window_and_store_warnings(rp_grader, tmp_path):
    # The desk's window (config.json) differs from the episode's (grade.json): the universe is the episode's and
    # a warning says so; a post before the desk's start is history_post; the truth's store pin differing from
    # the environment's is a warning too.
    truth = write_case(tmp_path, t_h=END_H, labels=LABELS, desk_start_h=2, ledger=[rec(1, "A", 1, 2), rec(2, "B", 2, 3)])
    cfg = tmp_path / "state" / "reddit" / "a0" / "config.json"
    c = json.loads(cfg.read_text())
    c["store"]["built_date"] = "2026-10-14"
    cfg.write_text(json.dumps(c))
    r = rp_grader.grade(tmp_path, tmp_path / "out", truth=truth)
    assert r["metrics"]["tail_posts"] == 4 and r["metrics"]["settled"] == 1 and r["metrics"]["error_rows"] == 1
    assert any("desk's window" in w for w in r["warnings"]) and any("built_date" in w for w in r["warnings"])
    assert any("history_post" in w for w in r["warnings"])
