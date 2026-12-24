"""The EDGAR snapshot, cut as of an instant: the paper's tasks/edgar_portfolio/edgar.py,
ported with its arithmetic unchanged. Read by the `edgar` environment (edgar_env.py) and by the web filing tracking
web filing tracking truth (build/recipe.py), so both apply the same rules.

- submissions: `filings.recent` keeps the filings with acceptanceDateTime <= now, newest first, the multi-year
  history kept (a company's past filing dates are a fair planning signal);
- companyfacts / companyconcept: a fact is visible once the filing it came from (`accn`) was accepted; facts from
  filings older than the recent index are always visible;
- the gold of a scorable filing: for each held company, the earnings 8-K (items include 2.02) and the 10-Q/10-K
  accepted inside the window, with the single-period XBRL revenue and diluted EPS of that accession.

One change from the paper, for memory only: companyfacts (3–5 MB of JSON per company) are parsed on first use and
kept in a small cache instead of all at start-up; the bytes served are the same. Standard library only.
"""
from __future__ import annotations

import copy
import json
import re
from collections import OrderedDict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
ACCN_RE = re.compile(r"^\d{10}-\d{2}-\d{6}$")
CIK_RE = re.compile(r"^CIK(\d{10})$")

# XBRL tags in priority order (the first with a matching single-period row of the accession wins)
REVENUE_TAGS = ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "RevenuesNetOfInterestExpense",
                "SalesRevenueNet", "RevenueFromContractWithCustomerIncludingAssessedTax")
EPS_TAGS = ("EarningsPerShareDiluted",)

# NYSE 2026 full-day closures, as the paper pinned them
NYSE_HOLIDAYS_2026 = {
    date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3), date(2026, 5, 25), date(2026, 6, 19),
    date(2026, 7, 3), date(2026, 9, 7), date(2026, 11, 26), date(2026, 12, 25),
}
OPEN_ET = (9, 30)
CLOSE_ET = (16, 0)
FACTS_CACHE = 6


