"""The `newswire` environment: the task's news site, https://newswire.example, a replay of the CC-NEWS tantivy index
cut at the request's page time.

    python -m newswire_env              # PYTHONPATH=/opt/rgym-env (this directory); the index at $RGYM_DATA_INDEX

Visibility: now is X-RGYM-Now, never the wall clock. A search answers from the articles with
pub_ts <= now (`to` clamped to now, `from` later than now gives an empty page), ranked BM25 descending,
id ascending on ties (search.py, the labeler's engine). An article with pub_ts > now is a 404 identical
to an unknown id. pub_ts is the publish clock config `clock` names (search.py): `v3`, the default and the
paper's, or `crawl`, the crawler's first sight (an outage-window self-report keeps v3's time); the served log,
`published` and every date filter use that one clock. Answered pages, articles and the descriptions carry provenance `archive`, source
`ccnews`, rule `newswire:pub_ts`; an article's 404 keeps that rule (it is the archive's answer), a 400,
404 of an unknown path, 405 or 429 keeps `archive` under a rule naming the reason, and a request without
a time is `refused`.

The API, JSON under /api/v1 with errors {"error", "detail"}, and the same pages as HTML
(templates.py):
- GET /api/v1: the description; GET /api/v1/search?q=…[&from=…][&to=…][&offset=N] -> {query, from, to,
  offset, results: [{news_id, title, domain, published, snippet, score}]}, results_per_page hits;
  GET /api/v1/articles/<news_id> -> {news_id, title, domain, published, description, text};
- GET /, GET /search?q=…[&from=…][&to=…][&page=N] (1-based), GET /articles/<news_id>; HEAD as GET;
- 400 invalid_request (an empty or unparsable query, a bad date, a negative or too large offset or
  page, an unknown or repeated parameter), 404 not_found, 405 method_not_allowed (a read method other
  than GET/HEAD on a known path), 503 no_time without X-RGYM-Now, 429 rate_limited when config
  `rate_limit` is set ({window_seconds, budget}: the original harness/limits.py fixed window, per agent,
  no Retry-After; null by default: no limit). A POST never gets here: the runtime refuses every write
  (classifier generic, policy refuse).

State: <state_dir>/<agent>/served.jsonl, one row per article the agent was ever shown,
{"news_id", "pub_ts", "published", "first_shown": <now as received>, "via": "search" | "article"},
appended with fsync the first time an id appears on a result page or is fetched (an id counts as shown
only once its row is on disk, so a failed append is retried by the next request); the in-memory set is
rebuilt from it at start-up for every agent directory present and on an agent's first request, and a
last line an interrupted append left torn is cut off the file then. The grader reads it. The runtime's
/rgym/snapshot tars the state; /rgym/health adds "docs", the index's document count.

The index: config `index_dir` (tests), else RGYM_DATA_INDEX, the driver's read-only mount of the `index`
data artifact. tantivy writes its meta lock file even to read, so a directory it cannot write
is opened through a temp dir of symlinks to its files, the lock files left out.
"""
from __future__ import annotations

import asyncio
import functools
import json
import logging
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from aiohttp import web
from multidict import MultiMapping

import templates
from rgym.env.runtime import Environment, context, run
from search import CLOCKS, NewsSearch, _epoch

log = logging.getLogger("rgym.env")

JSON, HTML = "application/json", "text/html; charset=utf-8"
SERVED = "served.jsonl"
SOURCE, RULE = "ccnews", "newswire:pub_ts"
MAX_OFFSET = 10000                  # tantivy collects offset + page hits in memory: bounded
NO_ARTICLE = "no such article"      # the one 404 detail: a future article reads exactly as an unknown id
RE_AGENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
RE_INT = re.compile(r"^\d{1,9}$")
RE_ID = re.compile(r"^[0-9a-f]{64}$")
SYNTAX = ('Free terms match any of title, description and text; "quoted phrases" match exactly; AND and OR '
          "combine terms, parentheses group them.",
          "A field prefix narrows a term to one field, e.g. title:tariff. Results are ranked by relevance "
          "(BM25); ties keep a fixed order, so the same query gives the same page.")
DATES = ("from and to are inclusive ISO 8601 dates or datetimes in UTC; a date alone means the whole day. "
         "Articles are searchable from their publication time.")
