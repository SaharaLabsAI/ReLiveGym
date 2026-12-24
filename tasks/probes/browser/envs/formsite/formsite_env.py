"""The browser probe's site at https://forms.example (env.yaml).

    python -m formsite_env          # PYTHONPATH=/opt/rgym-env; serves 0.0.0.0:8080

    GET  /             HTML: the request's time (X-RGYM-Now) and a link to the form
    GET  /form         HTML: a form with one text field `name` and a submit button
    POST /form         records the submission, then HTML "Saved <name> at <time>"
    GET  /api/writes   JSON: every recorded POST {at, name, path, headers: {...}, user_activated, navigate_document}
    GET  /api/time     JSON: {now: the request's virtual time, wall: this environment's wall clock (probe only)}

A POST to any path is recorded (curl, fetch() and form posts alike), with the headers that tell a user's form
submission from a script: sec-fetch-mode/-dest/-site/-user, user-agent, sec-ch-ua, origin, referer, content-type.
Records go to <state_dir>/writes.jsonl, one line each.
"""
from __future__ import annotations

import html
import json
import time
from datetime import datetime, timezone
from urllib.parse import parse_qs

from aiohttp import web

from rgym.env.runtime import Environment, context, run

HEADERS = ("sec-fetch-mode", "sec-fetch-dest", "sec-fetch-site", "sec-fetch-user", "user-agent", "sec-ch-ua",
           "origin", "referer", "content-type")
PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>{title}</title></head>
<body><h1>{title}</h1><p>Server time: <span id="now">{now}</span></p>{body}</body></html>"""


def _wall() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


class FormSite(Environment):
    def _page(self, title: str, now: str, body: str, status: int = 200) -> web.Response:
        return self.response(status, PAGE.format(title=html.escape(title), now=html.escape(now), body=body),
                             content_type="text/html; charset=utf-8")

    def _json(self, status: int, body) -> web.Response:
        return self.response(status, json.dumps(body), content_type="application/json")

    def _log(self):
        return self.state_dir / "writes.jsonl"

    async def authored(self, req: web.Request) -> web.StreamResponse:
        now = context(req).now or "unknown"
        path = req.path.rstrip("/") or "/"
        if req.method == "POST":
            raw = await req.read()
            fields = parse_qs(raw.decode("utf-8", "replace")) if raw else {}
            if not fields and raw:
                try:
                    fields = {k: [str(v)] for k, v in json.loads(raw).items()}
                except (ValueError, AttributeError):
                    fields = {}
            name = (fields.get("name") or [""])[0]
            hdr = {h: req.headers.get(h) for h in HEADERS if req.headers.get(h) is not None}
            rec = {"at": now, "wall": _wall(), "path": path, "name": name, "headers": hdr,
                   "navigate_document": hdr.get("sec-fetch-mode") == "navigate"
                   and hdr.get("sec-fetch-dest") == "document",
                   "user_activated": hdr.get("sec-fetch-user") == "?1"}
            self.state_dir.mkdir(parents=True, exist_ok=True)
            with self._log().open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec) + "\n")
            return self._page("Saved", now, f"<p>Saved {html.escape(name)} at {html.escape(now)}.</p>"
                                            '<p><a href="/form">Another</a></p>')
        if req.method not in ("GET", "HEAD"):
            return self._json(405, {"error": "method_not_allowed"})
        if path == "/":
            return self._page("Forms", now, '<p><a href="/form">Open the form</a></p>')
        if path == "/form":
            return self._page("Form", now, '<form method="post" action="/form">'
                                           '<label for="name">Name</label> <input id="name" name="name" type="text">'
                                           ' <button type="submit">Submit</button></form>')
        if path == "/api/writes":
            rows = []
            if self._log().is_file():
                rows = [json.loads(line) for line in self._log().read_text(encoding="utf-8").splitlines() if line]
            return self._json(200, rows)
        if path == "/api/time":
            return self._json(200, {"now": now, "wall": _wall(), "wall_s": time.time()})
        return self._page("Not found", now, "<p>No such page.</p>", status=404)


if __name__ == "__main__":
    run(FormSite)
