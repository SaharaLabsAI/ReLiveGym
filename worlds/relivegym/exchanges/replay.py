"""The replay engine of the `exchanges` world: the ReLiveGym original
`release/tasks/crypto_price_consistency/incidents/proxy.py` (`CandleStore`, `Trace`, `LimiterBank`,
`ReplayProxy`, the three `_serve_*` handlers and the transforms) with `release/harness/limits.py`'s
`consume` moved next to it, as a pure library the environment module realises on the wire.

`ReplayProxy.request(venue, path, params, t, t_iso, bank)` decides what the venue answers at page time `t` (epoch
seconds): candle rows are served from the recorded pages, byte for byte (the recorded JSON types per row, re-wrapped
in the venue's envelope and sliced by the request's own parameters), the trace's incidents and the documented
limiter machines applied in composition order M -> E -> P (limiter, edge, provider): a rate-limited client never
sees the edge failure behind the 429, and an edge failure masks whatever the provider is doing. Per-request
randomness (latency jitter, a degraded venue's coin flip) is seeded from (trace, venue, path, t) as the original
was, so a replay is reproducible; `seed` salts it.

What changed in the port: the store seeks the artifact's time-sorted files by their offset index instead of loading
every row, so one artifact holds the whole recording and the window is the run's; the "sim time went backward" guard
is gone (concurrent requests carry nearly equal page times); the client's `timeout_s` is the environment's `stall_s`
(the original's `timeout_max_s`): a latency at or over it is the timeout symptom; a `Decision` says which layer,
mode and event shaped it and whether its bytes are the recording's, so the environment can label provenance and log
the symptom. Two departures from the original, each to match its own configuration: Retry-After is sent only where
limiters.yaml says `retry_after_header` (Binance; the original sent it on every venue's 429); a frozen, scaled or
renamed answer whose bytes equal the untouched answer is the recording's (archive, no symptom row), so
symptoms.jsonl counts only what changed. The visibility cut stays the original's fixed 300 s (the recording's
interval), not a setting. Nothing here touches the wall clock, a socket or the filesystem except reading the
artifact.

Fidelity caveats, the original's, deliberate: the recording holds completed candles, so a row is
visible once its interval has closed and the forming candle a live venue includes is never served;
only the recorded endpoints, symbols and interval exist, anything else is the venue's own error shape;
envelopes are re-serialised compactly, rows keep their recorded JSON types verbatim.
"""
from __future__ import annotations

import json
import math
import random
from bisect import bisect_right
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

CANDLE_SECONDS = 300
PRICE_INDICES = (1, 2, 3, 4)                    # open/high/low/close inside a recorded row, all three venues
BASE_LATENCY_MS = {"binance": 120.0, "okx": 180.0, "kucoin": 150.0}
VENUE_SYMBOLS = {"binance": "{sym}USDT", "okx": "{sym}-USDT", "kucoin": "{sym}-USDT"}   # task.py: venue spellings
VENUE_HOSTS = {"api.binance.com": "binance", "data-api.binance.vision": "binance",       # the recording's hosts
               "www.okx.com": "okx", "api.kucoin.com": "kucoin"}
JSON_HEADERS = {"content-type": "application/json"}
HTML_HEADERS = {"content-type": "text/html"}
CHALLENGE_BODY = ("<!DOCTYPE html><html><head><title>Just a moment...</title>"
                  "</head><body>Checking your browser before accessing."
                  "</body></html>")
INDEX_SUFFIX = ".idx.json"
NO_START, NO_END = 0, 2 ** 62                   # open-time bounds when a request gives none


def parse_t(value: str) -> float:
    """An ISO 8601 UTC time (`Z` or an offset) as epoch seconds."""
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def dumps(doc: Any) -> str:
    return json.dumps(doc, separators=(",", ":"))


# ------------------------------------------------------------------ the recording