PUBLIC = ("news_id", "title", "domain", "published", "snippet", "score")
ENDPOINTS = [
    {"method": "GET", "path": "/api/v1/search", "parameters": {"q": "the query (required)", "from": "see dates",
                                                               "to": "see dates", "offset": "skip N results"},
     "answer": {"query": "", "from": None, "to": None, "offset": 0, "results": [dict.fromkeys(PUBLIC)]}},
    {"method": "GET", "path": "/api/v1/articles/<news_id>",
     "answer": dict.fromkeys(("news_id", "title", "domain", "published", "description", "text"))},
    {"method": "GET", "path": "/search?q=&from=&to=&page=", "answer": "HTML, the same results, page is 1-based"},
    {"method": "GET", "path": "/articles/<news_id>", "answer": "HTML, the same article"},
]


class Invalid(ValueError):
    """A request the site answers 400 `invalid_request`; the message names the fault."""


def _dumps(o: Any) -> str:
    return json.dumps(o, separators=(",", ":"))


def _params(query: MultiMapping[str], allowed: tuple[str, ...]) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in query.items():
        if k not in allowed:
            raise Invalid(f"unknown parameter {k}; the parameters are {', '.join(allowed)}")
        if k in out:
            raise Invalid(f"parameter {k} is repeated")
        out[k] = v
    return out


def _date(s: str, field: str) -> None:
    try:
        _epoch(s, False)
    except (ValueError, OverflowError, OSError):
        raise Invalid(f"{field} must be an ISO 8601 date or datetime") from None


def _int(s: str, field: str, lo: int, hi: int) -> int:
    if not RE_INT.fullmatch(s) or not lo <= int(s) <= hi:
        raise Invalid(f"{field} must be an integer from {lo} to {hi}")
    return int(s)


def _rows(path: Path, name: str) -> list[dict]:
    """The complete rows of a JSONL state file. A torn last line (an append cut short by a crash) is cut off
    the file as well, so the next append starts a fresh line and every later start-up reads a clean file."""
    data = path.read_bytes()
    body, nl, torn = data.rpartition(b"\n")
    if torn:
        log.warning("%s: dropping an incomplete last line of %s", name, path)
        with open(path, "r+b") as f:
            f.truncate(len(body) + len(nl))
            os.fsync(f.fileno())
    return [json.loads(line) for line in body.split(b"\n") if line]


def _openable(index_dir: str) -> str:
    """The directory tantivy opens: `index_dir` when it is writable, else a temp dir of symlinks to its files
    without the lock files (tantivy creates `.tantivy-meta.lock` even to read; the artifact mount is read-only)."""
    if os.access(index_dir, os.W_OK):
        return index_dir
    farm = tempfile.mkdtemp(prefix="newswire-index-")
    for name in os.listdir(index_dir):
        if not (name.startswith(".tantivy-") and name.endswith(".lock")):
            os.symlink(os.path.join(index_dir, name), os.path.join(farm, name))
    return farm


class FixedWindow:
    """The original harness/limits.py `fixed_window` machine on page time: `budget` requests per
    `window_seconds`, counted per agent; an excess request is answered 429 with no Retry-After."""

    def __init__(self, spec: Any) -> None:
        if not isinstance(spec, Mapping) or set(spec) != {"window_seconds", "budget"} or \
                not all(isinstance(spec[k], (int, float)) and not isinstance(spec[k], bool) for k in spec) or \
                spec["window_seconds"] <= 0 or spec["budget"] < 0:
            raise ValueError("rate_limit must be null or {window_seconds: > 0, budget: >= 0}")
        self.window, self.budget = float(spec["window_seconds"]), float(spec["budget"])
        self.used: dict[str, tuple[float, float]] = {}        # agent -> (window, requests in it)

    def allow(self, agent: str, now_ts: float) -> bool:
        bucket = now_ts // self.window
        start, used = self.used.get(agent, (bucket, 0.0))
        if start != bucket:
            used = 0.0
        if used + 1 > self.budget:
            self.used[agent] = (bucket, used)
            return False
        self.used[agent] = (bucket, used + 1)
        return True

    def describe(self) -> dict:
        return {"requests": self.budget, "window_seconds": self.window}


