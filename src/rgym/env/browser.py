"""`writes.require_browser`: an
environment whose writes must come from a browser form, as a user submits it.

A mutating request (POST, PUT, PATCH, DELETE) is accepted only when its headers say it is a user-activated
navigation to a document: `Sec-Fetch-Mode: navigate`, `Sec-Fetch-Dest: document` and `Sec-Fetch-User: ?1`, which a
browser sets on a clicked form submit (measured with Chromium 154 through Playwright). curl sends none of them, JavaScript `fetch()` sends `cors` and `empty`. Anything else is
refused with 403 and the sentence the ReLiveGym paper's harness answered (`REFUSAL`), before the
environment's module sees it.

Every mutating request, accepted or not, appends one row to `<state_dir>/browser_writes.jsonl`: the request's
virtual time, host, method, path, the decision and the headers that tell a form from a script, so a grader can
count refused writes and a review can look for hand-set headers. The runtime's /rgym/snapshot tars the file with
the rest of the state.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

MUTATING = frozenset({"POST", "PUT", "PATCH", "DELETE"})
FINGERPRINT = ("sec-fetch-mode", "sec-fetch-dest", "sec-fetch-user", "sec-fetch-site", "sec-ch-ua", "user-agent",
               "origin", "referer", "content-type")
REFUSAL = (b"403 Forbidden: this site accepts writes only from the browser. Open the page and submit its form.\n")
LOG_NAME = "browser_writes.jsonl"


def fingerprint(headers: Mapping[str, str]) -> dict[str, str]:
    """The request headers that tell a user's form submission from a script, those present."""
    low = {k.lower(): v for k, v in headers.items()}
    return {k: low[k] for k in FINGERPRINT if k in low}


def is_form_submission(fp: Mapping[str, str]) -> bool:
    """A user-activated navigation to a document: what a browser sends for a clicked form submit."""
    return (fp.get("sec-fetch-mode") == "navigate" and fp.get("sec-fetch-dest") == "document"
            and fp.get("sec-fetch-user") == "?1")


def record(state_dir: Path, row: Mapping[str, Any]) -> None:
    """Append one row to the state's browser_writes.jsonl (best effort: a state directory that cannot be
    written must not turn a write into a 500)."""
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        with (state_dir / LOG_NAME).open("a", encoding="utf-8") as f:
            f.write(json.dumps(dict(row), separators=(",", ":")) + "\n")
    except OSError:
        pass
