"""The SEC recipe (worlds/relivegym/edgar/build/recipe.py) without the network: made-up answers of the three
endpoints' shape read into the snapshot's files and the truth, the refusal without SEC_USER_AGENT, and the gold rules
on the unit tests' snapshot (two companies carved from the real one, tests/unit/world_edgar/fixtures/)."""
import gzip
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from rgym import recipe

ROOT = Path(__file__).resolve().parents[3]
RECIPE = ROOT / "worlds" / "relivegym" / "edgar" / "build" / "recipe.py"
MANIFEST = ROOT / "worlds" / "relivegym" / "edgar" / "artifacts" / "relivegym-edgar-snapshot-20260916-v1.rgym-artifact.json"
FIXTURE = ROOT / "tests" / "unit" / "world_edgar" / "fixtures" / "snapshot"
NAMES = ("relivegym-edgar-snapshot-20260916-v1", "relivegym-edgar-truth-v1")
UA = "Jane Doe jane@example.org"
RECENT = ("accessionNumber", "acceptanceDateTime", "form", "items")


@pytest.fixture(scope="module")
def r():
    return recipe.load_module(RECIPE, "edgar_recipe")


def _filings(*rows):
    return {k: [row[i] for row in rows] for i, k in enumerate(RECENT)}


def made_up_answers(r):
    """A body for every URL the recipe asks: the roster's tickers, no filings except GS's, DIS's and PEP's."""
    ciks = r.companies(r.read_rosters(ROOT))
    tickers = {str(i): {"cik_str": c, "ticker": t, "title": f"{t} INC"} for i, (t, c) in enumerate(ciks.items())}
    filings = {t: _filings() for t in ciks}
    filings["GS"] = _filings(("0000000001-26-000003", "2026-05-01T20:15:00.000Z", "10-Q", ""),
                             ("0000000001-26-000002", "2026-04-20T15:00:00.000Z", "424B2", ""),
                             ("0000000001-26-000004", "2026-04-16T12:00:00.000Z", "8-K", "5.02"),
                             ("0000000001-26-000001", "2026-04-14T10:45:00.000Z", "8-K", "2.02,9.01"))
    filings["DIS"] = _filings(("0000000002-26-000001", "2026-04-15T20:05:00.000Z", "8-K", "2.02"))   # before the buy
    filings["PEP"] = _filings(("0000000003-26-000001", "2026-04-21T10:30:00.000Z", "8-K", "2.02"))   # after the sale
    quarter = {"start": "2026-01-01", "end": "2026-03-31", "fy": 2026, "fp": "Q1", "form": "10-Q",
               "accn": "0000000001-26-000003"}
    answers = {r.TICKERS_URL: json.dumps(tickers).encode()}
    for t, c in ciks.items():
        answers[r.SUBMISSIONS_URL.format(cik=c)] = json.dumps(
            {"cik": str(c), "name": f"{t} INC", "tickers": [t], "filings": {"recent": filings[t], "files": []}}).encode()
        facts = {}
        if t == "GS":
            facts = {"us-gaap": {"Revenues": {"label": "Revenues", "units": {"USD": [{**quarter, "val": 15000000000}]}},
                                 "EarningsPerShareDiluted": {"label": "EPS", "units": {"USD/shares": [{**quarter, "val": 12.5}]}}}}
        answers[r.FACTS_URL.format(cik=c)] = json.dumps({"cik": c, "entityName": f"{t} INC", "facts": facts}).encode()
    return answers


