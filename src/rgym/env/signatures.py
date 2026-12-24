"""Write signatures.

One matcher shared by the environment runtime (write handling on the agent
leg) and the gate (the egress guard on the world leg), so the two can never
disagree about what is a write.

    Signature.parse(raw, where)              -> Signature      one entry of `writes.signatures`
    match_http(sigs, host, method, path, body) -> (index, Signature) | None
    match_ws(sigs, host, text, path=)        -> (index, Signature) | None
    classify_generic(method, path, body)     -> (cls, rule)   cls in {"read", "write"}
    needs_body(sigs, host, method, path, generic=) -> bool
                                             whether deciding may read the body (a caller can stream it otherwise)

Always-refuse signatures are tried first, then the others; within each group the first
that matches decides. A `jsonrpc` signature with no `method` or `body` also matches
WebSocket text frames: a JSON-RPC call is the same call in a POST body or in a frame.

The generic classifier's rules are listed, as data, in `src/rgym/env/rules/generic.yaml`; this
module is their code path, and a unit test keeps the two in step.

Host patterns follow the gate's route rules: an exact name, or `*.suffix`, which
never matches the apex.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

__all__ = ["Signature", "SignatureError", "host_matches", "match_http", "match_ws", "classify_generic",
           "json_pointer", "parse_all", "needs_body", "generic_needs_body"]

KINDS = ("read", "write")
_KEYS = ("kind", "host", "method", "path", "body", "jsonrpc", "ws", "always_refuse")    # of one signature
_COND_KEYS = ("pointer", "in", "and")                                                   # of its `body` or `ws`
_MISSING = object()


class SignatureError(ValueError):
    """A malformed signature; the message names where."""


def _unknown_keys(raw: dict, known: tuple[str, ...], where: str) -> None:
    """Refuse a key of `raw` that is not in `known`, naming it and the keys the level accepts."""
    unknown = [str(k) for k in raw if k not in known]
    if unknown:
        raise SignatureError(f"{where}: unknown key{'s' if len(unknown) > 1 else ''} {', '.join(unknown)} "
                             f"(known: {', '.join(known)})")


def host_matches(pattern: str, host: str) -> bool:
    host = host.lower().rstrip(".")
    pattern = pattern.lower()
    if pattern.startswith("*."):
        return host.endswith(pattern[1:]) and host != pattern[2:]
    return host == pattern


def json_pointer(doc: Any, pointer: str) -> Any:
    """RFC 6901 lookup; `_MISSING` (module private) when absent."""
    if pointer == "":
        return doc
    if not pointer.startswith("/"):
        return _MISSING
    cur = doc
    for part in pointer[1:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(cur, dict):
            if part not in cur:
                return _MISSING
            cur = cur[part]
        elif isinstance(cur, list):
            if not part.isdigit() or int(part) >= len(cur):
                return _MISSING
            cur = cur[int(part)]
        else:
            return _MISSING
    return cur


@dataclass(frozen=True)
class Cond:
    pointer: str
    values: tuple[Any, ...] | None          # None: present is enough
    and_: "Cond | None" = None

    @classmethod
    def parse(cls, raw: Any, where: str) -> "Cond":
        if not isinstance(raw, dict) or not isinstance(raw.get("pointer"), str):
            raise SignatureError(f"{where}: needs {{pointer: /…, in: [...]}}")
        _unknown_keys(raw, _COND_KEYS, where)
        vals = raw.get("in")
        if vals is not None and not isinstance(vals, list):
            raise SignatureError(f"{where}.in: must be a list")
        sub = cls.parse(raw["and"], f"{where}.and") if "and" in raw else None
        return cls(raw["pointer"], tuple(vals) if vals is not None else None, sub)

    def holds(self, doc: Any) -> bool:
        v = json_pointer(doc, self.pointer)
        if v is _MISSING:
            return False
        if self.values is not None and v not in self.values:
            return False
        return self.and_ is None or self.and_.holds(doc)


@dataclass(frozen=True)
class Signature:
    kind: str
    host: str | None = None
    method: str | None = None
    path: str | None = None
    body: Cond | None = None
    jsonrpc: tuple[str, ...] | None = None
    ws: Cond | None = None
    always_refuse: bool = False

    @classmethod
    def parse(cls, raw: Any, where: str = "signature") -> "Signature":
        if not isinstance(raw, dict):
            raise SignatureError(f"{where}: must be a mapping")
        _unknown_keys(raw, _KEYS, where)
        kind = raw.get("kind")
        if kind not in KINDS:
            raise SignatureError(f"{where}.kind: must be read or write")
        for k in ("host", "method", "path"):
            if k in raw and not (isinstance(raw[k], str) and raw[k]):
                raise SignatureError(f"{where}.{k}: must be a non-empty string")
        rpc = raw.get("jsonrpc")
        if rpc is not None and not (isinstance(rpc, list) and rpc and all(isinstance(m, str) and m for m in rpc)):
            raise SignatureError(f"{where}.jsonrpc: must be a non-empty list of method names")
        if "ws" in raw and any(k in raw for k in ("method", "path", "body", "jsonrpc")):
            raise SignatureError(f"{where}: a ws signature cannot also match method, path, body or jsonrpc")
        ar = raw.get("always_refuse", False)
        if not isinstance(ar, bool):
            raise SignatureError(f"{where}.always_refuse: must be true or false")
        if ar and kind != "write":
            raise SignatureError(f"{where}.always_refuse: only a write can be always refused")
        return cls(kind=kind, host=raw.get("host"), method=raw["method"].upper() if "method" in raw else None,
                   path=raw.get("path"),
                   body=Cond.parse(raw["body"], f"{where}.body") if "body" in raw else None,
                   jsonrpc=tuple(rpc) if rpc is not None else None,
                   ws=Cond.parse(raw["ws"], f"{where}.ws") if "ws" in raw else None,
                   always_refuse=ar)

    @property
    def is_ws(self) -> bool:
        return self.ws is not None

    @property
    def on_frames(self) -> bool:
        """Whether it applies to WebSocket text frames: a `ws` signature, or a `jsonrpc` one that sets no
        HTTP method or body condition."""
        return self.is_ws or (self.jsonrpc is not None and self.method is None and self.body is None)

    def _host_ok(self, host: str) -> bool:
        return self.host is None or host_matches(self.host, host)

    def _path_ok(self, path: str) -> bool:
        if self.path is None:
            return True
        p = path.split("?", 1)[0]
        if self.path.endswith("*"):
            return p.startswith(self.path[:-1])
        return p == self.path

    def matches_http(self, host: str, method: str, path: str, doc: Any) -> bool:
        if self.is_ws or not self._host_ok(host):
            return False
        if self.method is not None and method.upper() != self.method:
            return False
        if not self._path_ok(path):
            return False
        if self.body is not None and (doc is _MISSING or not self.body.holds(doc)):
            return False
        if self.jsonrpc is not None and not (set(_rpc_methods(doc)) & set(self.jsonrpc)):
            return False
        return True

    def matches_ws(self, host: str, path: str | None, doc: Any) -> bool:
        if not self.on_frames or not self._host_ok(host) or doc is _MISSING:
            return False
        if self.is_ws:
            return self.ws.holds(doc)
        if self.path is not None and (path is None or not self._path_ok(path)):
            return False
        return bool(set(_rpc_methods(doc)) & set(self.jsonrpc))


def _parse_json(body: bytes | str | None) -> Any:
    if body is None or body == b"" or body == "":
        return _MISSING
    try:
        return json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return _MISSING


def _rpc_methods(doc: Any) -> list[str]:
    items = doc if isinstance(doc, list) else [doc]
    return [x["method"] for x in items if isinstance(x, dict) and isinstance(x.get("method"), str)]


def _ordered(sigs: Sequence[Signature]) -> list[tuple[int, Signature]]:
    """(index, signature), the always-refuse ones first: no other signature can decide before them."""
    return [(i, s) for i, s in enumerate(sigs) if s.always_refuse] + \
        [(i, s) for i, s in enumerate(sigs) if not s.always_refuse]


def match_http(sigs: Sequence[Signature], host: str, method: str, path: str,
               body: bytes | str | None) -> tuple[int, Signature] | None:
    """The HTTP signature that decides, with its index in `sigs`."""
    doc = _parse_json(body) if any(s.body is not None or s.jsonrpc is not None for s in sigs) else _MISSING
    for i, s in _ordered(sigs):
        if s.matches_http(host, method, path, doc):
            return i, s
    return None


def match_ws(sigs: Sequence[Signature], host: str, text: str, path: str | None = None) -> tuple[int, Signature] | None:
    """The signature that decides a text frame sent toward upstream, with its index in `sigs`. `path` is
    the upgrade request's; without it, signatures with a `path` do not match."""
    if not any(s.on_frames for s in sigs):
        return None
    doc = _parse_json(text)
    for i, s in _ordered(sigs):
        if s.matches_ws(host, path, doc):
            return i, s
    return None


