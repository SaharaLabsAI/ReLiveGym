"""Header rules. Pure functions over ``(name, value)`` lists."""
from __future__ import annotations

import hashlib
from email.utils import formatdate
from typing import Iterable

Pairs = list[tuple[str, str]]

HOP_BY_HOP = frozenset({"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "proxy-connection",
                        "te", "trailer", "transfer-encoding", "upgrade"})
# regenerated per hop by the WebSocket implementation on each leg
WS_HANDSHAKE = frozenset({"sec-websocket-key", "sec-websocket-version", "sec-websocket-extensions",
                          "sec-websocket-protocol", "sec-websocket-accept"})
_LLM_REQ_DROP = frozenset({"authorization", "x-api-key", "api-key", "openai-organization", "openai-project"})
_LLM_RESP_KEEP = frozenset({"content-type", "content-length", "content-encoding", "x-request-id", "openai-model",
                            "openai-processing-ms", "retry-after"})
_LLM_RESP_KEEP_PREFIX = ("x-ratelimit-limit-", "x-ratelimit-remaining-")
# An anthropic route (src/rgym/gate/anthropic.py) also keeps Anthropic's request id, its retry hint (the SDK obeys it
# before the status) and its rate-limit headers, `anthropic-ratelimit-unified-*` included, but
# no `*reset*` one: those name a wall-clock instant, which a sim agent must not see (as x-ratelimit-reset-*).
_ANTHROPIC_RESP_KEEP = frozenset({"request-id", "x-should-retry"})
_ANTHROPIC_RESP_KEEP_PREFIX = "anthropic-ratelimit-"
PROVENANCE = {"x-rgym-provenance": "provenance", "x-rgym-source": "source", "x-rgym-rule": "rule",
              "x-rgym-decision": "decision",
              # the runtime's provenance check (src/rgym/env/runtime.py): present only when the label broke it
              "x-rgym-provenance-check": "provenance_check"}
REDACT = frozenset({"authorization", "proxy-authorization", "cookie", "set-cookie", "x-api-key", "api-key"})


