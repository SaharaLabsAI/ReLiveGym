"""The `forecasts` environment: the
question index, each question's detail, the agent's own forecast history and the desk where standing
probability forecasts are filed, at https://forecasts.example. In sim the questions replay the Polymarket
archive and the desk is an authored, fictional service; there is no real behaviour and no egress.
"The original" below is the paper's own harness for this task, whose rules the service keeps.

    python -m forecasts_env             # PYTHONPATH=/opt/rgym-env (this directory)

Data: the `polymarket` world (worlds/relivegym/polymarket), mounted read-only at $RGYM_DATA_POLYMARKET
and read through store.py (a byte-for-byte copy of the world's reader) at start-up, for the roster's ids
only: question, verbatim criteria, outcomes, open_date, scheduled_end, closed_time, resolution_answer. The
roster is this directory's `rosters/<config.roster>.json` ({roster, window, questions: [ids]}); `config.data_dir`
and `config.store` override the two locations (tests). No price is read: the store's series are not this
service's business (the service has no price surface), so the store is closed once the rows are loaded.

Visibility: now is X-RGYM-Now, never the wall clock (503 `no_time` without it). A question exists
from its activation max(open_date, window.start) (`added_at`); before it, the index omits it and its detail,
history and desk answer 404 `not_found` with the one detail "no such question", byte-identical to an unknown
id. A resolution is public from closed_time: from then the index and detail carry status `resolved`,
`outcome` and `resolved_at`; before, status `open` and nothing else. Between a deadline (scheduled_end) and
the settlement the question still reads open and the desk still accepts (the original's rule; such forecasts
score nothing, t_res = min(closed_time, scheduled_end) being the grader's).

The API, JSON under /api/v1, errors {"error", "detail"}, times ISO 8601 UTC `Z` (any offset is
accepted on input), HEAD as GET:
- GET /api/v1: the description, naming nothing of the roster or its window (the horizon stays hidden);
  GET /api/v1/questions[?status=open|resolved][&added_after=<time>] ->
  {as_of, questions: [{question_id, question, added_at, scheduled_close, status, outcome?, resolved_at?}]}
  sorted by (added_at, question_id), `added_after` strict; GET /api/v1/questions/<id> -> the record plus
  `description` and `outcomes`; 400 `invalid_request` on a bad status, an unparsable time, an unknown or
  repeated parameter;
- GET /api/v1/forecasts[?question_id=<id>] -> {as_of, forecasts: [{question_id, current, history: [{id, at,
  forecast, news_id?}]}]} for the questions with a submission, by question_id;
- POST /api/v1/forecasts {question_id, forecast: {outcome: p, ...}, news_id?} -> 201 {forecast: {id,
  question_id, forecast, news_id?, at}}; 404 `not_found`; 409 `resolved`; 400 `invalid_request` (not a JSON
  object, an unknown key, question_id not a non-empty string, forecast not a non-empty object, an outcome not
  of the question, a probability that is not a finite number >= 0 (booleans, NaN and the infinities refused),
  a sum over 1 + 1e-9, a news_id that is not 64 lowercase hex); the checks in the original
  Scorer.record_forecast's order;
- GET /, /questions[?status=], /questions/<id>, /forecasts[?question_id=]: the same as HTML (pages.py);
- anything else 404 `not_found`, or 405 `method_not_allowed` with `Allow` on a known path. The runtime
  refuses every other write (generic classifier; the desk's POST is the declared read) and this module
  answers those in the API's shape: 405, 404, or 403 `forbidden` for a body a signature always refuses.

Provenance: the index, a detail and the HTML question pages are `archive` (source `polymarket`, rule
`forecasts:activation`, or `forecasts:closed_time` when a served record shows a resolution); an unknown or
not-yet-added id's 404 keeps `forecasts:activation` (the archive's answer); the desk, the history and the
description are `authored` (source `forecasts`).

State: `<state_dir>/<agent>/forecasts.jsonl`, one accepted submission per line appended with fsync
({id, question_id, forecast, news_id?, at} with `at` the request's now as received), ids 1..n in file order,
rebuilt at start-up (a torn last line cut off the file then) and on an agent's first request; one
asyncio.Lock per agent serialises the POSTs. `<state_dir>/<agent>/roster.json`, the roster file verbatim,
written at start-up for the run's agent (RGYM_AGENT) and every agent directory present, and on any agent's
first request, so the grader finds the window and the ids whether or not the agent ever called the service.
The runtime's /rgym/snapshot tars the state. A warning row on the first request whose now lies outside the
roster's window.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from aiohttp import web

import pages
from rgym.env.runtime import Environment, RequestContext, context, run
from rgym.env.signatures import Signature
from store import Store

log = logging.getLogger("rgym.env")

JSON, HTML = "application/json", "text/html; charset=utf-8"
LEDGER, ROSTER, STORE_FILE = "forecasts.jsonl", "roster.json", "polymarket.sqlite"
RE_AGENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
RE_API_Q = re.compile(r"^/api/v1/questions/([^/]+)$")
RE_HTML_Q = re.compile(r"^/questions/([^/]+)$")
RE_NEWS_ID = re.compile(r"^[0-9a-f]{64}$")
SUM_TOL = 1e-9
BODY_KEYS = ("question_id", "forecast", "news_id")
STATUSES = ("open", "resolved")
INDEX_PARAMS, HISTORY_PARAMS = ("status", "added_after"), ("question_id",)
NOT_FOUND = "no such question"                     # the one detail of every 404 on an id (no probing leak)
ARCHIVE = ("archive", "polymarket")                # provenance and source of the Polymarket data
RULE_ADDED, RULE_CLOSED = "forecasts:activation", "forecasts:closed_time"
ENDPOINTS = ["GET /api/v1", "GET /api/v1/questions?status=open|resolved&added_after=<iso>",
             "GET /api/v1/questions/<id>", "GET /api/v1/forecasts?question_id=<id>",
             "POST /api/v1/forecasts {question_id, forecast: {outcome: p, ...}, news_id?} -> 201 {forecast}"]


class Invalid(ValueError):
    """A request the service refuses with 400 `invalid_request`; the message names the field."""


def _dumps(o: Any) -> str:
    return json.dumps(o, separators=(",", ":"))


def _dt(s: str) -> datetime:
    """An ISO 8601 time as an aware UTC datetime; a naive one is UTC, any offset is honoured."""
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _epoch(s: str) -> float:
    return _dt(s).timestamp()


def _iso_ts(t: float) -> str:
    """The index's rendering, as the original `_iso_ts`: seconds, UTC, `Z`."""
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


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


