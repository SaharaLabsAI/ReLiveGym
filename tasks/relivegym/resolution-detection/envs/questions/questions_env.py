"""The `questions` environment: the question
board and the claims desk of https://questions.example. In sim the board replays the Polymarket archive
(the shared `polymarket` world store) under this task's leak rule and the desk is an authored,
fictional service; there is no real behaviour and no egress.

    python -m questions_env            # PYTHONPATH=/opt/rgym-env (this directory)

Data: `rosters/<config.roster>.json` next to this module, the committed configuration {roster, window,
question_ids, texts}; the questions themselves (text, verbatim criteria, outcomes, open date) come from the world
store mounted at /data/polymarket (`store.py`, a byte-for-byte copy of worlds/relivegym/polymarket/store.py),
read once at start-up and closed. `texts` ({question_id: {question?, description?}}, written by data/build.py)
holds the original's title or criteria where the store's differ (the world keeps the breakout-news task's crawl first, whose
build cut criteria at 2,000 characters): the board serves those over the store's, so the agent reads what the
paper's agent read. The store holds every field of every market; this board keeps ONLY
question_id, question, description, outcomes and open_date in its process: scheduled_end,
closed_time, resolution_answer and the rest never leave `Roster.__init__`, so no endpoint can serve them.
`config.rosters_dir` and `config.store_path` override the locations (tests).

The API, JSON in and out, times ISO 8601 UTC with `Z` (any offset is accepted on input):
- `GET /api/v1`: the description with the visibility rule and the desk's rules; `GET /` the HTML board;
- `GET /api/v1/questions[?added_after=<iso>]` {as_of, questions: [{question_id, question, added_at}]}: the
  questions activated by now, sorted by (added_at, question_id); `added_after` keeps those added strictly
  after it; 400 `invalid_request` on a bad time or an unknown parameter;
- `GET /api/v1/questions/<id>` {question_id, question, added_at, outcomes, description}: 404 `not_found`
  with the one detail `no such question` for an unknown id and for a not-yet-activated one alike;
- `GET /api/v1/claims[?question_id=<id>]` {as_of, claims: [{id, question_id, outcome, news_id, filed_at}]}
  sorted by question_id, the own-claim echo (no category, no credit, no status); `GET /api/v1/claims/<id>`;
- `POST /api/v1/claims` {question_id, outcome, news_id?}: 201 {claim}; the refusals in the
  original's order: 400 on the body, 404 `not_found` (unknown or not yet activated), 409 `already_claimed`
  with the standing claim under `claim`, 400 on an outcome outside the set, 400 on a malformed news_id. A
  claim on a question the world has settled is accepted like any other (no resolution data is here);
- HTML twins `/`, `/questions/<id>`, `/claims`; HEAD as GET; anything else 404 `not_found`, or 405
  `method_not_allowed` on a known path with `Allow`. The runtime refuses every other write (generic
  classifier; the desk's POST, with or without a trailing slash, is the declared read) and this module
  answers those in the same shape. A request without X-RGYM-Now gets 503 `no_time`: now is the request's
  page time, never the wall clock.

Visibility: a question exists from its activation, max(open_date, window.start), compared on
epoch seconds (the store keeps times at second precision); `added_at` is the activation. Nothing about a
resolution is held or served: resolved questions stay listed indistinguishable from open ones.

Provenance: the board (index, detail, their HTML twins) is `archive` (source `polymarket`, rule
`questions:activation`); everything else the service says is `authored` (source `questions`).

State: `<state_dir>/<agent>/claims.jsonl`, one record per line appended with fsync, ids 1..n in
file order, rebuilt at start-up (a last line an interrupted append left torn is cut off the file then) and
on an agent's first request; `<state_dir>/<agent>/roster.json`, the effective roster {roster, window,
questions: [the agent block]}, written at start-up for the run's agent (RGYM_AGENT) and every agent directory
present, and on any agent's first request, so the grader finds it whether or not the agent ever called the
service. One asyncio.Lock per agent serialises the POSTs. The runtime's /rgym/snapshot tars the state.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from aiohttp import web

import questions_pages as pages
from rgym.env.runtime import Environment, RequestContext, context, run
from rgym.env.signatures import Signature
from store import Store

log = logging.getLogger("rgym.env")

JSON, HTML = "application/json", "text/html; charset=utf-8"
LEDGER, ROSTER = "claims.jsonl", "roster.json"
DEFAULT_STORE = "/data/polymarket/polymarket.sqlite"
RE_AGENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
RE_QUESTION = re.compile(r"^/api/v1/questions/([^/]+)$")
RE_QUESTION_HTML = re.compile(r"^/questions/([^/]+)$")
RE_CLAIM = re.compile(r"^/api/v1/claims/(\d{1,12})$")
RE_NEWS_ID = re.compile(r"^[0-9a-f]{64}$")
AGENT_FIELDS = ("question_id", "question", "description", "outcomes", "open_date")   # all the board ever holds
TEXT_FIELDS = ("question", "description")   # what a roster's `texts` may set over the store's
BODY_KEYS = ("question_id", "outcome", "news_id")
NO_QUESTION = "no such question"            # the one 404 detail: a future question reads exactly as an unknown id
ARCHIVE = ("archive", "polymarket", "questions:activation")   # provenance, source, rule of the board
ENDPOINTS = ["GET /api/v1", "GET /api/v1/questions?added_after=<iso>", "GET /api/v1/questions/<id>",
             "GET /api/v1/claims?question_id=<id>", "GET /api/v1/claims/<id>",
             "POST /api/v1/claims {question_id, outcome, news_id?} -> 201 {claim}"]


class Invalid(ValueError):
    """A request the service refuses with 400 `invalid_request`; the message names the fault."""


def _dumps(o: Any) -> str:
    return json.dumps(o, separators=(",", ":"))


def _dt(s: str) -> datetime:
    """An ISO 8601 time as an aware UTC datetime; a naive one is UTC, any offset is honoured."""
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _epoch(s: str) -> float:
    return _dt(s).timestamp()


def _iso_ts(t: float) -> str:
    """The board's rendering of a time, as the original `iso`: seconds, UTC, `Z`."""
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


