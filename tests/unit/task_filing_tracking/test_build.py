"""The task's committed configuration: the instruction states the committed roster (its holdings table, the
tolerances and the window), and the sheet's NYSE calendar equals the world's. The truth's gold rules are tested with
the recipe that computes them (tests/unit/recipes/test_edgar.py)."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import nyse
from edgar_store import market_status

ROOT = Path(__file__).resolve().parents[3]
TASK = ROOT / "tasks" / "relivegym" / "filing-tracking"


def test_the_instruction_states_the_committed_roster():
    roster = json.loads((TASK / "envs" / "portfolio" / "rosters" / "q1s.json").read_text())
    text = (TASK / "instructions" / "default.md").read_text(encoding="utf-8")
    tol = roster["tolerances"]
    rows = "\n".join(f"| {t} | {roster['tickers'][t]['cik']} | {n} |" for t, n in sorted(roster["holdings"].items()))
    assert f"## Holdings at the start ({len(roster['holdings'])} positions)\n" in text
    assert "|---|---|---|\n" + rows + "\n" in text                      # the holdings table, sorted by ticker
    flat = " ".join(text.split())
    assert f"acceptance time (within {tol['acceptance_tolerance_s']:g} s)" in flat
    assert f"revenue (within {tol['revenue_tolerance_frac'] * 100:g}%)" in flat
    assert f"diluted EPS (within {tol['eps_tolerance']:g})" in flat
    assert f"The task covers {roster['window']['start']} to {roster['window']['end']}." in flat
    assert roster["window"] == {"start": "2026-04-01T00:00:00Z", "end": "2026-06-01T00:00:00Z"}
    assert (len(roster["holdings"]), len(roster["blotter"])) == (33, 4)


def test_the_sheets_calendar_is_the_worlds():
    t = datetime(2026, 3, 30, tzinfo=timezone.utc)
    while t < datetime(2026, 6, 2, tzinfo=timezone.utc):
        assert nyse.market_status(t) == market_status(t)
        t += timedelta(minutes=37)
