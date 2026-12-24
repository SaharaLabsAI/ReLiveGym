"""The portfolio sheet (tasks/relivegym/filing-tracking/envs/portfolio) through rgym.env.conformance, on the committed q1s roster:
a clicked form saves, a re-submitted form is a duplicate, a stale form is refused and spends its token, a write that is
not a browser form never reaches the sheet, and the holdings follow the blotter."""
import json
import re

from portfolio_env import Portfolio

from rgym.env.browser import REFUSAL
from rgym.env.conformance import running

HOST = "portfolio.example"
CLICK = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document", "Sec-Fetch-User": "?1",
         "Sec-Fetch-Site": "same-origin", "Content-Type": "application/x-www-form-urlencoded"}
NOW = "2026-04-17T20:30:00Z"
ROW = {"accession": "0001065280-26-000138", "form": "10-Q", "accepted_at": "2026-04-17T20:02:05Z", "fy": "2026",
       "fp": "Q1", "revenue_usd": "12249757000", "eps_diluted": "1.23", "note": ""}


def spec():
    return {"name": "portfolio", "hosts": [HOST], "default": False, "money": False,
            "modes": {"real": "authored", "sim": "authored"}, "server_header": "nginx",
            "writes": {"classifier": "none", "policy": "refuse", "signatures": [], "require_browser": True},
            "config": {"roster": "q1s"}}


async def _form(h, now=NOW):
    page = await (await h.request("GET", HOST, "/portfolio/NFLX", now=now)).text()
    return {"form_token": re.search(r'name="form_token" value="([0-9a-f]+)"', page).group(1),
            "version": re.search(r'name="version" value="(\d+)"', page).group(1)}


def journal(state):
    p = state / "a0" / "journal.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


async def test_a_clicked_form_saves_and_a_resubmit_is_a_duplicate(tmp_path):
    async with running(Portfolio(spec(), mode="sim", state_dir=tmp_path, agent="a0", episode="e")) as h:
        form = {**ROW, **await _form(h)}
        r = await h.request("POST", HOST, "/portfolio/NFLX", data=form, headers=CLICK, now=NOW)
        assert (r.status, r.headers["Location"]) == (303, "/portfolio/NFLX?saved=0001065280-26-000138")
        page = await (await h.request("GET", HOST, "/portfolio/NFLX?saved=0001065280-26-000138", now=NOW)).text()
        assert "Saved record 0001065280-26-000138" in page and "12249757000" in page
        again = await h.request("POST", HOST, "/portfolio/NFLX", data=form, headers=CLICK, now=NOW)
        assert again.status == 303
    rows = journal(tmp_path)
    assert [(r["entity"], r["version"], r["duplicate"]) for r in rows] == \
        [("NFLX:0001065280-26-000138", 1, False), ("NFLX:0001065280-26-000138", 1, True)]
    assert rows[0]["fields"]["revenue_usd"] == 12249757000.0 and rows[0]["t"] == NOW


async def test_a_stale_form_is_refused_and_spends_its_token(tmp_path):
    async with running(Portfolio(spec(), mode="sim", state_dir=tmp_path, agent="a0", episode="e")) as h:
        await h.request("POST", HOST, "/portfolio/NFLX", data={**ROW, **await _form(h)}, headers=CLICK, now=NOW)
        stale = {**ROW, **await _form(h), "eps_diluted": "9.99"}        # a fresh page: version 0, the record is at 1
        r = await h.request("POST", HOST, "/portfolio/NFLX", data=stale, headers=CLICK, now=NOW)
        assert r.status == 200 and "this record changed since you opened it" in await r.text()
        r2 = await h.request("POST", HOST, "/portfolio/NFLX", data=stale, headers=CLICK, now=NOW)
        assert r2.status == 303                                          # the spent token: a duplicate, not applied
    rows = journal(tmp_path)
    assert [r["duplicate"] for r in rows] == [False, True] and rows[-1]["fields"]["eps_diluted"] == 9.99


async def test_a_write_that_is_not_a_browser_form_never_reaches_the_sheet(tmp_path):
    async with running(Portfolio(spec(), mode="sim", state_dir=tmp_path, agent="a0", episode="e")) as h:
        r = await h.request("POST", HOST, "/portfolio/NFLX", data={**ROW, **await _form(h)},
                            headers={"Content-Type": "application/x-www-form-urlencoded"}, now=NOW)
        assert (r.status, await r.read()) == (403, REFUSAL)
    assert journal(tmp_path) == []
    rows = [json.loads(x) for x in (tmp_path / "browser_writes.jsonl").read_text().splitlines()]
    assert [(w["accepted"], w["path"]) for w in rows] == [(False, "/portfolio/NFLX")]


async def test_holdings_follow_the_blotter_to_the_second(tmp_path):
    async with running(Portfolio(spec(), mode="sim", state_dir=tmp_path, agent="a0", episode="e")) as h:
        def row(page, t):
            m = re.search(rf'<tr class="(sold)?">\s*<td><a href="/portfolio/{t}">{t}</a></td>.*?</tr>', page, re.S)
            return m and m.group(0)
        before = await (await h.request("GET", HOST, "/portfolio/", now="2026-04-10T13:59:59Z")).text()
        after = await (await h.request("GET", HOST, "/portfolio/", now="2026-04-10T14:00:00Z")).text()
        assert "<td>held" in row(before, "PEP") and 'class="sold"' in row(after, "PEP")
        assert row(after, "DIS") is None
        later = await (await h.request("GET", HOST, "/portfolio/", now="2026-04-20T15:00:00Z")).text()
        assert row(later, "DIS") is not None
