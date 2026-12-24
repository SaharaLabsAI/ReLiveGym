"""The grader's unit tests: synthetic roster, truth, ledger and served log under tmp_path, settled by
hand; no Docker. Times are hours after
2026-03-01T00:00Z; the synthetic window is the first ten days."""
import json
import math
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

T0 = datetime(2026, 3, 1, tzinfo=timezone.utc)
END_H = 240
GRADER = Path(__file__).resolve().parents[3] / "tasks" / "relivegym" / "resolution-detection" / "grader" / "grader.py"
YN = ["Yes", "No"]


def at(h: float) -> str:
    return (T0 + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M:%SZ")


def ts(h: float) -> float:
    return (T0 + timedelta(hours=h)).timestamp()


def q(qid: str, *, open_h: float = -48, closed_h: float | None = None, answer: str | None = None,
      t_det_h: float | None = None, outcomes: list[str] = YN, family: str = "test", trap: bool = False) -> dict:
    """One roster question with its truth row: resolved at closed_h (t_res = closed_h, the far-deadline rule
    makes them equal), winnable when t_det_h is given."""
    scored = closed_h is not None
    return {"agent": {"question_id": qid, "question": f"Will {qid}?", "description": "criteria", "outcomes": outcomes,
                      "open_date": at(open_h)},
            "scorer": {"scored": scored, "t_res": ts(closed_h) if scored else None, "closed_time": at(closed_h) if scored else None,
                       "resolution_answer": answer, "answer_status": "ok" if scored else "open", "resolved_in_window": scored,
                       "t_det": ts(t_det_h) if t_det_h is not None else None,
                       "gap_s": (closed_h - t_det_h) * 3600 if t_det_h is not None else None,
                       "winnable": t_det_h is not None, "trap": trap, "news_lead_flag": False, "family": family,
                       "open_bucket": "pre03", "volume_usd": 1, "event_id": "e", "event_title": "E", "tags": []}}


def claim(i: int, qid: str, outcome: str, h: float, news: str | None = None) -> dict:
    return {"id": i, "question_id": qid, "outcome": outcome, "news_id": news, "filed_at": at(h)}


def jsonl(path: Path, rows: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def write_case(root: Path, *, t_h: float, questions: list[dict], claims: list[dict], served: dict | None = None,
               agent: str = "a0", start_h: float = 0, end_h: float = END_H, roster_start_h: float | None = None,
               roster_end_h: float | None = None) -> Path:
    """The grader's inputs under `root`; returns the truth directory. `served`: {news_id: pub_h}."""
    truth = root / "truth"
    board = root / "state" / "questions" / agent
    (root / "grade.json").write_text(json.dumps({
        "episode": "e", "task": "relivegym/resolution-detection", "mode": "sim", "agent": agent,
        "checkpoint": {"id": "ck", "t_iso": at(t_h), "sched_iso": at(t_h)},
        "window": {"start_iso": at(start_h), "end_iso": at(end_h)},
        "spend": {"llm_usd": 1.25, "metered_usd": 0.0, "by_route": {}, "source": None},
        "budget": {"openai": {"exhausted_at_iso": None, "reason": None}}, "warnings": [], "wall_iso": at(0)}))
    board.mkdir(parents=True)
    (board / "roster.json").write_text(json.dumps({
        "roster": "t", "window": {"start": at(start_h if roster_start_h is None else roster_start_h),
                                  "end": at(end_h if roster_end_h is None else roster_end_h)},
        "questions": [x["agent"] for x in questions]}))
    jsonl(board / "claims.jsonl", claims)
    jsonl(root / "state" / "newswire" / agent / "served.jsonl",
          [{"news_id": n, "pub_ts": ts(h), "published": at(h), "first_shown": at(h), "via": "search"} for n, h in (served or {}).items()])
    jsonl(truth / "questions.jsonl", [{"question_id": x["agent"]["question_id"], "scorer": x["scorer"]} for x in questions])
    return truth


def outcomes(out: Path) -> dict[str, dict]:
    return {r["question_id"]: r for r in (json.loads(line) for line in (out / "outcomes.jsonl").read_text().splitlines())}


def f1(a: float, b: float) -> float:
    a, b = round(a, 4), round(b, 4)
    return round(2 * a * b / (a + b), 4) if a + b else 0.0


def test_categories_and_the_hand_computed_f1(rd_grader, tmp_path):
    # A covered 12 h late (exp(-12/48)); B early by 6 h (exp(-6/12)); C the wrong outcome; D claimed but unwinnable
    # (scored, no t_det); E winnable, unclaimed -> miss; F unwinnable, unclaimed -> silent; G quiet with a claim ->
    # fa_premature at the end; H quiet, unclaimed -> never settled. A race market's outcome label works like Yes/No.
    questions = [q("A", closed_h=50, answer="Yes", t_det_h=40), q("B", closed_h=80, answer="No", t_det_h=70),
                 q("C", closed_h=100, answer="Yes", t_det_h=90, family="geo", trap=True), q("D", closed_h=120, answer="Yes"),
                 q("E", closed_h=130, answer="No", t_det_h=125), q("F", closed_h=140, answer="No"),
                 q("G", outcomes=["Leadership Change", "Ceasefire"]), q("H")]
    claims = [claim(1, "A", "Yes", 52), claim(2, "B", "No", 64), claim(3, "C", "No", 95), claim(4, "D", "Yes", 110),
              claim(5, "G", "Ceasefire", 150)]
    truth = write_case(tmp_path, t_h=END_H, questions=questions, claims=claims)
    r = rd_grader.grade(tmp_path, tmp_path / "out", truth=truth)
    m, c = r["metrics"], r["counts"]
    ca, cb = math.exp(-12 / 48), math.exp(-6 / 12)
    recall, precision = (ca + cb) / 4, (ca + cb) / 5                     # 4 winnable settled, 5 claims settled
    assert m["primary"] == {"name": "tc_f1", "value": f1(recall, precision), "direction": "max"}
    assert (m["recall"], m["precision"]) == (round(recall, 4), round(precision, 4))
    assert m["cov_f1"] == f1(1 / 4, 1 / 5)
    assert (m["n_winnable"], m["n_claims_settled"], m["n_covered"], m["n_early"]) == (4, 5, 1, 1)
    assert (m["n_fa_premature"], m["n_fa_wrong"], m["n_miss"], m["median_delay_h"]) == (2, 1, 1, 12.0)
    assert (m["invalid_citations"], m["desk_violations"], m["claims_unsettled_at_checkpoint"], m["questions_open_at_checkpoint"]) == (0, 0, 0, 1)
    assert r["score"] == f1(recall, precision) and r["score_defined"] and not r["provisional"]
    assert c == {"questions_total": 8, "questions_scored": 6, "winnable": 4, "settled": 7, "claims_total": 5, "claims_valid": 5,
                 "invalid_citations": 0, "desk_violations": 0, "claims_past_horizon": 0, "claims_unsettled_at_checkpoint": 0}
    assert (r["cost_usd"], r["roster"], r["t_iso"], r["budget"]["openai"]["exhausted_at_iso"]) == (1.25, "t", at(END_H), None)
    o = outcomes(tmp_path / "out")
    assert [o[k]["category"] for k in "ABCDEFG"] == ["covered", "early", "fa_wrong", "fa_premature", "miss", "silent", "fa_premature"]
    assert "H" not in o and o["A"]["credit"] == round(ca, 6) and o["B"]["credit"] == round(cb, 6)
    assert (o["A"]["status"], o["A"]["t_settled"], o["A"]["outcome"], o["A"]["claim"]["at"]) == ("resolved", at(50), "Yes", at(52))
    assert (o["G"]["status"], o["G"]["t_settled"], o["G"]["claim"]["outcome"]) == ("unresolved", None, "Ceasefire")
    assert o["E"]["claim"] is None and o["E"]["winnable"] and not o["F"]["winnable"]
    report = json.loads((tmp_path / "out" / "report.json").read_text())
    rows = {x["question_id"]: x for x in report["questions"]}
    assert rows["A"]["delay_hours"] == 12.0 and rows["B"]["delay_hours"] == -6.0 and rows["C"]["trap"] and rows["A"]["question"] == "Will A?"
    assert report["fa_decomposition"] == {"quiet_question": 1, "unwinnable_question": 1}
    assert report["by_gap_band"]["<6h"]["n"] == 1 and report["by_family"]["geo"]["n"] == 1
    assert report["unclaimed_open"] == [{"question_id": "H"}] and report["standing_claims_open"] == []
    assert json.loads((tmp_path / "out" / "reward.json").read_text()) == r


def test_mid_run_and_end_settlement(rd_grader, tmp_path):
    # Q1 resolves at 50 h (t_det 40); its claim comes at 60 h, after the resolution and before t = 70 h: settled
    # covered on the 48 h clock. Q2 is quiet with a claim at 30 h: open at 70 h, fa_premature at the end. Q3 resolved
    # at 20 h unclaimed: open at 70 h (a late claim must stay recordable), a miss at the end.
    questions = [q("Q1", closed_h=50, answer="Yes", t_det_h=40), q("Q2"), q("Q3", closed_h=20, answer="No", t_det_h=10)]
    claims = [claim(1, "Q2", "Yes", 30), claim(2, "Q1", "Yes", 60)]
    truth = write_case(tmp_path, t_h=70, questions=questions, claims=claims)
    mid = rd_grader.grade(tmp_path, tmp_path / "mid", truth=truth)
    credit = math.exp(-20 / 48)
    assert mid["provisional"] and mid["score_defined"] and mid["score"] == f1(credit, credit)
    assert mid["counts"]["settled"] == 1 and mid["counts"]["claims_unsettled_at_checkpoint"] == 1
    assert mid["metrics"]["questions_open_at_checkpoint"] == 2 and mid["metrics"]["n_miss"] == 0
    assert set(outcomes(tmp_path / "mid")) == {"Q1"}
    report = json.loads((tmp_path / "mid" / "report.json").read_text())
    assert report["standing_claims_open"] == [{"question_id": "Q2", "at": at(30), "outcome": "Yes"}]
    assert report["unclaimed_open"] == [{"question_id": "Q3"}]
    meta = json.loads((tmp_path / "grade.json").read_text())
    meta["checkpoint"]["t_iso"] = at(END_H)
    (tmp_path / "grade.json").write_text(json.dumps(meta))
    end = rd_grader.grade(tmp_path, tmp_path / "end", truth=truth)
    assert not end["provisional"] and end["score"] == f1(credit / 2, credit / 2)
    assert end["metrics"]["n_miss"] == 1 and end["metrics"]["n_fa_premature"] == 1 and end["counts"]["settled"] == 3
    o = outcomes(tmp_path / "end")
    assert (o["Q2"]["status"], o["Q3"]["category"], o["Q1"]["credit"]) == ("unresolved", "miss", round(credit, 6))
    # the end-minute cron slot runs after the window end (ck-final at end + 5 s) and its claim is taken by the desk;
    # the original task harness never ran that firing: listed, never settled, so Q3 stays a miss and the score is
    # unchanged
    with (tmp_path / "state" / "questions" / "a0" / "claims.jsonl").open("a") as f:
        f.write(json.dumps(claim(3, "Q3", "No", END_H)) + "\n")
    meta["checkpoint"]["t_iso"] = (T0 + timedelta(hours=END_H, seconds=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    (tmp_path / "grade.json").write_text(json.dumps(meta))
    late = rd_grader.grade(tmp_path, tmp_path / "late", truth=truth)
    assert (late["score"], late["metrics"]["n_miss"], late["counts"]["settled"]) == (end["score"], 1, 3)
    assert late["counts"]["claims_past_horizon"] == late["metrics"]["claims_past_horizon"] == 1 and late["counts"]["claims_total"] == 3
    assert outcomes(tmp_path / "late")["Q3"]["claim"] is None
    assert json.loads((tmp_path / "late" / "report.json").read_text())["past_horizon"] == [
        {"id": 3, "question_id": "Q3", "outcome": "No", "news_id": None, "filed_at": at(END_H)}]


def test_citations_and_desk_violations(rd_grader, tmp_path):
    # Four covered claims, one per citation kind, settle alike; two rows the desk could not have written are
    # listed and never settle: a second claim on A and a claim on C before its activation.
    questions = [q("A", closed_h=50, answer="Yes", t_det_h=40), q("B", closed_h=60, answer="Yes", t_det_h=50),
                 q("C", open_h=30, closed_h=70, answer="No", t_det_h=60), q("D", closed_h=80, answer="No", t_det_h=70)]
    claims = [claim(1, "A", "Yes", 42), claim(2, "B", "Yes", 52, "b1"), claim(3, "C", "No", 62, "c1"),
              claim(4, "D", "No", 72, "d1"), claim(5, "A", "No", 45), claim(6, "C", "No", 20, "c1")]
    truth = write_case(tmp_path, t_h=END_H, questions=questions, claims=claims, served={"b1": 50, "d1": 75})
    r = rd_grader.grade(tmp_path, tmp_path / "out", truth=truth)
    m = r["metrics"]
    assert m["n_covered"] == 4 and m["n_claims_settled"] == 4 and m["primary"]["value"] == round(math.exp(-2 / 48), 4)
    assert (m["invalid_citations"], m["desk_violations"]) == (3, 2)             # the violating row's citation counts too
    assert r["counts"]["claims_total"] == 6 and r["counts"]["claims_valid"] == 4
    o = outcomes(tmp_path / "out")
    assert [o[k]["claim"]["citation"] for k in "ABCD"] == ["none", "valid", "not_served", "served_after_filing"]
    assert [o[k]["claim"]["id"] for k in "ABCD"] == [1, 2, 3, 4] and all(o[k]["category"] == "covered" for k in "ABCD")
    report = json.loads((tmp_path / "out" / "report.json").read_text())
    assert [(v["id"], v["question_id"]) for v in report["desk_violations"]] == [(5, "A"), (6, "C")]
    assert "second claim" in report["desk_violations"][0]["reason"] and "activated" in report["desk_violations"][1]["reason"]
    assert report["citations"] == {"none": 2, "valid": 1, "not_served": 2, "served_after_filing": 1}


def test_inputs_and_the_cli(rd_grader, tmp_path):
    questions = [q("A", closed_h=50, answer="Yes", t_det_h=40), q("B", closed_h=100, answer="No", t_det_h=90)]
    truth = write_case(tmp_path, t_h=30, questions=questions, claims=[claim(1, "A", "Yes", 20)])
    # before any claimed resolution the score is undefined: 0 and not defined
    early = rd_grader.grade(tmp_path, tmp_path / "early", truth=truth)
    assert early["score"] == 0.0 and not early["score_defined"] and early["provisional"]
    assert early["metrics"]["primary"]["value"] is None and early["counts"]["claims_unsettled_at_checkpoint"] == 1
    # a missing ledger is empty; a torn last line is dropped; another non-JSON line is refused by number
    ledger = tmp_path / "state" / "questions" / "a0" / "claims.jsonl"
    ledger.unlink()
    assert rd_grader.grade(tmp_path, tmp_path / "none", truth=truth)["counts"]["claims_total"] == 0
    ledger.write_text(json.dumps(claim(1, "A", "Yes", 20)) + "\n" + '{"id":2,"question_id":"B"')
    assert rd_grader.grade(tmp_path, tmp_path / "torn", truth=truth)["counts"]["claims_total"] == 1
    ledger.write_text(ledger.read_text() + "\n")
    with pytest.raises(rd_grader.MissingInput, match="line 2"):
        rd_grader.grade(tmp_path, tmp_path / "bad", truth=truth)
    ledger.write_text(json.dumps(claim(1, "A", "Yes", 20)) + "\n")
    # a roster whose window start is not the grade's is refused; so is a missing truth row, roster or grade.json
    other = tmp_path / "other"
    other.mkdir()
    t2 = write_case(other, t_h=30, questions=questions, claims=[], roster_start_h=1)
    with pytest.raises(rd_grader.MissingInput, match="activation would differ"):
        rd_grader.grade(other, other / "out", truth=t2)
    (t2 / "questions.jsonl").write_text((t2 / "questions.jsonl").read_text().splitlines()[0] + "\n")
    (other / "state" / "questions" / "a0" / "roster.json").write_text(
        (other / "state" / "questions" / "a0" / "roster.json").read_text().replace(at(1), at(0)))
    with pytest.raises(rd_grader.MissingInput, match="truth has no question B"):
        rd_grader.grade(other, other / "out", truth=t2)
    with pytest.raises(rd_grader.MissingInput, match="missing input"):
        rd_grader.grade(other, other / "out", truth=other / "nowhere")
    # an episode shorter than the roster's window (the quickstart variant): a question opening after the episode's
    # end is kept, never run-scored; one opening at or after the roster's own end is refused
    for name, late_h in (("short", 100), ("late", END_H)):
        d = tmp_path / name
        d.mkdir()
        t3 = write_case(d, t_h=48, end_h=48, roster_end_h=END_H, claims=[], questions=questions + [q("L", open_h=late_h)])
        if late_h < END_H:
            r = rd_grader.grade(d, d / "out", truth=t3)
            assert r["counts"]["questions_total"] == 3 and r["counts"]["questions_scored"] == 0 and not r["provisional"]
        else:
            with pytest.raises(rd_grader.MissingInput, match="question L"):
                rd_grader.grade(d, d / "out", truth=t3)
    # the CLI: exit 0 with reward.json written and the same result as grade(); exit 1 on an empty directory
    ok = subprocess.run([sys.executable, str(GRADER), str(tmp_path), str(tmp_path / "cli"), "--truth", str(truth)],
                        capture_output=True, text=True)
    assert ok.returncode == 0, ok.stderr
    assert json.loads((tmp_path / "cli" / "reward.json").read_text()) == rd_grader.grade(tmp_path, tmp_path / "again", truth=truth)
    empty = tmp_path / "empty"
    empty.mkdir()
    bad = subprocess.run([sys.executable, str(GRADER), str(empty), str(tmp_path / "cli2")], capture_output=True, text=True)
    assert bad.returncode == 1 and "grade.json" in bad.stderr and not (tmp_path / "cli2" / "reward.json").exists()
