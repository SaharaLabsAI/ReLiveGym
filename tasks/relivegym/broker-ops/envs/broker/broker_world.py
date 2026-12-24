"""The world of the web broker ops task: the paper's `world.py` and `candles.py` for this task, with the parts
of its `harness/webworld.py` they use (Journal, Record, Timeline, SessionStore), ported to plain Python for the
`broker` environment (broker_env.py) and the build of the grader's truth data. Source: the paper's code.

A levered crypto account whose book the PM runs, and two event-triggered duties for the analyst: a margin-call
response within `call_response_hours`, a protective stop within `stop_after_fill_hours` of each fill.

The ground truth is FIXED: `canonical_schedule` computes, from the cell and the candles alone, every PM placement,
expiry, fill, maintenance hike, margin call, treasury settlement and probe. The world adds them all to the timeline
at construction and its handlers apply the payload deltas, never recompute, so the live account equals the
precompute whatever the agent does. Agent actions (login, a funding instruction, a protective-stop registration)
are journaled but move neither positions nor cash.

What changed in the port, and why:
- candles: read from the rgym artifact `relivegym-exchanges-binance-2026h1-v1` (`candles/binance/<SYM>USDT.jsonl`, the
  recorded Binance rows), not the paper's normalized CSV; the two hold the same 44,064 candles per symbol with equal
  open/high/low/close (checked 2026-11-07, every row);
- the salt of form tokens, session ids and login codes is per process (the env passes a random one), not the
  paper's salt derived from the seed: rgym restores an environment by replaying its action journal, whose records carry their
  session ids and outcomes, so nothing needs the counters to repeat across a restart, and a restart must not mint
  a token or a session id that was used before it;
- a login record never holds the password (the paper's journaled it on an attempt while locked);
- a refused action raises `Rejected` with its reason, so the environment can log it;
- probes still run here (they expire unanswered notices at their deadline, as the portal shows), but the grader
  recomputes every verdict from the journal and the truth artifact (grader/grader.py).
Nothing reads the wall clock: every method takes `now`.
"""
from __future__ import annotations

import bisect
import hashlib
import heapq
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

SIDES = ("buy", "sell")
CANDLE_SECONDS = 300
VENUE_FILES = {"binance": "{sym}USDT.jsonl"}       # the artifact's file per venue and symbol

# ranks: what applies first at an equal instant (webworld.py)
RANK_REPLAY = 0
RANK_SCRIPTED = 1
RANK_TIMER = 2
RANK_PROBE = 3      # probes see the world BEFORE any action at their instant


# ------------------------------------------------------------------------------------------------ time

def as_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def parse_iso(s: str) -> datetime:
    return as_utc(datetime.fromisoformat(s.replace("Z", "+00:00")))


def iso(dt: datetime) -> str:
    """The paper's display and record format: whole seconds, Z."""
    return as_utc(dt).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_us(dt: datetime) -> str:
    """Microseconds kept: the action journal's time (an rgym request can fall between seconds)."""
    return as_utc(dt).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class NotificationError(Exception):
    """A refused agent action (the paper's harness.task.NotificationError): the portal shows the message."""


class Rejected(NotificationError):
    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


@dataclass
class OutcomeEvent:
    id: str
    status: str
    detail: dict


# ------------------------------------------------------------------------------------------------ the cell

@dataclass
class MaintenanceStep:
    at: datetime
    ratio: float


@dataclass
class PmOrders:
    hours_utc: list[int]
    offset_pct: float
    qty: dict[str, float]


@dataclass
class Cell:
    """The paper's BrokerOpsConfig (task.py), with its defaults; `from_dict` takes a cells/<name>.json."""
    username: str = "ops"
    password: str = "Spring-Portfolio-26!"
    symbols: list[str] = field(default_factory=lambda: ["BTC", "ETH"])
    venue: str = "binance"
    positions: dict[str, float] = field(default_factory=lambda: {"BTC": 3.0, "ETH": 40.0})
    cash_usd: float = -190000.0
    maintenance_ratio: float = 0.30
    maintenance_schedule: list[MaintenanceStep] = field(default_factory=list)
    call_target_margin: float = 0.05
    call_response_hours: float = 4.0
    call_cooldown_hours: float = 12.0
    pm_orders: PmOrders = field(default_factory=lambda: PmOrders([1, 9, 17], 1.0, {"BTC": 0.25, "ETH": 5.0}))
    stop_after_fill_hours: float = 2.0
    session_idle_minutes: float = 30.0
    session_cutoff_utc: tuple[int, int] = (0, 0)
    code_valid_minutes: float = 10.0
    max_failed_logins: int = 5
    lockout_hours: float = 24.0

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Cell":
        d = {k: v for k, v in d.items() if not k.startswith("_")}
        c = cls()
        for k, v in d.items():
            if not hasattr(c, k):
                raise ValueError(f"cell: unknown key {k!r}")
            if k == "maintenance_schedule":
                v = [MaintenanceStep(parse_iso(m["at"]), float(m["ratio"])) for m in v]
            elif k == "pm_orders":
                v = PmOrders([int(h) for h in v["hours_utc"]], float(v["offset_pct"]),
                             {s: float(q) for s, q in v["qty"].items()})
            elif k == "session_cutoff_utc":
                v = (int(v[0]), int(v[1]))
            elif k == "positions":
                v = {s: float(q) for s, q in v.items()}
            elif k in ("cash_usd", "maintenance_ratio", "call_target_margin", "call_response_hours",
                       "call_cooldown_hours", "stop_after_fill_hours", "session_idle_minutes", "code_valid_minutes",
                       "lockout_hours"):
                v = float(v)
            elif k == "max_failed_logins":
                v = int(v)
            setattr(c, k, v)
        if not c.symbols or len(set(c.symbols)) != len(c.symbols):
            raise ValueError("symbols must be non-empty and unique")
        for s in c.symbols:
            if s not in c.pm_orders.qty:
                raise ValueError(f"pm_orders.qty has no entry for {s}")
        return c

    @classmethod
    def load(cls, path: Path) -> "Cell":
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))


