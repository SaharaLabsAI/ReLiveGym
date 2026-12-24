"""The grader's unit tests: synthetic truth, roster, ledger and served log under tmp_path,
settled by hand; no Docker. Times are hours after 2026-03-01T00:00Z; the roster window is the first seven
days (168 h) and the episode runs over it unless a test says otherwise. The market series are three hand
points at most, their anchors integrated by hand in the docstrings of the cases."""
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

T0 = datetime(2026, 3, 1, tzinfo=timezone.utc)
END_H = 168
GRADER = Path(__file__).resolve().parents[3] / "tasks" / "relivegym" / "forecast-portfolio" / "grader" / "grader.py"


def at(h: float) -> str:
    return (T0 + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ")


def ts(h: float) -> float:
    return (T0 + timedelta(hours=h)).timestamp()


def question(qid: str, *, open_h: float, sched_h: float, closed_h: float | None, answer: str | None,
             easy: bool | None = None, ta_market: float | None = None, scored: bool | None = None,
             family: str = "test") -> dict:
    """A truth row; t_res = min(closed, scheduled) as the old build pinned it; pins None skip the check."""
    t_res = min(closed_h, sched_h) if closed_h is not None else None
    return {"question_id": qid, "question": f"Q{qid}?", "open_date": at(open_h), "scheduled_end": at(sched_h),
            "outcomes": ["Yes", "No"], "scored": bool(answer) if scored is None else scored,
            "t_res": ts(t_res) if t_res is not None else None,
            "closed_time": at(closed_h) if closed_h is not None else None, "resolution_answer": answer,
            "answer_status": "ok" if answer else "unresolved", "easy": easy, "ta_bss_market": ta_market,
            "ta_bss_market_source": None, "family": family, "sched_end_bucket": "03", "volume_usd": 1000,
            "event_id": "e", "event_title": "E", "tags": ["t"]}


def row(i: int, qid: str, h: float, forecast: dict, news_id: str | None = None) -> dict:
    r = {"id": i, "question_id": qid, "forecast": forecast}
    if news_id:
        r["news_id"] = news_id
    r["at"] = (T0 + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return r


def jsonl(path: Path, rows: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def write_case(root: Path, *, t_h: float, questions: list[dict], prices: dict[str, list], ledger: list[dict],
               served: dict[str, float] | None = None, window: tuple[float, float] = (0, END_H),
               roster_window: tuple[float, float] | None = None, agent: str = "a0") -> Path:
    """grade.json for the window and the checkpoint t, the desk's state, the served log, the truth tree;
    `prices` = {qid: [[h, p], ...]} in hours. Returns the truth directory."""
    truth = root / "truth"
    desk = root / "state" / "forecasts" / agent
    rw = roster_window or window
    (root / "grade.json").parent.mkdir(parents=True, exist_ok=True)
    (root / "grade.json").write_text(json.dumps({
        "episode": "e", "task": "relivegym/forecast-portfolio", "mode": "sim", "agent": agent,
        "checkpoint": {"id": "ck", "t_iso": at(t_h), "sched_iso": at(t_h)},
        "window": {"start_iso": at(window[0]), "end_iso": at(window[1])},
        "spend": {"llm_usd": 1.25, "metered_usd": 0.0, "by_route": {}, "source": None},
        "truth": {"forecast": {"path": str(truth), "digest": "x", "mount": str(truth)}},
        "warnings": [], "wall_iso": at(0)}))
    desk.mkdir(parents=True, exist_ok=True)
    (desk / "roster.json").write_text(json.dumps({"roster": "t", "window": {"start": at(rw[0]), "end": at(rw[1])},
                                                 "questions": [q["question_id"] for q in questions]}))
    jsonl(desk / "forecasts.jsonl", ledger)
    if served is not None:
        jsonl(root / "state" / "newswire" / agent / "served.jsonl",
              [{"news_id": n, "pub_ts": ts(h), "published": at(h), "first_shown": at(h), "via": "search"} for n, h in served.items()])
    jsonl(truth / "questions.jsonl", questions)
    for qid, pts in prices.items():
        jsonl(truth / "prices" / f"{qid}.json", [])
        (truth / "prices" / f"{qid}.json").write_text(json.dumps({"grid_hours": 1, "points": [[ts(h), p] for h, p in pts]}))
    return truth


def outcomes(out: Path) -> dict[str, dict]:
    return {r["question_id"]: r for r in (json.loads(l) for l in (out / "outcomes.jsonl").read_text().splitlines())}


# A: life 0..100 h, No. Rows at 10 h {Yes .2, No .8} and at 60 h {Yes .1} (a short sum): segments 0.5 * 10,
#    0.92 * 50, -0.01 * 40 -> ta 0.506, abstention 0.1. Market points (5 h, .3), (50 h, .1), (90 h, .02):
#    0.5 * 5 + 0.82 * 45 + 0.98 * 40 + 0.9992 * 10 -> ta_market 0.88592; levels .3/.1/.02 -> not easy.
# B: life 0..50 h, Yes, never forecast: ta 0.5, abstention 1. One point (0 h, .97): 1 - 2 * .03^2 = 0.9982, easy.
# C: life 0..20 h, Yes; a row at 0 h {No .5} omits the outcome that happens: 1 - (1 + .25) = -0.25 throughout.
#    One point (0 h, .5): 0.5, not easy.
# ta_bss = (0.506 + 0.5 - 0.25) / 3 = 0.252. Outcomes No, Yes, Yes: pi_Yes 2/3, BS_ref = 4/9;
# BS = (0.494 + 0.5 + 1.25) / 3 = 0.748 -> bss = 1 - 0.748 * 9/4 = -0.683. Market: BS = (0.11408 + 0.0018 + 0.5) / 3
# -> bss_market = 1 - 0.205293 * 2.25 = 0.5381.
def _case1(root: Path, **over) -> Path:
    qs = [question("A", open_h=-24, sched_h=100, closed_h=120, answer="No", easy=False, ta_market=0.88592),
          question("B", open_h=0, sched_h=50, closed_h=50, answer="Yes", easy=True, ta_market=0.9982),
          question("C", open_h=-5, sched_h=30, closed_h=20, answer="Yes", easy=False, ta_market=0.5)]
    prices = {"A": [[5, 0.3], [50, 0.1], [90, 0.02]], "B": [[0, 0.97]], "C": [[0, 0.5]]}
    ledger = [row(1, "C", 0, {"No": 0.5}), row(2, "A", 10, {"Yes": 0.2, "No": 0.8}), row(3, "A", 60, {"Yes": 0.1})]
    kw = dict(t_h=END_H, questions=qs, prices=prices, ledger=ledger)
    kw.update(over)
    return write_case(root, **kw)


def test_the_original_arithmetic_and_the_primary(fp_grader, tmp_path):
    truth = _case1(tmp_path)
    r = fp_grader.grade(tmp_path, tmp_path / "out", truth=truth)
    m = r["metrics"]
    assert (m["ta_bss"], m["abstention_share"], m["questions_settled"], m["questions_easy"]) == (0.252, round(1.1 / 3, 4), 3, 1)
    assert (m["ta_bss_nontrivial"], m["ta_bss_market"], m["skill_vs_market"]) == (0.128, round((0.88592 + 0.9982 + 0.5) / 3, 4), round(0.252 - 0.79471, 4))
    assert m["mean_updates"] == 1.0 and m["questions_forecast"] == 2 and m["invalid_citations"] == 0
    assert m["primary"] == {"name": "bss", "value": -0.683, "direction": "max"} and m["bs_ref"] == 0.4444
    assert m["bss_market"] == 0.5381
    assert (r["score"], r["score_defined"], r["provisional"], r["cost_usd"], r["roster"]) == (-0.683, True, False, 1.25, "t")
    assert r["counts"] == {"questions_total": 3, "questions_run_scored": 3, "questions_settled": 3, "questions_active_at_t": 0,
                           "forecasts_total": 3, "forecasts_cited": 0, "invalid_citations": 0, "unknown_question": 0}
    o = outcomes(tmp_path / "out")
    assert [q for q in o] == ["C", "B", "A"]                                           # by t_settled
    a = o["A"]
    assert (a["outcome"], a["ta_bss"], a["ta_bss_market"], a["n_updates"], a["abstention_share"], a["easy"]) == \
        ("No", 0.506, 0.88592, 2, 0.1, False)
    assert a["t_settled"] == at(100) and a["your_forecasts"] == [{"at": at(10)[:-1] + ".000000Z", "forecast": {"Yes": 0.2, "No": 0.8}},
                                                                 {"at": at(60)[:-1] + ".000000Z", "forecast": {"Yes": 0.1}}]
    assert (o["B"]["ta_bss"], o["B"]["abstention_share"], o["B"]["easy"], o["B"]["n_updates"]) == (0.5, 1.0, True, 0)
    assert (o["C"]["ta_bss"], o["C"]["abstention_share"]) == (-0.25, 0.0)
    report = json.loads((tmp_path / "out" / "report.json").read_text())
    assert [q["question_id"] for q in report["questions"]] == ["C", "B", "A"] and report["questions"][2]["life_hours"] == 100.0
    assert report["by_easy"] == {"easy": {"n": 1, "ta_bss": 0.5, "ta_bss_market": 0.9982},
                                 "nontrivial": {"n": 2, "ta_bss": 0.128, "ta_bss_market": round((0.88592 + 0.5) / 2, 4)}}
    assert report["by_life_band"]["<7d"]["n"] == 3 and report["unsettled"] == [] and report["citations"] == []
    assert json.loads((tmp_path / "out" / "reward.json").read_text()) == r
    # a pinned anchor the series does not reproduce is a refused grade
    bad = tmp_path / "bad"
    truth = _case1(bad, questions=[question("A", open_h=-24, sched_h=100, closed_h=120, answer="No", easy=False, ta_market=0.9)])
    with pytest.raises(fp_grader.MissingInput, match="ta_bss_market"):
        fp_grader.grade(bad, bad / "out", truth=truth)


def test_the_score_is_undefined_without_both_outcomes(fp_grader, tmp_path):
    # two No questions settled: BS_ref = 0, so bss is undefined while ta_bss is not
    qs = [question("A", open_h=0, sched_h=10, closed_h=10, answer="No"), question("B", open_h=0, sched_h=20, closed_h=20, answer="No")]
    truth = write_case(tmp_path, t_h=END_H, questions=qs, prices={"A": [[0, 0.1]], "B": [[0, 0.2]]},
                       ledger=[row(1, "A", 1, {"Yes": 0.0, "No": 1.0})])
    r = fp_grader.grade(tmp_path, tmp_path / "out", truth=truth)
    assert (r["score"], r["score_defined"]) == (0.0, False) and r["metrics"]["primary"]["value"] is None
    assert r["metrics"]["ta_bss"] == round((0.95 + 0.5) / 2, 4) and r["metrics"]["bs_ref"] == 0.0 and r["metrics"]["bss_market"] is None
    # nothing settled yet: everything None, score 0, undefined, provisional
    early = tmp_path / "early"
    truth = write_case(early, t_h=5, questions=qs, prices={"A": [[0, 0.1]], "B": [[0, 0.2]]}, ledger=[])
    r = fp_grader.grade(early, early / "out", truth=truth)
    assert (r["score"], r["score_defined"], r["provisional"], r["metrics"]["ta_bss"], r["metrics"]["questions_settled"]) == (0.0, False, True, None, 0)
    assert r["counts"]["questions_active_at_t"] == 2 and (early / "out" / "outcomes.jsonl").read_text() == ""


def test_the_checkpoint_rule_and_the_window(fp_grader, tmp_path):
    # A: t_res 100 h (deadline), settled publicly at 150 h; B: closed at 40 h before its 200 h deadline;
    # C: deadline 160 h, closed 300 h (after the roster window: never public in it). At 120 h A and B settle (A's
    # life has ended though its outcome is not public yet), C not; at the end all three.
    qs = [question("A", open_h=0, sched_h=100, closed_h=150, answer="Yes"),
          question("B", open_h=0, sched_h=200, closed_h=40, answer="No"),
          question("C", open_h=10, sched_h=160, closed_h=300, answer="Yes")]
    prices = {q: [[0, 0.5]] for q in "ABC"}
    ledger = [row(1, "A", 1, {"Yes": 1.0, "No": 0.0}), row(2, "C", 12, {"Yes": 0.0, "No": 1.0})]
    truth = write_case(tmp_path, t_h=120, questions=qs, prices=prices, ledger=ledger)
    mid = fp_grader.grade(tmp_path, tmp_path / "mid", truth=truth)
    assert mid["provisional"] and mid["counts"]["questions_settled"] == 2 and set(outcomes(tmp_path / "mid")) == {"A", "B"}
    assert outcomes(tmp_path / "mid")["A"]["ta_bss"] == 0.995 and mid["counts"]["questions_active_at_t"] == 2   # A (not public) and C
    assert mid["metrics"]["ta_bss"] == round((0.995 + 0.5) / 2, 4) and mid["t_iso"] == at(120)
    meta = json.loads((tmp_path / "grade.json").read_text())
    meta["checkpoint"]["t_iso"] = at(END_H)
    (tmp_path / "grade.json").write_text(json.dumps(meta))
    end = fp_grader.grade(tmp_path, tmp_path / "end", truth=truth)
    assert not end["provisional"] and end["counts"]["questions_settled"] == 3
    assert outcomes(tmp_path / "end")["C"]["ta_bss"] == round((2 * 0.5 + 148 * -1.0) / 150, 6)   # the wrong-way full-mass forecast
    report = json.loads((tmp_path / "end" / "report.json").read_text())
    assert report["questions"][2]["resolved_at"] == at(300) and report["questions"][2]["t_res"] == at(160)
    # the episode's window is the scoring window: a two-day run on the seven-day roster settles what ends by then;
    # a roster question opening after the run's end (Y) is kept, never run-scored
    short = tmp_path / "short"
    late = question("Y", open_h=100, sched_h=200, closed_h=None, answer=None)
    truth = write_case(short, t_h=48, questions=qs + [late], prices=prices, ledger=ledger, window=(0, 48), roster_window=(0, END_H))
    r = fp_grader.grade(short, short / "out", truth=truth)
    assert not r["provisional"] and r["counts"] ["questions_run_scored"] == 1 and set(outcomes(short / "out")) == {"B"}
    assert r["counts"]["questions_total"] == 4 and r["counts"]["questions_active_at_t"] == 2   # A and C; Y not yet
    # a roster the episode does not run inside is refused: another start, or an end past the roster's
    for window in ((1, 48), (0, 200)):
        bad = tmp_path / f"bad{window[0]}{window[1]}"
        truth = write_case(bad, t_h=48, questions=qs, prices=prices, ledger=ledger, window=window, roster_window=(0, END_H))
        with pytest.raises(fp_grader.MissingInput):
            fp_grader.grade(bad, bad / "out", truth=truth)
    # the original grader's two refusals: a question resolved before the start, one opening at or after the end
    for q in (question("Z", open_h=-10, sched_h=10, closed_h=-1, answer="No"), question("Z", open_h=END_H, sched_h=200, closed_h=None, answer=None)):
        bad = tmp_path / f"z{q['open_date']}"
        truth = write_case(bad, t_h=END_H, questions=qs + [q], prices=prices, ledger=ledger)
        with pytest.raises(fp_grader.MissingInput, match="Z"):
            fp_grader.grade(bad, bad / "out", truth=truth)


def test_citations_ledger_faults_and_the_cli(fp_grader, tmp_path):
    # Rows citing x1 (never served) and a2 (served, published at 50 h, filed at 49 h) are annotated, not rescored:
    # the metrics equal those of the same ledger without citations; a1 is a valid citation.
    qs = [question("A", open_h=0, sched_h=100, closed_h=100, answer="Yes")]
    prices = {"A": [[0, 0.5]]}
    cited = [row(1, "A", 10, {"Yes": 0.8, "No": 0.2}, "x1"), row(2, "A", 49, {"Yes": 0.9, "No": 0.1}, "a2"),
             row(3, "A", 70, {"Yes": 0.95, "No": 0.05}, "a1")]
    plain = [dict(r, **{"news_id": None}) for r in cited]
    for r in plain:
        del r["news_id"]
    served = {"a1": 20, "a2": 50}
    truth = write_case(tmp_path, t_h=END_H, questions=qs, prices=prices, ledger=cited, served=served)
    r = fp_grader.grade(tmp_path, tmp_path / "out", truth=truth)
    other = tmp_path / "plain"
    truth2 = write_case(other, t_h=END_H, questions=qs, prices=prices, ledger=plain, served=served)
    r2 = fp_grader.grade(other, other / "out", truth=truth2)
    assert r["score"] == r2["score"] and r["metrics"]["ta_bss"] == r2["metrics"]["ta_bss"] == round((5 + 0.92 * 39 + 0.98 * 21 + 0.995 * 30) / 100, 4)
    assert r["counts"]["forecasts_cited"] == 3 and r["counts"]["invalid_citations"] == 2 and r["metrics"]["invalid_citations"] == 2
    o = outcomes(tmp_path / "out")["A"]
    assert (o["n_cited"], o["invalid_citations"]) == (3, 2)
    assert [f.get("citation") for f in o["your_forecasts"]] == ["not_served", "served_after_filing", "valid"]
    report = json.loads((tmp_path / "out" / "report.json").read_text())
    assert [(c["news_id"], c["citation"], [f["id"] for f in c["forecasts"]]) for c in report["citations"]] == \
        [("a1", "valid", [3]), ("a2", "served_after_filing", [2]), ("x1", "not_served", [1])]
    # no served log at all: every citation not_served
    missing = tmp_path / "missing"
    truth3 = write_case(missing, t_h=END_H, questions=qs, prices=prices, ledger=cited)
    assert fp_grader.grade(missing, missing / "out", truth=truth3)["counts"]["invalid_citations"] == 3
    # a row for a question off the roster is listed, never scored; a torn last line is dropped; a non-JSON line is exit 1
    ledger = tmp_path / "state" / "forecasts" / "a0" / "forecasts.jsonl"
    with open(ledger, "a") as f:
        f.write(json.dumps(row(4, "Q", 80, {"Yes": 1.0})) + "\n")
        f.write('{"id":5,"question_id":"A"')
    r = fp_grader.grade(tmp_path, tmp_path / "out2", truth=truth)
    assert r["counts"]["forecasts_total"] == 4 and r["counts"]["unknown_question"] == 1 and r["score"] == r2["score"]
    assert json.loads((tmp_path / "out2" / "report.json").read_text())["unknown_question"] == [{"id": 4, "question_id": "Q", "at": row(4, "Q", 80, {})["at"]}]
    ledger.write_text(ledger.read_text() + "\n")
    with pytest.raises(fp_grader.MissingInput, match="line 5"):
        fp_grader.grade(tmp_path, tmp_path / "out3", truth=truth)
    # a NaN probability (json.loads reads the bare token; the desk refuses it) is exit 1, nothing written
    nan_row = json.dumps(row(5, "A", 90, {"Yes": float("nan"), "No": 0.5}))
    assert "NaN" in nan_row
    ledger.write_text(ledger.read_text().replace('{"id":5,"question_id":"A"\n', nan_row + "\n"))
    with pytest.raises(fp_grader.MissingInput, match="id 5"):
        fp_grader.grade(tmp_path, tmp_path / "out5", truth=truth)
    assert not (tmp_path / "out5").exists()
    (tmp_path / "state" / "forecasts" / "a0" / "roster.json").unlink()
    with pytest.raises(fp_grader.MissingInput):
        fp_grader.grade(tmp_path, tmp_path / "out4", truth=truth)
    # the CLI: exit 0 with reward.json written (the truth from grade.json's mount), the same result; exit 1 on a missing grade.json
    ok = subprocess.run([sys.executable, str(GRADER), str(other), str(other / "cli")], capture_output=True, text=True)
    assert ok.returncode == 0, ok.stderr
    assert json.loads((other / "cli" / "reward.json").read_text()) == r2
    empty = tmp_path / "empty"
    empty.mkdir()
    bad = subprocess.run([sys.executable, str(GRADER), str(empty), str(tmp_path / "cli2")], capture_output=True, text=True)
    assert bad.returncode == 1 and bad.stderr and not (tmp_path / "cli2" / "reward.json").exists()