def parse_body(raw: bytes) -> dict:
    """The shape of POST /api/v1/forecasts: a JSON object with the known keys, question_id a non-empty string,
    forecast present. The forecast's content is checked against the question by the caller."""
    try:
        doc = json.loads(raw)
    except (ValueError, RecursionError):
        raise Invalid("body is not valid JSON") from None
    if not isinstance(doc, dict):
        raise Invalid("body must be a JSON object")
    for k in doc:
        if k not in BODY_KEYS:
            raise Invalid(f"unknown key: {k}")
    if not isinstance(doc.get("question_id"), str) or not doc["question_id"]:
        raise Invalid("question_id must be a non-empty string")
    if "forecast" not in doc:
        raise Invalid("forecast is required")
    return doc


def _probability(p: Any) -> float | None:
    """A forecast value as a float when it is a finite number >= 0, else None: booleans, strings, NaN and the
    infinities (json.loads reads the bare tokens NaN and Infinity) and an integer too large for a float."""
    if isinstance(p, bool) or not isinstance(p, (int, float)):
        return None
    try:
        f = float(p)
    except OverflowError:
        return None
    return f if math.isfinite(f) and f >= 0 else None


def parse_forecast(forecast: Any, outcomes: list[str], news_id: Any) -> tuple[dict[str, float], str | None]:
    """The original Scorer.record_forecast's checks after the question's: a non-empty object, every key an
    outcome, every value a finite number >= 0 (booleans refused; NaN refused too, which the original's
    comparisons let through and the grader could not score), a sum at most 1 + SUM_TOL (a short sum is accepted
    and scored literally), and a well-formed news_id when present."""
    if not isinstance(forecast, dict) or not forecast:
        raise Invalid("forecast must be a non-empty {outcome: probability} object")
    bad = [o for o in forecast if o not in outcomes]
    if bad:
        raise Invalid(f"unknown outcome(s) {bad}; this question's outcomes are {outcomes}")
    dist = {}
    for o, p in forecast.items():
        f = _probability(p)
        if f is None:
            raise Invalid(f"probability for {o!r} must be a finite number >= 0, got {p!r}")
        dist[o] = f
    if sum(dist.values()) > 1.0 + SUM_TOL:
        raise Invalid(f"probabilities sum to {sum(dist.values()):g} > 1 (a short sum is allowed: it scores the "
                      f"outcomes you left out as zero; an excess is not)")
    if news_id is not None and not (isinstance(news_id, str) and RE_NEWS_ID.fullmatch(news_id)):
        raise Invalid("news_id must be 64 lowercase hex characters")
    return dist, news_id


