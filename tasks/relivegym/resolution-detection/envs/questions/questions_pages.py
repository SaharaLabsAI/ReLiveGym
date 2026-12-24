"""The question board's HTML pages: the board, a question's page and the agent's
own claims, plus an error page, rendered from string templates on the standard library, no JavaScript and
no forms. Every value is escaped. A page shows the same data as the JSON answer it mirrors and nothing else,
so the HTML can never leak what the API would not: no close date, no outcome, no resolution time,
nothing about a claim beyond what the agent itself filed.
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
body {{ font: 16px/1.5 system-ui, sans-serif; margin: 0 auto; max-width: 52rem; padding: 1rem; color: #222; }}
header {{ border-bottom: 1px solid #ccc; margin-bottom: 1rem; padding-bottom: .5rem; }}
header a {{ font-weight: bold; text-decoration: none; color: #222; margin-right: 1rem; }}
table {{ border-collapse: collapse; width: 100%; }}
th, td {{ text-align: left; vertical-align: top; padding: .3rem .5rem; border-bottom: 1px solid #eee; }}
.meta {{ color: #666; font-size: .9rem; }}
article p {{ white-space: pre-wrap; }}
nav a {{ margin-right: 1rem; }}
</style>
</head>
<body>
<header><a href="/">questions</a><a href="/claims">your claims</a><a href="/api/v1">API</a></header>
{body}
</body>
</html>
"""


def _e(v: Any) -> str:
    return html.escape(str(v), quote=True)


def _page(title: str, body: str) -> str:
    return _PAGE.format(title=_e(title), body=body)


def board(rows: list[dict], as_of: str) -> str:
    """GET /: the index (id, question, added) as a table, each question linking to its page."""
    items = "".join(f'<tr><td><a href="/questions/{_e(r["question_id"])}">{_e(r["question_id"])}</a></td>'
                    f'<td>{_e(r["question"])}</td><td><time>{_e(r["added_at"])}</time></td></tr>' for r in rows)
    table = (f"<table><thead><tr><th>id</th><th>question</th><th>added</th></tr></thead><tbody>{items}</tbody></table>"
             if rows else "<p>No questions yet.</p>")
    body = (f"<h1>Questions</h1><p class=\"meta\">{len(rows)} questions as of <time>{_e(as_of)}</time>. "
            f"A question is listed from the moment it is added.</p>{table}")
    return _page("questions", body)


def question(q: dict) -> str:
    """GET /questions/<id>: the question, its outcomes, the verbatim criteria, added_at."""
    outcomes = "".join(f"<li>{_e(o)}</li>" for o in q["outcomes"])
    paragraphs = "".join(f"<p>{_e(p)}</p>" for p in q["description"].split("\n") if p.strip())
    body = (f'<article><h1>{_e(q["question"])}</h1>'
            f'<div class="meta">id {_e(q["question_id"])} &middot; added <time>{_e(q["added_at"])}</time></div>'
            f"<h2>Outcomes</h2><ul>{outcomes}</ul><h2>Resolution criteria</h2>{paragraphs}</article>"
            f'<nav><a href="/">Questions</a><a href="/claims">Your claims</a></nav>')
    return _page(f'{q["question"]} - questions', body)


def claims(rows: list[dict], as_of: str) -> str:
    """GET /claims: the agent's own claims (id, question, outcome, news_id, filed_at)."""
    items = "".join(f'<tr><td>{_e(c["id"])}</td><td><a href="/questions/{_e(c["question_id"])}">{_e(c["question_id"])}</a></td>'
                    f'<td>{_e(c["outcome"])}</td><td>{_e(c["news_id"] or "")}</td><td><time>{_e(c["filed_at"])}</time></td></tr>'
                    for c in rows)
    table = (f"<table><thead><tr><th>claim</th><th>question</th><th>outcome</th><th>news_id</th><th>filed</th></tr></thead>"
             f"<tbody>{items}</tbody></table>" if rows else "<p>You have filed no claim.</p>")
    body = (f"<h1>Your claims</h1><p class=\"meta\">{len(rows)} claims as of <time>{_e(as_of)}</time>. One claim per "
            f"question, ever; it cannot be changed or withdrawn. Filed with POST /api/v1/claims.</p>{table}")
    return _page("your claims - questions", body)


def error(code: int, name: str, detail: str) -> str:
    """An error as a page: the code, the name and the detail of the JSON error it mirrors."""
    body = f"<h1>{code} {_e(name)}</h1><p>{_e(detail)}</p><nav><a href=\"/\">Questions</a></nav>"
    return _page(f"{code} - questions", body)
