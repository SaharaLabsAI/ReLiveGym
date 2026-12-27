"""Model route policy, metering and budgets.

Responses and Chat Completions, streaming or not: an SSE body is metered from its terminal event
(Responses) or its usage chunk and ``[DONE]`` (Chat Completions); any other body from its JSON ``usage``."""
from __future__ import annotations

import io
import json
import zlib
from dataclasses import dataclass, field
from typing import Any, Callable

import zstandard

from .routes import Route

TERMINAL = ("response.completed", "response.incomplete", "response.failed")
_TERMINAL_BYTES = tuple(t.encode() for t in TERMINAL)
_USAGE_BYTES = (b'"usage":{', b'"usage": {')
CHAT_DONE = "[DONE]"
JSON_METER_CAP = 16 << 20       # bytes of a non-streaming response kept for its usage
DAY_NS = 86_400 * 1_000_000_000


class PolicyError(Exception):
    """A request the llm route refuses: HTTP ``status``, error ``code`` and the ledger ``detail``."""

    def __init__(self, status: int, code: str, detail: str | None = None) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.detail = detail or code


def decode_body(body: bytes, content_encoding: str, cap: int) -> bytes:
    """A decoded copy of the request body for inspection; the forwarded bytes stay as received."""
    enc = content_encoding.strip().lower()
    if enc in ("", "identity"):
        return body
    try:
        if enc == "zstd":
            # bounded: at most cap + 1 bytes are ever produced, whatever size the frame declares
            out = zstandard.ZstdDecompressor().stream_reader(io.BytesIO(body)).read(cap + 1)
            if len(out) > cap:
                raise ValueError("too large")
            return out
        if enc in ("gzip", "x-gzip"):
            d = zlib.decompressobj(16 + zlib.MAX_WBITS)
            out = d.decompress(body, cap + 1)
            if len(out) > cap or not d.eof:
                raise ValueError("too large or truncated")
            return out
    except Exception as e:
        raise PolicyError(415, "unsupported_encoding", f"unsupported_encoding: {enc} ({type(e).__name__})") from None
    raise PolicyError(415, "unsupported_encoding", f"unsupported_encoding: {enc[:40]}")


NAMESPACE = "namespace"         # a container of client-executed tools, not a tool the provider runs
MAX_TOOL_DEPTH = 8              # nesting bound for namespaces inside namespaces
ADDITIONAL_TOOLS = "additional_tools"   # the `input` item whose purpose is to declare tools (Codex, catalog slug)


def disallowed_tool_type(tools: Any, allowed: frozenset[str] | set[str], depth: int = 0) -> str | None:
    """The first reason a ``tools`` list is refused, or None when every tool is allowed.

    A tool is allowed when its ``type`` is in ``allowed`` (the route's ``tool_types``). A tool of
    type ``namespace`` (how Codex declares its sub-agent tools: one ``multi_agent_v1`` entry whose
    members are function tools) is allowed when every tool nested in its ``tools`` list is; nested
    namespaces are checked the same way. A namespace without a ``tools`` list is refused."""
    if not isinstance(tools, list):
        return "tools is not a list"
    for t in tools:
        typ = t.get("type") if isinstance(t, dict) else None
        if not isinstance(typ, str):
            return str(typ)
        if typ in allowed:
            continue
        if typ != NAMESPACE:
            return typ
        if depth >= MAX_TOOL_DEPTH:
            return "namespace nested too deeply"
        if not isinstance(t.get("tools"), list):
            return "namespace without a tools list"
        bad = disallowed_tool_type(t["tools"], allowed, depth + 1)
        if bad is not None:
            return bad
    return None