# ------------------------------------------------------------ generic classifier

_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_RPC_WRITE = re.compile(r"(?i)(send|submit|broadcast|transaction)")
_MCP_READ = re.compile(r"^(initialize|ping|tools/list|notifications/.*|resources/.*|prompts/.*)$")
_GRAPHQL_MUTATION = re.compile(r"^\s*mutation\b|\}\s*mutation\b", re.M)


def classify_generic(method: str, path: str, body: bytes | str | None) -> tuple[str, str]:
    """(cls, rule) for a request no signature matched; `rule` names the generic rule."""
    m = method.upper()
    if m in _READ_METHODS:
        return "read", "generic:read_method"
    p = path.split("?", 1)[0]
    if m == "POST" and p.endswith("/git-upload-pack"):
        return "read", "generic:git_fetch"
    if m == "POST" and p.endswith("/git-receive-pack"):
        return "write", "generic:git_push"
    doc = _parse_json(body)
    if doc is not _MISSING:
        methods = _rpc_methods(doc)
        items = doc if isinstance(doc, list) else [doc]
        is_rpc = methods and all(isinstance(x, dict) and ("jsonrpc" in x or "method" in x) for x in items)
        if is_rpc:
            if all(_MCP_READ.match(x) for x in methods):
                return "read", "generic:mcp_read"
            if any(x.startswith("tools/") or x == "tools/call" for x in methods):
                return "write", "generic:mcp_call"
            writes = [x for x in methods if _RPC_WRITE.search(x) and not x.lower().startswith(("get", "eth_get"))]
            return ("write", "generic:jsonrpc_write") if writes else ("read", "generic:jsonrpc_read")
        if isinstance(doc, dict) and isinstance(doc.get("query"), str):
            q = doc["query"]
            return ("write", "generic:graphql_mutation") if _GRAPHQL_MUTATION.search(q) else \
                ("read", "generic:graphql_query")
    return "write", "generic:other"