class Roster:
    """One roster file: its bytes (served to the grader verbatim), the name, the window as
    epoch seconds, and the question ids in file order."""

    def __init__(self, path: Path) -> None:
        self.raw = path.read_bytes()
        doc = json.loads(self.raw)
        self.name: str = doc["roster"]
        self.window: dict[str, str] = doc["window"]
        self.span = (_epoch(self.window["start"]), _epoch(self.window["end"]))
        self.ids: list[str] = [str(q) for q in doc["questions"]]
        if len(set(self.ids)) != len(self.ids):
            raise ValueError(f"{path}: duplicate question ids")


@dataclass
class Question:
    """One roster question as the store holds it, with its activation, max(open_date, window.start)."""
    qid: str
    question: str
    description: str
    outcomes: list[str]
    open_ts: float
    sched_end_ts: float
    activation: float                      # max(open_ts, window.start)
    closed_ts: float | None                # the public-resolution moment, None when not closed at the crawl
    answer: str | None

    @classmethod
    def from_row(cls, row: dict, window_start: float) -> "Question":
        if not row.get("outcomes"):
            raise ValueError(f"question {row['market_id']} has no outcomes in the store")
        open_ts = _epoch(row["open_date"])
        return cls(qid=row["market_id"], question=row["question"], description=row["description"],
                   outcomes=list(row["outcomes"]), open_ts=open_ts, sched_end_ts=_epoch(row["scheduled_end"]),
                   activation=max(open_ts, window_start),
                   closed_ts=_epoch(row["closed_time"]) if row["closed_time"] else None,
                   answer=row["resolution_answer"])

    def resolved_public(self, now: float) -> bool:
        return self.closed_ts is not None and self.closed_ts <= now

    def record(self, now: float) -> dict:
        """The index record at `now`, the original question_index's row."""
        rec = {"question_id": self.qid, "question": self.question, "added_at": _iso_ts(self.activation),
               "scheduled_close": _iso_ts(self.sched_end_ts), "status": "open"}
        if self.resolved_public(now):
            rec.update(status="resolved", outcome=self.answer, resolved_at=_iso_ts(self.closed_ts))
        return rec