def declared_tool_lists(obj: dict) -> list[Any]:
    """Every list of tools a request declares to the model: the top-level ``tools`` and the
    ``tools`` member of every ``input`` item, whatever the item's type. Codex with a
    catalog (code-mode) slug sends no top-level ``tools``; it declares them in one item of type
    ``additional_tools`` (role ``developer``) as a ``namespace`` of ``custom`` and ``function``
    tools. Such an item is listed even without a ``tools`` member (and is then refused); on any
    other item a missing or null ``tools`` declares nothing."""
    lists = []
    if obj.get("tools") is not None:
        lists.append(obj["tools"])
    items = obj.get("input")
    if isinstance(items, list):
        lists += [it.get("tools") for it in items if isinstance(it, dict)
                  and (it.get("tools") is not None or it.get("type") == ADDITIONAL_TOOLS)]
    return lists


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict:
    """``object_pairs_hook``: a JSON object that repeats a key is refused, at any depth. Python
    keeps the last occurrence and the body goes upstream as received, so a parser that keeps
    the first would see a request the policy never judged."""
    obj: dict = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError(f"duplicate key: {k[:80]}")
        obj[k] = v
    return obj


def _first_id(v: Any) -> str:
    """What a refused `plugins` or `models` value names first, for the ledger's detail."""
    first = v[0] if isinstance(v, list) and v else v
    if isinstance(first, dict):
        first = first.get("id")
    return str(first)[:80]


def _openai_tools(obj: dict, allowed: frozenset[str]) -> str | None:
    for tools in declared_tool_lists(obj):
        bad = disallowed_tool_type(tools, allowed)
        if bad is not None:
            return bad
    return None


def check_body(route: Route, decoded: bytes,
               tool_check: Callable[[dict, frozenset[str]], str | None] = _openai_tools) -> dict:
    """Apply the body policy; returns the JSON object or raises ``PolicyError``. ``tool_check`` names
    the first refused tool of a request (the API's own rule; an anthropic route's is src/rgym/gate/anthropic.py's)."""
    try:
        obj = json.loads(decoded, object_pairs_hook=_no_duplicate_keys)
    except (ValueError, RecursionError) as e:
        dup = str(e) if str(e).startswith("duplicate key") else None
        raise PolicyError(400, "invalid_json", f"invalid_json: {dup}" if dup else None) from None
    if not isinstance(obj, dict):
        raise PolicyError(400, "invalid_json")
    if obj.get("background") is True or obj.get("store") is True:
        raise PolicyError(400, "store_not_allowed")
    allowed = route.allowed_tool_types
    bad = tool_check(obj, allowed)
    if bad is not None:
        raise PolicyError(400, "tool_type_not_allowed", f"tool_type_not_allowed: {bad[:80]}")
    if obj.get("web_search_options") is not None and "web_search" not in allowed:
        # Chat Completions asks the provider to search by this field, not by a tool; that search would reach
        # the world outside the gate
        raise PolicyError(400, "tool_type_not_allowed", "tool_type_not_allowed: web_search_options")
    if obj.get("plugins") not in (None, []):
        # OpenRouter's provider-side plugins (web search, file parser, auto-router) reach the world outside the gate
        raise PolicyError(400, "plugin_not_allowed", f"plugin_not_allowed: {_first_id(obj['plugins'])}")
    if obj.get("models") not in (None, []):
        # provider-side model fallback: the call would be priced as `model` whichever model served it
        raise PolicyError(400, "model_fallback_not_allowed",
                          f"model_fallback_not_allowed: {_first_id(obj['models'])}")
    tier = obj.get("service_tier")
    if tier is not None and (not isinstance(tier, str) or tier not in route.service_tiers):
        raise PolicyError(400, "service_tier_not_allowed", f"service_tier_not_allowed: {str(tier)[:80]}")
    model = obj.get("model")
    if route.unpriced == "refuse" and (not isinstance(model, str) or model not in route.prices):
        raise PolicyError(400, "model_not_priced", f"model_not_priced: {str(model)[:80]}")
    return obj


def reasoning_effort(obj: dict) -> str | None:
    """``reasoning.effort`` (Responses), else ``reasoning_effort`` (Chat Completions)."""
    r = obj.get("reasoning")
    if isinstance(r, dict) and isinstance(r.get("effort"), str):
        return r["effort"]
    v = obj.get("reasoning_effort")
    return v if isinstance(v, str) else None


