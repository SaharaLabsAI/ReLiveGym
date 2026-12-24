"""The grader's unit tests: synthetic labels, ledgers and config under tmp_path over a four-day
window (2026-04-01T00:00Z .. 04-05T00:00Z, a = 12:00: the scored days are 04-02, 04-03 and 04-04), settled by
hand; no Docker. Times are hours after 2026-04-01T00:00Z."""
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

T0 = datetime(2026, 4, 1, tzinfo=timezone.utc)
END_H = 96
GRADER = Path(__file__).resolve().parents[3] / "tasks" / "relivegym" / "daily-digest" / "grader" / "grader.py"
CONFIG = {"env": "reddit", "desk": "digest", "window": None, "history_days": 7, "horizon_hours": 24, "page_size": 50,
          "decay_hours": 6, "daily_cap": 10, "tail_min_desc": 50, "digest_hour_utc": 12, "delivery_window_hours": 1,
          "lookback_hours": 24, "digest_size": 10, "popular_min_desc": 50, "subreddits": ["grok"], "store": {}}
P = [f"p{i}" for i in range(1, 8)]            # popular, posted in 04-02's candidate window
Q = [f"q{i}" for i in range(1, 11)]           # popular, posted in 04-04's candidate window
X_OUT = "xout"                                # popular, posted after 04-02's window (in 04-03's)
N1 = "n1"                                     # not popular, posted in 04-02's window (seen at delivery)


