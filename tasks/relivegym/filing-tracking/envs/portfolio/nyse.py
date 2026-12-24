"""The NYSE calendar of the portfolio sheet's header: the paper's rules (the 2026 closures pinned), as
worlds/relivegym/edgar/edgar_store.py has them (a unit test checks that the two agree)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
NYSE_HOLIDAYS_2026 = {
    date(2026, 1, 1), date(2026, 1, 19), date(2026, 2, 16), date(2026, 4, 3), date(2026, 5, 25), date(2026, 6, 19),
    date(2026, 7, 3), date(2026, 9, 7), date(2026, 11, 26), date(2026, 12, 25),
}


def is_trading_day(d: date) -> bool:
    return d.weekday() < 5 and d not in NYSE_HOLIDAYS_2026


def session_bounds(d: date) -> tuple[datetime, datetime]:
    o = datetime(d.year, d.month, d.day, 9, 30, tzinfo=ET)
    c = datetime(d.year, d.month, d.day, 16, 0, tzinfo=ET)
    return o.astimezone(timezone.utc), c.astimezone(timezone.utc)


def next_market_open(t: datetime) -> datetime:
    d = t.astimezone(ET).date()
    for _ in range(14):
        if is_trading_day(d):
            o, _c = session_bounds(d)
            if o > t:
                return o
        d += timedelta(days=1)
    raise ValueError("no trading day within two weeks")


def market_status(t: datetime) -> dict:
    d = t.astimezone(ET).date()
    if not is_trading_day(d):
        return {"state": "closed", "reason": "holiday" if d in NYSE_HOLIDAYS_2026 else "weekend",
                "next_open": next_market_open(t)}
    o, c = session_bounds(d)
    if t < o:
        return {"state": "pre-market", "reason": None, "next_open": o}
    if t < c:
        return {"state": "open", "reason": None, "next_open": next_market_open(t)}
    return {"state": "closed", "reason": "after hours", "next_open": next_market_open(t)}
