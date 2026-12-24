"""The forum archive's HTML pages: the home page listing the subreddits, a subreddit's newest or most-commented
posts, and a post with its visible comment tree indented by parent, plus an error page; string templates on the
standard library, no JavaScript. Every value is escaped. A page shows the same data as the JSON answer it mirrors
and nothing else, so the HTML can never leak what the API would not (nothing past now). Named for the world (the
newswire world has a `templates` module too; one test process imports both).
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
header a {{ font-weight: bold; text-decoration: none; color: #222; }}
ol {{ padding-left: 1.5rem; }}
li {{ margin-bottom: .75rem; }}
.meta {{ color: #666; font-size: .9rem; }}
nav a {{ margin-right: 1rem; }}
.c {{ border-left: 2px solid #ddd; margin: .5rem 0 .5rem 0; padding-left: .75rem; }}
.c p {{ white-space: pre-wrap; margin: .25rem 0; }}
article p {{ white-space: pre-wrap; }}
</style>
</head>
<body>
<header><a href="/">subreddits.example</a></header>
{body}
</body>
</html>
"""


def _e(v: Any) -> str:
    return html.escape(str(v), quote=True)


def _page(title: str, body: str) -> str:
    return _PAGE.format(title=_e(title), body=body)


def _label(post: dict) -> str:
    n = f'{post["num_comments"]} comments so far'
    if post["revealed"]:
        n += f' &middot; descendants {post["descendants"]} (revealed {_e(post["reveal_at"])})'
    return n


def home(subreddits: list[str], page_size: int) -> str:
    """GET /: the subreddits, each a link to its listing, and a pointer to the API."""
    items = "".join(f'<li><a href="/r/{_e(s)}">r/{_e(s)}</a> &middot; '
                    f'<a href="/r/{_e(s)}?sort=comments">most commented</a></li>' for s in subreddits)
    body = (f"<h1>Subreddits</h1><ul>{items}</ul>"
            f'<p class="meta">{page_size} posts a page. Posts are listed from their post time, comments as they '
            f'arrive, and a post\'s descendants count from its reveal. The same data as JSON: <a href="/api/v1">/api/v1</a>.</p>')
    return _page("subreddits.example", body)


def listing(sub: str, sort: str, page: int, posts: list[dict], has_next: bool, page_size: int, total: int) -> str:
    """GET /r/<subreddit>: one page of posts (title linking to the post, author, posted, the counts), prev/next."""
    items = "".join(
        f'<li><a href="/posts/{_e(p["id"])}">{_e(p["title"]) or "(untitled)"}</a>'
        f'<div class="meta">u/{_e(p["author"])} &middot; <time>{_e(p["posted_at"])}</time>'
        + (f' &middot; {_e(p["link_flair_text"])}' if p["link_flair_text"] else "")
        + f' &middot; {_label(p)}</div></li>' for p in posts)
    rows = f'<ol start="{(page - 1) * page_size + 1}">{items}</ol>' if posts else "<p>No posts on this page.</p>"
    other = "new" if sort == "comments" else "comments"
    links = [f'<a href="/r/{_e(sub)}?sort={other}">sort by {"time" if other == "new" else "comments"}</a>']
    if page > 1:
        links.append(f'<a href="/r/{_e(sub)}?sort={sort}&amp;page={page - 1}" rel="prev">&laquo; previous</a>')
    links.append(f'<span class="meta">page {page} &middot; {total} posts</span>')
    if has_next:
        links.append(f'<a href="/r/{_e(sub)}?sort={sort}&amp;page={page + 1}" rel="next">next &raquo;</a>')
    body = f"<h1>r/{_e(sub)} &middot; {'most commented' if sort == 'comments' else 'newest'}</h1>{rows}<nav>{' '.join(links)}</nav>"
    return _page(f"r/{sub} - subreddits.example", body)


def post(p: dict, nodes: list[dict], page: int, has_next: bool, n_comments: int) -> str:
    """GET /posts/<id>: the post, then the visible comment tree of this page, each comment indented under its
    parent when the parent is on the page (a parent off the page, or outside the cascade, shows at the top level)."""
    lead = f'<p class="meta">r/{_e(p["subreddit"])} &middot; u/{_e(p["author"])} &middot; <time>{_e(p["posted_at"])}</time>' \
           f' &middot; {_label(p)}</p>'
    text = "".join(f"<p>{_e(x)}</p>" for x in (p["selftext"] or "").split("\n") if x.strip())
    link = f'<p><a href="{_e(p["url"])}">{_e(p["domain"])}</a></p>' if not p["is_self"] and p["url"] else ""
    depth: dict[str, int] = {}
    out = []
    for n in nodes:
        if n["kind"] == "root":
            continue
        d = depth.get(n["parent_id"], -1) + 1
        depth[n["id"]] = d
        out.append(f'<div class="c" style="margin-left:{min(d, 12) * 1.25:g}rem" id="{_e(n["id"])}">'
                   f'<div class="meta">u/{_e(n["author"])} &middot; <time>{_e(n["created_utc_iso"])}</time>'
                   f' &middot; <a href="#{_e(n["parent_id"])}">parent</a></div><p>{_e(n["body"] or "")}</p></div>')
    links = []
    if page > 1:
        links.append(f'<a href="/posts/{_e(p["id"])}?page={page - 1}" rel="prev">&laquo; previous</a>')
    links.append(f'<span class="meta">page {page} &middot; {n_comments} comments visible</span>')
    if has_next:
        links.append(f'<a href="/posts/{_e(p["id"])}?page={page + 1}" rel="next">next &raquo;</a>')
    body = (f'<article id="{_e(p["id"])}"><h1>{_e(p["title"]) or "(untitled)"}</h1>{lead}{link}{text}</article>'
            f"<section>{''.join(out) or '<p class=\"meta\">No comments yet.</p>'}</section><nav>{' '.join(links)}</nav>")
    return _page(f'{p["title"]} - r/{p["subreddit"]}', body)


def error(status: int, code: str, detail: str) -> str:
    body = f"<h1>{status} {_e(code)}</h1><p>{_e(detail)}</p><nav><a href=\"/\">Home</a></nav>"
    return _page(f"{status} - subreddits.example", body)
