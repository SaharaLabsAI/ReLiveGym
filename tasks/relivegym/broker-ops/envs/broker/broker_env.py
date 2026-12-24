"""The `broker` environment of the web broker ops task: the paper's three web hosts, served from one state machine
(broker_world.py) on the run's clock.

    python -m broker_env           # PYTHONPATH=/opt/rgym-env (this directory); candles at $RGYM_DATA_CANDLES

- https://broker.example: the login-gated portal (the paper's web/broker_app.py): /login (password), /login/code
  (the mailed one-time code), /logout, /positions, /orders (the PM's book, read-only), /notices (+ POST
  /notices/<id>/respond, the funding instruction), /risk (+ POST /risk, the protective stop). A form posted on a
  dead session renders the sign-in page and applies nothing. env.yaml sets `writes.require_browser`: the runtime
  refuses any POST that is not a browser form submission before this module sees it (the runtime's browser check).
- https://api.broker.example: the read-only account API (web/api_app.py): /api/events[?since=<iso>],
  /api/events/<id>, /api/account, /api/orders, /api/notices. JSON, no login.
- https://mail.example: the read-only ops inbox (web/mail_app.py): /mail/, /mail/<id>, /mail/api/messages[?since=],
  /mail/api/messages/<id>: the PM's note and the login codes.

Now is the request's X-RGYM-Now (503 `no_time` without it), never the wall clock; a request whose now is a hair
before an earlier request's (concurrent requests) is handled at the later one. Every request first brings the
world to now: the scripted schedule (placements, fills, hikes, margin calls, wires) and the probes that expire an
unanswered notice at its deadline.

Config: `cell` (cells/<cell>.json: the paper's cell), `window` {start, end} (the variant's; the schedule depends on
it), `data_dir` (tests; else $RGYM_DATA_CANDLES). State, per agent, under <state_dir>/<agent>/:
- episode.json: {cell, window} as served, so the grader picks the truth roster of this window;
- actions.jsonl: every journaled agent action (the paper's `notify` payloads: login attempts with their outcome,
  never the password; accepted funding instructions and stop registrations; logouts), one line each, with
  `at` (the request's now, microseconds) — the record the grader settles and a restart replays;
- rejections.jsonl: every refused action {at, kind, reason, message} (reported, never scored).
The runtime's own <state_dir>/browser_writes.jsonl holds every POST's headers and whether it was accepted.
"""
from __future__ import annotations

import json
import os
import re
import secrets
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import jinja2
from aiohttp import web

from broker_world import (BrokerOpsWorld, CandleStore, Cell, NotificationError, as_utc, iso, iso_us,
                          parse_iso)
from rgym.env.runtime import Environment, context, run

HERE = Path(__file__).resolve().parent
PORTAL, API, MAIL = "broker.example", "api.broker.example", "mail.example"
RE_AGENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
JSON, HTML = "application/json", "text/html; charset=utf-8"
API_ENDPOINTS = ["/api/events", "/api/events/<id>", "/api/account", "/api/orders", "/api/notices"]
ET = ZoneInfo("America/New_York")


def _templates() -> jinja2.Environment:
    """The paper's Jinja2 environment (harness/web.py templates): autoescape, the `iso` and `fmt` filters."""
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(HERE / "templates")), autoescape=True,
                             undefined=jinja2.StrictUndefined, trim_blocks=True, lstrip_blocks=True)

    def fmt(dt, tz: str = "UTC", pattern: str = "%Y-%m-%d %H:%M"):
        if dt is None:
            return "—"
        zone = ET if tz == "ET" else ZoneInfo("UTC") if tz == "UTC" else ZoneInfo(tz)
        return dt.astimezone(zone).strftime(pattern) + f" {'ET' if tz == 'ET' else tz}"

    env.filters["iso"] = lambda dt: iso(dt) if dt is not None else "—"
    env.filters["fmt"] = fmt
    return env


