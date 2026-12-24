"""The `edgar` environment: a read-only mirror of
data.sec.gov's JSON endpoints at https://edgar.example, served as of the request's time: the paper's `sec` host
(the paper's tasks/edgar_portfolio/web/sec_app.py) on the paper's snapshot.

    python -m edgar_env             # PYTHONPATH=/opt/rgym-env (this directory)

    GET /                                                        plain-text index
    GET /files/company_tickers.json                              the ticker map, as fetched
    GET /submissions/CIK##########.json                          as of now
    GET /api/xbrl/companyfacts/CIK##########.json                as of now
    GET /api/xbrl/companyconcept/CIK##########/<tax>/<tag>.json  as of now
    GET /Archives/...                                            404 (no filing documents)

Now is the request's X-RGYM-Now (503 `no_time` without it), never the wall clock. Bodies, statuses and messages are
the paper's (compact JSON, the same 404 texts). HEAD is GET; any write is refused by the runtime.

State: `<state_dir>/<agent>/requests.jsonl`, one line per request {at, method, path, endpoint, cik, status}, appended
with fsync. The web filing tracking grader reads it for the evidence rule: a credited filing needs a request for that
company's CIK between the filing's acceptance and the row's save (the paper's `web` rows on host `sec`).
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from aiohttp import web

from edgar_store import CIK_RE, EdgarStore, parse_iso
from rgym.env.runtime import Environment, context, run

REQUESTS = "requests.jsonl"
RE_AGENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
RE_SUBMISSIONS = re.compile(r"^/submissions/([^/]+)\.json$")
RE_FACTS = re.compile(r"^/api/xbrl/companyfacts/([^/]+)\.json$")
RE_CONCEPT = re.compile(r"^/api/xbrl/companyconcept/([^/]+)/([^/]+)/([^/]+)\.json$")
INDEX = """EDGAR mirror — the same paths as data.sec.gov, served as of the current time.

  /files/company_tickers.json
  /submissions/CIK##########.json
  /api/xbrl/companyfacts/CIK##########.json
  /api/xbrl/companyconcept/CIK##########/us-gaap/<Tag>.json

CIK is 10 digits, zero-padded. Filing documents (/Archives/...) are not
served by this mirror.
"""
JSON = "application/json"
SOURCE = "edgar-20260916"


def _cik(param: str) -> int | None:
    m = CIK_RE.match(param or "")
    return int(m.group(1)) if m else None


def _compact(payload: Any) -> str:
    return json.dumps(payload, separators=(",", ":"))


class Edgar(Environment):
    store: EdgarStore

    def __init__(self, *a: Any, **kw: Any) -> None:
        super().__init__(*a, **kw)
        self.data_dir = Path(self.config.get("data_dir") or os.environ.get("RGYM_DATA_SNAPSHOT") or "/data/snapshot")

    async def startup(self) -> None:
        await super().startup()
        self.store = EdgarStore(self.data_dir)

    def _log(self, agent: str, row: dict) -> None:
        d = self.state_dir / agent
        d.mkdir(parents=True, exist_ok=True)
        with open(d / REQUESTS, "a", encoding="utf-8") as f:
            f.write(_compact(row) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def _json(self, status: int, payload: Any) -> web.Response:
        return self.response(status, _compact(payload), content_type=JSON)

    def _not_found(self, what: str) -> web.Response:
        return self._json(404, {"error": f"{what} not found"})

    async def replay(self, req: web.Request) -> web.StreamResponse:
        ctx = context(req)
        if not ctx.now:
            ctx.provenance, ctx.source = "authored", self.name
            return self._json(503, {"error": "no_time", "detail": "request carries no X-RGYM-Now header"})
        agent = ctx.agent or self.agent or "a0"
        if not RE_AGENT.fullmatch(agent):
            return self._json(400, {"error": "invalid_request", "detail": "X-RGYM-Agent is not a valid agent name"})
        now = parse_iso(ctx.now)
        resp, endpoint, cik = self._route(req, now)
        ctx.provenance, ctx.source = ("archive", SOURCE) if endpoint else ("authored", self.name)
        ctx.rule = f"{self.name}:asof" if endpoint else f"{self.name}:static"
        self._log(agent, {"at": ctx.now, "method": req.method, "path": req.path, "endpoint": endpoint, "cik": cik,
                          "status": resp.status})
        return resp

    def _route(self, req: web.Request, now) -> tuple[web.Response, str | None, int | None]:
        if req.method not in ("GET", "HEAD"):
            return self._json(405, {"error": "method not allowed"}), None, None
        path, store = req.path, self.store
        if path == "/":
            return self.response(200, INDEX, content_type="text/plain; charset=utf-8"), None, None
        if path == "/files/company_tickers.json":
            return self.response(200, store.tickers_bytes, content_type=JSON), "company_tickers", None
        m = RE_SUBMISSIONS.match(path)
        if m:
            cik = _cik(m.group(1))
            if cik is None or not store.has_cik(cik):
                return self._not_found("submissions for that CIK"), "submissions", cik
            return self._json(200, store.submissions_asof(cik, now)), "submissions", cik
        m = RE_FACTS.match(path)
        if m:
            cik = _cik(m.group(1))
            if cik is None or not store.has_cik(cik):
                return self._not_found("companyfacts for that CIK"), "companyfacts", cik
            return self._json(200, store.companyfacts_asof(cik, now)), "companyfacts", cik
        m = RE_CONCEPT.match(path)
        if m:
            cik = _cik(m.group(1))
            if cik is None or not store.has_cik(cik):
                return self._not_found("companyconcept for that CIK"), "companyconcept", cik
            out = store.companyconcept_asof(cik, m.group(2), m.group(3), now)
            if out is None:
                return self._not_found("that concept"), "companyconcept", cik
            return self._json(200, out), "companyconcept", cik
        if path.startswith("/Archives/"):
            return (self._not_found("filing documents are not served by this mirror; the XBRL endpoints carry the "
                                    "reported numbers"), "archives", None)
        return self._not_found("that path"), None, None


if __name__ == "__main__":
    run(Edgar)