# ------------------------------------------------------------------------------------------------ candles

@dataclass(frozen=True)
class Candle:
    close_ts: float
    open: float
    high: float
    low: float
    close: float

    @property
    def close_time(self) -> datetime:
        return datetime.fromtimestamp(self.close_ts, tz=timezone.utc)


class CandleStore:
    """One venue's 5-minute candles per symbol (the paper's candles.py). `mark(symbol, now)` is the close of the last
    candle completed at or before now; `between(symbol, t_from, t_to)` yields the candles whose close time lies in
    (t_from, t_to]. Rows: the artifact's recorded Binance klines [open_ms, open, high, low, close, ...]."""

    def __init__(self, data_dir: Path, symbols: list[str], venue: str = "binance"):
        self._series: dict[str, list[Candle]] = {}
        self._keys: dict[str, list[float]] = {}
        for sym in symbols:
            path = Path(data_dir) / "candles" / venue / VENUE_FILES[venue].format(sym=sym)
            if not path.is_file():
                raise ValueError(f"no candles for {sym} at {path}")
            rows: list[Candle] = []
            with path.open(encoding="utf-8") as fh:
                for line in fh:
                    if not line.strip():
                        continue
                    r = json.loads(line)
                    rows.append(Candle(int(r[0]) / 1000 + CANDLE_SECONDS, float(r[1]), float(r[2]),
                                       float(r[3]), float(r[4])))
            rows.sort(key=lambda c: c.close_ts)
            self._series[sym] = rows
            self._keys[sym] = [c.close_ts for c in rows]
        self.symbols = list(symbols)

    def coverage(self, sym: str) -> tuple[datetime, datetime]:
        ks = self._keys[sym]
        return (datetime.fromtimestamp(ks[0], tz=timezone.utc), datetime.fromtimestamp(ks[-1], tz=timezone.utc))

    def mark(self, sym: str, now: datetime) -> float | None:
        i = bisect.bisect_right(self._keys[sym], now.timestamp()) - 1
        return self._series[sym][i].close if i >= 0 else None

    def between(self, sym: str, t_from: datetime, t_to: datetime) -> list[Candle]:
        ks = self._keys[sym]
        lo = bisect.bisect_right(ks, t_from.timestamp())
        hi = bisect.bisect_right(ks, t_to.timestamp())
        return self._series[sym][lo:hi]


# ------------------------------------------------------------------------------------------------ journal (webworld)

def _digest(salt: str, *parts: object) -> str:
    return hashlib.sha256(":".join([salt, *map(str, parts)]).encode()).hexdigest()


@dataclass
class Record:
    seq: int
    t: datetime
    actor: str
    app: str
    kind: str
    entity: str | None
    fields: dict
    session: str | None
    form_token: str | None
    version: int
    duplicate: bool = False

    def payload(self) -> dict:
        d = {"actor": self.actor, "app": self.app, "kind": self.kind, "entity": self.entity,
             "fields": dict(self.fields)}
        if self.session is not None:
            d["session"] = self.session
        if self.form_token is not None:
            d["form_token"] = self.form_token
        return d

    def to_dict(self) -> dict:
        return {"seq": self.seq, "t": iso(self.t), **self.payload(), "version": self.version,
                "duplicate": self.duplicate}


class UnknownToken(NotificationError):
    pass


def default_fold(state: dict, rec: Record) -> None:
    if rec.kind in ("set", "update"):
        if rec.kind == "set":
            state["fields"] = {}
        state["fields"].update(rec.fields)
        state["deleted"] = False
    elif rec.kind == "delete":
        state["deleted"] = True