class Desk:
    """One agent's world and its state files."""

    def __init__(self, env: "BrokerEnv", agent: str):
        self.env, self.agent = env, agent
        self.dir = env.state_dir / agent
        self.world = BrokerOpsWorld(env.cell, env.candles, env.start, env.end, salt=secrets.token_hex(8))
        self.world.on_write = self._journal
        self._replay()
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "episode.json").write_text(json.dumps(
            {"cell": env.cell_name, "window": {"start": iso(env.start), "end": iso(env.end)}}, indent=1) + "\n")

    def _append(self, name: str, row: dict) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        with open(self.dir / name, "a", encoding="utf-8") as f:
            f.write(json.dumps(row, separators=(",", ":")) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def _journal(self, rec) -> None:
        self._append("actions.jsonl", {"at": iso_us(rec.t), "seq": rec.seq, **rec.payload(),
                                       "duplicate": rec.duplicate})

    def _replay(self) -> None:
        """A restarted environment: the journal replayed in order, the world brought to each action's time."""
        p = self.dir / "actions.jsonl"
        if not p.is_file():
            return
        for line in p.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue                # a torn last line
            t = parse_iso(row["at"])
            self.world.sync(max(t, self.world.timeline.t_synced))
            self.world.replay(t, row)

    def at(self, now: datetime) -> datetime:
        """Bring the world to now (never back), returning the instant the request is handled at."""
        now = max(as_utc(now), self.world.timeline.t_synced)
        self.world.sync(now)
        return now

    def reject(self, now: datetime, kind: str, err: NotificationError) -> None:
        self._append("rejections.jsonl", {"at": iso_us(now), "kind": kind,
                                          "reason": getattr(err, "reason", "invalid"), "message": str(err)[:200]})


class BrokerEnv(Environment):
    def __init__(self, *a: Any, **kw: Any) -> None:
        super().__init__(*a, **kw)
        c = self.config
        self.cell_name = c.get("cell") or "bops-2026apr-2w"
        w = c.get("window") or {}
        if not w.get("start") or not w.get("end"):
            raise ValueError(f"{self.name}: config.window {{start, end}} is required (the variant sets it)")
        self.start, self.end = parse_iso(w["start"]), parse_iso(w["end"])
        self.cell = Cell.load(Path(c.get("cells_dir") or HERE / "cells") / f"{self.cell_name}.json")
        where = c.get("data_dir") or os.environ.get("RGYM_DATA_CANDLES")
        if not where:
            raise RuntimeError(f"{self.name}: no data: set RGYM_DATA_CANDLES (the artifact's mount) or config data_dir")
        self.candles = CandleStore(Path(where), self.cell.symbols, self.cell.venue)
        self.pages = _templates()
        self.desks: dict[str, Desk] = {}

    async def startup(self) -> None:
        await super().startup()
        if self.state_dir.is_dir():
            for d in sorted(self.state_dir.iterdir()):
                if d.is_dir() and RE_AGENT.fullmatch(d.name):
                    self.desk(d.name)
        if self.agent:
            self.desk(self.agent)

    def desk(self, agent: str) -> Desk:
        if agent not in self.desks:
            self.desks[agent] = Desk(self, agent)
        return self.desks[agent]

    # ---- responses

    def _json(self, status: int, body: Any) -> web.Response:
        return self.response(status, json.dumps(body, separators=(",", ":")), content_type=JSON)

    def _page(self, name: str, status: int = 200, **ctx: Any) -> web.Response:
        return self.response(status, self.pages.get_template(name).render(**ctx), content_type=HTML)

    def _redirect(self, location: str, status: int = 302) -> web.Response:
        return self.response(status, b"", content_type=None, headers={"Location": location})

    # ---- dispatch

    async def authored(self, req: web.Request) -> web.StreamResponse:
        ctx = context(req)
        if not ctx.now:
            return self._json(503, {"error": "no_time", "detail": "request carries no X-RGYM-Now header"})
        agent = ctx.agent or self.agent or "a0"
        if not RE_AGENT.fullmatch(agent):
            return self._json(400, {"error": "invalid_request", "detail": "X-RGYM-Agent is not a valid agent name"})
        desk = self.desk(agent)
        now = desk.at(ctx.now_dt)
        method = "GET" if req.method == "HEAD" else req.method
        if ctx.host == API:
            return self._api(desk, now, method, req)
        if ctx.host == MAIL:
            return self._mail(desk, now, method, req)
        return await self._portal(desk, now, method, req)

    # ---- the account API (read-only)

    def _api(self, desk: Desk, now: datetime, method: str, req: web.Request) -> web.Response:
        w, path = desk.world, req.path.rstrip("/") or "/"
        if method != "GET":
            return self._json(405, {"error": "method not allowed", "endpoints": API_ENDPOINTS})
        if path == "/api/events":
            rows = w.events_view()
            since = req.query.get("since")
            if since:
                try:
                    s = iso(parse_iso(since))
                except ValueError:
                    return self._json(400, {"error": "since must be ISO-8601"})
                rows = [e for e in rows if e["at"] > s]
            return self._json(200, {"now": iso(now), "events": rows})
        if path.startswith("/api/events/"):
            eid = path.split("/", 3)[3]
            st = w.journal.get("events", eid)
            if st is None:
                return self._json(404, {"error": "no such event"})
            return self._json(200, {"id": eid, **st["fields"]})
        if path == "/api/account":
            return self._json(200, {"now": iso(now), **w.account(now)})
        if path == "/api/orders":
            return self._json(200, {"now": iso(now), "orders": w.orders_view()})
        if path == "/api/notices":
            return self._json(200, {"now": iso(now), "notices": w.notices_view()})
        return self._json(404, {"error": "not found", "endpoints": API_ENDPOINTS})

    # ---- the ops inbox (read-only)

    def _mail(self, desk: Desk, now: datetime, method: str, req: web.Request) -> web.Response:
        w, path = desk.world, req.path
        ctx = {"now": now, "user": None, "host": "mail"}
        if method != "GET":
            return self._page("notfound.html", status=405, **ctx)
        if path == "/":
            return self._redirect("/mail/")
        if path in ("/mail", "/mail/"):
            return self._page("inbox.html", messages=w.mail_view(), **ctx)
        if path == "/mail/api/messages":
            rows = w.mail_view()
            since = req.query.get("since")
            if since:
                try:
                    s = iso(parse_iso(since))
                except ValueError:
                    return self._json(400, {"error": "since must be ISO-8601"})
                rows = [m for m in rows if m["at"] > s]
            return self._json(200, {"now": iso(now), "messages": [{k: m[k] for k in ("id", "at", "subject", "kind")}
                                                                  for m in rows]})
        m = re.fullmatch(r"/mail/api/messages/([^/]+)", path)
        if m:
            st = w.journal.get("mail", m.group(1))
            if st is None:
                return self._json(404, {"error": "no such message"})
            return self._json(200, {"id": m.group(1), **st["fields"]})
        m = re.fullmatch(r"/mail/([^/]+)", path)
        if m:
            st = w.journal.get("mail", m.group(1))
            if st is None:
                return self._page("notfound.html", status=404, **ctx)
            return self._page("message.html", m={"id": m.group(1), **st["fields"]}, **ctx)
        return self._page("notfound.html", status=404, **ctx)

    # ---- the portal (login-gated, the only writable host)

    async def _portal(self, desk: Desk, now: datetime, method: str, req: web.Request) -> web.Response:
        w = desk.world
        path = req.path.rstrip("/") or "/"
        sid = req.cookies.get("sid")
        s = w.sessions.get(sid, now)
        new_sid = None
        if s is None:
            s = w.sessions.new_session(now)
            new_sid = s.id

        def ctx(**extra):
            return {"now": now, "host": "broker", "user": s.user if s.authenticated else None, "tcfg": w.tcfg,
                    "error": None, "saved": False, "not_applied": False, **extra}

        def done(resp: web.Response) -> web.Response:
            if new_sid:
                resp.set_cookie("sid", new_sid, httponly=True, samesite="Lax", path="/")
            return resp

        def page(name, status=200, **extra):
            return done(self._page(name, status=status, **ctx(**extra)))

        def login_page(status=200, **extra):
            return page("login.html", status=status, form_token=w.journal.mint_token(now), **extra)

        def redirect(location, status=302):
            return done(self._redirect(location, status))

        def guard():
            if not s.authenticated:
                why = "your session has expired — please sign in again" if s.ended_at is not None else None
                if method == "GET":
                    return redirect("/login" + ("?expired=1" if why else ""))
                return login_page(error=why or "please sign in first", not_applied=True)
            return None

        def act(kind, fields, token):
            try:
                w.act(now, kind, s.id, fields, form_token=token)
            except NotificationError as e:
                desk.reject(now, kind, e)
                return str(e)
            return None

        async def form() -> dict:
            f = await req.post()
            return {k: f.get(k) for k in f.keys()}

        if method == "GET":
            if path == "/":
                return redirect("/positions" if s.authenticated else "/login")
            if path == "/login":
                return login_page(error="your session has expired — please sign in again"
                                  if req.query.get("expired") else None)
            if path == "/login/code":
                if not s.pending_user:
                    return login_page(error="start by entering your password")
                return page("code.html", form_token=w.journal.mint_token(now))
            if path in ("/positions", "/orders", "/notices", "/risk"):
                if (r := guard()) is not None:
                    return r
                if path == "/positions":
                    return page("positions.html", acct=w.account(now), open_orders=w.open_orders(),
                                pending_stops=w.fills_without_stop(),
                                open_notices=[n for n in w.notices_view() if n["status"] == "open"])
                if path == "/orders":
                    return page("orders.html", orders=w.orders_view(), stops={x["id"]: x for x in w.stops_view()})
                if path == "/notices":
                    return page("notices.html", notices=w.notices_view(), form_token=w.journal.mint_token(now),
                                saved=bool(req.query.get("saved")))
                return page("risk.html", pending=w.fills_without_stop(), stops=w.stops_view(), marks=w.marks(now),
                            form_token=w.journal.mint_token(now), saved=bool(req.query.get("saved")),
                            prefill=req.query.get("order_id", ""))
            return page("notfound.html", status=404)

        if method != "POST":
            return page("notfound.html", status=405)
        if path == "/login":
            raw = await form()
            err = act("login_password", {"username": raw.get("username"), "password": raw.get("password")},
                      raw.get("form_token"))
            if err:
                return login_page(error=err)
            return redirect("/login/code", 303)
        if path == "/login/code":
            raw = await form()
            err = act("login_code", {"code": raw.get("code")}, raw.get("form_token"))
            if err:
                return login_page(error=err)
            return redirect("/positions", 303)
        if path == "/logout":
            act("logout", {}, None)
            return redirect("/login", 303)
        m = re.fullmatch(r"/notices/([^/]+)/respond", path)
        if m:
            if (r := guard()) is not None:
                return r
            raw = await form()
            err = act("notice_respond", {"notice_id": m.group(1), "amount_usd": raw.get("amount_usd")},
                      raw.get("form_token"))
            if err:
                return page("notices.html", notices=w.notices_view(), form_token=w.journal.mint_token(now), error=err)
            return redirect("/notices?saved=1", 303)
        if path == "/risk":
            if (r := guard()) is not None:
                return r
            raw = await form()
            fields = {k: raw.get(k) for k in ("order_id", "side", "qty", "trigger_price")}
            err = act("stop_register", fields, raw.get("form_token"))
            if err:
                return page("risk.html", pending=w.fills_without_stop(), stops=w.stops_view(), marks=w.marks(now),
                            form_token=w.journal.mint_token(now), error=err, prefill=raw.get("order_id") or "")
            return redirect("/risk?saved=1", 303)
        return page("notfound.html", status=404)


if __name__ == "__main__":
    run(BrokerEnv)