def test_made_up_answers_become_the_snapshots_files_and_the_truth(r, tmp_path):
    answers, asked = made_up_answers(r), []

    def transport(url, headers, timeout):
        asked.append((url, dict(headers)))
        body = answers[url]
        return (200, {"Content-Encoding": "gzip"}, gzip.compress(body)) if url == r.TICKERS_URL else (200, {}, body)

    run = recipe.Run(tmp_path / "out", tmp_path / "work", NAMES, None, ROOT, transport=transport,
                     sleep=lambda s: None, env={"SEC_USER_AGENT": UA}, log=lambda line: None)
    r.build(run)

    # 71 requests, each saying only the person's own client name
    assert len(asked) == 71 and {u for u, _ in asked} == set(answers)
    assert all(h == {"User-Agent": UA, "Accept-Encoding": "gzip"} for _, h in asked)
    # the registered snapshot's file names; each body as served
    snap = tmp_path / "out" / NAMES[0]
    paths = {p.relative_to(snap).as_posix() for p in snap.rglob("*") if p.is_file()}
    assert paths == {f["path"] for f in json.loads(MANIFEST.read_text())["files"]}
    assert (snap / "company_tickers.json").read_bytes() == answers[r.TICKERS_URL]
    gs = "CIK0000886982.json"
    assert (snap / "submissions" / gs).read_bytes() == answers[r.SUBMISSIONS_URL.format(cik=886982)]
    manifest = json.loads((snap / "fetch_manifest.json").read_text())
    assert set(manifest) == {"fetched_at", "user_agent_declared", "tickers"} and len(manifest["tickers"]) == 35
    assert set(json.loads((snap / "meta.json").read_text())) == \
        {"artifact", "built", "bytes_copied", "ciks", "fetched_at", "files", "note", "source"}
    # the truth of the same run: GS's earnings 8-K and 10-Q; not the 424B2, the 8-K without 2.02, DIS before its buy
    # or PEP after its sale
    truth = json.loads((tmp_path / "out" / NAMES[1] / "truth.json").read_text())
    events = truth["rosters"]["q1s"]["events"]
    assert [(e["id"], e["form"], e["sharp"]) for e in events] == [("GS:0000000001-26-000001", "8-K", True),
                                                                 ("GS:0000000001-26-000003", "10-Q", False)]
    q = events[1]
    assert (q["fy"], q["fp"], q["revenue_usd"], q["eps_diluted"], q["revenue_tag"], q["next_open"]) == \
        (2026, "Q1", 15000000000.0, 12.5, "Revenues", "2026-05-04T13:30:00Z")
    report = run.report()
    assert set(report["built"]) == set(NAMES) and report["skipped"] == {}
    assert sum(s["requests"] for s in report["sources"]) == 71


def test_refuses_to_start_without_SEC_USER_AGENT(r, tmp_path):
    def transport(url, headers, timeout):
        raise AssertionError("no request without the variable")

    run = recipe.Run(tmp_path / "out", tmp_path / "work", NAMES, None, ROOT, transport=transport, env={})
    with pytest.raises(recipe.Usage):
        r.build(run)
    env = {k: v for k, v in os.environ.items() if k != "SEC_USER_AGENT"}
    p = subprocess.run([sys.executable, str(RECIPE), "--out", str(tmp_path / "o"), "--work", str(tmp_path / "w"),
                        *(a for n in NAMES for a in ("--artifact", n))], env=env, capture_output=True, text=True)
    assert p.returncode == 2 and "error: " in p.stderr and "SEC_USER_AGENT" in p.stderr
    assert not (tmp_path / "o").exists() or not any((tmp_path / "o").rglob("*"))


def test_the_gold_follows_the_rules_and_holding_periods(r):
    es = recipe.load_module(ROOT / r.STORE)
    store = es.EdgarStore(FIXTURE)
    roster = {"window": {"start": "2026-04-01T00:00:00Z", "end": "2026-05-01T00:00:00Z"}, "holdings": {"GS": 10},
              "blotter": [{"at": "2026-04-17T00:00:00Z", "ticker": "NFLX", "action": "buy", "shares": 5}],
              "tickers": {"GS": {}, "NFLX": {}}}
    ev = r.truth_events(roster, store, es.parse_iso)
    # NFLX's 8-K of 04-16 was accepted before the buy: not scorable; its 10-Q of 04-17 is, with the XBRL quarter
    assert [(e["id"], e["form"]) for e in ev] == [("GS:0000886982-26-000096", "8-K"),
                                                  ("NFLX:0001065280-26-000138", "10-Q")]
    q = ev[1]
    assert (q["fy"], q["fp"], q["revenue_usd"], q["eps_diluted"], q["next_open"]) == \
        (2026, "Q1", 12249757000.0, 1.23, "2026-04-20T13:30:00Z")
    assert ev[0]["sharp"] and not q["sharp"]
    assert json.dumps(r.truth_events(roster, store, es.parse_iso)) == json.dumps(ev)      # deterministic