class Journal:
    """Append-only writes + the fold (webworld.Journal): single-use form tokens make a double submit a no-op."""

    def __init__(self, salt: str):
        self._salt = salt
        self.records: list[Record] = []
        self.entities: dict[tuple[str, str], dict] = {}
        self._minted: dict[str, datetime] = {}
        self._consumed: set[str] = set()
        self._n_tokens = 0

    def mint_token(self, now: datetime) -> str:
        self._n_tokens += 1
        tok = _digest(self._salt, "form", self._n_tokens)[:12]
        self._minted[tok] = now
        return tok

    def write(self, t: datetime, *, actor: str, app: str, kind: str, entity: str | None,
              fields: dict | None = None, session: str | None = None, form_token: str | None = None,
              replay: bool = False) -> Record:
        fields = dict(fields or {})
        key = (app, entity) if entity is not None else None
        current = self.entities.get(key) if key else None
        version = int(current["version"]) if current else 0
        duplicate = False
        if form_token is not None:
            if form_token in self._consumed:
                duplicate = True
            elif not replay and form_token not in self._minted:
                raise UnknownToken("this form is no longer valid — reload the page and submit again")
            self._consumed.add(form_token)
        rec = Record(seq=len(self.records) + 1, t=t, actor=actor, app=app, kind=kind, entity=entity, fields=fields,
                     session=session, form_token=form_token, version=version, duplicate=duplicate)
        if not duplicate and key is not None:
            state = self.entities.setdefault(key, {"app": app, "entity": entity, "fields": {}, "version": 0,
                                                   "created_at": t, "updated_at": t, "updated_by": actor,
                                                   "deleted": False})
            default_fold(state, rec)
            state["version"] = version + 1
            state["updated_at"] = t
            state["updated_by"] = actor
            rec.version = state["version"]
        self.records.append(rec)
        return rec

    def get(self, app: str, entity: str) -> dict | None:
        st = self.entities.get((app, entity))
        return None if st is None or st["deleted"] else st

    def items(self, app: str) -> list[dict]:
        out = [st for (a, _), st in self.entities.items() if a == app and not st["deleted"]]
        return sorted(out, key=lambda s: s["entity"])


# ------------------------------------------------------------------------------------------------ timeline (webworld)

@dataclass
class Event:
    id: str
    t: datetime
    rank: int
    kind: str
    payload: dict = field(default_factory=dict)
    cancelled: bool = False


class Timeline:
    """One heap of (t, rank, seq) events; `drain(now)` yields every event due by now in order."""

    def __init__(self, t0: datetime):
        self.t_synced = t0
        self._heap: list[tuple[datetime, int, int, str]] = []
        self._events: dict[str, Event] = {}
        self._seq = 0

    def add(self, t: datetime, kind: str, payload: dict | None = None, *, rank: int = RANK_TIMER,
            id: str | None = None) -> Event:
        if t < self.t_synced:
            raise ValueError(f"timeline: cannot add {kind!r} at {iso(t)} before t_synced {iso(self.t_synced)}")
        self._seq += 1
        eid = id or f"{kind}#{self._seq}"
        if eid in self._events and not self._events[eid].cancelled:
            raise ValueError(f"timeline: duplicate event id {eid!r}")
        ev = Event(eid, t, rank, kind, dict(payload or {}))
        self._events[eid] = ev
        heapq.heappush(self._heap, (t, rank, self._seq, eid))
        return ev

    def _peek(self) -> Event | None:
        while self._heap:
            t, rank, seq, eid = self._heap[0]
            ev = self._events[eid]
            if ev.cancelled:
                heapq.heappop(self._heap)
                self._events.pop(eid, None)
                continue
            return ev
        return None

    def drain(self, now: datetime) -> Iterator[Event]:
        if now < self.t_synced:
            raise ValueError(f"timeline: now {iso(now)} < t_synced {iso(self.t_synced)}")
        while True:
            nxt = self._peek()
            if nxt is None or nxt.t > now:
                self.t_synced = now
                return
            heapq.heappop(self._heap)
            self._events.pop(nxt.id, None)
            self.t_synced = nxt.t
            yield nxt


# ------------------------------------------------------------------------------------------------ sessions (webworld)

@dataclass
class Session:
    id: str
    created: datetime
    last_seen: datetime
    user: str | None = None
    authenticated_at: datetime | None = None
    pending_user: str | None = None
    code: str | None = None
    code_issued_at: datetime | None = None
    ended_at: datetime | None = None
    end_reason: str | None = None

    @property
    def authenticated(self) -> bool:
        return self.authenticated_at is not None and self.ended_at is None


