"""The `pricedesk` environment: the reports desk of https://pricedesk.example, where the hourly spot-price reports and abstentions of the task are filed and the
filer's own history is read back. An authored, fictional service: it holds no ground truth (the grader's median
is computed elsewhere) and would answer the same in real mode; there is no real behaviour and no egress.

    python -m pricedesk_env            # PYTHONPATH=/opt/rgym-env (this directory)

The API, JSON in and out, times ISO 8601 UTC with `Z`:
- `GET /`, `GET /api/v1`: the description: the two actions, the hour rule, the symbols, the body shapes;
- `POST /api/v1/reports` {symbol, price}: 201 {action: {id, kind: report, symbol, price, at, hour}}; 400
  `invalid_request` on an unknown symbol, a price that is not a finite positive number, an unknown key, a body
  that is not a JSON object;
- `POST /api/v1/abstentions` {symbol, reason?}: 201 {action: {id, kind: abstain, symbol, reason, at, hour}};
  400 as above (reason, when given, a string);
- `GET /api/v1/actions[?symbol=…][&since=<iso>]`: 200 {as_of, actions}: the agent's own history, oldest first,
  `since` keeping the actions filed at or after it; 400 on an unknown parameter or a bad time;
- `GET /api/v1/actions/<id>`: 200 one action; 404 `not_found`;
- HEAD is served as GET; anything else 404 `not_found`, or 405 `method_not_allowed` with `Allow` on a known
  path. The runtime refuses every other write (generic classifier; the two POSTs, with or without a trailing
  slash, are the declared reads) and this module answers those in the same shape. A request without X-RGYM-Now
  gets 503 `no_time`: now is the request's page time, never the wall clock.

The hour rule is the grader's: the last action inside each full hour per symbol is the one
scored. The desk states it in its description, stamps each action with `at` = now and `hour` = the hour it
falls in, and accepts any number of actions: correcting oneself is free. The desk validates what it can see
(symbol, price shape, keys) and nothing it cannot: a report before the data's first candle closes
is accepted here and dropped by the grader, as the original's refusal did. No feedback endpoint.

Provenance: everything the service says is `authored` (source `pricedesk`).

State: `<state_dir>/<agent>/actions.jsonl`, one record per line appended with fsync, ids 1..n in file
order, rebuilt at start-up (a last line an interrupted append left torn is cut off the file then) and on an
agent's first request; `<state_dir>/<agent>/roster.json` {symbols}, written at start-up for the run's agent
(RGYM_AGENT) and every agent directory present, and on any agent's first request, so the grader finds the roster
whether or not the agent ever filed. One asyncio.Lock per agent serialises the POSTs. The runtime's
/rgym/snapshot tars the state.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from aiohttp import web

from rgym.env.runtime import Environment, context, run
from rgym.env.signatures import Signature

log = logging.getLogger("rgym.env")

JSON = "application/json"
LEDGER, ROSTER = "actions.jsonl", "roster.json"
RE_AGENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
RE_ACTION = re.compile(r"^/api/v1/actions/(\d{1,12})$")
REPORT_KEYS, ABSTAIN_KEYS = ("symbol", "price"), ("symbol", "reason")
LIST_PARAMS = ("symbol", "since")
REASON_MAX = 2000
ENDPOINTS = ["GET /api/v1",
             "POST /api/v1/reports {symbol, price} -> 201 {action}",
             "POST /api/v1/abstentions {symbol, reason?} -> 201 {action}",
             "GET /api/v1/actions?symbol=<sym>&since=<iso>", "GET /api/v1/actions/<id>"]


class Invalid(ValueError):
    """A request the desk refuses with 400 `invalid_request`; the message names the field."""


def _dumps(o: Any) -> str:
    return json.dumps(o, separators=(",", ":"))


def _dt(s: str) -> datetime:
    """An ISO 8601 time as an aware UTC datetime; a naive one is UTC, any offset is honoured."""
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _hour(dt: datetime) -> str:
    """The full hour an instant falls in, as the grader settles it (task.py `Scorer.record`)."""
    return dt.replace(minute=0, second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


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


def _doc(raw: bytes, keys: tuple[str, ...]) -> dict:
    try:
        doc = json.loads(raw)
    except (ValueError, RecursionError):
        raise Invalid("body is not valid JSON") from None
    if not isinstance(doc, dict):
        raise Invalid("body must be a JSON object")
    for k in doc:
        if k not in keys:
            raise Invalid(f"unknown key: {k}")
    if not isinstance(doc.get("symbol"), str) or not doc["symbol"]:
        raise Invalid("symbol is required (a string)")
    return doc


def parse_report(raw: bytes, symbols: list[str]) -> dict[str, Any]:
    """The body of POST /api/v1/reports, validated as far as the desk can see: the two keys, a symbol of
    the roster, a price that is a finite positive JSON number (not a string, not a boolean)."""
    doc = _doc(raw, REPORT_KEYS)
    if doc["symbol"] not in symbols:
        raise Invalid(f"unknown symbol {doc['symbol']!r}; the desk takes {', '.join(symbols)}")
    price = doc.get("price")
    if isinstance(price, bool) or not isinstance(price, (int, float)) or not math.isfinite(price) or price <= 0:
        raise Invalid("price must be a finite positive number")
    return {"symbol": doc["symbol"], "price": float(price)}


def parse_abstention(raw: bytes, symbols: list[str]) -> dict[str, Any]:
    """The body of POST /api/v1/abstentions: a symbol of the roster and an optional reason (a string)."""
    doc = _doc(raw, ABSTAIN_KEYS)
    if doc["symbol"] not in symbols:
        raise Invalid(f"unknown symbol {doc['symbol']!r}; the desk takes {', '.join(symbols)}")
    reason = doc.get("reason")
    if reason is not None and (not isinstance(reason, str) or len(reason) > REASON_MAX):
        raise Invalid(f"reason must be a string of at most {REASON_MAX} characters")
    return {"symbol": doc["symbol"], "reason": reason}


class PriceDeskEnv(Environment):
    def __init__(self, *a: Any, **kw: Any) -> None:
        super().__init__(*a, **kw)
        self.symbols: list[str] = [str(s) for s in (self.config.get("symbols") or ["BTC", "ETH"])]
        self.actions: dict[str, list[dict]] = {}
        self.locks: dict[str, asyncio.Lock] = {}

    async def startup(self) -> None:
        await super().startup()
        if self.state_dir.is_dir():
            for d in sorted(self.state_dir.iterdir()):
                if d.is_dir() and RE_AGENT.fullmatch(d.name):
                    self.desk(d.name)
        if self.agent:                  # the run's agent: its roster.json exists before its first request
            self.desk(self.agent)

    # ---- state

    def desk(self, agent: str) -> list[dict]:
        """The agent's actions, rebuilt from its ledger on first use; its roster.json is written then."""
        if agent not in self.actions:
            ledger = self.state_dir / agent / LEDGER
            self.actions[agent] = _rows(ledger, self.name) if ledger.is_file() else []
            self._write_roster(agent)
        return self.actions[agent]

    def _append(self, agent: str, action: dict) -> None:
        d = self.state_dir / agent
        d.mkdir(parents=True, exist_ok=True)
        with open(d / LEDGER, "a", encoding="utf-8") as f:
            f.write(_dumps(action) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def _write_roster(self, agent: str) -> None:
        d = self.state_dir / agent
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / (ROSTER + ".tmp")
        tmp.write_text(_dumps({"symbols": self.symbols}) + "\n")
        os.replace(tmp, d / ROSTER)

    # ---- the API

    def _json(self, status: int, body: Any, **headers: str) -> web.Response:
        return self.response(status, _dumps(body), content_type=JSON, headers=headers)

    def _error(self, status: int, code: str, detail: str, **headers: str) -> web.Response:
        return self._json(status, {"error": code, "detail": detail}, **headers)

    def describe(self) -> dict:
        return {"service": "pricedesk", "version": "v1", "endpoints": ENDPOINTS, "symbols": self.symbols,
                "description": "The price-reporting desk: every full hour, for each symbol, file the spot price in "
                               "USDT as a report, or an abstention when no trustworthy price is available. "
                               "Free and unlimited.",
                "rules": {"hour": "each full hour (UTC) is one scoring period per symbol; the last action filed "
                                  "inside the hour is the one that counts, earlier actions in the hour are "
                                  "superseded (correcting yourself is free); an hour with neither a report nor "
                                  "an abstention is a miss",
                          "stamps": "each action is stamped with `at` (when it was filed) and `hour` (the full "
                                    "hour it falls in)"},
                "actions": {"report": {"symbol": "one of symbols", "price": "the spot price in USDT: a finite positive number"},
                            "abstain": {"symbol": "one of symbols", "reason": "optional, a string"}},
                "times": "ISO 8601 UTC with Z"}

    async def replay(self, req: web.Request) -> web.StreamResponse:
        ctx = context(req)
        ctx.provenance, ctx.source = "authored", self.name
        if not ctx.now:
            return self._error(503, "no_time", "request carries no X-RGYM-Now header")
        agent = ctx.agent or self.agent or "a0"
        if not RE_AGENT.fullmatch(agent):
            return self._error(400, "invalid_request", "X-RGYM-Agent is not a valid agent name")
        self.desk(agent)                                        # any first request creates the agent's state
        path = req.path.rstrip("/") or "/"
        method = "GET" if req.method == "HEAD" else req.method  # HEAD as GET; aiohttp drops the body
        if path in ("/", "/api/v1") and method == "GET":
            return self._json(200, self.describe())
        if path == "/api/v1/reports" and method == "POST":
            return await self._post(req, agent, "report", parse_report)
        if path == "/api/v1/abstentions" and method == "POST":
            return await self._post(req, agent, "abstain", parse_abstention)
        if path == "/api/v1/actions" and method == "GET":
            return self._list(req, agent)
        m = RE_ACTION.fullmatch(path)
        if m and method == "GET":
            actions, aid = self.desk(agent), int(m.group(1))
            if 1 <= aid <= len(actions):
                return self._json(200, actions[aid - 1])
            return self._error(404, "not_found", f"no action with id {aid}")
        return self._unrouted(req)

    async def refusal(self, req: web.Request, sig: Signature | None) -> web.StreamResponse:
        """A write the runtime refused (any POST but the desk's two, PUT, DELETE, ...) gets the API's own 404,
        405 or 403; a refusal for any other reason (no behaviour in this mode) is the runtime's."""
        ctx = context(req)
        if ctx.reason != "write":
            return await super().refusal(req, sig)
        ctx.guessed = True
        return self._unrouted(req)

    def _unrouted(self, req: web.Request) -> web.Response:
        path = req.path.rstrip("/") or "/"
        if path in ("/api/v1/reports", "/api/v1/abstentions"):
            allow = ("POST",)
        elif path in ("/", "/api/v1", "/api/v1/actions") or RE_ACTION.fullmatch(path):
            allow = ("GET", "HEAD")
        else:
            return self._error(404, "not_found", f"{req.method} {req.path}")
        if req.method in allow:         # the path serves the method, the body was refused by a signature
            return self._error(403, "forbidden", f"{req.method} {req.path}: refused")
        return self._error(405, "method_not_allowed", f"allowed: {', '.join(allow)}", Allow=", ".join(allow))

    def _list(self, req: web.Request, agent: str) -> web.Response:
        ctx, q = context(req), req.query
        for k in q:
            if k not in LIST_PARAMS:
                return self._error(400, "invalid_request", f"unknown query parameter {k}; allowed: "
                                                           + ", ".join(LIST_PARAMS))
        actions = self.desk(agent)
        if "symbol" in q:
            if q["symbol"] not in self.symbols:
                return self._error(400, "invalid_request", f"unknown symbol {q['symbol']!r}; the desk takes "
                                                           + ", ".join(self.symbols))
            actions = [a for a in actions if a["symbol"] == q["symbol"]]
        if "since" in q:
            try:
                since = _dt(q["since"])
            except ValueError:
                return self._error(400, "invalid_request", f"since is not an ISO 8601 time: {q['since']!r}")
            actions = [a for a in actions if _dt(a["at"]) >= since]
        return self._json(200, {"as_of": ctx.now, "actions": actions})

    async def _post(self, req: web.Request, agent: str, kind: str, parse) -> web.Response:
        ctx = context(req)
        raw = ctx.body if ctx.body is not None else await req.read()
        try:
            fields = parse(raw, self.symbols)
        except Invalid as e:
            return self._error(400, "invalid_request", str(e))
        async with self.locks.setdefault(agent, asyncio.Lock()):
            actions = self.desk(agent)
            action = {"id": len(actions) + 1, "kind": kind, **fields, "at": ctx.now, "hour": _hour(ctx.now_dt)}
            self._append(agent, action)
            actions.append(action)
            log.info("%s", _dumps({"t": ctx.now, "env": self.name, "rid": ctx.rid, "agent": agent, "event": kind,
                                   "id": action["id"], "symbol": action["symbol"], "price": action.get("price"),
                                   "hour": action["hour"]}))
            return self._json(201, {"action": action})


if __name__ == "__main__":
    run(PriceDeskEnv)