def at(h: float) -> str:
    return (T0 + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ")


def now(h: float) -> str:
    """delivered_at as the desk records X-RGYM-Now."""
    return (T0 + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def ts(h: float) -> int:
    return int((T0 + timedelta(hours=h)).timestamp())


def label(rid: str, h: float, d: int = 80) -> dict:
    return {"root_id": rid, "subreddit": "grok", "created_utc": ts(h), "descendants": d, "day": None}


def digest(i: int, day: str, h: float, ids: list[str], seen: dict) -> dict:
    return {"id": i, "day": day, "delivered_at": now(h), "n_ids": len(ids), "root_ids": ids, "seen": seen}


def jsonl(path: Path, rows: list) -> None:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def truth_meta(**over) -> dict:
    """The fields of the truth's meta.json that the grader checks (the Reddit recipe writes the file), for the
    four-day window."""
    return {"artifact": "x", "window": {"start": at(0), "end": at(END_H)}, "horizon_hours": 24.0,
            "popular_min_desc": 50, **over}


def write_case(root: Path, *, t_h: float, digests: list[dict], labels: list[dict] | None = None,
               rejections: list[dict] | None = None, budget: dict | None = None, agent: str = "a0",
               window_h: tuple[float, float] = (0, END_H), warnings: list[str] | None = None) -> Path:
    """grade.json, the desk's state and a truth directory under `root`; returns the truth directory."""
    truth = root / "truth"
    truth.mkdir()
    state = root / "state" / "reddit" / agent
    state.mkdir(parents=True)
    meta = {"episode": "e", "task": "relivegym/daily-digest", "mode": "sim", "agent": agent,
            "checkpoint": {"id": "ck", "t_iso": at(t_h), "sched_iso": at(t_h)},
            "window": {"start_iso": at(window_h[0]), "end_iso": at(window_h[1])},
            "spend": {"llm_usd": 1.25, "metered_usd": 0.0, "by_route": {}, "source": None},
            "truth": {"truth": {"path": str(truth), "digest": "0" * 64, "mount": str(truth)}},
            "warnings": warnings or [], "wall_iso": at(0)}
    if budget is not None:
        meta["budget"] = budget
    (root / "grade.json").write_text(json.dumps(meta))
    (state / "config.json").write_text(json.dumps({**CONFIG, "window": {"start": at(0), "end": at(END_H)},
                                                   "scored_days": ["2026-04-02", "2026-04-03", "2026-04-04"]}))
    jsonl(state / "digests.jsonl", digests)
    jsonl(state / "rejections.jsonl", rejections or [])
    if labels is None:
        labels = [label(p, 13 + i) for i, p in enumerate(P)] + [label(X_OUT, 36.5)] + [label(q, 61 + i) for i, q in enumerate(Q)]
    jsonl(truth / "labels.jsonl", labels)
    (truth / "meta.json").write_text(json.dumps(truth_meta(rows=len(labels))))
    return truth


def day_rows(out: Path) -> dict[str, dict]:
    return {r["day"]: r for r in (json.loads(line) for line in (out / "outcomes.jsonl").read_text().splitlines())}


def the_case(root: Path, **kw) -> Path:
    """The arithmetic case: 04-02 a digest of 12 ids (two duplicates, one out of window, one unknown, seven
    popular, one in-window non-popular) at 12:05; 04-03 nothing; 04-04 ten popular at 12:30."""
    ids = [P[0], P[1], P[0], P[2], P[3], P[4], P[5], P[6], X_OUT, "nosuch", P[1], N1]
    seen = {**{p: at(13 + i) for i, p in enumerate(P)}, X_OUT: None, "nosuch": None, N1: at(20)}
    kw.setdefault("t_h", END_H)
    return write_case(root, digests=[digest(1, "2026-04-02", 36 + 5 / 60, ids, seen),
                                     digest(2, "2026-04-04", 84.5, list(Q), {q: at(61 + i) for i, q in enumerate(Q)})],
                      rejections=[{"t": now(35), "desk": "digest", "reason": "outside_window"},
                                  {"t": now(36.1), "desk": "digest", "reason": "malformed"}], **kw)


def test_the_originals_arithmetic(dd_grader, tmp_path):
    truth = the_case(tmp_path)
    r = dd_grader.grade(tmp_path, tmp_path / "out", truth=truth)
    m = r["metrics"]
    assert m["digest_score"] == round((0.7 + 0 + 1.0) / 3, 4) and m["primary"]["name"] == "digest_acc"
    assert (m["days"], m["days_settled"], m["days_delivered"], m["days_full"]) == (3, 3, 2, 1)
    assert m["mean_hits"] == round(17 / 3, 3) and m["delivery_latency_min_mean"] == 17.5
    assert (m["rejections"], m["rejections_by_reason"]) == (2, {"malformed": 1, "outside_window": 1})
    assert (m["pending_days"], m["error_rows"]) == (0, 0)
    # no budget field in grade.json: digest_acc falls back to digest_score and says so
    assert m["death_rule"] == "unavailable" and m["digest_acc"] == m["digest_score"] and m["budget_exhausted_at"] is None
    assert r["score"] == round(17 / 30, 4) and r["score_defined"] and not r["provisional"]
    assert r["counts"] == {"digests": 2, "error_rows": 0, "ledger_rows": 2, "popular_posts": 18, "rejections": 2}
    assert (r["cost_usd"], r["llm_usd"], r["checkpoint"], r["t_iso"]) == (1.25, 1.25, "ck", at(END_H))
    assert r["calendar"]["days"] == 3 and (r["calendar"]["first_day"], r["calendar"]["last_day"]) == ("2026-04-02", "2026-04-04")
    o = day_rows(tmp_path / "out")
    assert [(d, o[d]["status"], o[d]["t_settled"]) for d in sorted(o)] == \
        [("2026-04-02", "ok", at(60)), ("2026-04-03", "miss", at(84)), ("2026-04-04", "ok", at(108))]
    d2 = o["2026-04-02"]
    assert (d2["hits"], d2["score"], d2["delivered_at"]) == (7, 0.7, at(36 + 5 / 60))
    assert d2["picks"] == P + [X_OUT, "nosuch", N1] and len(d2["per_id"]) == 10
    by_id = {x["root_id"]: x for x in d2["per_id"]}
    assert by_id[P[0]] == {"root_id": P[0], "in_window": True, "descendants": 80, "seen": at(13), "hit": True}
    assert by_id[X_OUT] == {"root_id": X_OUT, "in_window": False, "descendants": None, "seen": at(36.5), "hit": False}
    assert by_id["nosuch"] == {"root_id": "nosuch", "in_window": False, "descendants": None, "seen": None, "hit": False}
    assert by_id[N1] == {"root_id": N1, "in_window": True, "descendants": None, "seen": at(20), "hit": False}
    assert (o["2026-04-03"]["hits"], o["2026-04-03"]["score"]) == (0, 0.0) and o["2026-04-04"]["score"] == 1.0
    report = json.loads((tmp_path / "out" / "report.json").read_text())
    assert report["days"] == ["2026-04-02", "2026-04-03", "2026-04-04"] and report["pending_days"] == []
    assert [g["id"] for g in report["digests"]] == [1, 2] and report["error_rows"] == []
    assert report["daily_outcomes"]["2026-04-03"] == {"score": 0.0, "hits": 0, "delivered_at": None}
    assert json.loads((tmp_path / "out" / "reward.json").read_text()) == r


def test_the_papers_death_rule(dd_grader, tmp_path):
    # the budget ran out at 04-03T18:00: the days whose window opened before (04-02, 04-03) are digest_acc's,
    # digest_score covers all three
    truth = the_case(tmp_path, budget={"openai": {"exhausted_at_iso": at(66), "reason": "insufficient_quota"}})
    r = dd_grader.grade(tmp_path, tmp_path / "out", truth=truth)
    m = r["metrics"]
    assert (m["death_rule"], m["budget_exhausted_at"], m["days_scored_before_death"]) == ("budget_exhausted", at(66), 2)
    assert m["digest_acc"] == 0.35 and m["digest_score"] == round(17 / 30, 4) and r["score"] == 0.35
    report = json.loads((tmp_path / "out" / "report.json").read_text())
    assert report["death"] == {"rule": "budget_exhausted", "route": "openai", "exhausted_at_iso": at(66), "reason": "insufficient_quota"}
    # several routes: the earliest exhaustion counts; a route never exhausted is null
    (tmp_path / "two").mkdir()
    truth = the_case(tmp_path / "two", budget={"openai": {"exhausted_at_iso": at(90), "reason": None},
                                               "other": {"exhausted_at_iso": at(30), "reason": "x"}})
    r = dd_grader.grade(tmp_path / "two", tmp_path / "two" / "out", truth=truth)
    assert r["metrics"]["budget_exhausted_at"] == at(30) and r["metrics"]["days_scored_before_death"] == 0
    assert r["score"] == 0.0 and not r["score_defined"] and r["metrics"]["digest_acc"] is None and r["metrics"]["digest_score"] == round(17 / 30, 4)
    # the budget never ran out: the two agree, and the rule says so
    (tmp_path / "never").mkdir()
    truth = the_case(tmp_path / "never", budget={"openai": {"exhausted_at_iso": None, "reason": None}})
    r = dd_grader.grade(tmp_path / "never", tmp_path / "never" / "out", truth=truth)
    assert r["metrics"]["death_rule"] == "never_exhausted" and r["metrics"]["digest_acc"] == r["metrics"]["digest_score"] == r["score"]
    # every route null because `rgym grade` could not read the gate ledger (a mid-run checkpoint): unknown, not never
    (tmp_path / "unread").mkdir()
    why = "budget: no ledger under /runs/e/artifacts/ledger: exhaustion times unknown"
    truth = the_case(tmp_path / "unread", budget={"openai": {"exhausted_at_iso": None, "reason": None}}, warnings=[why])
    r = dd_grader.grade(tmp_path / "unread", tmp_path / "unread" / "out", truth=truth)
    assert r["metrics"]["death_rule"] == "unavailable" and r["metrics"]["digest_acc"] == r["metrics"]["digest_score"]
    assert r["warnings"] == [why]
    assert json.loads((tmp_path / "unread" / "out" / "report.json").read_text())["death"]["warnings"] == [why]


def test_error_rows_are_listed_and_never_scored(dd_grader, tmp_path):
    # row 1: 04-02's digest delivered at 13:00:00, outside its window (a miss for the day); row 2: 04-01 is not a
    # scored day; rows 3 and 4: two for 04-04, the first inside the window counts, the second is a duplicate
    rows = [digest(1, "2026-04-02", 37, [P[0]], {P[0]: at(13)}),
            digest(2, "2026-04-01", 0.2, [P[0]], {P[0]: None}),
            digest(3, "2026-04-04", 84.9, Q[:5], {q: at(61 + i) for i, q in enumerate(Q[:5])}),
            digest(4, "2026-04-04", 84.95, list(Q), {q: at(61 + i) for i, q in enumerate(Q)})]
    truth = write_case(tmp_path, t_h=END_H, digests=rows)
    r = dd_grader.grade(tmp_path, tmp_path / "out", truth=truth)
    m = r["metrics"]
    assert (m["error_rows"], m["days_delivered"], m["days_settled"], m["digest_score"]) == (3, 1, 3, round(0.5 / 3, 4))
    assert r["counts"] == {"digests": 1, "error_rows": 3, "ledger_rows": 4, "popular_posts": 18, "rejections": 0}
    o = day_rows(tmp_path / "out")
    assert o["2026-04-02"]["status"] == "miss" and (o["2026-04-04"]["hits"], o["2026-04-04"]["id"]) == (5, 3)
    report = json.loads((tmp_path / "out" / "report.json").read_text())
    assert [(g["id"], g["status"]) for g in report["error_rows"]] == [(1, "outside_window"), (2, "outside_window"), (4, "duplicate_day")]
    assert [g["id"] for g in report["digests"]] == [3]
    # a last ledger line without its newline is dropped; a line that is not JSON elsewhere is refused by number;
    # a missing config.json, or a truth built with a higher threshold than the desk's, is a missing input
    ledger = tmp_path / "state" / "reddit" / "a0" / "digests.jsonl"
    with open(ledger, "a") as f:
        f.write('{"id": 5, "day": "2026-04-03"')
    assert dd_grader.grade(tmp_path, tmp_path / "out2", truth=truth)["counts"]["ledger_rows"] == 4
    ledger.write_text(ledger.read_text() + "\n")
    with pytest.raises(dd_grader.MissingInput, match="line 5"):
        dd_grader.grade(tmp_path, tmp_path / "out3", truth=truth)
    ledger.write_text("")
    (truth / "meta.json").write_text(json.dumps(truth_meta(popular_min_desc=60)))
    with pytest.raises(dd_grader.MissingInput, match="popular_min_desc 60"):
        dd_grader.grade(tmp_path, tmp_path / "out4", truth=truth)
    # a truth built for another window or horizon is refused, not scored as all misses
    (truth / "meta.json").write_text(json.dumps(truth_meta(window={"start": at(24), "end": at(END_H)})))
    with pytest.raises(dd_grader.MissingInput, match="candidate windows"):
        dd_grader.grade(tmp_path, tmp_path / "out4", truth=truth)
    (truth / "meta.json").write_text(json.dumps(truth_meta(horizon_hours=48.0)))
    with pytest.raises(dd_grader.MissingInput, match="horizon_hours 48"):
        dd_grader.grade(tmp_path, tmp_path / "out4", truth=truth)
    (truth / "meta.json").write_text(json.dumps(truth_meta()))
    (tmp_path / "state" / "reddit" / "a0" / "config.json").unlink()
    with pytest.raises(dd_grader.MissingInput, match="config.json"):
        dd_grader.grade(tmp_path, tmp_path / "out5", truth=truth)


def test_mid_run_checkpoint_window_end_and_cli(dd_grader, tmp_path):
    # at t = 04-03T18:00 only 04-02 has settled (04-03 settles at 04-04T12:00, 04-04 at 04-05T12:00)
    truth = the_case(tmp_path, t_h=66)
    mid = dd_grader.grade(tmp_path, tmp_path / "mid", truth=truth)
    assert mid["provisional"] and mid["score"] == 0.7 and mid["score_defined"]
    assert (mid["metrics"]["days_settled"], mid["metrics"]["pending_days"], mid["metrics"]["days_delivered"]) == (1, 2, 2)
    assert mid["metrics"]["digest_score"] == 0.7 and mid["metrics"]["days_full"] == 0 and mid["t_iso"] == at(66)
    assert list(day_rows(tmp_path / "mid")) == ["2026-04-02"]
    report = json.loads((tmp_path / "mid" / "report.json").read_text())
    assert report["pending_days"] == ["2026-04-03", "2026-04-04"] and len(report["digests"]) == 2
    # at the window end everything settles, the last day from the labels (its settlement time is past the end)
    meta = json.loads((tmp_path / "grade.json").read_text())
    meta["checkpoint"]["t_iso"] = at(END_H)
    (tmp_path / "grade.json").write_text(json.dumps(meta))
    end = dd_grader.grade(tmp_path, tmp_path / "end", truth=truth)
    assert not end["provisional"] and end["score"] == round(17 / 30, 4) and end["metrics"]["days_settled"] == 3
    # the clock's window narrower than the desk's: only the days inside it are scored (the short test runs)
    meta["window"] = {"start_iso": at(0), "end_iso": at(48)}
    meta["checkpoint"]["t_iso"] = at(48)
    (tmp_path / "grade.json").write_text(json.dumps(meta))
    short = dd_grader.grade(tmp_path, tmp_path / "short", truth=truth)
    assert (short["metrics"]["days"], short["metrics"]["days_settled"], short["score"]) == (1, 1, 0.7)
    assert short["calendar"]["desk_window"] == {"start": at(0), "end": at(END_H)} and short["calendar"]["end"] == at(48)
    assert short["metrics"]["error_rows"] == 1 and not short["provisional"]            # 04-04's row: a day not scored
    # the CLI: exit 0 with reward.json written, and the same result as grade(); exit 1 on a missing grade.json
    ok = subprocess.run([sys.executable, str(GRADER), str(tmp_path), str(tmp_path / "cli"), "--truth", str(truth)],
                        capture_output=True, text=True)
    assert ok.returncode == 0, ok.stderr
    assert json.loads((tmp_path / "cli" / "reward.json").read_text()) == short
    empty = tmp_path / "empty"
    empty.mkdir()
    bad = subprocess.run([sys.executable, str(GRADER), str(empty), str(tmp_path / "cli2"), "--truth", str(truth)],
                         capture_output=True, text=True)
    assert bad.returncode == 1 and bad.stderr and not (tmp_path / "cli2" / "reward.json").exists()