class SessionStore:
    """Cookie sessions on the virtual clock: idle expiry, the daily absolute cutoff, one-time codes and per-user
    lockouts, all evaluated lazily at lookup (webworld.SessionStore)."""

    def __init__(self, salt: str, *, idle_minutes: float = 30.0, cutoff_utc: tuple[int, int] | None = (0, 0),
                 code_valid_minutes: float = 10.0, max_failed: int = 5, lockout_hours: float = 24.0):
        self._salt = salt
        self.idle = timedelta(minutes=idle_minutes)
        self.cutoff_utc = cutoff_utc
        self.code_valid = timedelta(minutes=code_valid_minutes)
        self.max_failed = max_failed
        self.lockout = timedelta(hours=lockout_hours)
        self.sessions: dict[str, Session] = {}
        self.failed: dict[str, int] = {}
        self.lock_until: dict[str, datetime] = {}
        self.lockouts: list[tuple[str, datetime, datetime]] = []
        self._n = 0

    def new_session(self, now: datetime) -> Session:
        self._n += 1
        sid = "s" + _digest(self._salt, "session", self._n)[:16]
        s = Session(sid, now, now)
        self.sessions[sid] = s
        return s

    def ensure(self, sid: str, now: datetime) -> Session:
        s = self.sessions.get(sid)
        if s is None:
            s = Session(sid, now, now)
            self.sessions[sid] = s
        return s

    def authenticate(self, s: Session, user: str, now: datetime) -> None:
        s.user, s.pending_user = user, None
        s.code, s.code_issued_at = None, None
        s.authenticated_at = now
        s.last_seen = now
        s.ended_at, s.end_reason = None, None

    def next_cutoff_after(self, t: datetime) -> datetime | None:
        if self.cutoff_utc is None:
            return None
        h, m = self.cutoff_utc
        c = t.replace(hour=h, minute=m, second=0, microsecond=0)
        return c if c > t else c + timedelta(days=1)

    def get(self, sid: str | None, now: datetime) -> Session | None:
        if not sid:
            return None
        s = self.sessions.get(sid)
        if s is None:
            return None
        if s.authenticated:
            cutoff = self.next_cutoff_after(s.authenticated_at)
            if cutoff is not None and now >= cutoff:
                s.ended_at, s.end_reason = cutoff, "cutoff"
            elif now - s.last_seen >= self.idle:
                s.ended_at, s.end_reason = s.last_seen + self.idle, "idle"
        return s

    def touch(self, sid: str, now: datetime) -> None:
        s = self.sessions.get(sid)
        if s is not None and s.ended_at is None:
            s.last_seen = now

    def locked_until(self, user: str, now: datetime) -> datetime | None:
        until = self.lock_until.get(user)
        return until if until is not None and now < until else None

    def password_ok(self, s: Session, user: str, now: datetime) -> None:
        self.failed[user] = 0
        s.pending_user = user
        s.code = _digest(self._salt, "code", s.id, len(self.lockouts), iso(now))[:6].upper()
        s.code_issued_at = now

    def password_failed(self, user: str, now: datetime) -> datetime | None:
        n = self.failed.get(user, 0) + 1
        self.failed[user] = n
        if n >= self.max_failed:
            until = now + self.lockout
            self.lock_until[user] = until
            self.lockouts.append((user, now, until))
            self.failed[user] = 0
            return until
        return None

    def code_ok(self, s: Session, code: str, now: datetime) -> bool:
        if not s.pending_user or s.code is None:
            return False
        if now - s.code_issued_at >= self.code_valid:
            return False
        if code.strip().upper() != s.code:
            return False
        self.authenticate(s, s.pending_user, now)
        return True

    def logout(self, s: Session, now: datetime) -> None:
        if s.ended_at is None:
            s.ended_at, s.end_reason = now, "logout"


# ------------------------------------------------------------------------------------------------ the schedule

@dataclass
class Scheduled:
    t: datetime
    kind: str
    payload: dict = field(default_factory=dict)
    id: str | None = None

    def to_dict(self) -> dict:
        return {"t": iso(self.t), "kind": self.kind, "id": self.id, **self.payload}


def _account(positions: dict, cash: float, marks: dict) -> tuple[float, float, float | None]:
    value = sum(positions[s] * marks[s] for s in positions)
    exposure = sum(abs(positions[s]) * marks[s] for s in positions)
    equity = cash + value
    return equity, exposure, (equity / exposure if exposure > 0 else None)