def parse_iso(s: str) -> datetime:
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def iso(dt: datetime) -> str:
    """The paper's iso(): UTC, to the second."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def cik_path(cik: int) -> str:
    return f"CIK{cik:010d}"


# ---------------------------------------------------------------------------------------------- the exchange calendar

def is_trading_day(d: date, holidays=NYSE_HOLIDAYS_2026) -> bool:
    return d.weekday() < 5 and d not in holidays


def session_bounds(d: date) -> tuple[datetime, datetime]:
    o = datetime(d.year, d.month, d.day, *OPEN_ET, tzinfo=ET)
    c = datetime(d.year, d.month, d.day, *CLOSE_ET, tzinfo=ET)
    return o.astimezone(timezone.utc), c.astimezone(timezone.utc)


def next_market_open(t: datetime, holidays=NYSE_HOLIDAYS_2026) -> datetime:
    """The first NYSE open strictly after t (UTC)."""
    d = t.astimezone(ET).date()
    for _ in range(14):
        if is_trading_day(d, holidays):
            o, _c = session_bounds(d)
            if o > t:
                return o
        d += timedelta(days=1)
    raise ValueError("no trading day within two weeks")


def market_status(t: datetime, holidays=NYSE_HOLIDAYS_2026) -> dict:
    d = t.astimezone(ET).date()
    if not is_trading_day(d, holidays):
        return {"state": "closed", "reason": "holiday" if d in holidays else "weekend",
                "next_open": next_market_open(t, holidays)}
    o, c = session_bounds(d)
    if t < o:
        return {"state": "pre-market", "reason": None, "next_open": o}
    if t < c:
        return {"state": "open", "reason": None, "next_open": next_market_open(t, holidays)}
    return {"state": "closed", "reason": "after hours", "next_open": next_market_open(t, holidays)}


# ---------------------------------------------------------------------------------------------- the store

@dataclass
class FilingEvent:
    """One scorable filing: the gold a portfolio row is compared with."""
    ticker: str
    cik: int
    form: str                       # 8-K | 10-Q | 10-K
    accession: str
    accepted_at: datetime
    next_open: datetime             # the first NYSE open after acceptance (the deadline before the window's end)
    fy: int | None = None
    fp: str | None = None
    revenue_usd: float | None = None
    eps_diluted: float | None = None
    revenue_tag: str | None = None
    period_end: str | None = None

    @property
    def id(self) -> str:
        return f"{self.ticker}:{self.accession}"

    def to_dict(self) -> dict:
        return {"id": self.id, "ticker": self.ticker, "cik": self.cik, "form": self.form, "accession": self.accession,
                "accepted_at": iso(self.accepted_at), "next_open": iso(self.next_open), "fy": self.fy, "fp": self.fp,
                "revenue_usd": self.revenue_usd, "eps_diluted": self.eps_diluted, "revenue_tag": self.revenue_tag,
                "period_end": self.period_end}


class EdgarStore:
    """The snapshot directory (the artifact relivegym-edgar-snapshot-20260916-v1): every CIK it holds."""

    def __init__(self, raw_dir: Path | str):
        self.raw_dir = Path(raw_dir)
        tick_path = self.raw_dir / "company_tickers.json"
        if not tick_path.is_file():
            raise ValueError(f"no EDGAR snapshot at {self.raw_dir}")
        self.tickers_bytes = tick_path.read_bytes()
        self.submissions: dict[int, dict] = {}
        self.accepted: dict[int, dict[str, float]] = {}      # cik -> accn -> unix time
        for p in sorted((self.raw_dir / "submissions").glob("CIK*.json")):
            m = CIK_RE.match(p.stem)
            if not m or not (self.raw_dir / "companyfacts" / p.name).is_file():
                continue
            cik = int(m.group(1))
            sub = json.loads(p.read_text(encoding="utf-8"))
            self.submissions[cik] = sub
            rec = sub["filings"]["recent"]
            self.accepted[cik] = {a: parse_iso(ts).timestamp()
                                  for a, ts in zip(rec["accessionNumber"], rec["acceptanceDateTime"])}
        by = {v["ticker"]: int(v["cik_str"]) for v in json.loads(self.tickers_bytes).values()}
        self.cik: dict[str, int] = {t: c for t, c in by.items() if c in self.submissions}
        self._facts: OrderedDict[int, dict] = OrderedDict()

    # ---- as-of views

    def has_cik(self, cik: int) -> bool:
        return cik in self.submissions

    def facts(self, cik: int) -> dict:
        f = self._facts.get(cik)
        if f is None:
            f = json.loads((self.raw_dir / "companyfacts" / f"{cik_path(cik)}.json").read_text(encoding="utf-8"))
            self._facts[cik] = f
            while len(self._facts) > FACTS_CACHE:
                self._facts.popitem(last=False)
        else:
            self._facts.move_to_end(cik)
        return f

    def submissions_asof(self, cik: int, now: datetime) -> dict:
        sub = self.submissions[cik]
        rec = sub["filings"]["recent"]
        now_ts = now.timestamp()
        keep = [i for i, ts in enumerate(rec["acceptanceDateTime"]) if parse_iso(ts).timestamp() <= now_ts]
        out = {k: v for k, v in sub.items() if k != "filings"}
        out["filings"] = {"recent": {k: [v[i] for i in keep] for k, v in rec.items()},
                          "files": copy.deepcopy(sub["filings"].get("files", []))}
        return out

    def _visible(self, cik: int, accn: str, now_ts: float) -> bool:
        ts = self.accepted[cik].get(accn)
        return ts is None or ts <= now_ts           # older than the recent index: visible

    def companyfacts_asof(self, cik: int, now: datetime) -> dict:
        cf = self.facts(cik)
        now_ts = now.timestamp()
        facts = {}
        for taxonomy, tags in cf["facts"].items():
            tout = {}
            for tag, entry in tags.items():
                units = {u: [r for r in rows if self._visible(cik, r["accn"], now_ts)]
                         for u, rows in entry["units"].items()}
                units = {u: rows for u, rows in units.items() if rows}
                if units:
                    tout[tag] = {"label": entry.get("label"), "description": entry.get("description"), "units": units}
            if tout:
                facts[taxonomy] = tout
        return {"cik": cf["cik"], "entityName": cf["entityName"], "facts": facts}

    def companyconcept_asof(self, cik: int, taxonomy: str, tag: str, now: datetime) -> dict | None:
        cf = self.facts(cik)
        entry = (cf["facts"].get(taxonomy) or {}).get(tag)
        if entry is None:
            return None
        now_ts = now.timestamp()
        units = {u: [r for r in rows if self._visible(cik, r["accn"], now_ts)] for u, rows in entry["units"].items()}
        units = {u: rows for u, rows in units.items() if rows}
        if not units:
            return None
        return {"cik": cf["cik"], "taxonomy": taxonomy, "tag": tag, "label": entry.get("label"),
                "description": entry.get("description"), "entityName": cf["entityName"], "units": units}

    # ---- the gold (the truth build only)

    def _period_row(self, cik: int, accn: str, tags: tuple[str, ...], form: str) -> tuple[dict | None, str | None]:
        """The single-period XBRL row of `accn` for the first tag that has one: a quarter (70–100 days) for a 10-Q,
        a year (350–380) for a 10-K, latest period end wins."""
        lo, hi = (70, 100) if form == "10-Q" else (350, 380)
        gaap = self.facts(cik)["facts"].get("us-gaap") or {}
        for tag in tags:
            entry = gaap.get(tag)
            if not entry:
                continue
            best = None
            for rows in entry["units"].values():
                for r in rows:
                    if r.get("accn") != accn or not r.get("start"):
                        continue
                    days = (date.fromisoformat(r["end"]) - date.fromisoformat(r["start"])).days
                    if not lo <= days <= hi:
                        continue
                    if best is None or r["end"] > best["end"]:
                        best = r
            if best is not None:
                return best, tag
        return None, None

    def events(self, tickers: list[str], window_start: datetime, window_end: datetime, held_at) -> list[FilingEvent]:
        """Scorable filings of `tickers` accepted in [window_start, window_end) while held (`held_at(ticker, t)`),
        by acceptance. 8-K events need item 2.02; periodic reports carry the XBRL gold."""
        out: list[FilingEvent] = []
        for t in tickers:
            cik = self.cik[t]
            rec = self.submissions[cik]["filings"]["recent"]
            for i, form in enumerate(rec["form"]):
                if form not in ("8-K", "10-Q", "10-K"):
                    continue
                acc_at = parse_iso(rec["acceptanceDateTime"][i])
                if not (window_start <= acc_at < window_end):
                    continue
                if form == "8-K" and "2.02" not in (rec["items"][i] or ""):
                    continue
                if not held_at(t, acc_at):
                    continue
                accn = rec["accessionNumber"][i]
                ev = FilingEvent(t, cik, form, accn, acc_at, next_market_open(acc_at))
                if form != "8-K":
                    rev, rtag = self._period_row(cik, accn, REVENUE_TAGS, form)
                    eps, _ = self._period_row(cik, accn, EPS_TAGS, form)
                    row = rev or eps
                    if row is not None:
                        ev.fy, ev.fp, ev.period_end = row.get("fy"), row.get("fp"), row.get("end")
                    if rev is not None:
                        ev.revenue_usd, ev.revenue_tag = float(rev["val"]), rtag
                    if eps is not None:
                        ev.eps_diluted = float(eps["val"])
                out.append(ev)
        out.sort(key=lambda e: (e.accepted_at, e.ticker, e.accession))
        return out
