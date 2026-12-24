"""Carves the unit tests' snapshot from the real one (relivegym-edgar-snapshot-20260916-v1):

    .venv/bin/python tests/unit/world_edgar/fixtures/carve.py <snapshot dir>

Two companies (NFLX, GS): their filing index cut to the 8-K/10-Q/10-K accepted 2026-03-01..05-01 plus the three before,
their XBRL facts cut to the revenue and diluted-EPS tags; the ticker map cut to the two. Writes snapshot/ beside
this file. The bytes are the source's values; only rows are dropped.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
KEEP = {"NFLX": 1065280, "GS": 886982}
TAGS = ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "RevenuesNetOfInterestExpense",
        "SalesRevenueNet", "RevenueFromContractWithCustomerIncludingAssessedTax", "EarningsPerShareDiluted")


def main(src: Path) -> None:
    out = HERE / "snapshot"
    (out / "submissions").mkdir(parents=True, exist_ok=True)
    (out / "companyfacts").mkdir(parents=True, exist_ok=True)
    tick = json.loads((src / "company_tickers.json").read_text())
    kept = {k: v for k, v in tick.items() if v["ticker"] in KEEP}
    (out / "company_tickers.json").write_text(json.dumps(kept, sort_keys=True))
    for t, cik in KEEP.items():
        name = f"CIK{cik:010d}.json"
        sub = json.loads((src / "submissions" / name).read_text())
        rec = sub["filings"]["recent"]
        forms = [i for i, f in enumerate(rec["form"]) if f in ("8-K", "10-Q", "10-K")]
        idx = [i for i in forms if "2026-03-01" <= rec["acceptanceDateTime"][i][:10] < "2026-05-01"]
        idx += [i for i in forms if i > max(idx)][:3]
        sub["filings"] = {"recent": {k: [v[i] for i in idx] for k, v in rec.items()}, "files": []}
        (out / "submissions" / name).write_text(json.dumps(sub, sort_keys=True))
        cf = json.loads((src / "companyfacts" / name).read_text())
        gaap = cf["facts"].get("us-gaap") or {}
        facts = {tag: {"label": e.get("label"), "description": None,
                       "units": {u: [r for r in rows if r.get("fy") in (2025, 2026)] for u, rows in e["units"].items()}}
                 for tag, e in gaap.items() if tag in TAGS}
        (out / "companyfacts" / name).write_text(json.dumps({"cik": cf["cik"], "entityName": cf["entityName"],
                                                             "facts": {"us-gaap": facts}}, sort_keys=True))


if __name__ == "__main__":
    main(Path(sys.argv[1]).expanduser())