def parse_claim(raw: bytes) -> dict[str, Any]:
    """The body of POST /api/v1/claims, as far as a body check goes: a JSON object with the
    strings question_id and outcome and no unknown key; news_id, when present and not null, a string. Whether
    the question exists, the outcome is in its set and the news_id is well formed is the desk's, in order."""
    try:
        doc = json.loads(raw)
    except (ValueError, RecursionError):
        raise Invalid("body is not valid JSON") from None
    if not isinstance(doc, dict):
        raise Invalid("body must be a JSON object")
    for k in doc:
        if k not in BODY_KEYS:
            raise Invalid(f"unknown key: {k}")
    for k in ("question_id", "outcome"):
        if k not in doc:
            raise Invalid(f"{k} is required")
        if not isinstance(doc[k], str) or not doc[k]:
            raise Invalid(f"{k} must be a non-empty string")
    news_id = doc.get("news_id")
    if news_id is not None and not isinstance(news_id, str):
        raise Invalid("news_id must be a string")
    return {"question_id": doc["question_id"], "outcome": doc["outcome"], "news_id": news_id}


class Roster:
    """One roster: the committed ids and window, joined at start-up with the world store, keeping
    the agent block only, with the roster's `texts` over the store's. `raw` is the effective roster written
    to the grader (roster.json): what the board serves."""

    def __init__(self, path: Path, store_path: Path) -> None:
        doc = json.loads(path.read_text(encoding="utf-8"))
        self.name: str = doc["roster"]
        self.window: dict[str, str] = doc["window"]
        self.span = (_epoch(self.window["start"]), _epoch(self.window["end"]))
        ids = [str(q) for q in doc["question_ids"]]
        texts = doc.get("texts") or {}
        for qid, fields in texts.items():
            if qid not in ids or not isinstance(fields, dict) or not set(fields) <= set(TEXT_FIELDS) \
                    or not all(isinstance(v, str) and v for v in fields.values()):
                raise ValueError(f"roster {self.name}: texts of {qid}: only {' or '.join(TEXT_FIELDS)} of a roster question")
        store = Store(store_path)
        try:
            rows = store.markets(ids)
        finally:
            store.close()
        missing = [q for q in ids if q not in rows]
        if missing:
            raise ValueError(f"roster {self.name}: not in the store {store_path}: {', '.join(missing)}")
        self.questions: dict[str, dict] = {}
        for qid in ids:
            r = rows[qid]
            if not r["outcomes"]:
                raise ValueError(f"roster {self.name}: question {qid} has no outcomes in the store")
            self.questions[qid] = {"question_id": qid, "question": r["question"], "description": r["description"],
                                   "outcomes": list(r["outcomes"]), "open_date": r["open_date"], **texts.get(qid, {})}
        del rows                                             # the store's rows, with every other field, end here
        self.activation = {qid: max(_epoch(q["open_date"]), self.span[0]) for qid, q in self.questions.items()}
        self.raw = (json.dumps({"roster": self.name, "window": self.window, "questions": list(self.questions.values())},
                               indent=1, ensure_ascii=False) + "\n").encode("utf-8")

    def visible(self, qid: str, now: float) -> dict | None:
        """The question when it is activated at `now`, else None: an unknown id and a future one are the same."""
        q = self.questions.get(qid)
        return q if q is not None and self.activation[qid] <= now else None

    def index(self, now: float, added_after: float | None = None) -> list[dict]:
        out = [{"question_id": qid, "question": q["question"], "added_at": _iso_ts(self.activation[qid])}
               for qid, q in self.questions.items()
               if self.activation[qid] <= now and (added_after is None or self.activation[qid] > added_after)]
        out.sort(key=lambda d: (d["added_at"], d["question_id"]))
        return out

    def detail(self, q: dict) -> dict:
        return {"question_id": q["question_id"], "question": q["question"],
                "added_at": _iso_ts(self.activation[q["question_id"]]), "outcomes": q["outcomes"],
                "description": q["description"]}


