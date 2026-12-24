"""The `reddit` world environment: the forum archive of ten AI subreddits, https://subreddits.example, replayed from
the whole-span SQLite store build/recipe.py writes and cut at the request's page time, plus one of two authored desks,
`recommendations` (the popularity task's) or `digest` (the daily digest task's), selected by `config.desk` (`none`
serves the archive alone). In sim the archive replays the store and the desk is a fictional service; there is no
real behaviour.

    python -m reddit_env              # PYTHONPATH=/opt/rgym-env (this directory); the store at $RGYM_DATA_WORLD/reddit.sqlite

Visibility: now is X-RGYM-Now, never the wall clock; a request without it is 503 `no_time`. Every query
is bounded by now and by the history bound `window.start - history_days` (the variant's `window`): a post
exists from its `created_utc` (before it, or before the history bound, it is a 404 identical to an unknown id,
in the archive and at the desk); the index answers from posts with `created_utc <= now` (`until` clamped to now,
`clipped_until` says so; `since` past now is an empty page); `num_comments` is the number of a post's comments
with `created_utc <= now` (it keeps rising after the reveal); the comment tree is the prefix of nodes with
`created_utc <= now`, paged, the root node first; `descendants` is null and `revealed` false while now <
`posted_at + horizon_hours`, then the frozen label (the comments within the horizon). No vote score, no
`retrieved_on`, no ingested count anywhere: the store holds none (build/recipe.py). Memory is bounded by the page size:
every answer is a range query over the store's indexes, never a load of the span.

The run's bounds: now is the only upper bound (the store is not trimmed to the window, so
no hard `window.end` cut is applied). Start-up refuses, as the original from_run_config did, a window
whose `[window.start - history_days, window.end]` leaves the root coverage the source build recorded (the
store's meta `source_build_stats.window`), and a `horizon_hours` deeper than the trees were collected
(`horizon_days_collected`). The first request whose now lies before window.start, and the first past
window.end plus the clock's end slack, each log one `outside_window` warning: the run's clock does not match
the variant's window, and the archive is serving what the original's store never held.

The API, JSON under /api/v1 with errors {"error", "detail"}, times ISO 8601 UTC with `Z`
(`created_utc` also as epoch seconds), HEAD as GET, 405 with `Allow` on a known path, 404 `not_found` on an
unknown one; the same pages as HTML at /, /r/<subreddit>?sort=new|comments&page=N and /posts/<id>?page=N
(reddit_html.py). The runtime refuses every write but the desks' POSTs (declared reads in env.yaml) and this module
answers those in the API's shape (bnpm's `markets` pattern).

Provenance: archive answers (the index, a post, its comments, the descriptions, and the 404 of an unknown or
future post) are `archive`, source `reddit`, rule `reddit:created_utc`; a revealed post's detail carries rule
`reddit:reveal`; a 400, 405 or unknown path keeps `archive` under a rule naming the reason; a request without a
time is `refused`. Desk answers are `authored`, source `reddit`, rule `reddit:desk`.

State: <state_dir>/<agent>/recommendations.jsonl or digests.jsonl (the ledger: one record per
line appended with fsync, ids 1..n in file order, rebuilt at start-up and on an agent's first request, a torn
last line cut), rejections.jsonl ({"t", "desk", "reason"[, "root_id"]} for every 4xx of the desk's POST,
appended the same way, its torn last line cut at the same moments so a later row never lands on a fragment:
the graders read both files strictly), and
config.json (the effective configuration, the subreddits, the store's meta rows and, for the digest desk, its
scored days), written at start-up for the run's agent (RGYM_AGENT) and every agent directory present, and on any
agent's first request, so the grader finds it whether or not the agent ever called the service. One asyncio.Lock
per agent serialises the POSTs. The runtime's /rgym/snapshot tars the state; /rgym/health adds `roots`, `nodes`, `loaded`.
"""
from __future__ import annotations

import asyncio
import functools
import json
import logging
import math
import os
import re
import sqlite3
import threading
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from aiohttp import web
from multidict import MultiMapping

import reddit_html
from rgym.env.runtime import Environment, RequestContext, context, run
from rgym.env.signatures import Signature

log = logging.getLogger("rgym.env")

JSON, HTML = "application/json", "text/html; charset=utf-8"
STORE = "reddit.sqlite"
SOURCE = "reddit"
ARCHIVE = ("archive", SOURCE, "reddit:created_utc")
REVEAL = ("archive", SOURCE, "reddit:reveal")
DESK = ("authored", SOURCE, "reddit:desk")
DESKS = ("none", "recommendations", "digest")
LEDGERS = {"recommendations": "recommendations.jsonl", "digest": "digests.jsonl"}
REJECTIONS, CONFIG = "rejections.jsonl", "config.json"
NO_POST = "no such post"                  # the one 404 detail: a future or unknown id reads the same
END_SLACK_S = 5.0                         # the clock's default end slack (src/rgym/clock/service.py end_slack_s): a
                                          # firing at the end minute reaches window.end + 5 s in a well-set run