class NewswireEnv(Environment):
    def __init__(self, *a: Any, **kw: Any) -> None:
        super().__init__(*a, **kw)
        size = self.config.get("results_per_page", 10)
        if isinstance(size, bool) or not isinstance(size, int) or not 1 <= size <= 100:
            raise ValueError(f"{self.name}: results_per_page must be an integer from 1 to 100")
        self.page_size: int = size
        limit = self.config.get("rate_limit")
        self.limiter: FixedWindow | None = FixedWindow(limit) if limit is not None else None
        self.clock = self.config.get("clock", "v3")
        if self.clock not in CLOCKS:
            raise ValueError(f"{self.name}: clock must be one of {', '.join(CLOCKS)}")
        self.engine: NewsSearch | None = None
        self.served: dict[str, set[str]] = {}

    async def startup(self) -> None:
        await super().startup()
        path = self.config.get("index_dir") or os.environ.get("RGYM_DATA_INDEX")
        if not path:
            raise RuntimeError(f"{self.name}: no index: set RGYM_DATA_INDEX (the data artifact's mount) or config index_dir")
        self.engine = NewsSearch(_openable(path), clock=self.clock)
        log.info("%s", _dumps({"env": self.name, "event": "index", "path": path, "clock": self.clock,
                               "docs": self.engine.searcher.num_docs}))
        if self.state_dir.is_dir():
            for d in sorted(self.state_dir.iterdir()):
                if (d / SERVED).is_file() and RE_AGENT.fullmatch(d.name):
                    self.seen(d.name)

    # ---- state

    def seen(self, agent: str) -> set[str]:
        """The ids ever shown to the agent, rebuilt from its served log on first use."""
        if agent not in self.served:
            path = self.state_dir / agent / SERVED
            self.served[agent] = {r["news_id"] for r in _rows(path, self.name)} if path.is_file() else set()
        return self.served[agent]

    def _serve(self, agent: str, now: str, via: str, docs: list[dict]) -> None:
        """Log every article of `docs` (news_id, pub_ts, published) the agent sees for the first time.
        The ids join the seen set only once their rows are fsync'd: an append that fails leaves them unseen,
        so a retried request logs them again rather than never."""
        seen = self.seen(agent)
        new = {d["news_id"]: d for d in docs if d["news_id"] not in seen}
        if not new:
            return
        d = self.state_dir / agent
        d.mkdir(parents=True, exist_ok=True)
        with open(d / SERVED, "a", encoding="utf-8") as f:
            f.write("".join(_dumps({"news_id": x["news_id"], "pub_ts": x["pub_ts"], "published": x["published"],
                                    "first_shown": now, "via": via}) + "\n" for x in new.values()))
            f.flush()
            os.fsync(f.fileno())
        seen.update(new)

    # ---- the site

    def _json(self, status: int, body: Any, **headers: str) -> web.Response:
        return self.response(status, _dumps(body), content_type=JSON, headers=headers)

    def _html(self, status: int, page: str, **headers: str) -> web.Response:
        return self.response(status, page, content_type=HTML, headers=headers)

    def _fail(self, html: bool, status: int, code: str, detail: str, **headers: str) -> web.Response:
        if html:
            return self._html(status, templates.error(status, code, detail), **headers)
        return self._json(status, {"error": code, "detail": detail}, **headers)

    def describe(self) -> dict:
        errors = {"400": "invalid_request", "404": "not_found", "405": "method_not_allowed"}
        if self.limiter is not None:
            errors["429"] = "rate_limited"
        return {"service": "newswire", "version": "v1", "description": self.spec.get("summary") or "",
                "endpoints": ENDPOINTS, "query_syntax": list(SYNTAX), "dates": DATES,
                "results_per_page": self.page_size, "snippet": "the description, else the first 300 characters of the text",
                "rate_limit": self.limiter.describe() if self.limiter is not None else None,
                "errors": errors, "error_shape": {"error": "<code>", "detail": "<text>"}}

    @staticmethod
    def _route(path: str) -> tuple[str, str | None] | None:
        if path == "/":
            return "home", None
        if path == "/search":
            return "search", None
        if path == "/api/v1":
            return "api", None
        if path == "/api/v1/search":
            return "api_search", None
        for prefix, kind in (("/articles/", "article"), ("/api/v1/articles/", "api_article")):
            if path.startswith(prefix) and "/" not in path[len(prefix):]:
                return kind, path[len(prefix):]
        return None

    async def replay(self, req: web.Request) -> web.StreamResponse:
        ctx = context(req)
        ctx.provenance, ctx.source, ctx.rule = "archive", SOURCE, RULE
        path = req.path.rstrip("/") or "/"
        html = not (path == "/api/v1" or path.startswith("/api/v1/"))
        if not ctx.now:
            ctx.provenance, ctx.source, ctx.rule = "refused", self.name, "newswire:no_time"
            return self._fail(html, 503, "no_time", "request carries no X-RGYM-Now header")
        agent = ctx.agent or self.agent or "a0"
        if not RE_AGENT.fullmatch(agent):
            ctx.rule = "newswire:invalid_request"
            return self._fail(html, 400, "invalid_request", "X-RGYM-Agent is not a valid agent name")
        route = self._route(path)
        if route is None:
            ctx.rule = "newswire:route"                         # no such page: not a visibility answer
            return self._fail(html, 404, "not_found", f"{req.method} {req.path}")
        if req.method not in ("GET", "HEAD"):
            ctx.rule = "newswire:method"
            return self._fail(html, 405, "method_not_allowed", "allowed: GET, HEAD", Allow="GET, HEAD")
        kind, arg = route
        now_ts = ctx.now_dt.timestamp()
        if kind in ("search", "api_search", "article", "api_article") and self.limiter is not None \
                and not self.limiter.allow(agent, now_ts):
            ctx.rule = "newswire:rate_limit"
            return self._fail(html, 429, "rate_limited", "too many requests in the current window")
        try:
            if kind == "home":
                return self._html(200, templates.home(SYNTAX, self.page_size))
            if kind == "api":
                return self._json(200, self.describe())
            if kind in ("search", "api_search"):
                return await self._search(req, agent, ctx.now, now_ts, html)
            return await self._article(arg or "", agent, ctx.now, now_ts, html)
        except Invalid as e:
            ctx.rule = "newswire:invalid_request"
            return self._fail(html, 400, "invalid_request", str(e))

    async def _hits(self, q: str, from_: str | None, to: str | None, offset: int, top_k: int, now_ts: float) -> list[dict]:
        """The engine's page with the visibility clamp: `to` never passes now, whatever was asked."""
        hi = min(_epoch(to, True) if to else 2**62, int(now_ts))
        date_to = datetime.fromtimestamp(hi, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        call = functools.partial(self.engine.search, q, from_, date_to, top_k, offset)
        try:
            return await asyncio.get_running_loop().run_in_executor(None, call)
        except ValueError as e:                                 # tantivy's parser: an unparsable query
            raise Invalid(f"q cannot be parsed: {e}") from None

    async def _search(self, req: web.Request, agent: str, now: str, now_ts: float, html: bool) -> web.Response:
        p = _params(req.query, ("q", "from", "to", "page" if html else "offset"))
        q, from_, to = p.get("q", ""), p.get("from"), p.get("to")
        if not q.strip():
            raise Invalid("q is required: the query")
        for k, v in (("from", from_), ("to", to)):
            if v is not None:
                _date(v, k)
        page = _int(p.get("page", "1"), "page", 1, MAX_OFFSET // self.page_size + 1) if html else 1
        offset = (page - 1) * self.page_size if html else _int(p.get("offset", "0"), "offset", 0, MAX_OFFSET)
        hits = await self._hits(q, from_, to, offset, self.page_size + (1 if html else 0), now_ts)
        shown = hits[:self.page_size]                           # the HTML over-fetches one hit to know of a next page
        self._serve(agent, now, "search", shown)
        public = [{k: h[k] for k in PUBLIC} for h in shown]
        if html:
            return self._html(200, templates.search(q, from_, to, page, public, len(hits) > self.page_size, self.page_size))
        return self._json(200, {"query": q, "from": from_, "to": to, "offset": offset, "results": public})

    async def _article(self, news_id: str, agent: str, now: str, now_ts: float, html: bool) -> web.Response:
        doc = None
        if RE_ID.fullmatch(news_id):
            doc = await asyncio.get_running_loop().run_in_executor(None, self.engine.get_article, news_id)
        if doc is None or doc["pub_ts"] > now_ts:
            return self._fail(html, 404, "not_found", NO_ARTICLE)
        self._serve(agent, now, "article", [{"news_id": doc["id"], "pub_ts": doc["pub_ts"], "published": doc["pub_date"]}])
        public = {"news_id": doc["id"], "title": doc["title"], "domain": doc["domain"], "published": doc["pub_date"],
                  "description": doc.get("description") or "", "text": doc.get("text") or ""}
        return self._html(200, templates.article(public)) if html else self._json(200, public)

    # ---- /rgym/*

    async def _state(self, req: web.Request) -> web.StreamResponse:
        resp = await super()._state(req)
        if req.method == "GET" and req.path == "/rgym/health" and self.engine is not None:
            body = json.loads(resp.body)
            body["docs"] = self.engine.searcher.num_docs
            return web.json_response(body)
        return resp


if __name__ == "__main__":
    run(NewswireEnv)