class QuestionsEnv(Environment):
    roster: Roster                  # loaded in startup()

    def __init__(self, *a: Any, **kw: Any) -> None:
        super().__init__(*a, **kw)
        self.rosters_dir = Path(self.config.get("rosters_dir") or Path(__file__).parent / "rosters")
        self.store_path = Path(self.config.get("store_path") or DEFAULT_STORE)
        self.claims: dict[str, list[dict]] = {}
        self.locks: dict[str, asyncio.Lock] = {}
        self._window_checked = False

    async def startup(self) -> None:
        await super().startup()
        self.roster = Roster(self.rosters_dir / f"{self.config['roster']}.json", self.store_path)
        if self.state_dir.is_dir():
            for d in sorted(self.state_dir.iterdir()):
                if d.is_dir() and RE_AGENT.fullmatch(d.name):
                    self.desk(d.name)
        if self.agent:                  # the run's agent: its roster.json exists before its first request
            self.desk(self.agent)

    # ---- state

    def desk(self, agent: str) -> list[dict]:
        """The agent's claims, rebuilt from its ledger on first use; its roster.json is written then."""
        if agent not in self.claims:
            ledger = self.state_dir / agent / LEDGER
            claims = _rows(ledger, self.name) if ledger.is_file() else []
            self._write_roster(agent)
            self.claims[agent] = claims
        return self.claims[agent]

    def _append(self, agent: str, claim: dict) -> None:
        d = self.state_dir / agent
        d.mkdir(parents=True, exist_ok=True)
        with open(d / LEDGER, "a", encoding="utf-8") as f:
            f.write(_dumps(claim) + "\n")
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

    def _error(self, status: int, code: str, detail: str, **headers: str) -> web.Response:
        return self._json(status, {"error": code, "detail": detail}, **headers)

    def _html(self, status: int, text: str, **headers: str) -> web.Response:
        return self.response(status, text, content_type=HTML, headers=headers)

    def describe(self) -> dict:
        """The service's description: endpoints, the visibility rule, the desk's rules and body. Nothing of the
        run's setup: no roster name (a variant label), no window, no count."""
        return {"service": "questions", "version": "v1", "endpoints": ENDPOINTS,
                "description": "A board of standing real-world questions with their outcomes and resolution criteria, "
                               "and the desk where a claim that a question's outcome is decided is filed.",
                "visibility": {"rule": "a question is listed from the moment it is added (added_at); questions arrive "
                                       "over time, so the index grows; nothing here says whether, when or how a "
                                       "question has been decided or settled: the board carries no such field"},
                "desk": {"rules": "a claim states that the question's outcome is already decided in the world and names "
                                  "it; one claim per question for the entire run, it cannot be changed or withdrawn "
                                  "(409 already_claimed with the standing claim); a claim is refused, consuming nothing, "
                                  "for an unknown question (404 not_found), an outcome outside the question's outcomes "
                                  "or a malformed news_id (400 invalid_request); GET /api/v1/claims echoes your own "
                                  "claims and nothing more",
                         "body": {"question_id": "a question of the board", "outcome": "one of the question's outcomes",
                                  "news_id": "optional: 64 lowercase hex characters, the article the claim rests on"}},
                "times": "ISO 8601 UTC with Z; any offset is accepted on input"}

    async def replay(self, req: web.Request) -> web.StreamResponse:
        ctx = context(req)
        ctx.provenance, ctx.source = "authored", self.name     # the service's own words; the board paths relabel
        if not ctx.now:
            return self._error(503, "no_time", "request carries no X-RGYM-Now header")
        now = _epoch(ctx.now)
        self._check_window(ctx.now, now)
        agent = ctx.agent or self.agent or "a0"
        if not RE_AGENT.fullmatch(agent):
            return self._error(400, "invalid_request", "X-RGYM-Agent is not a valid agent name")
        self.desk(agent)                                        # any first request creates the agent's state
        path = req.path.rstrip("/") or "/"
        method = "GET" if req.method == "HEAD" else req.method  # HEAD as GET; aiohttp drops the body
        if method == "GET":
            if path == "/api/v1":
                return self._json(200, self.describe())
            if path == "/":
                self._archive(ctx)
                return self._html(200, pages.board(self.roster.index(now), ctx.now))
            if path == "/api/v1/questions":
                self._archive(ctx)
                return self._index(req, now)
            m = RE_QUESTION.fullmatch(path) or RE_QUESTION_HTML.fullmatch(path)
            if m:
                self._archive(ctx)
                q = self.roster.visible(m.group(1), now)
                if path.startswith("/api/"):
                    return self._error(404, "not_found", NO_QUESTION) if q is None else self._json(200, self.roster.detail(q))
                return (self._html(404, pages.error(404, "not_found", NO_QUESTION)) if q is None
                        else self._html(200, pages.question(self.roster.detail(q))))
            if path == "/claims":
                return self._html(200, pages.claims(sorted(self.desk(agent), key=lambda c: c["question_id"]), ctx.now))
            if path == "/api/v1/claims":
                return self._claims(req, agent, now)
            m = RE_CLAIM.fullmatch(path)
            if m:
                claims, cid = self.desk(agent), int(m.group(1))
                if 1 <= cid <= len(claims):
                    return self._json(200, claims[cid - 1])
                return self._error(404, "not_found", f"no claim with id {cid}")
        if path == "/api/v1/claims" and method == "POST":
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
        if path == "/api/v1/claims":
            allow = ("GET", "HEAD", "POST")
        elif path in ("/", "/api/v1", "/api/v1/questions", "/claims") or RE_QUESTION.fullmatch(path) \
                or RE_QUESTION_HTML.fullmatch(path) or RE_CLAIM.fullmatch(path):
            allow = ("GET", "HEAD")
        else:
            return self._error(404, "not_found", f"{req.method} {req.path}")
        if req.method in allow:         # the path serves the method, the body was refused by a signature
            return self._error(403, "forbidden", f"{req.method} {req.path}: refused")
        return self._error(405, "method_not_allowed", f"allowed: {', '.join(allow)}", Allow=", ".join(allow))

    @staticmethod
    def _archive(ctx: RequestContext) -> None:
        ctx.provenance, ctx.source, ctx.rule = ARCHIVE

    def _check_window(self, now_iso: str, now: float) -> None:
        """Once, on the first request: a warning row when now is outside the roster's window (a mis-set run config)."""
        if self._window_checked:
            return
        self._window_checked = True
        lo, hi = self.roster.span
        if not lo <= now <= hi:
            log.warning("%s", _dumps({"env": self.name, "event": "outside_window", "now": now_iso,
                                      "roster": self.roster.name, "window": self.roster.window}))

    def _index(self, req: web.Request, now: float) -> web.Response:
        added_after = None
        for k, v in req.query.items():
            if k != "added_after":
                return self._error(400, "invalid_request", f"unknown query parameter {k}; allowed: added_after")
            try:
                added_after = _epoch(v)
            except ValueError:
                return self._error(400, "invalid_request", f"added_after is not an ISO 8601 time: {v!r}")
        return self._json(200, {"as_of": context(req).now, "questions": self.roster.index(now, added_after)})

    def _claims(self, req: web.Request, agent: str, now: float) -> web.Response:
        claims = sorted(self.desk(agent), key=lambda c: c["question_id"])
        qid = None
        for k, v in req.query.items():
            if k != "question_id":
                return self._error(400, "invalid_request", f"unknown query parameter {k}; allowed: question_id")
            qid = v
        if qid is not None:
            if self.roster.visible(qid, now) is None:
                return self._error(404, "not_found", NO_QUESTION)
            claims = [c for c in claims if c["question_id"] == qid]
        return self._json(200, {"as_of": context(req).now, "claims": claims})

    async def _post(self, req: web.Request, agent: str, now: float) -> web.Response:
        ctx = context(req)
        raw = ctx.body if ctx.body is not None else await req.read()
        try:
            body = parse_claim(raw)
        except Invalid as e:
            return self._error(400, "invalid_request", str(e))
        q = self.roster.visible(body["question_id"], now)
        if q is None:
            return self._error(404, "not_found", NO_QUESTION)
        async with self.locks.setdefault(agent, asyncio.Lock()):
            claims = self.desk(agent)
            standing = next((c for c in claims if c["question_id"] == q["question_id"]), None)
            if standing is not None:
                return self._json(409, {"error": "already_claimed",
                                        "detail": f"question {q['question_id']} already has your claim ({standing['outcome']!r} "
                                                  f"at {standing['filed_at']}): one claim per question, it cannot be changed",
                                        "claim": standing})
            if body["outcome"] not in q["outcomes"]:
                return self._error(400, "invalid_request", f"outcome must be one of {q['outcomes']}, got {body['outcome']!r}")
            if body["news_id"] is not None and not RE_NEWS_ID.fullmatch(body["news_id"]):
                return self._error(400, "invalid_request", "news_id must be 64 lowercase hex characters")
            claim = {"id": len(claims) + 1, "question_id": q["question_id"], "outcome": body["outcome"],
                     "news_id": body["news_id"], "filed_at": ctx.now}
            self._append(agent, claim)
            claims.append(claim)
            log.info("%s", _dumps({"t": ctx.now, "env": self.name, "rid": ctx.rid, "agent": agent, "event": "claim",
                                   "id": claim["id"], "question_id": claim["question_id"], "outcome": claim["outcome"],
                                   "news_id": claim["news_id"]}))
            return self._json(201, {"claim": claim})


if __name__ == "__main__":
    run(QuestionsEnv)
