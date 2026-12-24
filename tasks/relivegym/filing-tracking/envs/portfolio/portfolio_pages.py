"""The portfolio sheet's pages: the paper's Jinja templates (base, holdings, ticker, audit, notfound) as plain
Python, the same markup and words. No JavaScript."""
from __future__ import annotations

from datetime import datetime, timezone
from html import escape
from typing import Any
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
FORMS = ("8-K", "10-Q", "10-K")
PERIODS = ("Q1", "Q2", "Q3", "Q4", "FY")
STYLE = """body{font-family:system-ui,-apple-system,Segoe UI,Helvetica,Arial,sans-serif;margin:0;background:#f6f7f9;color:#1b1f24}
header{background:#1f3a5f;color:#fff;padding:10px 20px;display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px}
header a{color:#fff;text-decoration:none;margin-right:14px}
main{padding:20px;max-width:1100px}
table{border-collapse:collapse;background:#fff;width:100%;margin:10px 0}
th,td{border:1px solid #d6dbe1;padding:6px 8px;text-align:left;font-size:14px;vertical-align:top}
th{background:#e9edf2}
.muted{color:#5b6572;font-size:13px}
.badge{display:inline-block;padding:2px 6px;border-radius:3px;font-size:12px;background:#dfe7f0}
.badge.open{background:#d5f2dd}.badge.closed,.badge.pre-market{background:#f2e3d5}
.error{background:#fde8e8;border:1px solid #e3a4a4;padding:8px;margin:8px 0}
.ok{background:#e4f5e8;border:1px solid #9bd3a8;padding:8px;margin:8px 0}
form.record label{display:block;margin:6px 0 2px;font-size:13px}
form.record input,form.record select{padding:4px;font-size:14px;min-width:260px}
form.record button{margin-top:10px;padding:6px 14px}
.sold{color:#8a1c1c}"""


def e(v: Any) -> str:
    return escape("" if v is None else str(v), quote=True)


def iso(dt: datetime | None) -> str:
    return "—" if dt is None else dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fmt_et(dt: datetime | None) -> str:
    return "—" if dt is None else dt.astimezone(ET).strftime("%Y-%m-%d %H:%M") + " ET"


def base(title: str, now: datetime, market: dict, body: str) -> str:
    reason = f" ({e(market['reason'])})" if market.get("reason") else ""
    return (f'<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n<title>{e(title)}</title>\n'
            f"<style>\n{STYLE}\n</style>\n</head>\n<body>\n<header>\n"
            f'  <div><strong>Fund Portfolio Sheet</strong> &nbsp;\n'
            f'    <a href="/portfolio/">Holdings</a><a href="/portfolio/audit">Audit log</a></div>\n'
            f'  <div class="muted" style="color:#dfe7f0">\n'
            f'    As of <span id="asof">{fmt_et(now)}</span> ({iso(now)}) ·\n'
            f'    NYSE <span class="badge {e(market["state"])}">{e(market["state"])}{reason}</span>\n'
            f'    · next open {fmt_et(market["next_open"])}\n  </div>\n</header>\n<main>\n{body}\n</main>\n'
            f"</body>\n</html>\n")


def holdings(now: datetime, market: dict, rows: list[dict]) -> str:
    trs = []
    for r in rows:
        since = f' <span class="muted">since {fmt_et(r["since"])}</span>' if r["since"] else ""
        last = r["last"]
        last_s = (f'{e(last["form"])} {e(last["accession"])} <span class="muted">accepted {e(last["accepted_at"])}</span>'
                  if last else "—")
        trs.append(f'<tr class="{"sold" if r["status"] == "sold" else ""}">\n'
                   f'  <td><a href="/portfolio/{e(r["ticker"])}">{e(r["ticker"])}</a></td>\n'
                   f'  <td>{e(r["name"])}</td>\n  <td>{e(r["cik"])}</td>\n  <td>{e(r["shares"])}</td>\n'
                   f'  <td>{e(r["status"])}{since}</td>\n  <td>{e(r["n_records"])}</td>\n  <td>{last_s}</td>\n</tr>')
    body = ('<h2>Holdings</h2>\n<p class="muted">Positions as of now. Open a ticker to view or record its filings. '
            'Sold positions stay listed for the record.</p>\n<table id="holdings">\n'
            '<tr><th>Ticker</th><th>Company</th><th>CIK</th><th>Shares</th><th>Status</th><th>Filing records</th>'
            '<th>Last recorded filing</th></tr>\n' + "\n".join(trs) + "\n</table>")
    return base("Holdings — Portfolio Sheet", now, market, body)


def _opt(value: str, current: Any) -> str:
    sel = "selected" if current == value else ""
    return f'<option value="{e(value)}" {sel}>{e(value)}</option>'


def _val(values: dict, k: str) -> str:
    v = values.get(k)
    return "" if v is None else e(v)