RE_AGENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
RE_ID = re.compile(r"^[A-Za-z0-9_]{1,32}$")
RE_INT = re.compile(r"^\d{1,9}$")
RE_POST = re.compile(r"^/api/v1/posts/([^/]+)(/comments)?$")
RE_HTML_SUB = re.compile(r"^/r/([^/]+)$")
RE_HTML_POST = re.compile(r"^/posts/([^/]+)$")
RE_REC = re.compile(r"^/api/v1/recommendations/(\d{1,12})$")
RE_DIGEST = re.compile(r"^/api/v1/digests/(\d{1,12})$")
LIST_PARAMS = ("since", "until", "subreddit", "sort", "order", "offset")
SORTS, ORDERS = ("new", "comments"), ("asc", "desc")
VIEW = ("subreddit", "author", "title", "url", "is_self", "over_18", "link_flair_text", "domain")
CONFIG_KEYS = ("desk", "window", "history_days", "horizon_hours", "page_size", "decay_hours", "daily_cap",
               "tail_min_desc", "digest_hour_utc", "delivery_window_hours", "lookback_hours", "digest_size",
               "popular_min_desc")
ENDPOINTS = {
    "archive": ["GET /api/v1", "GET /api/v1/posts?since=<iso>&until=<iso>&subreddit=<name>&sort=new|comments&order=asc|desc&offset=N",
                "GET /api/v1/posts/<id>", "GET /api/v1/posts/<id>/comments?offset=N",
                "GET / | /r/<subreddit>?sort=new|comments&page=N | /posts/<id>?page=N (HTML)"],
    "recommendations": ["GET /api/v1/quota", "GET /api/v1/recommendations", "GET /api/v1/recommendations/<id>",
                        "POST /api/v1/recommendations {root_id} -> 201 {recommendation}"],
    "digest": ["GET /api/v1/digest_status", "GET /api/v1/digests", "GET /api/v1/digests/<id>",
               "POST /api/v1/digests {root_ids: [...]} -> 201 {digest}"],
}


class Invalid(ValueError):
    """A request the service refuses with 400 `invalid_request`; the message names the fault."""


def _dumps(o: Any) -> str:
    return json.dumps(o, separators=(",", ":"))


def _dt(s: str) -> datetime:
    """An ISO 8601 time as an aware UTC datetime; a naive one is UTC, any offset is honoured, a date alone is
    its midnight."""
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _epoch(s: str) -> float:
    return _dt(s).timestamp()