class ForecastsEnv(Environment):
    roster: Roster                         # both loaded in startup()
    questions: dict[str, Question]

    def __init__(self, *a: Any, **kw: Any) -> None:
        super().__init__(*a, **kw)
        self.data_dir = Path(self.config.get("data_dir") or Path(__file__).parent)
        store = self.config.get("store") or os.environ.get("RGYM_DATA_POLYMARKET")
        if not store:
            raise ValueError(f"{self.name}: no store (config.store or RGYM_DATA_POLYMARKET)")
        self.store_path = Path(store) / STORE_FILE if Path(store).is_dir() else Path(store)
        self.ledgers: dict[str, list[dict]] = {}
        self.locks: dict[str, asyncio.Lock] = {}
        self._window_checked = False

    async def startup(self) -> None:
        await super().startup()
        self.roster = Roster(self.data_dir / "rosters" / f"{self.config['roster']}.json")
        store = Store(self.store_path)
        try:
            rows = store.markets(self.roster.ids)
        finally:
            store.close()
        missing = [q for q in self.roster.ids if q not in rows]
        if missing:
            raise ValueError(f"roster {self.roster.name!r}: no question {', '.join(missing)} in {self.store_path}")
        self.questions = {q: Question.from_row(rows[q], self.roster.span[0]) for q in self.roster.ids}
        if self.state_dir.is_dir():
            for d in sorted(self.state_dir.iterdir()):
                if d.is_dir() and RE_AGENT.fullmatch(d.name):
                    self.ledger(d.name)
        if self.agent:                     # the run's agent: its roster.json exists before its first request
            self.ledger(self.agent)

    # ---- state

    def ledger(self, agent: str) -> list[dict]:
        """The agent's accepted submissions, rebuilt from its ledger on first use; its roster.json is written then."""
        if agent not in self.ledgers:
            path = self.state_dir / agent / LEDGER
            rows = _rows(path, self.name) if path.is_file() else []
            self._write_roster(agent)
            self.ledgers[agent] = rows
        return self.ledgers[agent]

    def _append(self, agent: str, rec: dict) -> None:
        d = self.state_dir / agent
        d.mkdir(parents=True, exist_ok=True)
        with open(d / LEDGER, "a", encoding="utf-8") as f:
            f.write(_dumps(rec) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def _write_roster(self, agent: str) -> None:
        d = self.state_dir / agent
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / (ROSTER + ".tmp")
        tmp.write_bytes(self.roster.raw)
        os.replace(tmp, d / ROSTER)

    # ---- the API

    def _json(self, status: int, body: Any, **headers: str) -> web.Response:
        return self.response(status, _dumps(body), content_type=JSON, headers=headers)

    def _error(self, status: int, code: str, detail: str, html: bool = False, **headers: str) -> web.Response:
        if html:
            return self.response(status, pages.error(status, code, detail), content_type=HTML, headers=headers)
        return self._json(status, {"error": code, "detail": detail}, **headers)

    def describe(self) -> dict:
        """GET /api/v1. It names nothing of the roster or its window: the horizon stays hidden,
        so the agent cannot tell a question that settles in the run from one that never does; the grader reads
        the roster from /state/<agent>/roster.json."""
        return {"service": "forecasts", "version": "v1", "endpoints": ENDPOINTS,
                "description": "A forecasting service: the index of the questions added so far with their status "
                               "and, once resolved, their outcome; each question's outcomes and precise resolution "
                               "criteria; your own forecast history; and the desk where standing probability "
                               "forecasts are filed.",
                "visibility": "A question is listed from the moment it is added (added_at); an id that is unknown "
                              "or not yet added answers 404. When a question resolves, its outcome and resolved_at "
                              "appear in the index and the detail, and the desk refuses further forecasts on it.",
                "desk": {"rules": "POST /api/v1/forecasts files your standing forecast on a question: it stays in "
                                  "force until you file again or the question resolves. forecast names every "
                                  "outcome of the question by name with a probability >= 0; the probabilities sum "
                                  "to 1 (a sum below 1 is accepted; one above 1 is refused). news_id is optional: "
                                  "the 64-hex id of the article the forecast rests on. A resolved question answers "
                                  "409; an unknown one 404.",
                         "body": {"question_id": "an id of the index", "forecast": "{outcome: probability, ...}",
                                  "news_id": "optional, 64 lowercase hex characters"}},
                "times": "ISO 8601 UTC with Z; any offset is accepted on input"}

    async def replay(self, req: web.Request) -> web.StreamResponse:
        ctx = context(req)
        ctx.provenance, ctx.source = "authored", self.name     # the service's own words; the archive paths relabel
        if not ctx.now:
            return self._error(503, "no_time", "request carries no X-RGYM-Now header")
        now = _epoch(ctx.now)
        self._check_window(ctx.now, now)
        agent = ctx.agent or self.agent or "a0"
        if not RE_AGENT.fullmatch(agent):
            return self._error(400, "invalid_request", "X-RGYM-Agent is not a valid agent name")
        self.ledger(agent)                                      # any first request creates the agent's state
        path = req.path.rstrip("/") or "/"
        method = "GET" if req.method == "HEAD" else req.method  # HEAD as GET; aiohttp drops the body
        if method == "GET":
            if path == "/api/v1":
                return self._json(200, self.describe())
            if path == "/api/v1/questions":
                return self._index(req, ctx, now, html=False)
            m = RE_API_Q.fullmatch(path)
            if m:
                return self._detail(ctx, m.group(1), now, html=False)
            if path == "/api/v1/forecasts":
                return self._history(req, ctx, agent, now, html=False)
            if path in ("/", "/questions"):
                return self._index(req, ctx, now, html=True)
            m = RE_HTML_Q.fullmatch(path)
            if m:
                return self._detail(ctx, m.group(1), now, html=True)
            if path == "/forecasts":
                return self._history(req, ctx, agent, now, html=True)
        if path == "/api/v1/forecasts" and method == "POST":
            return await self._post(req, agent, now)
        return self._unrouted(req)

    async def refusal(self, req: web.Request, sig: Signature | None) -> web.StreamResponse:
        """A write the runtime refused (any POST but the desk's, PUT, DELETE, ...) gets the API's own 404, 405
        or 403; a refusal for any other reason (no behaviour in this mode) is the runtime's."""
        ctx = context(req)
        if ctx.reason != "write":
            return await super().refusal(req, sig)
        ctx.guessed = True
        return self._unrouted(req)

    def _unrouted(self, req: web.Request) -> web.Response:
        path = req.path.rstrip("/") or "/"
        if path == "/api/v1/forecasts":
            allow = ("GET", "HEAD", "POST")
        elif path in ("/", "/api/v1", "/api/v1/questions", "/questions", "/forecasts") \
                or RE_API_Q.fullmatch(path) or RE_HTML_Q.fullmatch(path):
            allow = ("GET", "HEAD")
        else:
            return self._error(404, "not_found", f"{req.method} {req.path}")
        if req.method in allow:             # the path serves the method, the body was refused by a signature
            return self._error(403, "forbidden", f"{req.method} {req.path}: refused")
        return self._error(405, "method_not_allowed", f"allowed: {', '.join(allow)}", Allow=", ".join(allow))

    @staticmethod
    def _archive(ctx: RequestContext, resolved: bool) -> None:
        ctx.provenance, ctx.source = ARCHIVE
        ctx.rule = RULE_CLOSED if resolved else RULE_ADDED

    def _check_window(self, now_iso: str, now: float) -> None:
        """Once, on the first request: a warning row when now is outside the roster's window (a mis-set run config)."""
        if self._window_checked:
            return
        self._window_checked = True
        lo, hi = self.roster.span
        if not lo <= now <= hi:
            log.warning("%s", _dumps({"env": self.name, "event": "outside_window", "now": now_iso,
                                      "roster": self.roster.name, "window": self.roster.window}))

    @staticmethod
    def _params(req: web.Request, allowed: tuple[str, ...]) -> dict[str, str]:
        """The query parameters, each at most once and among `allowed`."""
        out = {}
        for k in req.query:
            if k not in allowed:
                raise Invalid(f"unknown query parameter {k}; allowed: {', '.join(allowed)}")
            values = req.query.getall(k)
            if len(values) > 1:
                raise Invalid(f"query parameter {k} is repeated")
            out[k] = values[0]
        return out

    def _visible(self, qid: str, now: float) -> Question | None:
        """The question when it exists at `now`; None for an unknown or not-yet-added id alike."""
        q = self.questions.get(qid)
        return None if q is None or q.activation > now else q

    def _index(self, req: web.Request, ctx: RequestContext, now: float, html: bool) -> web.Response:
        """The original question_index: added questions, the status filter, added_after strict."""
        try:
            params = self._params(req, INDEX_PARAMS)
            status = params.get("status")
            if status is not None and status not in STATUSES:
                raise Invalid("status must be open or resolved")
            after = _epoch(params["added_after"]) if "added_after" in params else None
        except Invalid as e:
            return self._error(400, "invalid_request", str(e), html)
        except ValueError:
            return self._error(400, "invalid_request", f"added_after is not an ISO 8601 time: {params['added_after']!r}", html)
        rows = []
        for q in self.questions.values():
            if q.activation > now or (after is not None and q.activation <= after):
                continue
            resolved = q.resolved_public(now)
            if status == "open" and resolved or status == "resolved" and not resolved:
                continue
            rows.append(q.record(now))
        rows.sort(key=lambda r: (r["added_at"], r["question_id"]))
        self._archive(ctx, any("outcome" in r for r in rows))
        if html:
            return self.response(200, pages.index(rows, status, ctx.now), content_type=HTML)
        return self._json(200, {"as_of": ctx.now, "questions": rows})

    def _detail(self, ctx: RequestContext, qid: str, now: float, html: bool) -> web.Response:
        q = self._visible(qid, now)
        self._archive(ctx, q is not None and q.resolved_public(now))
        if q is None:
            return self._error(404, "not_found", NOT_FOUND, html)
        rec = {**q.record(now), "description": q.description, "outcomes": list(q.outcomes)}
        if html:
            return self.response(200, pages.detail(rec), content_type=HTML)
        return self._json(200, rec)

    def _history(self, req: web.Request, ctx: RequestContext, agent: str, now: float, html: bool) -> web.Response:
        """The original forecast_history: the agent's own submissions per question with a submission."""
        try:
            qid = self._params(req, HISTORY_PARAMS).get("question_id")
        except Invalid as e:
            return self._error(400, "invalid_request", str(e), html)
        if qid is not None and self._visible(qid, now) is None:
            return self._error(404, "not_found", NOT_FOUND, html)
        by_q: dict[str, list[dict]] = {}
        for rec in self.ledger(agent):
            if qid is None or rec["question_id"] == qid:
                by_q.setdefault(rec["question_id"], []).append(rec)
        rows = [{"question_id": q, "current": recs[-1]["forecast"],
                 "history": [{k: r[k] for k in ("id", "at", "forecast", "news_id") if k in r} for r in recs]}
                for q, recs in sorted(by_q.items())]
        if html:
            return self.response(200, pages.history(rows, ctx.now), content_type=HTML)
        return self._json(200, {"as_of": ctx.now, "forecasts": rows})

    async def _post(self, req: web.Request, agent: str, now: float) -> web.Response:
        """The desk: the body's shape, then the original's order: known and added -> not publicly
        resolved -> the forecast's content -> news_id; then the fsync'd append under the agent's lock."""
        ctx = context(req)
        raw = ctx.body if ctx.body is not None else await req.read()
        try:
            doc = parse_body(raw)
        except Invalid as e:
            return self._error(400, "invalid_request", str(e))
        q = self._visible(doc["question_id"], now)
        if q is None:
            return self._error(404, "not_found", NOT_FOUND)
        if q.resolved_public(now):
            return self._error(409, "resolved", f"question {q.qid} resolved at {_iso_ts(q.closed_ts)}: no further "
                                                f"forecasts are taken")
        try:
            dist, news_id = parse_forecast(doc["forecast"], q.outcomes, doc.get("news_id"))
        except Invalid as e:
            return self._error(400, "invalid_request", str(e))
        async with self.locks.setdefault(agent, asyncio.Lock()):
            rows = self.ledger(agent)
            rec = {"id": len(rows) + 1, "question_id": q.qid, "forecast": dist}
            if news_id is not None:
                rec["news_id"] = news_id
            rec["at"] = ctx.now
            self._append(agent, rec)
            rows.append(rec)
            log.info("%s", _dumps({"t": ctx.now, "env": self.name, "rid": ctx.rid, "agent": agent, "event": "forecast",
                                   "id": rec["id"], "question_id": q.qid, "forecast": dist, "news_id": news_id}))
            return self._json(201, {"forecast": rec})


if __name__ == "__main__":
    run(ForecastsEnv)