class SseMeter:
    """Incremental SSE parser that captures the usage of a streamed model response.

    Responses: ``response.usage`` from the first terminal event. Chat Completions: the ``usage`` of a
    ``chat.completion.chunk`` (sent with ``stream_options.include_usage``), terminal at ``data: [DONE]``.
    Events end at a blank line (``\\n\\n`` or ``\\r\\n\\r\\n``); ``data:`` lines are joined with
    a newline; there is no size cap. ``feed`` may be called with any split of the stream.
    """

    def __init__(self) -> None:
        self._line = bytearray()
        self._data: list[bytes] = []
        self.terminal: str | None = None        # type of the first terminal event
        self.usage: dict | None = None
        self.response_id: str | None = None

    def feed(self, chunk: bytes) -> bool:
        """Consume bytes; returns True once a terminal event has been seen."""
        if self.terminal is not None:
            return True
        start = 0
        while True:
            nl = chunk.find(b"\n", start)
            if nl < 0:
                self._line += chunk[start:]
                break
            self._line += chunk[start:nl]
            start = nl + 1
            line = bytes(self._line)
            self._line.clear()
            if line.endswith(b"\r"):
                line = line[:-1]
            if not line:
                self._dispatch()
                if self.terminal is not None:
                    return True
            elif line.startswith(b"data:"):
                v = line[5:]
                self._data.append(v[1:] if v.startswith(b" ") else v)
        return False

    def _dispatch(self) -> None:
        data, self._data = b"\n".join(self._data), []
        if data.strip() == CHAT_DONE.encode():
            self.terminal = CHAT_DONE
            return
        terminal = any(t in data for t in _TERMINAL_BYTES)
        if not data or not (terminal or any(u in data for u in _USAGE_BYTES)):
            return
        try:
            obj = json.loads(data)
        except (ValueError, RecursionError):
            return
        if not isinstance(obj, dict):
            return
        if obj.get("type") in TERMINAL:
            self.terminal = obj["type"]
            resp = obj.get("response")
            if isinstance(resp, dict):
                if isinstance(resp.get("usage"), dict):
                    self.usage = resp["usage"]
                if isinstance(resp.get("id"), str):
                    self.response_id = resp["id"]
        elif obj.get("object") == "chat.completion.chunk" and isinstance(obj.get("usage"), dict):
            self.usage = obj["usage"]
            if isinstance(obj.get("id"), str):
                self.response_id = obj["id"]


class JsonMeter:
    """Usage of a non-streaming response: its JSON body's ``usage`` and ``id``, read when settled."""

    terminal = None                             # the model call ends with the body

    def __init__(self, cap: int = JSON_METER_CAP) -> None:
        self._buf = bytearray()
        self._cap = cap
        self._parsed = False
        self._usage: dict | None = None
        self._id: str | None = None

    def feed(self, chunk: bytes) -> bool:
        if len(self._buf) <= self._cap:
            self._buf += chunk[: self._cap + 1 - len(self._buf)]
        return False

    def _parse(self) -> None:
        if self._parsed:
            return
        self._parsed = True
        if len(self._buf) > self._cap:
            return
        try:
            obj = json.loads(bytes(self._buf))
        except (ValueError, RecursionError, UnicodeDecodeError):
            return
        if isinstance(obj, dict):
            if isinstance(obj.get("usage"), dict):
                self._usage = obj["usage"]
            if isinstance(obj.get("id"), str):
                self._id = obj["id"]

    @property
    def usage(self) -> dict | None:
        self._parse()
        return self._usage

    @property
    def response_id(self) -> str | None:
        self._parse()
        return self._id


def _int(v: Any) -> int:
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0


