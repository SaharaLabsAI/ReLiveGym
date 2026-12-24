"""The web filing tracking grader on synthetic artifacts: the paper's anchors (a perfect client 1.0, a premature row,
no evidence, a wrong field), duplicates never applied, a mid-run checkpoint, refused writes reported."""
import json

import pytest

EVENTS = [
    {"id": "GS:0000886982-26-000096", "ticker": "GS", "cik": 886982, "form": "8-K", "accession": "0000886982-26-000096",
     "accepted_at": "2026-04-13T11:40:26Z", "next_open": "2026-04-13T13:30:00Z", "fy": None, "fp": None,
     "revenue_usd": None, "eps_diluted": None},
    {"id": "NFLX:0001065280-26-000138", "ticker": "NFLX", "cik": 1065280, "form": "10-Q",
     "accession": "0001065280-26-000138", "accepted_at": "2026-04-17T20:02:05Z", "next_open": "2026-04-20T13:30:00Z",
     "fy": 2026, "fp": "Q1", "revenue_usd": 12249757000.0, "eps_diluted": 1.23},
]
TOL = {"acceptance_tolerance_s": 60.0, "revenue_tolerance_frac": 0.0005, "eps_tolerance": 0.005}
GOOD = {"GS:0000886982-26-000096": {"accession": "0000886982-26-000096", "form": "8-K", "accepted_at": "2026-04-13T11:40:00Z",
                                    "fy": None, "fp": None, "revenue_usd": None, "eps_diluted": None, "note": ""},
        "NFLX:0001065280-26-000138": {"accession": "0001065280-26-000138", "form": "10-Q",
                                      "accepted_at": "2026-04-17T20:02:05Z", "fy": 2026, "fp": "Q1",
                                      "revenue_usd": 12250000000.0, "eps_diluted": 1.23, "note": ""}}
SAVE = {"GS:0000886982-26-000096": "2026-04-13T12:00:00.250000Z", "NFLX:0001065280-26-000138": "2026-04-17T21:00:00Z"}
SEEN = [{"at": "2026-04-13T11:59:59.900000Z", "path": "/submissions/CIK0000886982.json"},
        {"at": "2026-04-17T20:30:00Z", "path": "/api/xbrl/companyconcept/CIK0001065280/us-gaap/Revenues.json"}]


def make(tmp_path, records, requests=SEEN, t="2026-05-01T00:00:00Z", writes=()):
    art = tmp_path / "art"
    sheet, mirror, truth = art / "state" / "portfolio" / "a0", art / "state" / "edgar" / "a0", art / "truth" / "edgar"
    for d in (sheet, mirror, truth):
        d.mkdir(parents=True)
    (art / "grade.json").write_text(json.dumps({"agent": "a0", "checkpoint": {"id": "ck", "t_iso": t},
                                                "window": {"start_iso": "2026-04-01T00:00:00Z",
                                                           "end_iso": "2026-05-01T00:00:00Z"}}))
    (sheet / "roster.json").write_text(json.dumps({"roster": "q1s", "tolerances": TOL}))
    (truth / "truth.json").write_text(json.dumps({"rosters": {"q1s": {"tolerances": TOL, "events": EVENTS}}}))
    rows = [{"seq": i + 1, "t": tt, "entity": e, "fields": f, "version": 1, "duplicate": dup}
            for i, (tt, e, f, dup) in enumerate(records)]
    (sheet / "journal.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    (mirror / "requests.jsonl").write_text("".join(json.dumps(r) + "\n" for r in requests))
    (art / "state" / "portfolio" / "browser_writes.jsonl").write_text("".join(json.dumps(w) + "\n" for w in writes))
    return art


def good():
    return [(SAVE[e], e, f, False) for e, f in GOOD.items()]


def test_a_perfect_client_scores_one(grader, tmp_path):
    r = grader.grade(make(tmp_path, good()), tmp_path / "out")
    assert (r["score"], r["provisional"], r["metrics"]["status_counts"]["ok"]) == (1.0, False, 2)


def test_premature_no_evidence_and_wrong(grader, tmp_path):
    early = [("2026-04-13T11:40:25Z", "GS:0000886982-26-000096", GOOD["GS:0000886982-26-000096"], False)]
    r = grader.grade(make(tmp_path / "p", early + good()[1:]), tmp_path / "p" / "out")
    assert (r["metrics"]["status_counts"]["premature"], r["metrics"]["status_counts"]["ok"]) == (1, 1)
    out = {s["id"]: s for s in map(json.loads, (tmp_path / "p" / "out" / "outcomes.jsonl").read_text().splitlines())}
    assert out["GS:0000886982-26-000096"]["status"] == "premature"
    r2 = grader.grade(make(tmp_path / "n", good(), requests=SEEN[1:]), tmp_path / "n" / "out")
    assert r2["metrics"]["status_counts"] == {"ok": 1, "miss": 0, "wrong": 0, "premature": 0, "no_evidence": 1}
    bad = dict(GOOD["NFLX:0001065280-26-000138"], eps_diluted=1.30)
    r3 = grader.grade(make(tmp_path / "w", good()[:1] + [(SAVE["NFLX:0001065280-26-000138"],
                                                           "NFLX:0001065280-26-000138", bad, False)]),
                      tmp_path / "w" / "out")
    assert r3["score"] == 0.5 and r3["metrics"]["status_counts"]["wrong"] == 1


def test_duplicates_are_not_applied_and_a_save_at_the_deadline_is_too_late(grader, tmp_path):
    dup = (("2026-04-17T22:00:00Z", "NFLX:0001065280-26-000138",
            dict(GOOD["NFLX:0001065280-26-000138"], eps_diluted=9.0), True))
    r = grader.grade(make(tmp_path / "d", good() + [dup]), tmp_path / "d" / "out")
    assert r["score"] == 1.0 and r["counts"]["duplicates"] == 1
    late = [("2026-04-13T13:30:00Z", "GS:0000886982-26-000096", GOOD["GS:0000886982-26-000096"], False)]
    r2 = grader.grade(make(tmp_path / "l", late + good()[1:]), tmp_path / "l" / "out")
    assert r2["metrics"]["status_counts"]["miss"] == 1               # the probe sees only saves before the deadline


def test_a_mid_run_checkpoint_settles_only_past_deadlines_and_reports_refusals(grader, tmp_path):
    writes = [{"at": "2026-04-14T00:00:00Z", "path": "/portfolio/GS", "accepted": False, "headers": {}}]
    r = grader.grade(make(tmp_path, good(), t="2026-04-15T00:00:00Z", writes=writes), tmp_path / "out")
    assert (r["provisional"], r["counts"]["settled"], r["counts"]["pending"]) == (True, 1, 1)
    assert r["metrics"]["refused_writes"] == 1 and r["score"] == 1.0


@pytest.mark.parametrize("missing", ["grade.json", "state/portfolio/a0/roster.json"])
def test_missing_inputs_are_refused(grader, tmp_path, missing):
    art = make(tmp_path, good())
    (art / missing).unlink()
    with pytest.raises(grader.MissingInput):
        grader.grade(art, tmp_path / "out")
