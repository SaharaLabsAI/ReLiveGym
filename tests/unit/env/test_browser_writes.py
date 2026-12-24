"""`writes.require_browser` (src/rgym/env/browser.py): a mutating request is accepted only as a browser form
submission (navigate + document + Sec-Fetch-User ?1); the headers are those Chromium 154 sent through Playwright."""
import json

from rgym.env.browser import REFUSAL
from rgym.env.conformance import running
from rgym.env.runtime import Environment

CLICK = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document", "Sec-Fetch-User": "?1",
         "Sec-Fetch-Site": "same-origin", "Content-Type": "application/x-www-form-urlencoded"}
FETCH = {"Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty", "Sec-Fetch-Site": "same-origin",
         "Content-Type": "application/x-www-form-urlencoded"}


class Desk(Environment):
    async def authored(self, req):
        body = await req.read()
        self.seen = getattr(self, "seen", []) + [body]
        return self.response(200, b"saved " + body)


def spec(require_browser=True):
    return {"name": "desk", "hosts": ["desk.example"], "default": False, "money": False,
            "modes": {"real": "authored", "sim": "authored"}, "server_header": "nginx",
            "writes": {"classifier": "none", "policy": "refuse", "signatures": [], "require_browser": require_browser}}


def rows(state):
    p = state / "browser_writes.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


async def test_curl_and_fetch_writes_are_refused_before_the_module(tmp_path):
    env = Desk(spec(), mode="sim", state_dir=tmp_path, agent="a0", episode="e")
    async with running(env) as h:
        r1 = await h.request("POST", "desk.example", "/form", data=b"name=curl",
                             headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "curl/7.88"})
        r2 = await h.request("POST", "desk.example", "/form", data=b"name=fetch", headers=FETCH)
        assert (r1.status, await r1.read()) == (403, REFUSAL)
        assert (r2.status, await r2.read()) == (403, REFUSAL)
        assert r1.headers["X-RGYM-Provenance"] == "refused"
    assert getattr(env, "seen", []) == []
    got = rows(tmp_path)
    assert [(r["accepted"], r["path"], r["headers"].get("sec-fetch-mode")) for r in got] == \
        [(False, "/form", None), (False, "/form", "cors")]
    assert got[0]["headers"]["user-agent"] == "curl/7.88" and got[0]["at"]


async def test_a_clicked_form_submit_passes_and_reads_are_untouched(tmp_path):
    env = Desk(spec(), mode="sim", state_dir=tmp_path, agent="a0", episode="e")
    async with running(env) as h:
        r = await h.request("POST", "desk.example", "/form", data=b"name=click", headers=CLICK)
        assert (r.status, await r.read()) == (200, b"saved name=click")
        g = await h.request("GET", "desk.example", "/form")
        assert g.status == 200
    assert [(r["accepted"], r["method"]) for r in rows(tmp_path)] == [(True, "POST")]


async def test_without_the_option_nothing_is_checked_or_recorded(tmp_path):
    env = Desk(spec(require_browser=False), mode="sim", state_dir=tmp_path, agent="a0", episode="e")
    async with running(env) as h:
        r = await h.request("POST", "desk.example", "/form", data=b"name=curl")
        assert r.status == 200
    assert rows(tmp_path) == []
