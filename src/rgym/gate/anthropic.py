"""Anthropic Messages on a model route (``api: anthropic``).

What differs from the OpenAI shapes of src/rgym/gate/llm.py, and only on such a route:
- **Metering.** A stream's usage is ``message_start``'s ``message.usage`` overlaid by each ``message_delta``'s
  ``usage`` (cumulative: its fields replace the earlier ones); the call ends at ``message_stop`` or ``error``.
  A JSON body's usage is its top-level ``usage`` (llm.JsonMeter as it is). ``POST /v1/messages/count_tokens``
  is forwarded under the same policy and never metered or billed (Anthropic does not charge it).
- **Ledger token fields** (``usage_fields``): ``input_tokens`` = uncached + cache writes + cache reads (every
  prompt token, as an OpenAI row's), ``cached_input_tokens`` = cache reads, ``cache_write_5m_tokens`` and
  ``cache_write_1h_tokens`` (from ``cache_creation``; writes it does not break down are 5-minute ones, the
  default TTL), ``output_tokens`` (thinking included: the API does not split it out), ``reasoning_output_tokens``
  0, ``total_tokens`` = input + output.
- **Cost** (``cost_usd``): uncached·input + w5m·cache_write_5m + w1h·cache_write_1h + reads·cached_input +
  output·output, per 10^6 tokens.
- **Tools** (``disallowed_tool``): a custom tool has no ``type`` (or ``null``, or ``custom``) and is judged as
  ``custom``; any other ``type`` (``web_search_*``, ``web_fetch_*``, ``code_execution_*``, ``computer_*``,
  ``tool_search_*``, ``memory_*``, ``mcp_toolset``, ``bash_*``, …) must be in the route's tool types, which list
  ``custom`` only. ``mcp_servers`` and ``container`` ask Anthropic to reach or run something outside the world,
  and are refused the same way.
- **Ledger extras**: ``reasoning_effort`` is ``output_config.effort``; ``thinking`` is the request's ``thinking``
  as ``{type, budget_tokens?}`` (null when the request has none).
- **Keys** (``request_pairs``): with ``key_scheme: x-api-key`` (the provider's API key) the ``oauth-*`` element
  of ``anthropic-beta`` is dropped (the agent's Claude Code holds a dummy OAuth token and sends it); with
  ``bearer`` the header goes on as received.
- **Refusals** (``error_body``): ``{"type":"error","error":{"type","message"}}``, the type from the status.
  An exhausted budget is HTTP 400 ``invalid_request_error`` with the API's own low-credit text, not 429:
  Claude Code retries 429 and 5xx with backoff, but not 400.
"""
from __future__ import annotations

import json
from typing import Any, Iterable

from .llm import LlmCall, RouteMeter, SseMeter, _int, check_body as _check_body
from .routes import Route

API = "anthropic"
CUSTOM = "custom"
UNBILLED_PATHS = frozenset({"/v1/messages/count_tokens"})
OAUTH_BETA_PREFIX = "oauth-"
TERMINAL = ("message_stop", "error")
_EVENT_BYTES = (b'"message_start"', b'"message_delta"', b'"message_stop"', b'"error"')
# the API's answer to an account without credit, which is what an exhausted budget is to the agent
BUDGET_MESSAGE = ("Your credit balance is too low to access the Anthropic API. Please go to Plans & Billing to "
                  "upgrade or purchase credits.")
_ERROR_TYPES = {400: "invalid_request_error", 401: "authentication_error", 402: "billing_error",
                403: "permission_error", 404: "not_found_error", 413: "request_too_large", 429: "rate_limit_error",
                529: "overloaded_error"}


class AnthropicSseMeter(SseMeter):
    """``SseMeter``'s line parser with the Messages events: usage from ``message_start`` and every
    ``message_delta``, the id from ``message_start``, terminal at ``message_stop`` or ``error``. An ``error``
    before any usage leaves an empty usage (the call is charged nothing, not estimated)."""

    def _dispatch(self) -> None:
        data, self._data = b"\n".join(self._data), []
        if not data or not any(t in data for t in _EVENT_BYTES):
            return
        try:
            obj = json.loads(data)
        except (ValueError, RecursionError):
            return
        if not isinstance(obj, dict):
            return
        typ = obj.get("type")
        if typ == "message_start":
            msg = obj.get("message")
            if isinstance(msg, dict):
                if isinstance(msg.get("id"), str):
                    self.response_id = msg["id"]
                self._merge(msg.get("usage"))
        elif typ == "message_delta":
            self._merge(obj.get("usage"))
        elif typ in TERMINAL:
            self.terminal = typ
            if self.usage is None:
                self.usage = {}

    def _merge(self, usage: Any) -> None:
        if isinstance(usage, dict):
            self.usage = {**(self.usage or {}), **{k: v for k, v in usage.items() if v is not None}}