def ticker(now: datetime, market: dict, ticker: str, holding: dict, records: list[dict], form_token: str,
           version: int, values: dict, error: str | None, saved: str | None) -> str:
    since = f' <span class="muted">since {fmt_et(holding["since"])}</span>' if holding["since"] else ""
    sold = "sold" if holding["status"] == "sold" else ""
    parts = [f'<p><a href="/portfolio/">← Holdings</a></p>',
             f'<h2>{e(ticker)} <span class="muted">{e(holding["name"])} · CIK {e(holding["cik"])}</span></h2>',
             f'<p>Position: <strong>{e(holding["shares"])}</strong> shares · status <strong class="{sold}">'
             f'{e(holding["status"])}</strong>{since}</p>', "", "<h3>Filing records</h3>"]
    if records:
        rows = []
        for r in records:
            rev = "%.0f" % r["revenue_usd"] if r.get("revenue_usd") is not None else ""
            eps = "%.2f" % r["eps_diluted"] if r.get("eps_diluted") is not None else ""
            fy = r["fy"] if r.get("fy") is not None else ""
            rows.append(f'<tr>\n  <td>{e(r["accession"])}</td><td>{e(r["form"])}</td><td>{e(r["accepted_at"])}</td>\n'
                        f'  <td>{e(fy)}</td><td>{e(r.get("fp") or "")}</td>\n  <td>{rev}</td>\n  <td>{eps}</td>\n'
                        f'  <td>{e(r.get("note"))}</td>\n'
                        f'  <td class="muted">{iso(r["updated_at"])} (v{r["version"]})</td>\n'
                        f'  <td><a href="/portfolio/{e(ticker)}?accession={e(r["accession"])}">edit</a></td>\n</tr>')
        parts.append('<table id="records">\n<tr><th>Accession</th><th>Form</th><th>Accepted (UTC)</th><th>FY</th>'
                     '<th>FP</th><th>Revenue (USD)</th><th>Diluted EPS</th><th>Note</th><th>Recorded</th><th></th></tr>\n'
                     + "\n".join(rows) + "\n</table>")
    else:
        parts.append(f'<p class="muted">No filing recorded for {e(ticker)} yet.</p>')
    parts.append("")
    if saved:
        parts.append(f'<div class="ok">Saved record {e(saved)} for {e(ticker)}.</div>')
    if error:
        parts.append(f'<div class="error">Not saved: {e(error)}</div>')
    head = "Update" if values.get("accession") else "Record"
    forms = "".join(_opt(f, values.get("form")) for f in FORMS)
    fp_none = "selected" if not values.get("fp") else ""
    periods = "".join(_opt(p, values.get("fp")) for p in PERIODS)
    parts.append(
        f"\n<h3>{head} a filing</h3>\n"
        f'<form class="record" method="post" action="/portfolio/{e(ticker)}" id="filing-form">\n'
        f'  <input type="hidden" name="form_token" value="{e(form_token)}">\n'
        f'  <input type="hidden" name="version" value="{e(version)}">\n'
        f'  <label for="accession">Accession number (e.g. 0000320193-26-000013)</label>\n'
        f'  <input id="accession" name="accession" value="{_val(values, "accession")}" required>\n'
        f'  <label for="form">Form</label>\n  <select id="form" name="form">\n    {forms}\n  </select>\n'
        f'  <label for="accepted_at">Acceptance time, UTC (e.g. 2026-04-30T20:30:41Z)</label>\n'
        f'  <input id="accepted_at" name="accepted_at" value="{_val(values, "accepted_at")}" required>\n'
        f'  <label for="fy">Fiscal year (periodic reports)</label>\n'
        f'  <input id="fy" name="fy" value="{_val(values, "fy")}">\n'
        f'  <label for="fp">Fiscal period</label>\n  <select id="fp" name="fp">\n'
        f'    <option value="" {fp_none}>—</option>\n    {periods}\n  </select>\n'
        f'  <label for="revenue_usd">Revenue, USD (periodic reports; full amount, e.g. 95359000000)</label>\n'
        f'  <input id="revenue_usd" name="revenue_usd" value="{_val(values, "revenue_usd")}">\n'
        f'  <label for="eps_diluted">Diluted EPS, USD (periodic reports; e.g. 1.65)</label>\n'
        f'  <input id="eps_diluted" name="eps_diluted" value="{_val(values, "eps_diluted")}">\n'
        f'  <label for="note">Note (optional)</label>\n'
        f'  <input id="note" name="note" value="{_val(values, "note")}">\n'
        f'  <button type="submit" id="save">Save record</button>\n</form>')
    return base(f"{ticker} — Portfolio Sheet", now, market, "\n".join(parts))


def audit(now: datetime, market: dict, records: list[dict]) -> str:
    rows = []
    for r in records:
        dup = " (duplicate submit, ignored)" if r.get("duplicate") else ""
        rows.append(f'<tr><td>{e(r["seq"])}</td><td>{e(r["t"])}</td><td>{e(r["actor"])}</td><td>{e(r["app"])}</td>'
                    f'<td>{e(r["kind"])}{dup}</td><td>{e(r["entity"])}</td><td>{e(r["fields"])}</td>'
                    f'<td>{e(r["version"])}</td></tr>')
    body = ('<h2>Audit log</h2>\n<p class="muted">Newest first, last 200 entries. World entries are the desk\'s own '
            'trades.</p>\n<table id="audit">\n<tr><th>#</th><th>When (UTC)</th><th>Actor</th><th>Sheet</th>'
            '<th>Action</th><th>Entity</th><th>Fields</th><th>Version</th></tr>\n' + "\n".join(rows) + "\n</table>")
    return base("Audit log — Portfolio Sheet", now, market, body)


def notfound(now: datetime, market: dict) -> str:
    return base("Not found — Portfolio Sheet", now, market,
                '<h2>Not found</h2>\n<p>That page does not exist. <a href="/portfolio/">Back to holdings</a>.</p>')
