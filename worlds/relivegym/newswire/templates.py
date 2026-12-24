"""The newswire site's HTML pages: the home page with its search form, the result pages
and the article page, plus an error page, rendered from string templates on the standard library, no
JavaScript. Every value is escaped. A page shows the same data as the JSON answer it mirrors and
nothing else, so the HTML can never leak what the API would not (nothing past now).
"""
from __future__ import annotations

import html
from typing import Any
from urllib.parse import urlencode

_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
body {{ font: 16px/1.5 system-ui, sans-serif; margin: 0 auto; max-width: 48rem; padding: 1rem; color: #222; }}
header {{ border-bottom: 1px solid #ccc; margin-bottom: 1rem; padding-bottom: .5rem; }}
header a {{ font-weight: bold; text-decoration: none; color: #222; }}
form {{ display: flex; flex-wrap: wrap; gap: .5rem; margin-bottom: 1rem; }}
input[name=q] {{ flex: 1 1 16rem; }}
ol {{ padding-left: 1.5rem; }}
li {{ margin-bottom: .75rem; }}
.meta {{ color: #666; font-size: .9rem; }}
nav a {{ margin-right: 1rem; }}
article p {{ white-space: pre-wrap; }}
</style>
</head>
<body>
<header><a href="/">newswire</a></header>
{body}
</body>
</html>
"""


def _e(v: Any) -> str:
    return html.escape(str(v), quote=True)


def _page(title: str, body: str) -> str:
    return _PAGE.format(title=_e(title), body=body)


def _form(q: str = "", from_: str | None = None, to: str | None = None) -> str:
    return (f'<form method="get" action="/search">'
            f'<input type="search" name="q" value="{_e(q)}" placeholder="query" required>'
            f'<input type="text" name="from" value="{_e(from_ or "")}" placeholder="from (date or datetime)">'
            f'<input type="text" name="to" value="{_e(to or "")}" placeholder="to (date or datetime)">'
            f'<button type="submit">Search</button></form>')


def search_url(q: str, from_: str | None, to: str | None, page: int) -> str:
    """The HTML search page's own address for `page`, the filters carried along."""
    params = {"q": q}
    if from_:
        params["from"] = from_
    if to:
        params["to"] = to
    if page > 1:
        params["page"] = str(page)
    return "/search?" + urlencode(params)


def home(syntax: tuple[str, ...], page_size: int) -> str:
    """GET /: the search form, the query syntax, a link to the API."""
    lines = "".join(f"<p>{_e(s)}</p>" for s in syntax)
    body = (f"<h1>Search the news</h1>{_form()}{lines}"
            f"<p class=\"meta\">{page_size} results a page. The same data as JSON: <a href=\"/api/v1\">/api/v1</a>.</p>")
    return _page("newswire", body)


def search(q: str, from_: str | None, to: str | None, page: int, hits: list[dict], has_next: bool,
           page_size: int) -> str:
    """GET /search: one page of hits (title linking to the article, domain, published, snippet), prev/next."""
    items = "".join(
        f'<li><a href="/articles/{_e(h["news_id"])}">{_e(h["title"]) or "(untitled)"}</a>'
        f'<div class="meta">{_e(h["domain"])} &middot; <time>{_e(h["published"])}</time></div>'
        f'<div>{_e(h["snippet"])}</div></li>' for h in hits)
    results = f'<ol start="{(page - 1) * page_size + 1}">{items}</ol>' if hits else "<p>No results on this page.</p>"
    links = []
    if page > 1:
        links.append(f'<a href="{_e(search_url(q, from_, to, page - 1))}" rel="prev">&laquo; previous</a>')
    links.append(f"<span class=\"meta\">page {page}</span>")
    if has_next:
        links.append(f'<a href="{_e(search_url(q, from_, to, page + 1))}" rel="next">next &raquo;</a>')
    body = f"{_form(q, from_, to)}{results}<nav>{' '.join(links)}</nav>"
    return _page(f"{q} - newswire", body)


def article(doc: dict) -> str:
    """GET /articles/<id>: title, domain, published, the description as the lead, the text."""
    paragraphs = "".join(f"<p>{_e(p)}</p>" for p in doc["text"].split("\n") if p.strip())
    lead = f'<p><strong>{_e(doc["description"])}</strong></p>' if doc["description"] else ""
    body = (f'<link rel="canonical" href="/articles/{_e(doc["news_id"])}">'
            f'<article><h1>{_e(doc["title"]) or "(untitled)"}</h1>'
            f'<div class="meta">{_e(doc["domain"])} &middot; <time>{_e(doc["published"])}</time></div>'
            f'{lead}{paragraphs}</article><nav><a href="/">Search</a></nav>')
    return _page(f'{doc["title"]} - newswire', body)


def error(status: int, code: str, detail: str) -> str:
    """An error as a page: the status, the code and the detail of the JSON error it mirrors."""
    body = f"<h1>{status} {_e(code)}</h1><p>{_e(detail)}</p><nav><a href=\"/\">Search</a></nav>"
    return _page(f"{status} - newswire", body)
