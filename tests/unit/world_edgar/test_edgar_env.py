"""The EDGAR mirror (worlds/relivegym/edgar/edgar_env.py) on the fixture snapshot: the as-of cut to the second, an unknown
CIK, and the request log the evidence rule reads. NFLX's 10-Q 0001065280-26-000138 was accepted
2026-04-17T20:02:05Z."""
import json
from pathlib import Path

from edgar_env import Edgar                     # conftest puts the world directory on sys.path

from rgym.env.conformance import running

SNAPSHOT = Path(__file__).resolve().parent / "fixtures" / "snapshot"

HOST = "edgar.example"
ACCN = "0001065280-26-000138"
BEFORE, AFTER = "2026-04-17T20:02:04.999999Z", "2026-04-17T20:02:05Z"


def spec():
    return {"name": "edgar", "hosts": [HOST], "default": False, "money": False,
            "modes": {"real": None, "sim": "replay"}, "server_header": "nginx",
            "writes": {"classifier": "generic", "policy": "refuse", "signatures": []},
            "config": {"data_dir": str(SNAPSHOT)}}


async def test_filing_index_and_facts_appear_at_acceptance_to_the_second(tmp_path):
    async with running(Edgar(spec(), mode="sim", state_dir=tmp_path, agent="a0", episode="e")) as h:
        sub = "/submissions/CIK0001065280.json"
        early = await (await h.request("GET", HOST, sub, now=BEFORE)).json()
        late = await (await h.request("GET", HOST, sub, now=AFTER)).json()
        assert ACCN not in early["filings"]["recent"]["accessionNumber"]
        assert late["filings"]["recent"]["accessionNumber"][0] == ACCN          # newest first
        concept = "/api/xbrl/companyconcept/CIK0001065280/us-gaap/Revenues.json"
        accns = lambda b: {r["accn"] for rows in b["units"].values() for r in rows}
        assert ACCN not in accns(await (await h.request("GET", HOST, concept, now=BEFORE)).json())
        assert ACCN in accns(await (await h.request("GET", HOST, concept, now=AFTER)).json())


async def test_unknown_cik_is_the_papers_404_and_time_is_required(tmp_path):
    async with running(Edgar(spec(), mode="sim", state_dir=tmp_path, agent="a0", episode="e")) as h:
        r = await h.request("GET", HOST, "/submissions/CIK0000000001.json", now=AFTER)
        assert (r.status, await r.json()) == (404, {"error": "submissions for that CIK not found"})
        h_no_time = await h.client.request("GET", "/", headers={"Host": HOST, "X-RGYM-Request": "r-1"})
        assert h_no_time.status == 503


async def test_every_request_is_logged_with_its_cik_and_time(tmp_path):
    async with running(Edgar(spec(), mode="sim", state_dir=tmp_path, agent="a0", episode="e")) as h:
        await h.request("GET", HOST, "/submissions/CIK0001065280.json", now=AFTER)
        await h.request("GET", HOST, "/files/company_tickers.json", now=AFTER)
    rows = [json.loads(x) for x in (tmp_path / "a0" / "requests.jsonl").read_text().splitlines()]
    assert [(r["endpoint"], r["cik"], r["status"], r["at"]) for r in rows] == \
        [("submissions", 1065280, 200, AFTER), ("company_tickers", None, 200, AFTER)]