def parse_all(raws: Iterable[Any], where: str) -> tuple[Signature, ...]:
    """Parse a `writes.signatures` list; SignatureError names the first bad entry."""
    return tuple(Signature.parse(r, f"{where}[{i}]") for i, r in enumerate(raws or ()))


# ------------------------------------------------------------ when the body decides (added for the runtime)

def needs_body(sigs: Sequence[Signature], host: str, method: str, path: str, *, generic: bool = False) -> bool:
    """Whether deciding this request may have to read its body.

    The first HTTP signature (in match order) whose host, method and path match decides: True when it
    carries a `body` or `jsonrpc` condition. When none can match, the generic classifier decides if
    `generic` is set (`generic_needs_body`), else nothing needs the body."""
    for _, s in _ordered(sigs):
        if s.is_ws or not s._host_ok(host) or (s.method is not None and method.upper() != s.method) \
                or not s._path_ok(path):
            continue
        return s.body is not None or s.jsonrpc is not None
    return generic and generic_needs_body(method, path)


def generic_needs_body(method: str, path: str) -> bool:
    """Whether `classify_generic` reads the body for this method and path (its first rules do not)."""
    m = method.upper()
    if m in _READ_METHODS:
        return False
    p = path.split("?", 1)[0]
    return not (m == "POST" and p.endswith(("/git-upload-pack", "/git-receive-pack")))
