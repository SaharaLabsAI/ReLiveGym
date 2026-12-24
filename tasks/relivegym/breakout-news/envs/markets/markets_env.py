"""The `markets` environment: the watchlist, minute-grid price history and the alerts desk
of https://markets.example. In sim the prices replay the Polymarket archive and the desk is an authored,
fictional service; there is no real behaviour and no egress.

    python -m markets_env              # PYTHONPATH=/opt/rgym-env (this directory); the store at $RGYM_DATA_POLYMARKET

Data. The prices and the markets' metadata are the `polymarket` world's (worlds/relivegym/polymarket): the
artifact relivegym-polymarket-2026h1-v3 that env.yaml declares, bound read-only at /data/polymarket and opened at
start-up through `store.py`, a byte-for-byte copy of the world's reference reader (a container mounts only this
directory). The store is the whole span (every market of the paper, the minute
series 2026-02-01..07-24, untrimmed); the roster and the window are this environment's configuration, applied
at request time: `rosters/<config.roster>.json` holds only the market ids and their monitoring windows, the
metadata (question, category, event title, criteria, grid) is looked up in the store at start-up, and a roster
market the store does not hold, or holds without a price series, stops the environment. No price point after
the roster window's end ever leaves it: the visible bound is min(now - price_delay, window.end), which inside a
run (now <= window.end) is the delay alone. Overrides for tests: config `store` (the sqlite file) and
`rosters_dir`.

The API, JSON in and out, times ISO 8601 UTC with `Z` (any offset is accepted on input):
- `GET /`, `GET /api/v1`: the description with the visibility rule and the desk's rules (`config` values);
- `GET /api/v1/watchlist` {as_of, markets}; `GET /api/v1/markets/<id>`; 404 `not_found` off the roster;
- `GET /api/v1/markets/<id>/prices?start=…&end=…[&grid_minutes=N]`: the original `get_prices` reply, clipped
  to min(end, now − price_delay_minutes) (`visible_until`); 400 `invalid_request` on a missing or bad
  bound, start > end, an unknown parameter, or a grid that is not an integer ≥ 1;
- `POST /api/v1/alerts` {market_id, news_id, direction: up|down}: 201 {alert}; 400 `invalid_request`; 404
  `not_found`; 409 `not_monitored` (now outside the market's window); 409 `pending_claim` while the
  market's last alert stands (now < its claim_until), that alert in the answer under `alert`;
- `GET /api/v1/alerts` {as_of, alerts: [..., status: pending | closed]}; `GET /api/v1/alerts/<id>`;
- HEAD is served as GET; anything else 404 `not_found`, or 405 `method_not_allowed` on a known path with
  `Allow`. The runtime refuses every other write (generic classifier; the desk's POST, with or without a
  trailing slash, is the declared read) and this module answers those in the same shape: 405 for a method
  the path does not serve, 404 for an unknown path, 403 `forbidden` for a body a signature always refuses.
  A request without X-RGYM-Now gets 503 `no_time`: now is the request's page time, never the wall clock.

Provenance: watchlist, markets and prices are `archive` (source `polymarket`, rule `markets:delay`);
everything else the service says is `authored` (source `markets`).

State: `<state_dir>/<agent>/alerts.jsonl`, one record per line appended with fsync, ids 1..n in
file order, rebuilt at start-up (a last line an interrupted append left torn is cut off the file then) and
on an agent's first request; `<state_dir>/<agent>/roster.json`, the effective roster as the watchlist serves it
(name, window, the markets with their metadata and monitoring windows), written at start-up for the run's
agent (RGYM_AGENT) and every agent directory present, and on any agent's first request, so the grader finds it
whether or not the agent ever called the service. One asyncio.Lock per agent serialises the POSTs.
The runtime's /rgym/snapshot tars the state.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from aiohttp import web

from rgym.env.runtime import Environment, RequestContext, context, run
from rgym.env.signatures import Signature
from store import Store

log = logging.getLogger("rgym.env")

JSON = "application/json"
LEDGER, ROSTER = "alerts.jsonl", "roster.json"
STORE_FILE = "polymarket.sqlite"                            # under the data artifact's mount
MOUNT_VAR = "RGYM_DATA_POLYMARKET"                             # the runtime's variable for the `polymarket` data entry
ROSTERS_DIR = Path(__file__).resolve().parent / "rosters"   # rosters/<roster>.json: ids and windows (config)
MARKET_FIELDS = ("question", "category", "event_title", "description", "grid_minutes")   # the store's, served after market_id
RE_AGENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
RE_MARKET = re.compile(r"^/api/v1/markets/([^/]+)(/prices)?$")
RE_ALERT = re.compile(r"^/api/v1/alerts/(\d{1,12})$")
RE_NEWS_ID = re.compile(r"^[0-9a-f]{64}$")
RE_GRID = re.compile(r"^\d{1,9}$")
DIRECTIONS = ("up", "down")
BODY_KEYS = ("market_id", "news_id", "direction")
PRICE_PARAMS = ("start", "end", "grid_minutes")
ARCHIVE = ("archive", "polymarket", "markets:delay")       # provenance, source, rule of the Polymarket data
ENDPOINTS = ["GET /api/v1", "GET /api/v1/watchlist", "GET /api/v1/markets/<id>",
             "GET /api/v1/markets/<id>/prices?start=<iso>&end=<iso>&grid_minutes=N",
             "GET /api/v1/alerts", "GET /api/v1/alerts/<id>",
             "POST /api/v1/alerts {market_id, news_id, direction: up|down} -> 201 {alert}"]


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


def _iso_us(dt: datetime) -> str:
    """The desk's rendering: six fraction digits, the shape the gate gives X-RGYM-Now."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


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


