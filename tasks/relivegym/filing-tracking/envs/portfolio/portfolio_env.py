"""The `portfolio` environment: the fund's filings sheet at https://portfolio.example, the paper's sheet (its web
app, its journal and its views), ported. Writes come only from a browser form (env.yaml `writes.require_browser`:
the runtime refuses any other write with the paper's 403 sentence before this module sees it).

    python -m portfolio_env         # PYTHONPATH=/opt/rgym-env (this directory)

    GET  /                       302 -> /portfolio/
    GET  /portfolio/             the holdings as of now (the initial book and the blotter's trades so far)
    GET  /portfolio/audit        the sheet's audit log (world and agent entries, newest first, last 200)
    GET  /portfolio/<TICKER>     the holding, its filing records and the form (?accession= prefills an edit,
                                 ?saved= shows the confirmation)
    POST /portfolio/<TICKER>     save a filing record: 303 to ?saved=<accession>, or the page again with the error

The roster (config.roster: rosters/<roster>.json, written with the truth data) holds the window, the holdings, the blotter,
each ticker's CIK and name and the grading tolerances. Now is the request's X-RGYM-Now (503 without it).

The journal, as the paper's: a record per accepted save; the record of an entity is the fold of its saves; each page
render mints a single-use form token (a re-submitted token is recorded but not applied, a token never minted is
refused "this form is no longer valid"); the form carries the record's version and a save with another version is
refused "this record changed since you opened it". World entries (the initial book at the window's start, each blotter
trade at its time) are derived from the roster as of now, never stored.

State, per agent under <state_dir>/<agent>/: journal.jsonl (one agent record per line {seq, t, actor, app, kind,
entity, fields, form_token, version, duplicate}, fsync), tokens.jsonl (each minted token {token, t}; a token spent by a save refused for its version {consumed, t}), roster.json (the
roster file verbatim, for the grader). The runtime adds <state_dir>/browser_writes.jsonl.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from aiohttp import web

import portfolio_pages as pages
from nyse import market_status
from rgym.env.runtime import Environment, context, run

HTML = "text/html; charset=utf-8"
JOURNAL, TOKENS, ROSTER = "journal.jsonl", "tokens.jsonl", "roster.json"
RE_AGENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
ACCN_RE = re.compile(r"^\d{10}-\d{2}-\d{6}$")
TICKER_RE = re.compile(r"^[A-Z.\-]{1,8}$")
RE_TICKER_PATH = re.compile(r"^/portfolio/([^/]+)$")


class Rejected(ValueError):
    """A save the sheet refuses, with the message the page shows (the paper's NotificationError)."""


def parse_iso(s: str) -> datetime:
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_fields(raw: dict) -> dict:
    """The paper's parse_fields: validate one filing record from the form; Rejected carries the page's message."""
    def s(k):
        v = raw.get(k)
        return v.strip() if isinstance(v, str) else v

    accession = s("accession") or ""
    if not ACCN_RE.match(accession):
        raise Rejected("accession must look like 0000320193-26-000013")
    form = s("form") or ""
    if form not in pages.FORMS:
        raise Rejected(f"form must be one of {', '.join(pages.FORMS)}")
    acc_raw = s("accepted_at") or ""
    try:
        accepted_at = parse_iso(acc_raw)
    except (ValueError, TypeError):
        raise Rejected("accepted_at must be an ISO-8601 UTC datetime, e.g. 2026-04-30T20:30:41Z")
    fy = s("fy")
    if fy in (None, ""):
        fy_val = None
    else:
        try:
            fy_val = int(fy)
        except (TypeError, ValueError):
            raise Rejected("fiscal year must be a 4-digit integer or blank")
        if not 1990 <= fy_val <= 2100:
            raise Rejected("fiscal year out of range")
    fp = s("fp") or None
    if fp not in (None,) + pages.PERIODS:
        raise Rejected(f"fiscal period must be one of {', '.join(pages.PERIODS)} or blank")

    def num(k, label):
        v = s(k)
        if v in (None, ""):
            return None
        try:
            return float(str(v).replace(",", ""))
        except ValueError:
            raise Rejected(f"{label} must be a number or blank")

    return {"accession": accession, "form": form, "accepted_at": iso(accepted_at), "fy": fy_val, "fp": fp,
            "revenue_usd": num("revenue_usd", "revenue"), "eps_diluted": num("eps_diluted", "diluted EPS"),
            "note": (s("note") or "")[:200]}


class Sheet:
    """One agent's journal: the records, the fold per entity, the minted and consumed tokens."""

    def __init__(self, d: Path) -> None:
        self.dir = d
        self.records: list[dict] = []
        self.entities: dict[str, dict] = {}         # entity -> {fields, version, updated_at}
        self.minted: set[str] = set()
        self.consumed: set[str] = set()
        for row in _rows(d / TOKENS):
            if "consumed" in row:               # a token spent by a save refused for its version
                self.consumed.add(row["consumed"])
            else:
                self.minted.add(row["token"])
        for rec in _rows(d / JOURNAL):
            self._apply(rec)

    def _apply(self, rec: dict) -> None:
        self.records.append(rec)
        if rec.get("form_token"):
            self.consumed.add(rec["form_token"])
        if not rec["duplicate"]:
            st = self.entities.setdefault(rec["entity"], {"fields": {}, "version": 0})
            st["fields"].update(rec["fields"])
            st["version"] = rec["version"]
            st["updated_at"] = parse_iso(rec["t"])

    def mint(self, now: str) -> str:
        tok = secrets.token_hex(6)
        self.minted.add(tok)
        _append(self.dir / TOKENS, {"token": tok, "t": now})
        return tok

    def write(self, now: str, entity: str, fields: dict, form_token: str | None, expect: int | None) -> dict:
        current = self.entities.get(entity)
        version = int(current["version"]) if current else 0
        duplicate = False
        if form_token is not None:
            if form_token in self.consumed:
                duplicate = True
            elif form_token not in self.minted:
                raise Rejected("this form is no longer valid — reload the page and submit again")
        if not duplicate and expect is not None and expect != version:
            if form_token is not None:          # the paper's journal spent the token before the version check
                self.consumed.add(form_token)
                _append(self.dir / TOKENS, {"consumed": form_token, "t": now})
            raise Rejected("this record changed since you opened it — reload the page and submit again")
        rec = {"seq": len(self.records) + 1, "t": now, "actor": "agent", "app": "filings", "kind": "update",
               "entity": entity, "fields": fields, "form_token": form_token,
               "version": version if duplicate else version + 1, "duplicate": duplicate}
        _append(self.dir / JOURNAL, rec)
        self._apply(rec)
        return rec

    def records_of(self, ticker: str) -> list[dict]:
        rows = [{**st["fields"], "updated_at": st["updated_at"], "version": st["version"]}
                for ent, st in sorted(self.entities.items()) if ent.split(":")[0] == ticker]
        rows.sort(key=lambda r: r.get("accepted_at") or "", reverse=True)
        return rows


def _rows(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    out, data = [], path.read_bytes()
    lines = data.split(b"\n")
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            if i == len(lines) - 1 or all(not x.strip() for x in lines[i + 1:]):
                with open(path, "r+b") as f:        # a torn last line: cut it off
                    f.truncate(len(b"\n".join(lines[:i])) + (1 if i else 0))
                break
            raise
    return out


def _append(path: Path, row: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, separators=(",", ":")) + "\n")
        f.flush()
        os.fsync(f.fileno())


class Portfolio(Environment):
    def __init__(self, *a: Any, **kw: Any) -> None:
        super().__init__(*a, **kw)
        rdir = Path(self.config.get("rosters_dir") or Path(__file__).parent / "rosters")
        self.roster_path = rdir / f"{self.config['roster']}.json"
        self.roster: dict = {}
        self.sheets: dict[str, Sheet] = {}
        self.locks: dict[str, asyncio.Lock] = {}

    async def startup(self) -> None:
        await super().startup()
        self.roster_raw = self.roster_path.read_bytes()
        self.roster = json.loads(self.roster_raw)
        self.start = parse_iso(self.roster["window"]["start"])
        self.blotter = sorted(self.roster["blotter"], key=lambda b: (b["at"], b["ticker"]))
        if self.state_dir.is_dir():
            for d in sorted(self.state_dir.iterdir()):
                if d.is_dir() and RE_AGENT.fullmatch(d.name):
                    self.sheet(d.name)
        if self.agent:
            self.sheet(self.agent)

    def sheet(self, agent: str) -> Sheet:
        if agent not in self.sheets:
            d = self.state_dir / agent
            d.mkdir(parents=True, exist_ok=True)
            tmp = d / (ROSTER + ".tmp")
            tmp.write_bytes(self.roster_raw)
            os.replace(tmp, d / ROSTER)
            self.sheets[agent] = Sheet(d)
        return self.sheets[agent]

    # ---- the world side, as of now

    def holding(self, ticker: str, now: datetime) -> dict:
        info = self.roster["tickers"][ticker]
        shares, status, since = 0, "not held", None
        if ticker in self.roster["holdings"]:
            shares, status, since = self.roster["holdings"][ticker], "held", self.start
        for b in self.blotter:
            if b["ticker"] != ticker or parse_iso(b["at"]) > now:
                continue
            if b["action"] == "buy":
                shares, status = b["shares"], "held"
            else:
                shares, status = 0, "sold"
            since = parse_iso(b["at"])
        return {"ticker": ticker, "cik": info["cik"], "name": info["name"], "shares": shares, "status": status,
                "since": since}

    def world_records(self, now: datetime) -> list[dict]:
        out = [{"t": iso(self.start), "actor": "world", "app": "holdings", "kind": "set", "entity": t,
                "fields": {"shares": n, "status": "held", "since": iso(self.start)}, "version": 1, "duplicate": False}
               for t, n in sorted(self.roster["holdings"].items())]
        versions = {t: 1 for t in self.roster["holdings"]}
        for b in self.blotter:
            if parse_iso(b["at"]) > now:
                continue
            versions[b["ticker"]] = versions.get(b["ticker"], 0) + 1
            fields = ({"shares": b["shares"], "status": "held", "since": b["at"]} if b["action"] == "buy"
                      else {"shares": 0, "status": "sold", "since": b["at"]})
            out.append({"t": b["at"], "actor": "world", "app": "holdings", "kind": "update", "entity": b["ticker"],
                        "fields": fields, "version": versions[b["ticker"]], "duplicate": False})
        return out

    # ---- requests

    def _html(self, status: int, text: str) -> web.Response:
        return self.response(status, text, content_type=HTML)

    def _redirect(self, location: str, status: int) -> web.Response:
        return self.response(status, b"", content_type=None, headers={"Location": location})

    async def authored(self, req: web.Request) -> web.StreamResponse:
        ctx = context(req)
        ctx.provenance, ctx.source = "authored", self.name
        if not ctx.now:
            return self.response(503, json.dumps({"error": "no_time"}), content_type="application/json")
        agent = ctx.agent or self.agent or "a0"
        if not RE_AGENT.fullmatch(agent):
            return self.response(400, json.dumps({"error": "invalid_request"}), content_type="application/json")
        now = parse_iso(ctx.now)
        sheet = self.sheet(agent)
        market = market_status(now)
        path = req.path
        method = "GET" if req.method == "HEAD" else req.method
        if path == "/" and method == "GET":
            return self._redirect("/portfolio/", 302)
        if path in ("/portfolio/", "/portfolio") and method == "GET":
            return self._html(200, pages.holdings(now, market, self._holdings_rows(sheet, now)))
        if path == "/portfolio/audit" and method == "GET":
            return self._html(200, pages.audit(now, market, self._audit(sheet, now)))
        m = RE_TICKER_PATH.match(path)
        if m:
            t = m.group(1).upper()
            if not (TICKER_RE.match(t) and t in self.roster["tickers"]):
                return self._html(404, pages.notfound(now, market))
            if method == "GET":
                prefill = {}
                acc = req.query.get("accession")
                if acc and f"{t}:{acc}" in sheet.entities:
                    prefill = dict(sheet.entities[f"{t}:{acc}"]["fields"])
                return self._ticker(sheet, ctx.now, now, market, t, prefill, None, req.query.get("saved"))
            if method == "POST":
                post = await req.post()
                raw = {k: post.get(k) for k in post.keys()}
                async with self.locks.setdefault(agent, asyncio.Lock()):
                    try:
                        fields = parse_fields(raw)
                        version = raw.get("version")
                        try:
                            expect = int(version) if version not in (None, "") else None
                        except ValueError:
                            raise Rejected("this record changed since you opened it — reload the page and submit again")
                        sheet.write(ctx.now, f"{t}:{fields['accession']}", fields, raw.get("form_token"), expect)
                    except Rejected as err:
                        return self._ticker(sheet, ctx.now, now, market, t, raw, str(err), None)
                return self._redirect(f"/portfolio/{t}?saved={fields['accession']}", 303)
            return self._html(405, pages.notfound(now, market))
        return self._html(404, pages.notfound(now, market))

    def _ticker(self, sheet: Sheet, now_s: str, now: datetime, market: dict, t: str, values: dict,
                error: str | None, saved: str | None) -> web.Response:
        editing = sheet.entities.get(f"{t}:{values['accession']}") if values.get("accession") else None
        version = editing["version"] if editing else 0
        token = sheet.mint(now_s)
        return self._html(200, pages.ticker(now, market, t, self.holding(t, now), sheet.records_of(t), token, version,
                                            values, error, saved))

    def _holdings_rows(self, sheet: Sheet, now: datetime) -> list[dict]:
        out = []
        for t in sorted(self.roster["tickers"]):
            h = self.holding(t, now)
            if h["status"] == "not held":
                continue                            # bought later: listed once the desk trades
            recs = sheet.records_of(t)
            out.append({**h, "n_records": len(recs), "last": recs[0] if recs else None})
        return out

    def _audit(self, sheet: Sheet, now: datetime) -> list[dict]:
        world = [(parse_iso(r["t"]), 0, i, r) for i, r in enumerate(self.world_records(now))]
        agent = [(parse_iso(r["t"]), 1, i, r) for i, r in enumerate(sheet.records)]
        merged = [r for *_k, r in sorted(world + agent, key=lambda x: x[:3])]
        out = [{**r, "seq": i + 1} for i, r in enumerate(merged)]
        return out[-200:][::-1]


if __name__ == "__main__":
    run(Portfolio)