def usage_fields(usage: dict | None) -> dict[str, int]:
    """The ledger's token fields from a Responses or Chat Completions ``usage`` object (zeros when absent).
    ``cache_write_tokens`` (input tokens newly written to the prompt cache, a part of ``input_tokens`` beside the
    cached ones) is there only when the provider reports it."""
    u = usage or {}
    chat = "prompt_tokens" in u or "completion_tokens" in u
    pre = ("prompt", "completion") if chat else ("input", "output")
    ind = u.get(f"{pre[0]}_tokens_details") if isinstance(u.get(f"{pre[0]}_tokens_details"), dict) else {}
    outd = u.get(f"{pre[1]}_tokens_details") if isinstance(u.get(f"{pre[1]}_tokens_details"), dict) else {}
    inp, out = _int(u.get(f"{pre[0]}_tokens")), _int(u.get(f"{pre[1]}_tokens"))
    total = u.get("total_tokens")
    writes = {"cache_write_tokens": _int(ind["cache_write_tokens"])} if "cache_write_tokens" in ind else {}
    return {"input_tokens": inp, "cached_input_tokens": _int(ind.get("cached_tokens")), **writes, "output_tokens": out,
            "reasoning_output_tokens": _int(outd.get("reasoning_tokens")),
            "total_tokens": _int(total) if total is not None else inp + out}


def cost_usd(price: dict | None, f: dict[str, int]) -> float | None:
    """``((input − cached − written)·p.input + written·p.cache_write + cached·p.cached_input + output·p.output)
    / 10^6``; None when unpriced. Without a ``cache_write`` price, written tokens cost what other input does. With
    ``long_context``, a request of more than ``above`` input tokens is charged by that row instead, all of it."""
    if price is None:
        return None
    if (long := price.get("long_context")) is not None and f["input_tokens"] > long["above"]:
        price = long
    cached = min(f["cached_input_tokens"], f["input_tokens"])
    written = min(f.get("cache_write_tokens", 0), f["input_tokens"] - cached)
    return ((f["input_tokens"] - cached - written) * price["input"] + written * price.get("cache_write", price["input"])
            + cached * price["cached_input"] + f["output_tokens"] * price["output"]) / 1_000_000


@dataclass
class RouteMeter:
    """Running totals of one model route: the budget checks and the ``/stats`` entry.

    ``spent`` is the total; ``spent_day`` the spend of UTC day ``day`` on the page clock. Both are
    rebuilt from the ledger when the gate starts (``replay``), on top of the totals a fork carries from its
    parent when the ledger starts with them (``restore``; src/rgym/gate/carry.py).

    ``calls`` counts a call from its begin row; ``settled`` counts it once its ``llm`` object is made, which is
    when its ``http`` row is written. The two differ by the calls in flight, so ``settled`` is the number of
    calls at a ledger position: it is what ``state`` gives."""
    budget_usd: float | None
    budget_usd_per_day: float | None = None
    calls: int = 0
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0
    spent: float = 0.0
    day: int | None = None
    spent_day: float = 0.0
    unpriced_calls: int = 0
    settled: int = 0

    def _roll(self, now_v: int) -> None:
        d = now_v // DAY_NS
        if d != self.day:
            self.day, self.spent_day = d, 0.0

    def exhausted(self, now_v: int) -> str | None:
        """Which budget is used up at page time ``now_v``: ``budget_usd``, ``budget_usd_per_day`` or None."""
        self._roll(now_v)
        if self.budget_usd is not None and self.spent >= self.budget_usd:
            return "budget_usd"
        if self.budget_usd_per_day is not None and self.spent_day >= self.budget_usd_per_day:
            return "budget_usd_per_day"
        return None

    def charge(self, f: dict[str, int], usd: float | None, now_v: int) -> float:
        self._roll(now_v)
        self.settled += 1
        self.input_tokens += f["input_tokens"]
        self.cached_input_tokens += f["cached_input_tokens"]
        self.output_tokens += f["output_tokens"]
        if usd is None:
            self.unpriced_calls += 1
        else:
            self.spent += usd
            self.spent_day += usd
        return self.spent

    def replay(self, llm: dict, v_realtime_ns: int, now_v: int) -> None:
        """Fold one ledger ``http`` row's ``llm`` object into the totals (a restarted gate)."""
        self.calls += 1
        self.settled += 1
        for k in ("input_tokens", "cached_input_tokens", "output_tokens"):
            setattr(self, k, getattr(self, k) + _int(llm.get(k)))
        usd = llm.get("usd", llm.get("cost_usd"))
        if isinstance(usd, (int, float)) and not isinstance(usd, bool):
            self.spent += usd
            if v_realtime_ns // DAY_NS == now_v // DAY_NS:
                self.spent_day += usd
        elif usd is None:
            self.unpriced_calls += 1
        self.day = now_v // DAY_NS

    def state(self) -> dict:
        """The counters as a fork carries them (src/rgym/gate/carry.py): what ``restore`` needs to go on from here.
        The budgets are not in it: they are the new gate's own. ``usd_day`` is the spend of UTC day ``day``
        (null before the first call), and the day travels with it: only a gate that starts on that same day
        may go on from it."""
        return {"calls": self.settled, "input_tokens": self.input_tokens,
                "cached_input_tokens": self.cached_input_tokens, "output_tokens": self.output_tokens,
                "usd": self.spent, "unpriced_calls": self.unpriced_calls, "day": self.day,
                "usd_day": self.spent_day}

    def restore(self, state: dict, now_v: int) -> None:
        """Start from a carried ``state()`` at page time ``now_v`` (a checked one: ``carry.check_meters``).
        The day's spend is taken only when ``now_v`` is in the day it belongs to; on any other day this day
        starts at zero, as it does for a gate that sees a new day. ``replay`` then folds later rows in."""
        self.calls = self.settled = state["calls"]
        self.input_tokens = state["input_tokens"]
        self.cached_input_tokens = state["cached_input_tokens"]
        self.output_tokens = state["output_tokens"]
        self.spent = float(state["usd"])
        self.unpriced_calls = state["unpriced_calls"]
        if state["day"] is not None and state["day"] == now_v // DAY_NS:
            self.day, self.spent_day = state["day"], float(state["usd_day"])
        else:
            self.day, self.spent_day = None, 0.0

    def stats(self) -> dict:
        return {"calls": self.calls, "input_tokens": self.input_tokens,
                "cached_input_tokens": self.cached_input_tokens, "output_tokens": self.output_tokens,
                "usd": None if self.unpriced_calls else self.spent, "budget_usd": self.budget_usd,
                "usd_day": None if self.unpriced_calls else self.spent_day,
                "budget_usd_per_day": self.budget_usd_per_day}

    def usage(self, now_v: int) -> dict:
        """``stats()`` at page time ``now_v``: ``usd_day`` is that UTC day's spend (0 before its first call)."""
        self._roll(now_v)
        return self.stats()