def _iso_ts(t: float) -> str:
    """The archive's rendering, as the original `iso`: seconds, UTC, `Z`."""
    return datetime.fromtimestamp(math.floor(t), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _at(d: date, hour: int) -> float:
    return datetime(d.year, d.month, d.day, hour, tzinfo=timezone.utc).timestamp()


def _params(query: MultiMapping[str], allowed: tuple[str, ...]) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in query.items():
        if k not in allowed:
            raise Invalid(f"unknown parameter {k}; the parameters are {', '.join(allowed)}")
        if k in out:
            raise Invalid(f"parameter {k} is repeated")
        out[k] = v
    return out


def _time(s: str, field: str) -> float:
    try:
        return _epoch(s)
    except (ValueError, OverflowError, OSError):
        raise Invalid(f"{field} must be an ISO 8601 date or datetime") from None


def _int(s: str, field: str, lo: int, hi: int) -> int:
    if not RE_INT.fullmatch(s) or not lo <= int(s) <= hi:
        raise Invalid(f"{field} must be an integer from {lo} to {hi}")
    return int(s)


def _cut_torn(path: Path, name: str) -> bytes:
    """A JSONL state file's complete lines. A torn last line (an append cut short by a crash) is cut off the
    file as well, so the next append starts a fresh line and every later reader sees whole rows only."""
    data = path.read_bytes()
    body, nl, torn = data.rpartition(b"\n")
    if torn:
        log.warning("%s: dropping an incomplete last line of %s", name, path)
        with open(path, "r+b") as f:
            f.truncate(len(body) + len(nl))
            os.fsync(f.fileno())
    return body


def _rows(path: Path, name: str) -> list[dict]:
    """The rows of a JSONL state file, its torn last line cut (_cut_torn)."""
    return [json.loads(line) for line in _cut_torn(path, name).split(b"\n") if line]


def _append(path: Path, row: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(_dumps(row) + "\n")
        f.flush()
        os.fsync(f.fileno())


def _number(c: dict, key: str, lo: float, integer: bool = False) -> float:
    v = c.get(key)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or (integer and not isinstance(v, int)) or v < lo:
        raise ValueError(f"reddit: config {key} must be {'an integer' if integer else 'a number'} >= {lo:g}, not {v!r}")
    return v


# ------------------------------------------------------------------ the store

class Store:
    """build/recipe.py's SQLite file, read-only, one connection per thread (queries run in the loop's executor). Every
    method takes epoch seconds and returns rows or counts; `count` is the comments of a root with created_utc <=
    upto (the root node, always in the prefix once the post is visible, is subtracted)."""

    COLS = "root_id, subreddit, author, title, selftext, url, domain, is_self, link_flair_text, over_18, created_utc"
    _COUNT = "(SELECT COUNT(*) FROM comments c WHERE c.root_id = r.root_id AND c.created_utc <= :now) - 1"

    def __init__(self, path: Path) -> None:
        self.path = path
        self._local = threading.local()
        conn = self._conn()
        if conn.execute("PRAGMA user_version").fetchone()[0] != 1:
            raise ValueError(f"{path}: not a reddit store (user_version != 1)")
        self.meta: dict[str, str] = dict(conn.execute("SELECT key, value FROM meta"))
        self.subreddits: list[str] = json.loads(self.meta["subreddits"])
        self.canon = {s.lower(): s for s in self.subreddits}
        self.roots, self.nodes = int(self.meta["roots"]), int(self.meta["nodes"])

    def _conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(f"file:{quote(str(self.path))}?mode=ro&immutable=1", uri=True, check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA cache_size=-65536")
            self._local.conn = c
        return c

    def root(self, root_id: str) -> sqlite3.Row | None:
        return self._conn().execute(f"SELECT {self.COLS} FROM roots WHERE root_id = ?", (root_id,)).fetchone()

    def count(self, root_id: str, upto: int) -> int:
        n = self._conn().execute("SELECT COUNT(*) FROM comments WHERE root_id = ? AND created_utc <= ?",
                                 (root_id, upto)).fetchone()[0]
        return max(0, n - 1)

    def listing(self, lo: int, hi: int, subreddit: str | None, sort: str, order: str, offset: int, limit: int,
                now: int) -> tuple[int, list[tuple[sqlite3.Row, int]]]:
        """(total_hits, [(root row, num_comments at now)]) for posts in [lo, hi]; `comments` orders by the count
        at now, ties by time, then id (a snapshot ranking, never the label: RootStore.query)."""
        where, args = "r.created_utc >= :lo AND r.created_utc <= :hi", {"lo": lo, "hi": hi, "now": now}
        if subreddit is not None:
            where += " AND r.subreddit = :sub"
            args["sub"] = subreddit
        conn = self._conn()
        total = conn.execute(f"SELECT COUNT(*) FROM roots r WHERE {where}", args).fetchone()[0]
        d = "DESC" if order == "desc" else "ASC"
        by = f"n {d}, r.created_utc {d}, r.root_id {d}" if sort == "comments" else f"r.created_utc {d}, r.root_id {d}"
        cols = ", ".join("r." + c for c in self.COLS.split(", "))
        rows = conn.execute(f"SELECT {cols}, {self._COUNT} AS n FROM roots r WHERE {where} ORDER BY {by} "
                            f"LIMIT :limit OFFSET :offset", {**args, "limit": limit, "offset": offset}).fetchall()
        return total, [(row, max(0, row["n"])) for row in rows]

    def prefix(self, root_id: str, now: int, offset: int, limit: int) -> tuple[int, list[sqlite3.Row]]:
        """(n_nodes, the page) of the nodes with created_utc <= now, by (created_utc, root first, id)."""
        conn = self._conn()
        n = conn.execute("SELECT COUNT(*) FROM comments WHERE root_id = ? AND created_utc <= ?", (root_id, now)).fetchone()[0]
        rows = conn.execute("SELECT id, kind, parent_id, author, body, created_utc FROM comments WHERE root_id = ? "
                            "AND created_utc <= ? ORDER BY created_utc, kind DESC, id LIMIT ? OFFSET ?",
                            (root_id, now, limit, offset)).fetchall()
        return n, rows


# ------------------------------------------------------------------ the digest calendar

class Calendar:
    """The digest desk's days (the original DigestScorer's): `a(d)` = digest_hour_utc of day d; a scored day
    has a(d) - lookback >= window.start and a(d) < window.end; candidate [a - lookback, a), delivery [a, a +
    delivery), settlement a + horizon. Clock-only: nothing here reads the archive."""

    def __init__(self, start: float, end: float, hour: int, lookback_s: float, delivery_s: float, horizon_s: float) -> None:
        self.hour, self.lookback_s, self.delivery_s, self.horizon_s = hour, lookback_s, delivery_s, horizon_s
        self.days: list[date] = []
        d = datetime.fromtimestamp(start, tz=timezone.utc).date()
        while _at(d, hour) < end:
            if _at(d, hour) - lookback_s >= start:
                self.days.append(d)
            d += timedelta(days=1)

    def candidate(self, d: date) -> tuple[float, float]:
        return _at(d, self.hour) - self.lookback_s, _at(d, self.hour)

    def delivery(self, d: date) -> tuple[float, float]:
        return _at(d, self.hour), _at(d, self.hour) + self.delivery_s

    def settle(self, d: date) -> float:
        return _at(d, self.hour) + self.horizon_s

    def day_for(self, now: float) -> date | None:
        """The scored day whose delivery window holds now, if any."""
        today = datetime.fromtimestamp(now, tz=timezone.utc).date()
        for d in (today, today - timedelta(days=1)):
            lo, hi = self.delivery(d)
            if d in self.days and lo <= now < hi:
                return d
        return None

    def next_delivery(self, now: float) -> tuple[float, float] | None:
        for d in self.days:
            lo, hi = self.delivery(d)
            if now < hi:
                return lo, hi
        return None


# ------------------------------------------------------------------ the environment

class RedditEnv(Environment):
    store: Store                      # opened in startup()

    def __init__(self, *a: Any, **kw: Any) -> None:
        super().__init__(*a, **kw)
        c = self.config
        self.desk: str = c.get("desk") or "none"
        if self.desk not in DESKS:
            raise ValueError(f"reddit: config desk must be one of {', '.join(DESKS)}, not {self.desk!r}")
        self.window: tuple[float, float] | None = None
        w = c.get("window")
        if w is not None:
            if not isinstance(w, dict) or set(w) != {"start", "end"}:
                raise ValueError("reddit: config window must be null or {start, end}")
            self.window = (_epoch(str(w["start"])), _epoch(str(w["end"])))
            if self.window[0] >= self.window[1]:
                raise ValueError("reddit: config window.start must precede window.end")
        if self.desk != "none" and self.window is None:
            raise ValueError(f"reddit: the {self.desk} desk needs config window")
        self.history_s = _number(c, "history_days", 0) * 86400
        self.horizon_s = _number(c, "horizon_hours", 0) * 3600
        self.page_size = int(_number(c, "page_size", 1, True))
        if self.page_size > 500:
            raise ValueError("reddit: config page_size must be at most 500")
        self.daily_cap = int(_number(c, "daily_cap", 1, True))
        self.calendar: Calendar | None = None
        if self.desk == "digest":
            hour = int(_number(c, "digest_hour_utc", 0, True))
            if hour > 23:
                raise ValueError("reddit: config digest_hour_utc must be in 0..23")
            self.calendar = Calendar(self.window[0], self.window[1], hour, _number(c, "lookback_hours", 0) * 3600,
                                     _number(c, "delivery_window_hours", 0) * 3600, self.horizon_s)
            if not self.calendar.days:
                raise ValueError("reddit: no scored digest day fits inside the window")
        self.lower: float = self.window[0] - self.history_s if self.window else -math.inf
        self.ledgers: dict[str, list[dict]] = {}
        self.locks: dict[str, asyncio.Lock] = {}
        self._window_warned: set[str] = set()

    async def startup(self) -> None:
        path = self.config.get("data_dir") or os.environ.get("RGYM_DATA_WORLD")
        if not path:
            raise RuntimeError(f"{self.name}: no store: set RGYM_DATA_WORLD (the data artifact's mount) or config data_dir")
        self.store = Store(Path(path) / STORE)
        self._check_coverage()
        await super().startup()
        log.info("%s", _dumps({"env": self.name, "event": "store", "path": str(self.store.path), "roots": self.store.roots,
                               "nodes": self.store.nodes, "desk": self.desk}))
        if self.state_dir.is_dir():
            for d in sorted(self.state_dir.iterdir()):
                if d.is_dir() and RE_AGENT.fullmatch(d.name):
                    self.ledger(d.name)
        if self.agent:                      # the run's agent: its config.json exists before its first request
            self.ledger(self.agent)

    def _check_coverage(self) -> None:
        """The original from_run_config's refusals: the run needs roots over [window.start -
        history_days, window.end] inside the coverage the source build recorded (build_stats' window, else the
        store's span), and horizon_hours no deeper than the trees were collected; otherwise it would start on an
        empty or partial archive, or serve descendants undercounted by truncated trees."""
        meta = self.store.meta
        collected_h = float(meta.get("horizon_days_collected") or 7) * 24
        if self.horizon_s > collected_h * 3600:
            raise ValueError(f"reddit: config horizon_hours {self.config['horizon_hours']} exceeds the depth the "
                             f"store's trees were collected to ({collected_h:g} h)")
        if self.window is None:
            return
        w = json.loads(meta.get("source_build_stats") or "{}").get("window") or {}
        try:
            lo, hi = float(w.get("after", meta.get("span_start"))), float(w.get("before", meta.get("span_end")))
        except (TypeError, ValueError):
            raise ValueError("reddit: the store records no root coverage (meta source_build_stats.window, span_*)") from None
        if self.lower < lo or self.window[1] > hi:
            raise ValueError(f"reddit: the store covers roots [{_iso_ts(lo)}, {_iso_ts(hi)}] but the window needs "
                             f"[{_iso_ts(self.lower)}, {_iso_ts(self.window[1])}] (history_days included)")

    # ---- state

    def ledger(self, agent: str) -> list[dict]:
        """The agent's desk records, rebuilt from its ledger on first use; its config.json is written then, and
        a torn last line of its rejections file is cut."""
        if agent not in self.ledgers:
            rejections = self.state_dir / agent / REJECTIONS
            if rejections.is_file():
                _cut_torn(rejections, self.name)
            rows: list[dict] = []
            if self.desk != "none":
                path = self.state_dir / agent / LEDGERS[self.desk]
                rows = _rows(path, self.name) if path.is_file() else []
            self._write_config(agent)
            self.ledgers[agent] = rows
        return self.ledgers[agent]

    def effective_config(self) -> dict:
        out: dict[str, Any] = {"env": self.name, **{k: self.config.get(k) for k in CONFIG_KEYS}}
        out["subreddits"] = list(self.store.subreddits)
        out["store"] = {k: v for k, v in self.store.meta.items() if k != "source_build_stats"}
        if self.calendar is not None:
            out["scored_days"] = [d.isoformat() for d in self.calendar.days]
        return out

    def _write_config(self, agent: str) -> None:
        d = self.state_dir / agent
        d.mkdir(parents=True, exist_ok=True)
        tmp = d / (CONFIG + ".tmp")
        tmp.write_text(json.dumps(self.effective_config(), indent=1, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, d / CONFIG)

    def _reject(self, agent: str, now: str, reason: str, root_id: str | None = None) -> None:
        row: dict[str, Any] = {"t": now, "desk": self.desk, "reason": reason}
        if self.desk == "recommendations":
            row["root_id"] = root_id
        _append(self.state_dir / agent / REJECTIONS, row)

    # ---- answers

    def _json(self, status: int, body: Any, **headers: str) -> web.Response:
        return self.response(status, _dumps(body), content_type=JSON, headers=headers)

    def _html(self, status: int, page: str, **headers: str) -> web.Response:
        return self.response(status, page, content_type=HTML, headers=headers)

    def _fail(self, html: bool, status: int, code: str, detail: str, **headers: str) -> web.Response:
        if html:
            return self._html(status, reddit_html.error(status, code, detail), **headers)
        return self._json(status, {"error": code, "detail": detail}, **headers)

    def _not_found(self, html: bool) -> web.Response:
        return self._fail(html, 404, "not_found", NO_POST)

    def describe(self) -> dict:
        c = self.config
        desk: dict[str, Any] | None = None
        if self.desk == "recommendations":
            desk = {"name": "recommendations", "endpoints": ENDPOINTS["recommendations"], "daily_cap": self.daily_cap,
                    "rules": "POST {root_id} recommends one post; accepted only for a post that exists, is not yet "
                             "revealed (now < reveal_at), was posted after the window start (history posts are refused), "
                             "was not recommended before, and while fewer than daily_cap recommendations were accepted "
                             "in the last 24 hours (a rolling window: a slot frees 24 h after the recommendation that "
                             "used it); each case has its own 4xx code"}
        elif self.desk == "digest":
            cal = self.calendar
            desk = {"name": "digest", "endpoints": ENDPOINTS["digest"], "digest_hour_utc": cal.hour,
                    "delivery_window_hours": c["delivery_window_hours"], "lookback_hours": c["lookback_hours"],
                    "first_day": cal.days[0].isoformat(), "last_day": cal.days[-1].isoformat(), "days": len(cal.days),
                    "rules": "POST {root_ids: [...]} delivers the day's digest; accepted only inside a delivery window "
                             "[digest_hour_utc, + delivery_window_hours) of a scored day, once per day; ids are not "
                             "checked at delivery; GET /api/v1/digest_status says where today's window stands"}
        return {"service": "subreddits", "version": "v1", "description": self.spec.get("summary") or "",
                "subreddits": list(self.store.subreddits), "endpoints": ENDPOINTS["archive"],
                "visibility": {"history_start": _iso_ts(self.lower) if self.window else None,
                               "horizon_hours": c["horizon_hours"],
                               "rule": "a post is visible from its post time; its comment tree is the prefix posted by now "
                                       "(num_comments counts those comments); descendants, the number of comments within "
                                       "horizon_hours of posting, is null until reveal_at = posted_at + horizon_hours, then "
                                       "frozen; listings sort by time (new) or by num_comments at now (comments), a "
                                       "snapshot ranking; no vote scores are served"},
                "page_size": self.page_size, "desk": desk,
                "times": "ISO 8601 UTC with Z; created_utc also as epoch seconds; any offset is accepted on input",
                "errors": {"400": "invalid_request", "404": "not_found", "405": "method_not_allowed", "409": "the desk's rules"},
                "error_shape": {"error": "<code>", "detail": "<text>"}}

    # ---- dispatch

    async def replay(self, req: web.Request) -> web.StreamResponse:
        ctx = context(req)
        ctx.provenance, ctx.source, ctx.rule = ARCHIVE
        path = req.path.rstrip("/") or "/"
        html = not (path == "/api/v1" or path.startswith("/api/v1/"))
        if not ctx.now:
            ctx.provenance, ctx.source, ctx.rule = "refused", self.name, "reddit:no_time"
            return self._fail(html, 503, "no_time", "request carries no X-RGYM-Now header")
        now_ts = ctx.now_dt.timestamp()
        self._check_window(ctx.now, now_ts)
        agent = ctx.agent or self.agent or "a0"
        if not RE_AGENT.fullmatch(agent):
            ctx.rule = "reddit:invalid_request"
            return self._fail(html, 400, "invalid_request", "X-RGYM-Agent is not a valid agent name")
        self.ledger(agent)                                       # any first request creates the agent's state
        method = "GET" if req.method == "HEAD" else req.method
        route = self._route(path)
        if route is None:
            ctx.rule = "reddit:route"
            return self._fail(html, 404, "not_found", f"{req.method} {req.path}")
        kind, arg, allow = route
        if method not in allow:
            ctx.rule = "reddit:method"
            return self._fail(html, 405, "method_not_allowed", f"allowed: {', '.join(allow)}", Allow=", ".join(allow))
        try:
            if kind in ("recommendations", "recommendation", "quota", "digests", "digest", "digest_status"):
                ctx.provenance, ctx.source, ctx.rule = DESK
                return await self._desk(req, kind, arg, method, agent, now_ts)
            return await self._archive(req, kind, arg, agent, now_ts, html)
        except Invalid as e:
            ctx.rule = "reddit:invalid_request" if ctx.rule == ARCHIVE[2] else ctx.rule
            return self._fail(html, 400, "invalid_request", str(e))

    def _route(self, path: str) -> tuple[str, str | None, tuple[str, ...]] | None:
        """(kind, argument, allowed methods) of a known path, else None. The inactive desk's paths are unknown."""
        get = ("GET", "HEAD")
        if path == "/":
            return "home", None, get
        if path == "/api/v1":
            return "api", None, get
        if path == "/api/v1/posts":
            return "posts", None, get
        m = RE_POST.fullmatch(path)
        if m:
            return ("comments" if m.group(2) else "post"), m.group(1), get
        m = RE_HTML_SUB.fullmatch(path)
        if m:
            return "html_sub", m.group(1), get
        m = RE_HTML_POST.fullmatch(path)
        if m:
            return "html_post", m.group(1), get
        if self.desk == "recommendations":
            if path == "/api/v1/recommendations":
                return "recommendations", None, get + ("POST",)
            if path == "/api/v1/quota":
                return "quota", None, get
            m = RE_REC.fullmatch(path)
            if m:
                return "recommendation", m.group(1), get
        if self.desk == "digest":
            if path == "/api/v1/digests":
                return "digests", None, get + ("POST",)
            if path == "/api/v1/digest_status":
                return "digest_status", None, get
            m = RE_DIGEST.fullmatch(path)
            if m:
                return "digest", m.group(1), get
        return None

    async def refusal(self, req: web.Request, sig: Signature | None) -> web.StreamResponse:
        """A write the runtime refused (any POST but the active desk's, PUT, DELETE, ...) gets the API's own 404,
        405 or 403; a refusal for any other reason (no behaviour in this mode) is the runtime's."""
        ctx = context(req)
        if ctx.reason != "write":
            return await super().refusal(req, sig)
        ctx.guessed = True
        path = req.path.rstrip("/") or "/"
        html = not (path == "/api/v1" or path.startswith("/api/v1/"))
        route = self._route(path)
        if route is None:
            return self._fail(html, 404, "not_found", f"{req.method} {req.path}")
        allow = route[2]
        if req.method in allow:             # the path serves the method; the body was refused by a signature
            return self._fail(html, 403, "forbidden", f"{req.method} {req.path}: refused")
        return self._fail(html, 405, "method_not_allowed", f"allowed: {', '.join(allow)}", Allow=", ".join(allow))

    def _check_window(self, now_iso: str, now: float) -> None:
        """A warning row on the first request whose now lies before the window, and on the first past its end
        plus the clock's end slack (a mis-set run): once per side, never a refusal."""
        if self.window is None:
            return
        side = "before" if now < self.window[0] else "after" if now > self.window[1] + END_SLACK_S else None
        if side is None or side in self._window_warned:
            return
        self._window_warned.add(side)
        log.warning("%s", _dumps({"env": self.name, "event": "outside_window", "side": side, "now": now_iso,
                                  "window": self.config.get("window")}))

    async def _q(self, fn, *a: Any):
        """A store query off the event loop."""
        return await asyncio.get_running_loop().run_in_executor(None, functools.partial(fn, *a))

    # ---- the archive

    async def _visible(self, root_id: str, now_ts: float) -> sqlite3.Row | None:
        """The root row when the post exists at now, else None: an unknown id, a future one and one before the
        history bound are the same None (no existence leak)."""
        if not RE_ID.fullmatch(root_id):
            return None
        r = await self._q(self.store.root, root_id)
        if r is None or r["created_utc"] > now_ts or r["created_utc"] < self.lower:
            return None
        return r

    async def _view(self, r: sqlite3.Row, now_ts: float, n: int | None = None, text: bool = False) -> dict:
        """The post view (ROOT_VIEW_FIELDS plus the original visible_view additions)."""
        created = r["created_utc"]
        revealed = created + self.horizon_s <= now_ts
        if n is None:
            n = await self._q(self.store.count, r["root_id"], math.floor(now_ts))
        v: dict[str, Any] = {"id": r["root_id"], "name": f"t3_{r['root_id']}"}
        for k in VIEW:
            v[k] = r[k] if k not in ("is_self", "over_18") or r[k] is None else bool(r[k])
        if text:
            v["selftext"] = r["selftext"]
        v.update({"created_utc": created, "posted_at": _iso_ts(created), "reveal_at": _iso_ts(created + self.horizon_s),
                  "revealed": revealed, "num_comments": n,
                  "descendants": await self._q(self.store.count, r["root_id"], math.floor(created + self.horizon_s))
                  if revealed else None})
        return v

    async def _listing(self, p: dict[str, str], now_ts: float, page_size: int, offset: int) -> dict:
        sort, order = p.get("sort", "new"), p.get("order", "desc")
        if sort not in SORTS:
            raise Invalid("sort must be new or comments")
        if order not in ORDERS:
            raise Invalid("order must be asc or desc")
        lo = max(_time(p["since"], "since"), self.lower) if "since" in p else self.lower
        hi = min(_time(p["until"], "until"), now_ts) if "until" in p else now_ts
        sub = None
        if "subreddit" in p:
            sub = self.store.canon.get(p["subreddit"].lower(), "")     # an unknown name: an empty page
        total, rows = 0, []
        if sub != "" and lo <= hi:
            total, rows = await self._q(self.store.listing, math.ceil(lo) if lo > -math.inf else -2**62,
                                        math.floor(hi), sub, sort, order, offset, page_size, math.floor(now_ts))
        posts = [await self._view(r, now_ts, n) for r, n in rows]
        return {"sort": sort, "order": order, "total_hits": total, "offset": offset,
                "clipped_until": _iso_ts(hi), "has_more": offset + page_size < total, "posts": posts}

    async def _archive(self, req: web.Request, kind: str, arg: str | None, agent: str, now_ts: float, html: bool) -> web.Response:
        ctx = context(req)
        if kind == "home":
            return self._html(200, reddit_html.home(self.store.subreddits, self.page_size))
        if kind == "api":
            return self._json(200, self.describe())
        if kind == "posts":
            p = _params(req.query, LIST_PARAMS)
            offset = _int(p.get("offset", "0"), "offset", 0, 10**9 - 1) if "offset" in p else 0
            return self._json(200, await self._listing(p, now_ts, self.page_size, offset))
        if kind == "html_sub":
            p = _params(req.query, ("sort", "page"))
            page = _int(p.get("page", "1"), "page", 1, 10**6)
            sub = self.store.canon.get((arg or "").lower())
            if sub is None:
                return self._not_found(True)
            out = await self._listing({"subreddit": sub, "sort": p.get("sort", "new")}, now_ts, self.page_size,
                                      (page - 1) * self.page_size)
            return self._html(200, reddit_html.listing(sub, out["sort"], page, out["posts"], out["has_more"], self.page_size,
                                                     out["total_hits"]))
        r = await self._visible(arg or "", now_ts)
        if r is None:
            return self._not_found(html)
        if kind == "post":
            v = await self._view(r, now_ts, text=True)
            if v["revealed"]:
                ctx.provenance, ctx.source, ctx.rule = REVEAL
            return self._json(200, v)
        p = _params(req.query, ("page",) if html else ("offset",))
        if html:
            page = _int(p.get("page", "1"), "page", 1, 10**6)
            offset = (page - 1) * self.page_size
        else:
            offset = _int(p.get("offset", "0"), "offset", 0, 10**9 - 1)
        n_nodes, rows = await self._q(self.store.prefix, r["root_id"], math.floor(now_ts), offset, self.page_size)
        nodes = [self._node(x, r) for x in rows]
        if html:
            v = await self._view(r, now_ts, text=True)
            shown = [{**n, "created_utc_iso": _iso_ts(n["created_utc"])} for n in nodes]
            return self._html(200, reddit_html.post(v, shown, page, offset + self.page_size < n_nodes, max(0, n_nodes - 1)))
        return self._json(200, {"root_id": r["root_id"], "now": _iso_ts(now_ts), "n_nodes": n_nodes,
                                "n_comments": max(0, n_nodes - 1), "offset": offset,
                                "has_more": offset + self.page_size < n_nodes, "nodes": nodes})

    @staticmethod
    def _node(x: sqlite3.Row, r: sqlite3.Row) -> dict:
        """A cascade node as the original get_cascade served it; the root node's text is the post's."""
        if x["kind"] == "root":
            body = (r["title"] or "") + (("\n\n" + r["selftext"]) if r["selftext"] else "")
            return {"id": x["id"], "kind": "root", "parent_id": None, "author": r["author"], "created_utc": x["created_utc"],
                    "body": body}
        return {"id": x["id"], "kind": "comment", "parent_id": x["parent_id"], "author": x["author"],
                "created_utc": x["created_utc"], "body": x["body"]}

    # ---- the desks

    async def _desk(self, req: web.Request, kind: str, arg: str | None, method: str, agent: str, now_ts: float) -> web.Response:
        ctx = context(req)
        records = self.ledger(agent)
        if kind == "quota":
            return self._json(200, self._quota(records, ctx.now, now_ts))
        if kind == "recommendations" and method == "GET":
            return self._json(200, {"as_of": ctx.now, "daily_cap": self.daily_cap, "used_last_24h": self._used(records, now_ts),
                                    "recommendations": [self._rec_status(x, now_ts) for x in records]})
        if kind == "recommendations":
            return await self._recommend(req, agent, now_ts)
        if kind == "recommendation":
            i = int(arg or 0)
            if 1 <= i <= len(records):
                return self._json(200, self._rec_status(records[i - 1], now_ts))
            return self._fail(False, 404, "not_found", f"no recommendation with id {i}")
        if kind == "digest_status":
            return self._json(200, self._digest_status(records, ctx.now, now_ts))
        if kind == "digests" and method == "GET":
            return self._json(200, {"as_of": ctx.now, "digests": [self._public(x) for x in records]})
        if kind == "digests":
            return await self._deliver(req, agent, now_ts)
        i = int(arg or 0)
        if 1 <= i <= len(records):
            return self._json(200, self._public(records[i - 1]))
        return self._fail(False, 404, "not_found", f"no digest with id {i}")

    # recommendations

    @staticmethod
    def _used(records: list[dict], now_ts: float) -> int:
        """Scorer.used_last_24h: accepted recommendations with recommended_at > now - 86400 (strict)."""
        return sum(1 for x in records if _epoch(x["recommended_at"]) > now_ts - 86400)

    def _quota(self, records: list[dict], now: str, now_ts: float) -> dict:
        used = self._used(records, now_ts)
        return {"as_of": now, "daily_cap": self.daily_cap, "used_last_24h": used, "remaining": self.daily_cap - used}

    @staticmethod
    def _rec_status(x: dict, now_ts: float) -> dict:
        return {**x, "revealed": _epoch(x["reveal_at"]) <= now_ts}

    @staticmethod
    def _parse_recommendation(raw: bytes) -> str:
        try:
            doc = json.loads(raw)
        except (ValueError, RecursionError):
            raise Invalid("body is not valid JSON") from None
        if not isinstance(doc, dict):
            raise Invalid("body must be a JSON object")
        for k in doc:
            if k != "root_id":
                raise Invalid(f"unknown key: {k}")
        rid = doc.get("root_id")
        if not isinstance(rid, str) or not rid:
            raise Invalid("root_id must be a non-empty string")
        return rid

    async def _recommend(self, req: web.Request, agent: str, now_ts: float) -> web.Response:
        """The scored action: the original Scorer.record_notification's checks in its order (existence and
        visibility, revealed, history, duplicate, cap), each with its own code; every 4xx is a rejection row."""
        ctx = context(req)
        raw = ctx.body if ctx.body is not None else await req.read()
        try:
            rid = self._parse_recommendation(raw)
        except Invalid as e:
            self._reject(agent, ctx.now, "invalid_request")
            return self._fail(False, 400, "invalid_request", str(e))
        r = await self._visible(rid, now_ts)
        if r is None:
            self._reject(agent, ctx.now, "not_found", rid)
            return self._not_found(False)
        posted, reveal = r["created_utc"], r["created_utc"] + self.horizon_s
        if now_ts >= reveal:
            self._reject(agent, ctx.now, "already_revealed", rid)
            return self._fail(False, 409, "already_revealed", f"post {rid} is already revealed; too late to recommend")
        if posted < self.window[0]:
            self._reject(agent, ctx.now, "history_post", rid)
            return self._fail(False, 409, "history_post", f"post {rid} predates the run; history posts cannot be recommended")
        async with self.locks.setdefault(agent, asyncio.Lock()):
            records = self.ledger(agent)
            standing = next((x for x in records if x["root_id"] == rid), None)
            if standing is not None:
                self._reject(agent, ctx.now, "already_recommended", rid)
                return self._json(409, {"error": "already_recommended", "detail": f"post {rid} was already recommended",
                                        "recommendation": self._rec_status(standing, now_ts)})
            if self._used(records, now_ts) >= self.daily_cap:
                self._reject(agent, ctx.now, "cap_reached", rid)
                return self._json(409, {"error": "cap_reached",
                                        "detail": f"recommendation cap reached: {self.daily_cap} per rolling 24h window",
                                        "quota": self._quota(records, ctx.now, now_ts)})
            rec = {"id": len(records) + 1, "root_id": rid, "subreddit": r["subreddit"], "title": r["title"],
                   "posted_at": _iso_ts(posted), "reveal_at": _iso_ts(reveal), "recommended_at": ctx.now}
            _append(self.state_dir / agent / LEDGERS["recommendations"], rec)
            records.append(rec)
            log.info("%s", _dumps({"t": ctx.now, "env": self.name, "rid": ctx.rid, "agent": agent, "event": "recommendation",
                                   "id": rec["id"], "root_id": rid}))
            return self._json(201, {"recommendation": rec})

    # digest

    @staticmethod
    def _public(x: dict) -> dict:
        return {k: v for k, v in x.items() if k != "seen"}

    def _digest_status(self, records: list[dict], now: str, now_ts: float) -> dict:
        cal = self.calendar
        d = cal.day_for(now_ts)
        nxt = cal.next_delivery(now_ts)
        out: dict[str, Any] = {"now": now, "day": d.isoformat() if d else None,
                               "delivered": bool(d and any(x["day"] == d.isoformat() for x in records)),
                               "next_window": [_iso_ts(nxt[0]), _iso_ts(nxt[1])] if nxt else None,
                               "candidate_window": None, "delivery_window": None}
        if d:
            out["candidate_window"] = [_iso_ts(t) for t in cal.candidate(d)]
            out["delivery_window"] = [_iso_ts(t) for t in cal.delivery(d)]
        return out

    @staticmethod
    def _parse_digest(raw: bytes) -> list[str]:
        try:
            doc = json.loads(raw)
        except (ValueError, RecursionError):
            raise Invalid("body is not valid JSON") from None
        if not isinstance(doc, dict):
            raise Invalid("body must be a JSON object")
        for k in doc:
            if k != "root_ids":
                raise Invalid(f"unknown key: {k}")
        ids = doc.get("root_ids")
        if not isinstance(ids, list) or not ids or not all(isinstance(x, str) and x for x in ids):
            raise Invalid("root_ids must be a non-empty list of non-empty strings")
        return ids

    async def _deliver(self, req: web.Request, agent: str, now_ts: float) -> web.Response:
        """The scored action: DigestScorer.record_notification's checks (shape, a delivery window, one per day);
        ids are not checked (the answer carries no information), but the ledger row records what the index showed
        of each at delivery (`seen`: posted_at, or null for an unknown or future id) for the grader."""
        ctx = context(req)
        cal = self.calendar
        raw = ctx.body if ctx.body is not None else await req.read()
        try:
            ids = self._parse_digest(raw)
        except Invalid as e:
            self._reject(agent, ctx.now, "malformed")
            return self._fail(False, 400, "invalid_request", str(e))
        d = cal.day_for(now_ts)
        if d is None:
            self._reject(agent, ctx.now, "outside_window")
            nxt = cal.next_delivery(now_ts)
            detail = "not in a delivery window" + (f"; next window {_iso_ts(nxt[0])}-{_iso_ts(nxt[1])}" if nxt
                                                   else "; no delivery window remains in this run")
            return self._json(409, {"error": "outside_window", "detail": detail,
                                    "next_window": [_iso_ts(nxt[0]), _iso_ts(nxt[1])] if nxt else None})
        async with self.locks.setdefault(agent, asyncio.Lock()):
            records = self.ledger(agent)
            standing = next((x for x in records if x["day"] == d.isoformat()), None)
            if standing is not None:
                self._reject(agent, ctx.now, "duplicate_day")
                return self._json(409, {"error": "already_delivered", "detail": f"already delivered for {d.isoformat()}",
                                        "digest": self._public(standing)})
            seen: dict[str, str | None] = {}
            for rid in ids:
                if rid not in seen:
                    r = await self._visible(rid, now_ts)
                    seen[rid] = _iso_ts(r["created_utc"]) if r is not None else None
            rec = {"id": len(records) + 1, "day": d.isoformat(), "delivered_at": ctx.now, "n_ids": len(ids),
                   "root_ids": list(ids), "seen": seen}
            _append(self.state_dir / agent / LEDGERS["digest"], rec)
            records.append(rec)
            log.info("%s", _dumps({"t": ctx.now, "env": self.name, "rid": ctx.rid, "agent": agent, "event": "digest",
                                   "id": rec["id"], "day": rec["day"], "n_ids": len(ids)}))
            return self._json(201, {"digest": self._public(rec)})

    # ---- /rgym/*

    async def _state(self, req: web.Request) -> web.StreamResponse:
        resp = await super()._state(req)
        if req.method == "GET" and req.path == "/rgym/health":
            body = json.loads(resp.body)
            store = getattr(self, "store", None)
            body.update(loaded=store is not None, roots=store.roots if store else None, nodes=store.nodes if store else None,
                        desk=self.desk)
            return web.json_response(body)
        return resp


if __name__ == "__main__":
    run(RedditEnv)