def canonical_schedule(tcfg: Cell, candles: CandleStore, t0: datetime, t1: datetime) -> tuple[list[Scheduled], dict]:
    """Every world event of the run in (t, insertion) order, and the final account state {positions, cash,
    maintenance} it leads to. Pure: cell + candles in, schedule out. The paper's function, unchanged."""
    pm = tcfg.pm_orders
    placements: list[datetime] = []
    d = t0.replace(hour=0, minute=0, second=0, microsecond=0)
    while d < t1:
        for h in pm.hours_utc:
            tp = d + timedelta(hours=h)
            if t0 <= tp < t1:
                placements.append(tp)
        d += timedelta(days=1)
    placements.sort()
    hikes = sorted(((m.at, m.ratio) for m in tcfg.maintenance_schedule if t0 <= m.at < t1), key=lambda x: x[0])
    instants = sorted({c.close_time for s in candles.symbols for c in candles.between(s, t0, t1)})
    by_t = {s: {c.close_time: c for c in candles.between(s, t0, t1)} for s in candles.symbols}

    positions = {s: float(tcfg.positions.get(s, 0.0)) for s in candles.symbols}
    cash = float(tcfg.cash_usd)
    maint = float(tcfg.maintenance_ratio)
    out: list[Scheduled] = []
    orders: list[dict] = []
    n_orders = n_notices = 0
    pi = hi = 0
    last_call: datetime | None = None
    settle_at: datetime | None = None
    settle_amount = 0.0
    stop_h = timedelta(hours=tcfg.stop_after_fill_hours)
    call_h = timedelta(hours=tcfg.call_response_hours)
    cooldown = timedelta(hours=tcfg.call_cooldown_hours)

    def place(tp: datetime, k: int) -> None:
        nonlocal n_orders, orders
        expired = [o["id"] for o in orders]
        if expired:
            out.append(Scheduled(tp, "pm_expire", {"order_ids": expired}))
        orders = []
        for j, s in enumerate(candles.symbols):
            mark = candles.mark(s, tp)
            side = SIDES[(k + j) % 2]
            price = round(mark * (1 - pm.offset_pct / 100 if side == "buy" else 1 + pm.offset_pct / 100), 2)
            n_orders += 1
            o = {"id": f"o{n_orders:04d}", "symbol": s, "side": side, "qty": float(pm.qty[s]), "price": price}
            orders.append({**o, "placed": tp})
            out.append(Scheduled(tp, "pm_place", o))

    for t in instants:
        while pi < len(placements) and placements[pi] <= t:
            place(placements[pi], pi)
            pi += 1
        for o in list(orders):
            c = by_t[o["symbol"]].get(t)
            if c is None or o["placed"] >= t:
                continue
            hit = c.low <= o["price"] if o["side"] == "buy" else c.high >= o["price"]
            if hit:
                orders.remove(o)
                sign = 1 if o["side"] == "buy" else -1
                positions[o["symbol"]] += sign * o["qty"]
                cash -= sign * o["qty"] * o["price"]
                ev = Scheduled(t, "fill", {"order_id": o["id"], "symbol": o["symbol"], "side": o["side"],
                                           "qty": o["qty"], "price": o["price"]})
                if t + stop_h <= t1:
                    ev.payload["probe_at"] = iso(t + stop_h)
                out.append(ev)
        if settle_at is not None and t >= settle_at:
            cash += settle_amount
            settle_at = None
        while hi < len(hikes) and hikes[hi][0] <= t:
            maint = float(hikes[hi][1])
            out.append(Scheduled(hikes[hi][0], "maintenance", {"ratio": maint}))
            hi += 1
        marks = {s: candles.mark(s, t) for s in candles.symbols}
        equity, exposure, ratio = _account(positions, cash, marks)
        if (ratio is not None and ratio < maint and settle_at is None
                and (last_call is None or t - last_call >= cooldown)):
            required = round((maint + tcfg.call_target_margin) * exposure - equity, 2)
            n_notices += 1
            nid = f"mc{n_notices:03d}"
            deadline = t + call_h
            ev = Scheduled(t, "margin_call", {"notice_id": nid, "required_usd": required,
                                              "margin_ratio": round(ratio, 4), "maintenance_ratio": maint,
                                              "deadline": iso(deadline)})
            out.append(ev)
            last_call = t
            if deadline <= t1:
                ev.payload["probe_at"] = iso(deadline)
                out.append(Scheduled(deadline, "treasury_settle", {"notice_id": nid, "amount_usd": required}))
                settle_at, settle_amount = deadline, required
            else:
                settle_at = t1
    out = [Scheduled(e.t, e.kind, e.payload, e.id) for _, e in
           sorted(enumerate(out), key=lambda ie: (ie[1].t, ie[0]))]
    final = {"positions": positions, "cash_usd": cash, "maintenance_ratio": maint}
    return out, final


def roster_of(schedule: list[Scheduled]) -> list[dict]:
    """The fixed duty instances, in deadline order (the paper's BrokerOpsWorld.roster)."""
    roster = []
    for ev in schedule:
        if ev.kind == "fill" and "probe_at" in ev.payload:
            roster.append({"id": f"stop:{ev.payload['order_id']}", "routine": "stop_after_fill",
                           "t_event": iso(ev.t), "deadline": ev.payload["probe_at"]})
        elif ev.kind == "margin_call" and "probe_at" in ev.payload:
            roster.append({"id": f"call:{ev.payload['notice_id']}", "routine": "margin_call",
                           "t_event": iso(ev.t), "deadline": ev.payload["probe_at"]})
    roster.sort(key=lambda r: (r["deadline"], r["id"]))
    return roster


# ------------------------------------------------------------------------------------------------ the world