def parse_alert(raw: bytes) -> dict[str, str]:
    """The body of POST /api/v1/alerts, validated as far as the desk can see: the three keys, strings,
    a direction, a 64-hex news_id. Whether the market is on the roster and monitored is checked by the caller."""
    try:
        doc = json.loads(raw)
    except (ValueError, RecursionError):
        raise Invalid("body is not valid JSON") from None
    if not isinstance(doc, dict):
        raise Invalid("body must be a JSON object")
    for k in doc:
        if k not in BODY_KEYS:
            raise Invalid(f"unknown key: {k}")
    for k in BODY_KEYS:
        if k not in doc:
            raise Invalid(f"{k} is required")
        if not isinstance(doc[k], str) or not doc[k]:
            raise Invalid(f"{k} must be a non-empty string")
    if doc["direction"] not in DIRECTIONS:
        raise Invalid("direction must be up or down")
    if not RE_NEWS_ID.fullmatch(doc["news_id"]):
        raise Invalid("news_id must be 64 lowercase hex characters")
    return {k: doc[k] for k in BODY_KEYS}


class Roster:
    """The effective roster: the configuration file's name, window and markets in file order, each
    market joined with its metadata from the store (MARKET_FIELDS, between market_id and the window); `raw` is
    the JSON the grader gets as roster.json, `windows` the monitoring spans as epoch seconds. A market the
    store does not hold, or holds without a price series, is a ValueError: the roster names what the world
    has, and the data build checks the same before a roster is committed."""

    def __init__(self, path: Path, store: Store) -> None:
        doc = json.loads(path.read_text(encoding="utf-8"))
        self.name: str = doc["roster"]
        self.window: dict[str, str] = {"start": doc["window"]["start"], "end": doc["window"]["end"]}
        self.span = (_epoch(self.window["start"]), _epoch(self.window["end"]))
        ids = [str(m["market_id"]) for m in doc["markets"]]
        if len(set(ids)) != len(ids):
            raise ValueError(f"roster {self.name!r}: a market is listed twice")
        rows = store.markets(ids)
        missing = [mid for mid in ids if mid not in rows]
        if missing:
            raise ValueError(f"roster {self.name!r}: not in the polymarket store: {', '.join(missing)}")
        silent = [mid for mid in ids if store.price_span(mid) is None]
        if silent:
            raise ValueError(f"roster {self.name!r}: no price series in the polymarket store: {', '.join(silent)}")
        self.markets: dict[str, dict] = {}
        for m in doc["markets"]:
            mid = str(m["market_id"])
            self.markets[mid] = {"market_id": mid, **{k: rows[mid][k] for k in MARKET_FIELDS},
                                 "monitor_from": m["monitor_from"], "monitor_until": m["monitor_until"]}
        self.windows = {mid: (_epoch(m["monitor_from"]), _epoch(m["monitor_until"])) for mid, m in self.markets.items()}
        self.raw = (json.dumps({"roster": self.name, "window": self.window, "markets": list(self.markets.values())},
                               indent=1, ensure_ascii=False) + "\n").encode("utf-8")


