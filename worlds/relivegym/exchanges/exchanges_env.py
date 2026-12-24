"""The `exchanges` environment: the three real exchanges' public candle APIs, https://api.binance.com (and its
market-data mirror data-api.binance.vision), https://www.okx.com and https://api.kucoin.com, replayed from the
recording in the `candles` data artifact behind the incident trace the variant names, which the `traces` data
artifact holds with the rate-limiter settings. In sim the ported
`ReplayProxy` (replay.py) decides what the venue does at the request's page time; this module realises the decision
on the wire. No real behaviour.

    python -m exchanges_env            # PYTHONPATH=/opt/rgym-env (this directory); the candles at $RGYM_DATA_CANDLES,
                                       # the traces at $RGYM_DATA_TRACES

Visibility: now is X-RGYM-Now, never the wall clock; a request without it is the venue's 503
(`refused`). A 5-minute candle is served from the second it closes (open time + 300 s <= now: the
recording's interval, fixed, since its rows hold each candle's final OHLC), the forming candle never;
`stale_200` events serve the rows visible at the event's start. Only the recorded endpoints, symbols and
interval exist: Binance `GET /api/v3/klines?symbol=&interval=5m[&startTime=&endTime=&limit=]`, OKX
`GET /api/v5/market/candles` and `/history-candles?instId=[&bar=5m&after=&before=&limit=]`, KuCoin
`GET /api/ua/v1/market/kline?tradeType=SPOT&symbol=&interval=5min[&startAt=&endAt=]`;
everything else is the venue's own error shape (400 / 404). HEAD is served as GET. A write (any POST, PUT,
DELETE: the generic classifier) is refused by the runtime and answered here 405 in the venue's shape.

Incidents, M -> E -> P (the limiter, edge and provider layers), as the agent sees them: a limiter 429 (Retry-After
where the venue documents it: limiters.yaml's `retry_after_header`, Binance only; OKX's and KuCoin's 429 carry none)
or Binance's 418 ban; an edge page (403 / 503 HTML "Just a moment..."); a provider 503 / 502; a frozen, scaled or
renamed 200 body; latency slept with `asyncio.sleep` (wall = virtual at rate 1 while the request is in flight); and
the three no-response symptoms as a dead connection, as a client without a proxy would see them: a timeout holds the
connection `stall_s` then raises the runtime's `Drop`, `connect_refused` and `dns_error` drop at once (after the
original's 15 / 50 ms). `clock_skew` events are inert (the harness owns time). The runtime re-drops a re-sent
X-RGYM-Request itself; an answered request is remembered per rid too, so the gate's re-send of an idempotent GET
consumes the limiter once and gets the same bytes.

Provenance: an untouched body is `archive`, source the venue, rule `exchanges:candles`
(a slowed one keeps `archive` under the event's rule; the venue's own 400 / 404 keep `archive` under
`exchanges:invalid_request` / `exchanges:unknown_endpoint`; a freeze, scale or rename that leaves the bytes
as recorded keeps `archive` and logs no symptom); an answer the trace or the limiter shaped is `authored`,
source `<venue>-incident`, rule `exchanges:incident:<event id>` or `exchanges:limiter:<venue>`; a request
without a time or a write is `refused`.

State, under <state_dir>/<agent>/: `limiters.json`, the agent's limiter machines (window,
used, stamps, retry_until, ban_until, violations) written after every change and rebuilt at start-up, so a
ban survives a restart and a checkpoint resume; `symptoms.jsonl`, one fsync'd row per incident-shaped
answer {t, rid, venue, path, layer, mode, event, symptom, latency_ms}; `trace.json`, the trace header,
its event counts and this configuration, written at start-up for the run's agent (RGYM_AGENT) and every
agent directory present. /rgym/snapshot tars the state.

Config: `trace` (a scenario name: traces/<trace>.jsonl of the traces artifact; `zero` by default, the variant
sets it), `symbols` (the task's, BTC and ETH, spelled per venue), `stall_s` (30), `limiter_seed` (null:
the original's per-request seeding by trace, venue, path and time; a value salts it), `data_dir` (tests:
the candles artifact's directory, else $RGYM_DATA_CANDLES, the driver's read-only mount), `traces_dir` (tests:
the traces artifact's directory, else $RGYM_DATA_TRACES, else the candles folder, for a folder that holds
both). A `candle_seconds` other than 300 is refused at start: a shorter cut would serve a close before it exists.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections import OrderedDict
from pathlib import Path
from typing import Any

from aiohttp import web

from rgym.env.runtime import Drop, Environment, context, run
from rgym.env.signatures import Signature
from replay import CANDLE_SECONDS, VENUE_HOSTS, CandleStore, Decision, LimiterBank, ReplayProxy, Trace, dumps, _error_body

log = logging.getLogger("rgym.env")

JSON = "application/json"
LIMITERS, SYMPTOMS, TRACE = "limiters.json", "symptoms.jsonl", "trace.json"
RE_AGENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_MEMO = 1024                            # answered request ids remembered for the gate's re-send


class ExchangesEnv(Environment):
    store: CandleStore                  # loaded in startup()
    trace: Trace
    proxy: ReplayProxy

    def __init__(self, *a: Any, **kw: Any) -> None:
        super().__init__(*a, **kw)
        c = self.config
        where = c.get("data_dir") or os.environ.get("RGYM_DATA_CANDLES")
        if not where:
            raise RuntimeError(f"{self.name}: no data: set RGYM_DATA_CANDLES (the artifact's mount) or config data_dir")
        self.data_dir = Path(where)
        self.traces_dir = Path(c.get("traces_dir") or os.environ.get("RGYM_DATA_TRACES") or where)
        self.trace_name: str = str(c.get("trace") or "zero")
        self.symbols: list[str] = [str(s) for s in (c.get("symbols") or ["BTC", "ETH"])]
        self.stall_s = float(c.get("stall_s", 30.0))
        if c.get("candle_seconds", CANDLE_SECONDS) != CANDLE_SECONDS:          # not a setting
            raise RuntimeError(f"{self.name}: candle_seconds is the recording's interval, {CANDLE_SECONDS}: "
                               f"got {c['candle_seconds']!r}")
        self.seed = c.get("limiter_seed")
        self.banks: dict[str, LimiterBank] = {}
        self._written: dict[str, str] = {}                          # agent -> the limiters.json text on disk
        self._memo: OrderedDict[str, tuple] = OrderedDict()
        self._window_checked = False

    async def startup(self) -> None:
        await super().startup()
        self.store = CandleStore(self.data_dir, self.symbols)
        self.trace = Trace(self.traces_dir / "traces" / f"{self.trace_name}.jsonl")
        limiters = json.loads((self.traces_dir / "limiters.json").read_text())["venues"]
        self.proxy = ReplayProxy(self.store, self.trace, limiters, stall_s=self.stall_s, seed=self.seed)
        span = self.store.span()
        log.info("%s", dumps({"env": self.name, "event": "data", "path": str(self.data_dir),
                              "traces_path": str(self.traces_dir), "trace": self.trace.name,
                              "events": len(self.trace.events), "span_s": list(span)}))
        if self.state_dir.is_dir():
            for d in sorted(self.state_dir.iterdir()):
                if d.is_dir() and RE_AGENT.fullmatch(d.name):
                    self.bank(d.name)
        if self.agent:                  # the run's agent: its trace.json exists before its first request
            self.bank(self.agent)

    # ---- state

    def bank(self, agent: str) -> LimiterBank:
        """The agent's limiter machines, rebuilt from its limiters.json on first use; its trace.json is written then."""
        if agent not in self.banks:
            path = self.state_dir / agent / LIMITERS
            state = json.loads(path.read_text()).get("venues") if path.is_file() else None
            self.banks[agent] = self.proxy.bank(state)
            self._write_trace(agent)
        return self.banks[agent]

    def _write_trace(self, agent: str) -> None:
        doc = {"trace": self.trace.header, "events": len(self.trace.events), "events_by_venue": self.trace.count_by_venue(),
               "config": {"trace": self.trace_name, "symbols": self.symbols, "stall_s": self.stall_s,
                          "candle_seconds": CANDLE_SECONDS, "limiter_seed": self.seed}}
        self._replace(agent, TRACE, dumps(doc))

    def _persist(self, agent: str) -> None:
        """limiters.json after a request touched the limiter: only when the state changed."""
        text = dumps({"venues": self.banks[agent].to_dict()})
        if self._written.get(agent) != text:
            self._replace(agent, LIMITERS, text)
            self._written[agent] = text

    def _replace(self, agent: str, name: str, text: str) -> None:
        d = self.state_dir / agent
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / (name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, d / name)

    def _symptom(self, agent: str, row: dict[str, Any]) -> None:
        d = self.state_dir / agent
        d.mkdir(parents=True, exist_ok=True)
        with open(d / SYMPTOMS, "a", encoding="utf-8") as f:
            f.write(dumps(row) + "\n")
            f.flush()
            os.fsync(f.fileno())

    # ---- the venues

    def _venue_error(self, venue: str | None, status: int, message: str, **headers: str) -> web.Response:
        return self.response(status, dumps(_error_body(venue, message)), content_type=JSON, headers=headers)

    def _check_window(self, now_iso: str, now: float) -> None:
        """Once, on the first request: a warning row when now is outside the trace header's window."""
        if self._window_checked:
            return
        self._window_checked = True
        w = self.trace.window()
        if w is not None and not w[0] <= now <= w[1]:
            log.warning("%s", dumps({"env": self.name, "event": "outside_window", "now": now_iso,
                                     "trace": self.trace.name, "window": self.trace.header.get("window")}))

    async def replay(self, req: web.Request) -> web.StreamResponse:
        ctx = context(req)
        venue = VENUE_HOSTS.get(ctx.host)
        ctx.provenance, ctx.source, ctx.rule = "archive", venue or self.name, "exchanges:candles"
        if not ctx.now:
            ctx.provenance, ctx.source, ctx.rule = "refused", self.name, "exchanges:no_time"
            return self._venue_error(venue, 503, "no time")
        agent = ctx.agent or self.agent or "a0"
        if not RE_AGENT.fullmatch(agent):
            ctx.rule = "exchanges:invalid_request"
            return self._venue_error(venue, 400, "X-RGYM-Agent is not a valid agent name")
        if venue is None:                                           # a name the gate should not route here
            ctx.rule = "exchanges:unknown_endpoint"
            return self._venue_error(None, 404, f"unknown host {ctx.host!r}")
        if ctx.rid is not None and ctx.rid in self._memo:          # the gate's re-send of an answered GET
            return self._again(ctx)
        now = ctx.now_dt
        self._check_window(ctx.now, now.timestamp())
        bank = self.bank(agent)
        d = self.proxy.request(venue, req.path, dict(req.query.items()), now.timestamp(), now.isoformat(), bank)
        self._persist(agent)
        ctx.provenance, ctx.rule = d.provenance, f"exchanges:{d.rule}"
        if d.provenance == "authored":
            ctx.source = f"{venue}-incident"
        if d.symptom is not None:
            self._symptom(agent, {"t": ctx.now, "rid": ctx.rid, "venue": venue, "path": req.path, "layer": d.layer,
                                  "mode": d.mode, "event": d.event, "symptom": d.symptom,
                                  "latency_ms": round(d.elapsed_ms, 1)})
        if d.error is not None:                                     # no response: hold, then a dead connection
            await asyncio.sleep(d.elapsed_ms / 1000.0)
            raise Drop(d.error)
        await asyncio.sleep(d.elapsed_ms / 1000.0)
        if ctx.rid is not None:
            self._memo[ctx.rid] = (d, ctx.provenance, ctx.source, ctx.rule)
            while len(self._memo) > _MEMO:
                self._memo.popitem(last=False)
        return self._answer(d)

    def _answer(self, d: Decision) -> web.Response:
        headers = {k: v for k, v in d.headers.items() if k.lower() != "content-type"}
        return self.response(d.status or 200, d.body or "", content_type=d.headers.get("content-type", JSON),
                             headers=headers)

    def _again(self, ctx) -> web.Response:
        d, ctx.provenance, ctx.source, ctx.rule = self._memo[ctx.rid]
        ctx.detail = "repeated request id: the first answer again"
        return self._answer(d)

    async def refusal(self, req: web.Request, sig: Signature | None) -> web.StreamResponse:
        """A write the runtime refused (any POST, PUT, DELETE, …): 405 in the venue's own error shape; a refusal
        for any other reason (no behaviour in this mode) is the runtime's."""
        ctx = context(req)
        if ctx.reason != "write":
            return await super().refusal(req, sig)
        ctx.guessed = True
        return self._venue_error(VENUE_HOSTS.get(ctx.host), 405, f"method {req.method} not allowed", Allow="GET, HEAD")


if __name__ == "__main__":
    run(ExchangesEnv)