def imf(v_realtime_ns: int) -> str:
    """IMF-fixdate (RFC 9110) of a virtual CLOCK_REALTIME instant."""
    return formatdate(v_realtime_ns // 1_000_000_000, usegmt=True)


def _connection_tokens(pairs: Iterable[tuple[str, str]]) -> set[str]:
    out: set[str] = set()
    for k, v in pairs:
        if k.lower() == "connection":
            out.update(t.strip().lower() for t in v.split(",") if t.strip())
    return out


def request_headers(pairs: Iterable[tuple[str, str]], *, kind: str, body_len: int, has_body: bool,
                    add: Iterable[tuple[str, str]] = (), key: str | None = None, ws: bool = False,
                    key_scheme: str = "bearer") -> Pairs:
    """Headers sent on toward the target. ``kind``: ``llm`` (key injected; ``add`` holds the route's
    ``key_headers``, which replace any the client sent), ``env`` (the agent leg; ``add`` holds the X-RGYM-*
    headers) or ``egress`` (the world leg). ``has_body`` says whether the client's request was framed with a
    body. ``ws``: a WebSocket handshake, whose own headers the next hop regenerates. ``key_scheme`` (llm): the
    key goes in ``Authorization: Bearer`` or, for ``x-api-key``, in ``x-api-key`` with no Authorization; the
    client's Authorization and x-api-key are dropped either way. ``key`` None (a route with no key): they are
    dropped and nothing is put in their place."""
    pairs = list(pairs)
    add = list(add)
    # `Connection: host` must not remove Host: the target would get another name instead
    drop = HOP_BY_HOP | (_connection_tokens(pairs) - {"host"}) | {"content-length", "accept-encoding", "expect"}
    if kind == "llm":
        drop |= _LLM_REQ_DROP | {k.lower() for k, _ in add}
    if ws:
        drop |= WS_HANDSHAKE
    out: Pairs = []
    for k, v in pairs:
        lk = k.lower()
        if lk in drop or lk.startswith("x-rgym-"):
            continue
        out.append((k, v))
    out.append(("Accept-Encoding", "identity"))
    if (has_body or body_len) and not ws:
        out.append(("Content-Length", str(body_len)))
    if kind == "llm" and key is not None:
        out.append(("x-api-key", str(key)) if key_scheme == "x-api-key" else ("Authorization", f"Bearer {key}"))
    out += add
    return out


def _anthropic_keep(lk: str) -> bool:
    return lk in _ANTHROPIC_RESP_KEEP or (lk.startswith(_ANTHROPIC_RESP_KEEP_PREFIX) and "reset" not in lk)


def llm_response_headers(pairs: Iterable[tuple[str, str]], *, date: str, server: str,
                         extra_keep: frozenset[str] = frozenset(), api: str = "openai") -> Pairs:
    """Model routes: the allowlist (plus ``retry-after`` and the CLI profile's headers; an anthropic route's own
    above), then the virtual ``Date`` and the route's ``Server``."""
    pairs = list(pairs)
    hop = HOP_BY_HOP | _connection_tokens(pairs)
    out: Pairs = []
    for k, v in pairs:
        lk = k.lower()
        if lk in hop:
            continue
        if lk not in _LLM_RESP_KEEP and lk not in extra_keep and not lk.startswith(_LLM_RESP_KEEP_PREFIX) \
                and not (api == "anthropic" and _anthropic_keep(lk)):
            continue
        out.append((k, v))
    out += [("Date", date), ("Server", server)]
    return out


def env_response_headers(pairs: Iterable[tuple[str, str]], *, date: str, server: str,
                         ws: bool = False) -> tuple[Pairs, dict[str, str | None]]:
    """Environment routes: the environment's headers minus hop-by-hop and ``X-RGYM-*``; ``Date`` replaced
    in place by the virtual time; ``Server`` left alone (``server`` only when there is none). Returns the
    headers and the captured provenance ``{provenance, source, rule, decision}``, plus ``provenance_check`` when
    the environment flagged its label (X-RGYM-Provenance-Check)."""
    pairs = list(pairs)
    hop = HOP_BY_HOP | _connection_tokens(pairs) | (WS_HANDSHAKE if ws else frozenset())
    prov: dict[str, str | None] = {"provenance": None, "source": None, "rule": None, "decision": None}
    out: Pairs = []
    has_date = has_server = False
    for k, v in pairs:
        lk = k.lower()
        if lk in PROVENANCE:
            prov[PROVENANCE[lk]] = v
            continue
        if lk in hop or lk.startswith("x-rgym-"):
            continue
        if lk == "date":
            if has_date:
                continue
            has_date = True
            v = date
        elif lk == "server":
            has_server = True
        out.append((k, v))
    if not has_date:
        out.append(("Date", date))
    if not has_server:
        out.append(("Server", server))
    return out, prov


def egress_response_headers(pairs: Iterable[tuple[str, str]], *, ws: bool = False) -> Pairs:
    """World leg: the upstream's headers minus hop-by-hop; the environment sees the live set. An
    ``X-RGYM-*`` header from the internet is dropped too, so no upstream can forge provenance (it stays in the
    capture's ``resp_headers_orig``)."""
    pairs = list(pairs)
    hop = HOP_BY_HOP | _connection_tokens(pairs) | (WS_HANDSHAKE if ws else frozenset())
    return [(k, v) for k, v in pairs if k.lower() not in hop and not k.lower().startswith("x-rgym-")]


def redact(pairs: Iterable[tuple[str, str]]) -> list[list[str]]:
    """Headers as written to the ledger: credential and cookie values become ``sha256:<16 hex>``."""
    out = []
    for k, v in pairs:
        if k.lower() in REDACT:
            v = "sha256:" + hashlib.sha256(v.encode("utf-8", "surrogateescape")).hexdigest()[:16]
        out.append([k, v])
    return out