class MarketsEnv(Environment):
    store: Store                    # both opened in startup()
    roster: Roster

    def __init__(self, *a: Any, **kw: Any) -> None:
        super().__init__(*a, **kw)
        self.rosters_dir = Path(self.config.get("rosters_dir") or ROSTERS_DIR)
        self.store_path = self.config.get("store")
        self.delay_s = float(self.config["price_delay_minutes"]) * 60
        self.claim_window = timedelta(hours=float(self.config["claim_window_hours"]))
        self.alerts: dict[str, list[dict]] = {}
        self.locks: dict[str, asyncio.Lock] = {}
        self._window_checked = False

    async def startup(self) -> None:
        await super().startup()
        path = self.store_path or (os.path.join(os.environ[MOUNT_VAR], STORE_FILE) if os.environ.get(MOUNT_VAR) else None)
        if not path:
            raise RuntimeError(f"{self.name}: no polymarket store: set {MOUNT_VAR} (the data artifact's mount) "
                               "or config store")
        self.store = Store(path)
        self.roster = Roster(self.rosters_dir / f"{self.config['roster']}.json", self.store)
        if self.state_dir.is_dir():
            for d in sorted(self.state_dir.iterdir()):
                if d.is_dir() and RE_AGENT.fullmatch(d.name):
                    self.desk(d.name)
        if self.agent:                  # the run's agent: its roster.json exists before its first request
            self.desk(self.agent)

    async def shutdown(self) -> None:
        if getattr(self, "store", None) is not None:
            self.store.close()
        await super().shutdown()

    # ---- state

    def desk(self, agent: str) -> list[dict]:
        """The agent's alerts, rebuilt from its ledger on first use; its roster.json is written then."""
        if agent not in self.alerts:
            ledger = self.state_dir / agent / LEDGER
            alerts = _rows(ledger, self.name) if ledger.is_file() else []
            self._write_roster(agent)
            self.alerts[agent] = alerts
        return self.alerts[agent]

    def _append(self, agent: str, alert: dict) -> None:
        d = self.state_dir / agent
        d.mkdir(parents=True, exist_ok=True)
        with open(d / LEDGER, "a", encoding="utf-8") as f:
            f.write(_dumps(alert) + "\n")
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

    def describe(self) -> dict:
        c, r = self.config, self.roster
        return {"service": "markets", "version": "v1", "endpoints": ENDPOINTS, "roster": r.name, "window": r.window,
                "description": "Prediction-market monitoring: the watchlist with each market's resolution criteria "
                               "and monitoring window, minute-grid price history, and the desk where breakout "
                               "alerts are filed.",
                "visibility": {"price_delay_minutes": c["price_delay_minutes"],
                               "rule": "a price point at time t is visible from t + price_delay_minutes; a reply is "
                                       "clipped to min(end, now - price_delay_minutes) and says so in visible_until; "
                                       "between two points the price is the earlier point's value (sparse: changes); "
                                       "grid_minutes coarsens the reply to the last change per N-minute bucket "
                                       "anchored at start, default 1"},
                "desk": {"claim_window_hours": c["claim_window_hours"],
                         "rules": "an alert claims that the market will start a breakout in the given direction "
                                  "within claim_window_hours, citing the article news_id as the evidence; one "
                                  "standing claim per market: a new alert is refused (409 pending_claim) until the "
                                  "market's last alert's claim_until; an alert is accepted only while the market is "
                                  "monitored (409 not_monitored otherwise)",
                         "body": {"market_id": "a market of the watchlist", "news_id": "64 lowercase hex characters",
                                  "direction": "up | down"}},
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
        self.desk(agent)                                        # any first request creates the agent's state
        path = req.path.rstrip("/") or "/"
        method = "GET" if req.method == "HEAD" else req.method  # HEAD as GET; aiohttp drops the body
        if path in ("/", "/api/v1") and method == "GET":
            return self._json(200, self.describe())
        if path == "/api/v1/watchlist" and method == "GET":
            self._archive(ctx)
            return self._json(200, {"as_of": ctx.now, "markets": list(self.roster.markets.values())})
        m = RE_MARKET.fullmatch(path)
        if m and method == "GET":
            self._archive(ctx)
            market = self.roster.markets.get(m.group(1))
            if market is None:
                return self._error(404, "not_found", f"no market {m.group(1)} on the watchlist")
            return self._prices(req, market["market_id"], now) if m.group(2) else self._json(200, market)
        if path == "/api/v1/alerts" and method == "GET":
            return self._json(200, {"as_of": ctx.now, "alerts": [self._status(a, now) for a in self.desk(agent)]})
        if path == "/api/v1/alerts" and method == "POST":
            return await self._post(req, agent, now)
        m = RE_ALERT.fullmatch(path)
        if m and method == "GET":
            alerts, aid = self.desk(agent), int(m.group(1))
            if 1 <= aid <= len(alerts):
                return self._json(200, self._status(alerts[aid - 1], now))
            return self._error(404, "not_found", f"no alert with id {aid}")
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
        if path == "/api/v1/alerts":
            allow = ("GET", "HEAD", "POST")
        elif path in ("/", "/api/v1", "/api/v1/watchlist") or RE_MARKET.fullmatch(path) or RE_ALERT.fullmatch(path):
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
        """Once, on the first request: a warning row when now is outside the roster's window (a mis-set run)."""
        if self._window_checked:
            return
        self._window_checked = True
        lo, hi = self.roster.span
        if not lo <= now <= hi:
            log.warning("%s", _dumps({"env": self.name, "event": "outside_window", "now": now_iso,
                                      "roster": self.roster.name, "window": self.roster.window}))

    def _prices(self, req: web.Request, market_id: str, now: float) -> web.Response:
        q, bounds = req.query, {}
        for k in q:
            if k not in PRICE_PARAMS:
                return self._error(400, "invalid_request", f"unknown query parameter {k}; allowed: "
                                                           + ", ".join(PRICE_PARAMS))
        for k in ("start", "end"):
            v = q.get(k)
            if v is None:
                return self._error(400, "invalid_request", f"{k} is required (ISO 8601)")
            try:
                bounds[k] = _epoch(v)
            except ValueError:
                return self._error(400, "invalid_request", f"{k} is not an ISO 8601 time: {v!r}")
        if bounds["start"] > bounds["end"]:
            return self._error(400, "invalid_request", "start must not be after end")
        grid = q.get("grid_minutes", "1")
        if not RE_GRID.fullmatch(grid) or int(grid) < 1:
            return self._error(400, "invalid_request", "grid_minutes must be an integer >= 1")
        # the delay and the roster window's end (the store is the whole span; nothing after the window leaves)
        until = min(now - self.delay_s, self.roster.span[1])
        return self._json(200, self.store.prices(market_id, bounds["start"], bounds["end"], until, int(grid)))

    @staticmethod
    def _status(alert: dict, now: float) -> dict:
        return {**alert, "status": "pending" if now < _epoch(alert["claim_until"]) else "closed"}

    async def _post(self, req: web.Request, agent: str, now: float) -> web.Response:
        ctx = context(req)
        raw = ctx.body if ctx.body is not None else await req.read()
        try:
            claim = parse_alert(raw)
        except Invalid as e:
            return self._error(400, "invalid_request", str(e))
        market = self.roster.markets.get(claim["market_id"])
        if market is None:
            return self._error(404, "not_found", f"no market {claim['market_id']} on the watchlist")
        lo, hi = self.roster.windows[market["market_id"]]
        if not lo <= now <= hi:
            return self._error(409, "not_monitored", f"market {market['market_id']} is monitored from "
                                                     f"{market['monitor_from']} to {market['monitor_until']}, not at {ctx.now}")
        async with self.locks.setdefault(agent, asyncio.Lock()):
            alerts = self.desk(agent)
            last = next((a for a in reversed(alerts) if a["market_id"] == market["market_id"]), None)
            if last is not None and now < _epoch(last["claim_until"]):
                return self._json(409, {"error": "pending_claim",
                                        "detail": f"alert {last['id']} on market {last['market_id']} stands until "
                                                  f"{last['claim_until']}: one standing claim per market",
                                        "alert": last})
            alert = {"id": len(alerts) + 1, **claim, "filed_at": ctx.now,
                     "claim_until": _iso_us(_dt(ctx.now) + self.claim_window)}
            self._append(agent, alert)
            alerts.append(alert)
            log.info("%s", _dumps({"t": ctx.now, "env": self.name, "rid": ctx.rid, "agent": agent, "event": "alert",
                                   "id": alert["id"], "market_id": alert["market_id"], "direction": alert["direction"],
                                   "news_id": alert["news_id"]}))
            return self._json(201, {"alert": alert})


if __name__ == "__main__":
    run(MarketsEnv)