def usage_fields(usage: dict | None) -> dict[str, int]:
    """The ledger's token fields from a Messages ``usage`` (zeros when absent); see the module docstring."""
    u = usage or {}
    cc = u.get("cache_creation") if isinstance(u.get("cache_creation"), dict) else {}
    w1h = _int(cc.get("ephemeral_1h_input_tokens"))
    writes = max(_int(u.get("cache_creation_input_tokens")), _int(cc.get("ephemeral_5m_input_tokens")) + w1h)
    reads = _int(u.get("cache_read_input_tokens"))
    inp = _int(u.get("input_tokens")) + writes + reads
    out = _int(u.get("output_tokens"))
    return {"input_tokens": inp, "cached_input_tokens": reads, "cache_write_5m_tokens": writes - w1h,
            "cache_write_1h_tokens": w1h, "output_tokens": out, "reasoning_output_tokens": 0,
            "total_tokens": inp + out}


def cost_usd(price: dict | None, f: dict[str, int]) -> float | None:
    """``(uncached·input + w5m·cache_write_5m + w1h·cache_write_1h + reads·cached_input + output·output) / 10^6``;
    None when unpriced. A row without cache-write prices (a rendered configuration always has them) charges
    them at the API's multipliers, 1.25× and 2× input."""
    if price is None:
        return None
    reads = min(f["cached_input_tokens"], f["input_tokens"])
    w5m, w1h = f.get("cache_write_5m_tokens", 0), f.get("cache_write_1h_tokens", 0)
    uncached = max(f["input_tokens"] - reads - w5m - w1h, 0)
    return (uncached * price["input"] + w5m * price.get("cache_write_5m", 1.25 * price["input"])
            + w1h * price.get("cache_write_1h", 2.0 * price["input"]) + reads * price["cached_input"]
            + f["output_tokens"] * price["output"]) / 1_000_000


def disallowed_tool(obj: dict, allowed: frozenset[str]) -> str | None:
    """The first reason a Messages request's tools are refused, or None (see the module docstring)."""
    tools = obj.get("tools")
    if tools is not None:
        if not isinstance(tools, list):
            return "tools is not a list"
        for t in tools:
            if not isinstance(t, dict):
                return "a tool is not an object"
            typ = CUSTOM if t.get("type") is None else t["type"]
            if not isinstance(typ, str) or typ not in allowed:
                return str(typ)
    for key in ("mcp_servers", "container"):         # Anthropic-side MCP connections; its code container
        if obj.get(key) not in (None, []):
            return key
    return None


def check_body(route: Route, decoded: bytes) -> dict:
    """llm.check_body with the Messages tool rule."""
    return _check_body(route, decoded, tool_check=disallowed_tool)


def thinking_of(obj: dict) -> dict | None:
    """The request's ``thinking`` as the ledger keeps it: ``{type, budget_tokens?}``, or None without one."""
    t = obj.get("thinking")
    if not isinstance(t, dict):
        return None
    out: dict[str, Any] = {"type": t.get("type") if isinstance(t.get("type"), str) else None}
    if "budget_tokens" in t:
        b = t["budget_tokens"]
        out["budget_tokens"] = b if isinstance(b, int) and not isinstance(b, bool) else None
    return out


def effort_of(obj: dict) -> str | None:
    oc = obj.get("output_config")
    return oc["effort"] if isinstance(oc, dict) and isinstance(oc.get("effort"), str) else None


def llm_call(route: Route, totals: RouteMeter, obj: dict, request_json_len: int) -> LlmCall:
    """The metering state of one Messages call."""
    model = obj.get("model") if isinstance(obj.get("model"), str) else None
    return LlmCall(route=route, totals=totals, model=model, request_json_len=request_json_len,
                   reasoning_effort=effort_of(obj), stream=obj.get("stream") is True, meter=AnthropicSseMeter(),
                   usage_of=usage_fields, cost_of=cost_usd, extra={"thinking": thinking_of(obj)})


def request_pairs(pairs: Iterable[tuple[str, str]], key_scheme: str) -> list[tuple[str, str]]:
    """The agent's headers before the key goes in: for ``x-api-key``, every ``oauth-*`` element is removed from
    ``anthropic-beta`` (a header left empty goes); for ``bearer``, unchanged."""
    out = []
    for k, v in pairs:
        if key_scheme == "x-api-key" and k.lower() == "anthropic-beta":
            v = ",".join(b for b in (p.strip() for p in v.split(",")) if b and not b.startswith(OAUTH_BETA_PREFIX))
            if not v:
                continue
        out.append((k, v))
    return out


def error_type(status: int) -> str:
    return _ERROR_TYPES.get(status, "api_error" if status >= 500 else "invalid_request_error")


def error_body(status: int, message: str) -> bytes:
    """A gate-built refusal in the Messages API's error shape."""
    return json.dumps({"type": "error", "error": {"type": error_type(status), "message": message}},
                      separators=(",", ":")).encode()
