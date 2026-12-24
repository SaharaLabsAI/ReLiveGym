"""The forecast service's HTML pages : the question index as a
table, one question's detail with its resolution criteria, the agent's own forecast history, and an error
page, rendered from string templates on the standard library, no JavaScript. Every value is escaped. A page
shows the same data as the JSON answer it mirrors and nothing else, so the HTML can never leak what the API
would not.
"""
from __future__ import annotations

import html
from typing import Any

_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
body {{ font: 16px/1.5 system-ui, sans-serif; margin: 0 auto; max-width: 60rem; padding: 1rem; color: #222; }}
header {{ border-bottom: 1px solid #ccc; margin-bottom: 1rem; padding-bottom: .5rem; }}
header a {{ font-weight: bold; text-decoration: none; color: #222; margin-right: 1rem; }}
table {{ border-collapse: collapse; width: 100%; font-size: .9rem; }}
th, td {{ border-bottom: 1px solid #ddd; padding: .3rem .5rem; text-align: left; vertical-align: top; }}
.meta {{ color: #666; font-size: .9rem; }}
article p {{ white-space: pre-wrap; }}
nav a {{ margin-right: 1rem; }}
</style>
</head>
<body>
<header><a href="/">forecasts</a><a href="/questions">questions</a><a href="/forecasts">my forecasts</a></header>
{body}
</body>
</html>
"""


def _e(v: Any) -> str:
    return html.escape(str(v), quote=True)


def _page(title: str, body: str) -> str:
    return _PAGE.format(title=_e(title), body=body)


def index(rows: list[dict], status: str | None, as_of: str) -> str:
    """GET /, GET /questions[?status=]: the index as a table (id linking to the detail, question, added,
    scheduled close, status, outcome), the filter links and a link to the API."""
    items = "".join(
        f'<tr><td><a href="/questions/{_e(r["question_id"])}">{_e(r["question_id"])}</a></td>'
        f'<td>{_e(r["question"])}</td><td><time>{_e(r["added_at"])}</time></td>'
        f'<td><time>{_e(r["scheduled_close"])}</time></td><td>{_e(r["status"])}</td>'
        f'<td>{_e(r.get("outcome", ""))}</td></tr>' for r in rows)
    table = (f'<table><thead><tr><th>id</th><th>question</th><th>added</th><th>scheduled close</th>'
             f'<th>status</th><th>outcome</th></tr></thead><tbody>{items}</tbody></table>'
             if rows else "<p>No questions.</p>")
    filters = " ".join(f'<a href="/questions{"" if s is None else "?status=" + s}">'
                       f'{"all" if s is None else s}</a>' + (" (shown)" if s == status else "")
                       for s in (None, "open", "resolved"))
    body = (f"<h1>Questions</h1><p class=\"meta\">as of <time>{_e(as_of)}</time> &middot; {filters}</p>{table}"
            f"<p class=\"meta\">The same data as JSON: <a href=\"/api/v1\">/api/v1</a>.</p>")
    return _page("questions - forecasts", body)


def detail(rec: dict) -> str:
    """GET /questions/<id>: the index record plus the outcomes and the verbatim resolution criteria."""
    paragraphs = "".join(f"<p>{_e(p)}</p>" for p in rec["description"].split("\n") if p.strip())
    facts = [("added", rec["added_at"]), ("scheduled close", rec["scheduled_close"]), ("status", rec["status"]),
             ("outcomes", ", ".join(rec["outcomes"]))]
    if "outcome" in rec:
        facts += [("outcome", rec["outcome"]), ("resolved", rec["resolved_at"])]
    meta = " &middot; ".join(f"{_e(k)}: {_e(v)}" for k, v in facts)
    body = (f'<article><h1>{_e(rec["question"])}</h1><div class="meta">{_e(rec["question_id"])} &middot; {meta}</div>'
            f"<h2>Resolution criteria</h2>{paragraphs}</article>"
            f'<nav><a href="/questions">Questions</a><a href="/forecasts?question_id={_e(rec["question_id"])}">My forecasts on it</a></nav>')
    return _page(f'{rec["question"]} - forecasts', body)


def history(rows: list[dict], as_of: str) -> str:
    """GET /forecasts: the agent's own submissions per question, newest last, with the standing forecast."""
    blocks = []
    for r in rows:
        items = "".join(
            f'<tr><td>{_e(h["id"])}</td><td><time>{_e(h["at"])}</time></td><td>{_e(_dist(h["forecast"]))}</td>'
            f'<td>{_e(h.get("news_id", ""))}</td></tr>' for h in r["history"])
        blocks.append(f'<h2><a href="/questions/{_e(r["question_id"])}">{_e(r["question_id"])}</a>'
                      f' <span class="meta">standing: {_e(_dist(r["current"]))}</span></h2>'
                      f"<table><thead><tr><th>id</th><th>at</th><th>forecast</th><th>news_id</th></tr></thead>"
                      f"<tbody>{items}</tbody></table>")
    body = (f"<h1>My forecasts</h1><p class=\"meta\">as of <time>{_e(as_of)}</time></p>"
            + ("".join(blocks) if blocks else "<p>No forecasts filed yet.</p>"))
    return _page("my forecasts - forecasts", body)


def error(status: int, code: str, detail_text: str) -> str:
    """An error as a page: the status, the code and the detail of the JSON error it mirrors."""
    body = f"<h1>{status} {_e(code)}</h1><p>{_e(detail_text)}</p><nav><a href=\"/questions\">Questions</a></nav>"
    return _page(f"{status} - forecasts", body)


def _dist(d: dict) -> str:
    return ", ".join(f"{o}: {p:g}" for o, p in d.items())