@dataclass
class LlmCall:
    """Per-request metering state; ``settle`` produces the ledger's ``llm`` object exactly once."""
    route: Route
    totals: RouteMeter
    model: str | None
    request_json_len: int
    reasoning_effort: str | None = None
    stream: bool = False                    # the request's `stream: true`
    meter: SseMeter | JsonMeter = field(default_factory=SseMeter)
    result: dict | None = None
    # the API's usage -> ledger token fields, and fields + price -> USD (an anthropic route's: src/rgym/gate/anthropic.py)
    usage_of: Callable[[dict | None], dict[str, int]] = usage_fields
    cost_of: Callable[[dict | None, dict[str, int]], float | None] = cost_usd
    extra: dict | None = None               # request facts the ledger keeps beside reasoning_effort (anthropic: thinking)

    def settle(self, *, billable: bool, now_v: int) -> dict:
        """``billable`` is False when the upstream answered with an error status (nothing to estimate)."""
        if self.result is not None:
            return self.result
        price = self.route.prices.get(self.model) if isinstance(self.model, str) else None
        estimated = False
        if self.meter.usage is not None or not billable:
            f = self.usage_of(self.meter.usage)
        else:                                   # no terminal event: charge the request size
            est = self.request_json_len // 4
            f = self.usage_of({"input_tokens": est, "total_tokens": est})
            estimated = True
        usd = self.cost_of(price, f)
        cum = self.totals.charge(f, usd, now_v)
        self.result = {"model": self.model, "reasoning_effort": self.reasoning_effort, **(self.extra or {}),
                       "response_id": self.meter.response_id, **f, "usd": usd, "usd_cum": cum,
                       "usage_estimated": estimated, "key_injected": True}
        return self.result