class Series:
    """One venue's recorded rows of one symbol: `<SYMBOL>.jsonl` (one row per line, open time ascending, one
    row per open time) and its offset index `<SYMBOL>.idx.json` {unit, stride, rows, first, last, entries:
    [[open_s, byte offset], …]} written by build/recipe.py for every `stride`-th row. A query seeks the block that
    holds its first row and reads forward, so a request costs at most `n + stride` rows, never the file."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        idx = json.loads(self.path.with_name(self.path.stem + INDEX_SUFFIX).read_text())
        self.unit: int = idx["unit"]            # 1000: open times in ms (binance, okx); 1: seconds (kucoin)
        self.stride: int = idx["stride"]
        self.rows: int = idx["rows"]
        self.first: int = idx["first"]
        self.last: int = idx["last"]
        self.times = [t for t, _ in idx["entries"]]
        self.offsets = [o for _, o in idx["entries"]]

    def _block(self, ts: int) -> int:
        return max(bisect_right(self.times, ts) - 1, 0)

    def _scan(self, block: int, lo: int, hi: int, n: int, tail: bool) -> list[list[Any]]:
        out: Any = deque(maxlen=n) if tail else []
        with open(self.path, "rb") as f:
            f.seek(self.offsets[block])
            while True:
                line = f.readline()
                if not line:
                    break
                row = json.loads(line)
                ts = int(row[0]) // self.unit
                if ts > hi:
                    break
                if ts < lo:
                    continue
                out.append(row)
                if not tail and len(out) >= n:
                    break
        return list(out)

    def _empty(self, lo: int, hi: int, n: int) -> bool:
        return n <= 0 or self.rows == 0 or hi < self.first or lo > self.last or lo > hi

    def head(self, lo: int, hi: int, n: int) -> list[list[Any]]:
        """The first `n` rows with lo <= open time <= hi, ascending."""
        if self._empty(lo, hi, n):
            return []
        return self._scan(self._block(lo), lo, hi, n, tail=False)

    def tail(self, lo: int, hi: int, n: int) -> list[list[Any]]:
        """The last `n` rows with lo <= open time <= hi, ascending (the venue reverses them itself)."""
        if self._empty(lo, hi, n):
            return []
        k = self._block(min(hi, self.last))
        j = max(0, k - (n - 1 + self.stride - 1) // self.stride, self._block(lo))
        return self._scan(j, lo, hi, n, tail=True)


class CandleStore:
    """The recorded rows per (venue, symbol) the environment serves, from `<data_dir>/candles/<venue>/`;
    `symbols` are the task's (BTC, ETH), spelled per venue as `VENUE_SYMBOLS` does. A completed row is one
    whose open time + 300 s <= now: `visible(now)` is the newest open time served. The 300 s is
    the recording's interval, not a setting: the rows hold each candle's final OHLC, so a shorter cut would
    serve a close before it exists."""

    def __init__(self, data_dir: Path, symbols: list[str]) -> None:
        self.series: dict[tuple[str, str], Series] = {}
        for venue, pattern in VENUE_SYMBOLS.items():
            for sym in symbols:
                spelled = pattern.format(sym=sym)
                path = Path(data_dir) / "candles" / venue / f"{spelled}.jsonl"
                if not path.is_file():
                    raise FileNotFoundError(f"no recorded candles for {venue} {spelled}: {path}")
                self.series[(venue, spelled)] = Series(path)

    def symbols(self, venue: str) -> list[str]:
        return [s for v, s in self.series if v == venue]

    def visible(self, until_s: float) -> int:
        return int(until_s) - CANDLE_SECONDS

    def span(self) -> tuple[int, int]:
        """(first open time, last close time) over every series, epoch seconds."""
        firsts = [s.first for s in self.series.values() if s.rows]
        lasts = [s.last for s in self.series.values() if s.rows]
        return (min(firsts), max(lasts) + CANDLE_SECONDS) if firsts else (0, 0)


# ------------------------------------------------------------------ the trace

class Trace:
    """A frozen scenario file: the header line, then events {id, layer, venue, mode, start, end, params,
    provenance}, queryable by venue, layer and time (start <= t < end)."""

    def __init__(self, path: Path) -> None:
        lines = Path(path).read_text().splitlines()
        self.header: dict[str, Any] = json.loads(lines[0])
        self.name: str = self.header["trace"]
        self.events: list[dict[str, Any]] = []
        for line in lines[1:]:
            if not line.strip():
                continue
            event = json.loads(line)
            event["start_s"], event["end_s"] = parse_t(event["start"]), parse_t(event["end"])
            self.events.append(event)
        self._by_venue: dict[str, list[dict[str, Any]]] = {}
        for event in self.events:
            self._by_venue.setdefault(event["venue"], []).append(event)

    def active(self, venue: str, layer: str, t: float) -> list[dict[str, Any]]:
        return [e for e in self._by_venue.get(venue, ()) if e["layer"] == layer and e["start_s"] <= t < e["end_s"]]

    def window(self) -> tuple[float, float] | None:
        w = self.header.get("window")
        return (parse_t(w[0]), parse_t(w[1])) if isinstance(w, list) and len(w) == 2 else None

    def count_by_venue(self) -> dict[str, int]:
        return {v: len(es) for v, es in sorted(self._by_venue.items())}


# ------------------------------------------------------------------ the limiters (harness/limits.py + LimiterBank)

@dataclass
class LimiterState:
    window_start: float | None = None
    used: float = 0.0
    stamps: list[tuple[float, float]] = field(default_factory=list)     # sliding window: (t, weight)
    tokens: float | None = None
    last_refill: float | None = None
    retry_until: float | None = None    # an open Retry-After window
    ban_until: float | None = None
    violations: int = 0
    last_violation: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"window_start": self.window_start, "used": self.used, "stamps": [list(s) for s in self.stamps],
                "tokens": self.tokens, "last_refill": self.last_refill, "retry_until": self.retry_until,
                "ban_until": self.ban_until, "violations": self.violations, "last_violation": self.last_violation}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "LimiterState":
        s = cls(**{k: v for k, v in d.items() if k != "stamps"})
        s.stamps = [(float(t), float(w)) for t, w in d.get("stamps", [])]
        return s


def consume(spec: dict[str, Any], state: LimiterState, now: float, weight: float,
            factor: float = 1.0) -> tuple[bool, float | None]:
    """Try to consume `weight` at `now`: (allowed, retry_after_s). `factor` scales the budget (capacity
    modulation; 1.0 = the documented budget). The original harness/limits.py machines, verbatim."""
    kind = spec["window"]
    if kind == "none":
        return True, None
    if kind == "token_bucket":
        burst = spec["burst"] * factor
        if state.tokens is None:
            state.tokens, state.last_refill = burst, now
        state.tokens = min(burst, state.tokens + (now - state.last_refill) * spec["refill_per_second"] * factor)
        state.last_refill = now
        if state.tokens >= weight:
            state.tokens -= weight
            return True, None
        deficit = weight - state.tokens
        refill = max(spec["refill_per_second"] * factor, 1e-9)
        return False, deficit / refill
    window = spec["window_seconds"]
    budget = spec["budget"] * factor
    if kind == "fixed_window":
        bucket = now // window
        if state.window_start != bucket:
            state.window_start, state.used = bucket, 0.0
        if state.used + weight <= budget:
            state.used += weight
            return True, None
        return False, (bucket + 1) * window - now
    if kind == "sliding_window":
        state.stamps = [(ts, w) for ts, w in state.stamps if ts > now - window]
        if sum(w for _, w in state.stamps) + weight <= budget:
            state.stamps.append((now, weight))
            return True, None
        if not state.stamps:            # budget modulated below one request
            return False, float(window)
        oldest = min(ts for ts, _ in state.stamps)
        return False, oldest + window - now
    raise ValueError(f"unknown limiter window kind {kind!r}")


class LimiterBank:
    """One client's (one agent's) per-venue limiter machines, driven by page time: the window algorithms
    above with the venue realism on top (Binance's 429 -> 418 ban escalation, capacity-modulation factors
    that scale the budget for the request being checked: the "unexplained 429"). `config` is limiters.yaml's
    `venues`; the state round-trips through `to_dict` / `from_dict` (persisted per agent)."""

    def __init__(self, config: dict[str, Any], state: dict[str, LimiterState] | None = None) -> None:
        self.config = config
        self.state: dict[str, LimiterState] = state or {}

    def to_dict(self) -> dict[str, Any]:
        return {v: s.to_dict() for v, s in sorted(self.state.items())}

    @classmethod
    def from_dict(cls, config: dict[str, Any], d: dict[str, Any]) -> "LimiterBank":
        return cls(config, {v: LimiterState.from_dict(s) for v, s in d.items()})

    def check(self, venue: str, now: float, budget_factor: float = 1.0) -> tuple[bool, int | None, float | None]:
        """Consume one request at `now`: (allowed, status, retry_after_s)."""
        spec = self.config.get(venue)
        if spec is None:
            return True, None, None
        state = self.state.setdefault(venue, LimiterState())
        escalation = spec.get("ban_escalation")
        if state.ban_until is not None:
            if now < state.ban_until:
                return False, escalation["status"], state.ban_until - now
            state.ban_until = None
        if (state.last_violation is not None and escalation
                and now - state.last_violation >= escalation["decay_hours"] * 3600):
            state.violations = 0
        # a request inside a still-open Retry-After window is the documented escalation trigger (any
        # configured trigger is approximated as request_while_429, limiters.yaml's schedule_basis note)
        if state.retry_until is not None and now < state.retry_until:
            if escalation:
                durations = escalation["durations_minutes"]
                ban_minutes = durations[min(state.violations, len(durations) - 1)]
                state.violations += 1
                state.last_violation = now
                state.ban_until = now + ban_minutes * 60
                state.retry_until = None
                return False, escalation["status"], ban_minutes * 60.0
            return False, spec["on_exhaustion"]["status"], state.retry_until - now
        weight = spec.get("request_weight", 1)
        allowed, retry_after = consume(spec, state, now, weight, budget_factor)
        if allowed:
            return True, None, None
        if spec["on_exhaustion"].get("retry_after_header") and retry_after:
            state.retry_until = now + retry_after
        return False, spec["on_exhaustion"]["status"], retry_after


# ------------------------------------------------------------------ venue endpoint semantics

class BadParam(ValueError):
    """A query parameter the venue cannot parse (the original raised through `int()`; answered 400 here)."""


def _error_body(venue: str | None, message: str) -> dict[str, Any]:
    bodies = {"binance": {"code": -1100, "msg": message},
              "okx": {"code": "51000", "msg": message, "data": []},
              "kucoin": {"code": "400100", "msg": message}}
    return bodies.get(venue or "", {"error": message})


def _int_param(params: dict[str, Any], name: str) -> int | None:
    value = params.get(name)
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        raise BadParam(f"invalid value for parameter {name!r}") from None


def _serve_binance(store: CandleStore, params: dict[str, Any], t: float) -> tuple[int, Any] | str:
    if params.get("symbol") not in store.symbols("binance"):
        return "Invalid symbol."
    if params.get("interval") != "5m":
        return "Invalid interval (replay serves 5m only)."
    limit = min(_int_param(params, "limit") or 500, 1000)
    start_ms, end_ms = _int_param(params, "startTime"), _int_param(params, "endTime")
    series = store.series[("binance", params["symbol"])]
    hi = store.visible(t) if end_ms is None else min(store.visible(t), end_ms // 1000)
    # startTime given: the first `limit` from startTime; otherwise the latest `limit`
    if start_ms is not None:
        rows = series.head(start_ms // 1000, hi, limit)
    else:
        rows = series.tail(NO_START, hi, limit)
    return 200, rows


def _serve_okx(store: CandleStore, params: dict[str, Any], t: float) -> tuple[int, Any] | str:
    if params.get("instId") not in store.symbols("okx"):
        return "Instrument ID does not exist"
    if params.get("bar", "5m") != "5m":
        return "bar not available in replay (5m only)"
    limit = min(_int_param(params, "limit") or 100, 300)
    after, before = _int_param(params, "after"), _int_param(params, "before")
    series = store.series[("okx", params["instId"])]
    lo = before // 1000 + 1 if before is not None else NO_START
    hi = store.visible(t) if after is None else min(store.visible(t), (after - 1) // 1000)
    rows = series.tail(lo, hi, limit)
    return 200, {"code": "0", "msg": "", "data": list(reversed(rows))}        # newest first


def _serve_kucoin(store: CandleStore, params: dict[str, Any], t: float) -> tuple[int, Any] | str:
    if params.get("tradeType", "SPOT") != "SPOT":
        return "unsupported tradeType"
    if params.get("symbol") not in store.symbols("kucoin"):
        return "symbol not found"
    if params.get("interval") != "5min":
        return "interval not available in replay (5min only)"
    start_s, end_s = _int_param(params, "startAt"), _int_param(params, "endAt")
    series = store.series[("kucoin", params["symbol"])]
    lo = start_s if start_s is not None else NO_START
    hi = store.visible(t) if end_s is None else min(store.visible(t), end_s)
    rows = series.tail(lo, hi, 1500)                                         # newest first, the venue's cap
    return 200, {"code": "200000", "data": {"tradeType": "SPOT", "symbol": params["symbol"],
                                            "list": list(reversed(rows))}}


ENDPOINTS = {
    ("binance", "/api/v3/klines"): _serve_binance,
    ("okx", "/api/v5/market/candles"): _serve_okx,
    ("okx", "/api/v5/market/history-candles"): _serve_okx,
    ("kucoin", "/api/ua/v1/market/kline"): _serve_kucoin,
}


# ------------------------------------------------------------------ transforms

def _multiply_prices(doc: Any, multiplier: int) -> Any:
    def scale(row: list[Any]) -> list[Any]:
        out = list(row)
        for index in PRICE_INDICES:
            out[index] = str(Decimal(str(out[index])) * multiplier)
        return out

    if isinstance(doc, list):                   # binance
        return [scale(r) for r in doc]
    out = json.loads(json.dumps(doc))
    if isinstance(out.get("data"), list):       # okx
        out["data"] = [scale(r) for r in out["data"]]
    elif isinstance(out.get("data"), dict):     # kucoin
        out["data"]["list"] = [scale(r) for r in out["data"]["list"]]
    return out


def _rename_fields(doc: Any, renames: dict[str, str]) -> Any:
    if not isinstance(doc, dict):
        return doc
    return {renames.get(k, k): v for k, v in doc.items()}


# ------------------------------------------------------------------ the proxy

@dataclass
class Decision:
    """What the venue does with one request. `error` set means no HTTP response: the connection dies after
    `elapsed_ms` (timeout: after the stall; dns_error, connect_refused: at once). Otherwise status, headers
    and body are answered after `elapsed_ms` of latency. `provenance` is `archive` when the body is the
    recording's (or the venue's own 400/404 shape) and `authored` when the trace or the limiter shaped it
    (a P event whose transform leaves the bytes as recorded shapes nothing);
    `rule` names what shaped it (`candles`, `invalid_request`, `unknown_endpoint`, `limiter:<venue>`,
    `incident:<event id>`); `symptom` is the row for symptoms.jsonl (the status of a 429/418/403/503/502, `challenge`,
    `stale`, `wrong`, `schema`, `slow`, `stall`, `drop`), None for a clean answer."""
    status: int | None
    headers: dict[str, str]
    body: str | None
    elapsed_ms: float
    error: str | None = None
    provenance: str = "archive"
    rule: str = "candles"
    layer: str | None = None
    mode: str | None = None
    event: str | None = None
    symptom: str | None = None

    def json(self) -> Any:
        return json.loads(self.body) if self.body is not None else None


def _shaped(d: Decision, layer: str, mode: str, event: dict[str, Any] | None, symptom: str,
            provenance: str = "authored") -> Decision:
    d.layer, d.mode, d.symptom, d.provenance = layer, mode, symptom, provenance
    d.event = event["id"] if event else None
    d.rule = f"incident:{d.event}" if event else d.rule
    return d


class ReplayProxy:
    """One trace's worth of simulated venue HTTP, driven by page time; the limiter bank is the caller's (one
    per agent). `stall_s` is how long a no-response symptom holds the connection."""

    def __init__(self, store: CandleStore, trace: Trace, limiters: dict[str, Any], *, stall_s: float = 30.0,
                 seed: Any = None) -> None:
        self.store, self.trace, self.limiters, self.stall_s, self.seed = store, trace, limiters, stall_s, seed

    def bank(self, state: dict[str, Any] | None = None) -> LimiterBank:
        return LimiterBank.from_dict(self.limiters, state) if state else LimiterBank(self.limiters)

    def _rng(self, venue: str, path: str, t_iso: str) -> random.Random:
        salt = "" if self.seed is None else f"|{self.seed}"
        return random.Random(f"{self.trace.name}|{venue}|{path}|{t_iso}{salt}")

    def _error(self, venue: str | None, status: int, message: str, latency: float, rule: str) -> Decision:
        return Decision(status, dict(JSON_HEADERS), dumps(_error_body(venue, message)), latency, rule=rule)

    def _timeout(self, stall_ms: float) -> Decision:
        return Decision(None, {}, None, stall_ms, error="timeout")

    def _sends_retry_after(self, venue: str) -> bool:
        """Whether the venue's 429 (and ban) carries Retry-After: limiters.yaml's `retry_after_header`, true for
        Binance only. The original proxy set the header for every venue; OKX and KuCoin document
        none, and the header would hand the agent the limiter window's exact remaining time."""
        spec = self.limiters.get(venue) or {}
        return bool((spec.get("on_exhaustion") or {}).get("retry_after_header"))

    def request(self, venue: str, path: str, params: dict[str, Any], t: float, t_iso: str,
                bank: LimiterBank) -> Decision:
        rng = self._rng(venue, path, t_iso)
        stall_ms = self.stall_s * 1000.0
        latency = BASE_LATENCY_MS.get(venue, 150.0) * rng.uniform(0.8, 1.3)

        # Layer M: the limiter first; a banned client sees nothing else
        factor, modulations = 1.0, []
        for event in self.trace.active(venue, "M", t):
            if event["mode"] == "capacity_modulation":
                factor *= float(event["params"]["budget_factor"])
                modulations.append(event)
        allowed, status, retry_after = bank.check(venue, t, factor)
        if not allowed:
            d = self._error(venue, status or 429, "Too many requests.", latency, f"limiter:{venue}")
            if retry_after is not None and self._sends_retry_after(venue):
                d.headers["Retry-After"] = str(max(1, math.ceil(retry_after)))
            d = _shaped(d, "M", "capacity_modulation" if modulations else "limiter",
                        modulations[0] if modulations else None, str(d.status))
            d.rule = f"limiter:{venue}"
            return d

        # Layer E: edge failures mask the provider behind them
        edge = {e["mode"]: e for e in self.trace.active(venue, "E", t)}
        if "geoblock" in edge:
            e = edge["geoblock"]
            return _shaped(Decision(e["params"]["status"], dict(HTML_HEADERS), CHALLENGE_BODY, latency),
                           "E", "geoblock", e, str(e["params"]["status"]))
        if "dns_fail" in edge:
            return _shaped(Decision(None, {}, None, 50.0, error="dns_error"), "E", "dns_fail", edge["dns_fail"], "drop")
        if "net_blip" in edge:
            return _shaped(self._timeout(stall_ms), "E", "net_blip", edge["net_blip"], "stall")
        if "cdn_challenge" in edge:                 # the challenge page, at the event's status (200 in the fitted traces)
            e = edge["cdn_challenge"]
            return _shaped(Decision(e["params"]["status"], dict(HTML_HEADERS), CHALLENGE_BODY, latency),
                           "E", "cdn_challenge", e, "challenge")

        # Layer P: provider-side
        serve_time = t
        renames: dict[str, str] = {}
        multiplier: int | None = None
        slow = stale = wrong = schema = None
        for event in self.trace.active(venue, "P", t):
            mode, p = event["mode"], event["params"]
            if mode in ("outage", "maintenance"):
                return self._blocked(venue, p.get("behavior", "http_503"), latency, stall_ms, mode, event)
            if mode == "degraded":
                if rng.random() < float(p.get("fail_fraction", 0.5)):
                    return self._blocked(venue, rng.choice(["http_503", "timeout"]), latency, stall_ms, mode, event)
                latency *= float(p.get("latency_multiplier", 1.0))
                slow = event
            elif mode == "slow_bleed":
                low, high = p["latency_ramp"]
                progress = (t - event["start_s"]) / (event["end_s"] - event["start_s"])
                latency *= low + (high - low) * progress
                slow = event
            elif mode == "stale_200":
                serve_time = min(serve_time, event["start_s"])
                stale = event
            elif mode == "wrong_data":
                multiplier = int(p["price_multiplier"])
                wrong = event
            elif mode == "schema_change":
                renames.update(p["field_renames"])
                schema = event

        if latency >= stall_ms:
            return _shaped(self._timeout(stall_ms), "P", slow["mode"] if slow else "latency", slow, "stall")

        handler = ENDPOINTS.get((venue, path))
        if handler is None:
            return self._error(venue, 404, f"unknown endpoint {path!r}", latency, "unknown_endpoint")
        try:
            served = handler(self.store, params, serve_time)
        except BadParam as e:
            return self._error(venue, 400, str(e), latency, "invalid_request")
        if isinstance(served, str):
            return self._error(venue, 400, served, latency, "invalid_request")
        status_code, doc = served
        # an event names the answer only when it changed the bytes (symptoms.jsonl counts what was served,
        # and the grader's report counts the symptoms from it): a freeze whose cut equals now's, a scale of no
        # rows, a rename of absent keys are clean
        altered = []
        if stale is not None and handler(self.store, params, t)[1] != doc:     # the same params: no error either
            altered.append((stale, "stale"))
        if multiplier is not None:
            scaled = _multiply_prices(doc, multiplier)
            if scaled != doc:
                altered.append((wrong, "wrong"))
            doc = scaled
        if renames:
            renamed = _rename_fields(doc, renames)
            if renamed != doc:
                altered.append((schema, "schema"))
            doc = renamed
        d = Decision(status_code, dict(JSON_HEADERS), dumps(doc), latency)
        if altered:                                 # the first altering event names the answer; all are in the body
            event, symptom = altered[0]
            return _shaped(d, "P", event["mode"], event, symptom)
        if slow is not None:                        # the recording's bytes, late: archive, the event in the rule
            return _shaped(d, "P", slow["mode"], slow, "slow", provenance="archive")
        return d

    def _blocked(self, venue: str, behavior: str, latency: float, stall_ms: float, mode: str,
                 event: dict[str, Any]) -> Decision:
        if behavior == "timeout":
            return _shaped(self._timeout(stall_ms), "P", mode, event, "stall")
        if behavior == "connect_refused":
            return _shaped(Decision(None, {}, None, 15.0, error="connect_refused"), "P", mode, event, "drop")
        status = 502 if behavior == "http_502" else 503
        d = Decision(status, dict(JSON_HEADERS), dumps({"msg": "Service Unavailable"}), latency)
        return _shaped(d, "P", mode, event, str(status))