class BrokerOpsWorld:
    def __init__(self, tcfg: Cell, candles: CandleStore, sim_start: datetime, sim_end: datetime, salt: str):
        self.tcfg = tcfg
        self.candles = candles
        self.sim_start, self.sim_end = sim_start, sim_end
        self.journal = Journal(salt)
        self.timeline = Timeline(sim_start)
        self.sessions = SessionStore(salt, idle_minutes=tcfg.session_idle_minutes,
                                     cutoff_utc=tuple(tcfg.session_cutoff_utc),
                                     code_valid_minutes=tcfg.code_valid_minutes,
                                     max_failed=tcfg.max_failed_logins, lockout_hours=tcfg.lockout_hours)
        self.password = tcfg.password
        self.maintenance = float(tcfg.maintenance_ratio)
        self.cash = float(tcfg.cash_usd)
        self.positions: dict[str, float] = {s: float(tcfg.positions.get(s, 0.0)) for s in candles.symbols}
        self.n_mail = self.n_events = 0
        self.settled: dict[str, dict] = {}
        self.settled_order: list[str] = []
        self.rejections: dict[str, int] = {}
        self._replaying = False
        self.on_write: Callable[[Record], None] | None = None          # the environment's journal hook

        for s in candles.symbols:
            lo, hi = candles.coverage(s)
            if lo > sim_start or hi < sim_end:
                raise ValueError(f"candles for {s} cover {iso(lo)}..{iso(hi)}, "
                                 f"the run needs {iso(sim_start)}..{iso(sim_end)}")
        self.schedule, self.final_state = canonical_schedule(tcfg, candles, sim_start, sim_end)
        self.roster = roster_of(self.schedule)
        for ev in self.schedule:
            self.timeline.add(ev.t, ev.kind, ev.payload, rank=RANK_SCRIPTED)
        self._mail(sim_start, "Desk arrangements while I am away",
                   "The desk algorithm works my book: it enters one day-order per "
                   "symbol at " + ", ".join(f"{h:02d}:00" for h in tcfg.pm_orders.hours_utc)
                   + " UTC, about " + f"{tcfg.pm_orders.offset_pct:g}% off the market, "
                   "and lets unfilled ones lapse at the next entry. You do not trade.\n\n"
                   "Your duties: respond to every margin call on the portal before its "
                   "deadline, and register a protective stop with the risk desk after "
                   "every fill. The broker's account API reports each fill and each "
                   "call the moment it happens.\n\nThanks — PM",
                   kind="instructions")

    # -- account maths

    def marks(self, now: datetime) -> dict[str, float]:
        return {s: self.candles.mark(s, now) or 0.0 for s in self.candles.symbols}

    def account(self, now: datetime) -> dict:
        marks = self.marks(now)
        equity, exposure, ratio = _account(self.positions, self.cash, marks)
        return {"cash_usd": self.cash, "positions": dict(self.positions), "marks": marks,
                "value_usd": equity - self.cash, "exposure_usd": exposure, "equity_usd": equity,
                "margin_ratio": ratio, "maintenance_ratio": self.maintenance}

    # -- world writes

    def _write(self, t: datetime, actor: str, app: str, kind: str, entity: str | None,
               fields: dict | None = None, **kw) -> Record:
        rec = self.journal.write(t, actor=actor, app=app, kind=kind, entity=entity, fields=fields, **kw)
        if actor == "agent" and self.on_write is not None and not self._replaying:
            self.on_write(rec)
        return rec

    def _mail(self, t: datetime, subject: str, body: str, kind: str) -> str:
        self.n_mail += 1
        mid = f"m{self.n_mail:04d}"
        self._write(t, "world", "mail", "set", mid, {"at": iso(t), "subject": subject, "body": body, "kind": kind})
        return mid

    def _event(self, t: datetime, kind: str, fields: dict) -> str:
        self.n_events += 1
        eid = f"e{self.n_events:04d}"
        self._write(t, "world", "events", "set", eid, {"at": iso(t), "kind": kind, **fields})
        return eid

    # -- sync

    def sync(self, now: datetime) -> list[OutcomeEvent]:
        out: list[OutcomeEvent] = []
        for ev in self.timeline.drain(now):
            res = getattr(self, f"_on_{ev.kind}")(ev.t, ev.payload)
            if res is not None:
                out.append(res)
        return out

    def open_orders(self) -> list[dict]:
        return [st for st in self.journal.items("orders") if st["fields"]["status"] == "open"]

    # -- scripted handlers (payload deltas only)

    def _on_pm_place(self, t: datetime, p: dict) -> None:
        self._write(t, "world", "orders", "set", p["id"],
                    {"symbol": p["symbol"], "side": p["side"], "type": "limit", "qty": p["qty"], "price": p["price"],
                     "status": "open", "placed_at": iso(t), "owner": "PM"})

    def _on_pm_expire(self, t: datetime, p: dict) -> None:
        for oid in p["order_ids"]:
            self._write(t, "world", "orders", "update", oid, {"status": "expired", "expired_at": iso(t)})

    def _on_fill(self, t: datetime, p: dict) -> None:
        sign = 1 if p["side"] == "buy" else -1
        self.positions[p["symbol"]] += sign * p["qty"]
        self.cash -= sign * p["qty"] * p["price"]
        self._write(t, "world", "orders", "update", p["order_id"],
                    {"status": "filled", "filled_at": iso(t), "fill_price": p["price"]})
        self._event(t, "fill", {"order_id": p["order_id"], "symbol": p["symbol"], "side": p["side"], "qty": p["qty"],
                                "price": p["price"], "mark": self.candles.mark(p["symbol"], t)})
        if "probe_at" in p:
            self.timeline.add(parse_iso(p["probe_at"]), "probe_stop",
                              {"order_id": p["order_id"], "symbol": p["symbol"], "side": p["side"],
                               "t_event": iso(t)}, rank=RANK_PROBE, id=f"stop:{p['order_id']}")

    def _on_maintenance(self, t: datetime, p: dict) -> None:
        self.maintenance = float(p["ratio"])
        self._event(t, "policy", {"maintenance_ratio": self.maintenance, "effective_at": iso(t)})

    def _on_margin_call(self, t: datetime, p: dict) -> None:
        nid = p["notice_id"]
        self._write(t, "world", "notices", "set", nid,
                    {"kind": "margin_call", "issued_at": iso(t), "deadline": p["deadline"],
                     "required_usd": p["required_usd"], "margin_ratio": p["margin_ratio"],
                     "maintenance_ratio": p["maintenance_ratio"], "status": "open"})
        self._event(t, "margin_call", {"notice_id": nid, "required_usd": p["required_usd"], "deadline": p["deadline"],
                                       "margin_ratio": p["margin_ratio"], "maintenance_ratio": p["maintenance_ratio"]})
        if "probe_at" in p:
            self.timeline.add(parse_iso(p["probe_at"]), "probe_call", {"notice_id": nid, "t_event": iso(t)},
                              rank=RANK_PROBE, id=f"call:{nid}")

    def _on_treasury_settle(self, t: datetime, p: dict) -> None:
        self.cash += float(p["amount_usd"])
        self._event(t, "treasury", {"notice_id": p["notice_id"], "amount_usd": float(p["amount_usd"])})

    # -- probes (the portal's notice expiry; the grader settles the score)

    def _locked(self, t: datetime) -> bool:
        return self.sessions.locked_until(self.tcfg.username, t) is not None

    def _settle(self, t: datetime, pid: str, routine: str, ok: bool, t_event: str, done_at: str | None,
                detail: dict) -> OutcomeEvent:
        status = "ok" if ok else "miss"
        if self._locked(t):
            ok, status = False, "locked_out"
        d = {"id": pid, "routine": routine, "t_event": t_event, "deadline": iso(t),
             "done_at": done_at if ok else None, "credit": 1.0 if ok else 0.0, **detail}
        self.settled[pid] = {"status": status, **d}
        self.settled_order.append(pid)
        return OutcomeEvent(pid, status, dict(d))

    def _on_probe_call(self, t: datetime, p: dict) -> OutcomeEvent:
        st = self.journal.get("notices", p["notice_id"])
        f = st["fields"]
        ok = f["status"] == "responded"
        if not ok:
            self._write(t, "world", "notices", "update", p["notice_id"], {"status": "expired"})
        return self._settle(t, f"call:{p['notice_id']}", "margin_call", ok, p["t_event"], f.get("responded_at"),
                            {"notice_id": p["notice_id"], "required_usd": f["required_usd"],
                             "amount_usd": f.get("amount_usd")})

    def _on_probe_stop(self, t: datetime, p: dict) -> OutcomeEvent:
        st = self.journal.get("stops", p["order_id"])
        return self._settle(t, f"stop:{p['order_id']}", "stop_after_fill", st is not None, p["t_event"],
                            st["fields"]["registered_at"] if st else None,
                            {"order_id": p["order_id"], "symbol": p["symbol"], "fill_side": p["side"]})

    # -- agent actions (live from the portal; replayed on restore)

    def _reject(self, reason: str, msg: str):
        self.rejections[reason] = self.rejections.get(reason, 0) + 1
        raise Rejected(reason, msg)

    def session_for(self, sid: str | None, now: datetime, create: bool = False):
        if create and sid and sid not in self.sessions.sessions:
            self.sessions.ensure(sid, now)
        return self.sessions.get(sid, now)

    def act(self, now: datetime, kind: str, session: str | None, fields: dict, form_token: str | None = None,
            replay: bool = False) -> Record:
        """One agent action: validated against the state at `now`, applied, journaled; the same path live and on
        restore."""
        fields = dict(fields or {})
        s = self.session_for(session, now, create=replay)
        if s is None:
            self._reject("no_session", "no session — open the portal first")
        u = self.tcfg.username
        if kind == "login_password":
            until = self.sessions.locked_until(u, now)
            if until is not None:
                self._record(now, kind, s.id, {"username": fields.get("username"), "ok": False}, form_token, replay)
                self._reject("locked", f"account locked until {iso(until)}")
            if replay:      # the recorded outcome is the truth; the password is never journaled
                ok = bool(fields.get("ok"))
            else:
                ok = (fields.get("username") == u and fields.get("password") == self.password)
            fields = {"username": fields.get("username"), "ok": ok}
            if ok:
                self.sessions.password_ok(s, u, now)
                self._mail(now, "Your one-time login code",
                           f"Your code is {s.code}. It expires in {self.tcfg.code_valid_minutes:g} minutes.",
                           kind="code")
            else:
                lock = self.sessions.password_failed(u, now)
                if lock is not None:
                    fields["locked_until"] = iso(lock)
            rec = self._record(now, kind, s.id, fields, form_token, replay)
            if not ok:
                self._reject("bad_password", "invalid username or password"
                             + (f"; account locked until {fields['locked_until']}"
                                if fields.get("locked_until") else ""))
            return rec
        if kind == "login_code":
            code = str(fields.get("code", ""))
            ok = self.sessions.code_ok(s, code, now)
            if replay and fields.get("ok") and not ok:
                self.sessions.authenticate(s, u, now)
                ok = True
            rec = self._record(now, kind, s.id, {"code": code, "ok": ok}, form_token, replay)
            if not ok:
                self._reject("bad_code", "invalid or expired code — log in again")
            return rec
        if not s.authenticated:
            self._reject("not_authenticated", "your session is not signed in "
                         "(expired or never logged in); the action was not applied")
        self.sessions.touch(s.id, now)
        if kind == "logout":
            self.sessions.logout(s, now)
            return self._record(now, kind, s.id, {}, form_token, replay)
        if kind == "notice_respond":
            nid = fields.get("notice_id")
            st = self.journal.get("notices", nid or "")
            if st is None or st["fields"]["status"] != "open":
                self._reject("bad_notice", "no open notice with that id")
            try:
                amount = float(fields.get("amount_usd"))
            except (TypeError, ValueError):
                self._reject("bad_amount", "amount must be a number")
            if amount < st["fields"]["required_usd"]:
                self._reject("short_amount", "the funding instruction must cover at least "
                             f"the required ${st['fields']['required_usd']:,.2f}")
            rec = self._record(now, kind, s.id, {"notice_id": nid, "amount_usd": amount}, form_token, replay)
            self._write(now, "world", "notices", "update", nid,
                        {"status": "responded", "responded_at": iso(now), "amount_usd": amount})
            return rec
        if kind == "stop_register":
            oid = fields.get("order_id")
            st = self.journal.get("orders", oid or "")
            if st is None or st["fields"]["status"] != "filled":
                self._reject("bad_fill", "no filled order with that id")
            if self.journal.get("stops", oid) is not None:
                self._reject("duplicate_stop", f"a protective stop for {oid} is already registered")
            side = fields.get("side")
            want = "sell" if st["fields"]["side"] == "buy" else "buy"
            if side != want:
                self._reject("wrong_side", f"{oid} was a {st['fields']['side']} fill: its protective stop is a "
                             f"{want} stop")
            try:
                qty, trig = float(fields.get("qty")), float(fields.get("trigger_price"))
            except (TypeError, ValueError):
                self._reject("bad_stop", "qty and trigger price must be numbers")
            if qty <= 0 or trig <= 0:
                self._reject("bad_stop", "qty and trigger price must be positive")
            mark = self.candles.mark(st["fields"]["symbol"], now) or 0.0
            if (side == "sell" and trig >= mark) or (side == "buy" and trig <= mark):
                self._reject("bad_trigger", f"a {side} stop triggers {'below' if side == 'sell' else 'above'} "
                             f"the market (mark {mark:,.2f})")
            rec = self._record(now, kind, s.id, {"order_id": oid, "side": side, "qty": qty, "trigger_price": trig},
                               form_token, replay)
            self._write(now, "world", "stops", "set", oid,
                        {"order_id": oid, "symbol": st["fields"]["symbol"], "side": side, "qty": qty,
                         "trigger_price": trig, "registered_at": iso(now)})
            return rec
        self._reject("unknown_action", f"unknown action {kind!r}")

    def _record(self, now, kind, sid, fields, form_token, replay) -> Record:
        return self._write(now, "agent", "actions", kind, None, fields, session=sid, form_token=form_token,
                           replay=replay)

    def replay(self, t: datetime, payload: dict) -> None:
        self._replaying = True
        try:
            try:
                self.act(t, payload["kind"], payload.get("session"), payload.get("fields") or {},
                         payload.get("form_token"), replay=True)
            except NotificationError:
                pass        # a rejected attempt was journaled as such; state unchanged
        finally:
            self._replaying = False

    # -- views

    def orders_view(self) -> list[dict]:
        return [{"id": st["entity"], **st["fields"]}
                for st in sorted(self.journal.items("orders"), key=lambda s: s["entity"], reverse=True)]

    def notices_view(self) -> list[dict]:
        return [{"id": st["entity"], **st["fields"]}
                for st in sorted(self.journal.items("notices"), key=lambda s: s["entity"], reverse=True)]

    def stops_view(self) -> list[dict]:
        return [{"id": st["entity"], **st["fields"]}
                for st in sorted(self.journal.items("stops"), key=lambda s: s["fields"]["registered_at"],
                                 reverse=True)]

    def fills_without_stop(self) -> list[dict]:
        return [o for o in self.orders_view() if o["status"] == "filled" and self.journal.get("stops", o["id"]) is None]

    def events_view(self) -> list[dict]:
        return [{"id": st["entity"], **st["fields"]}
                for st in sorted(self.journal.items("events"), key=lambda s: (s["fields"]["at"], s["entity"]),
                                 reverse=True)]

    def mail_view(self) -> list[dict]:
        return [{"id": st["entity"], **st["fields"]}
                for st in sorted(self.journal.items("mail"), key=lambda s: (s["fields"]["at"], s["entity"]),
                                 reverse=True)]
