"""An anthropic model route: Messages metering with cache fields, the two
key schemes (`bearer` and `x-api-key`), the tool rule and refusals in the Messages error shape."""

import json

import pytest

from rgym.gate import anthropic
from rgym.gate.llm import JsonMeter, PolicyError
from rgym.gate.routes import Route

# conftest.py is loaded by pytest, not importable by name under --import-mode=importlib
SECRET = "sk-upstream-test-9f3a7c"
DUMMY = "sk-ant-oat01-dummy-0000000000"
MSG_USAGE = {"input_tokens": 30, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0, "output_tokens": 7}
MODEL = "claude-haiku-4-5"
PRICE = {"input": 1.0, "cached_input": 0.1, "output": 5.0, "cache_write_5m": 1.25, "cache_write_1h": 2.0}
ALLOW = [{"method": "POST", "path": "/v1/messages"}, {"method": "POST", "path": "/v1/messages/count_tokens"}]
BETA = "oauth-2025-04-20,claude-code-20250219,interleaved-thinking-2025-05-14"
START_USAGE = {"input_tokens": 12, "cache_creation_input_tokens": 3000, "cache_read_input_tokens": 20000,
               "cache_creation": {"ephemeral_5m_input_tokens": 1000, "ephemeral_1h_input_tokens": 2000},
               "output_tokens": 1, "service_tier": "standard"}


def _route(**over) -> dict:
    return {"id": "anthropic", "hosts": ["api.anthropic.com"], "api": "anthropic", "key_scheme": "bearer",
            "allow": ALLOW, "tool_types": ["custom"], "service_tiers": ["auto", "standard_only"],
            "prices": {MODEL: PRICE}, **over}


def _ev(obj: dict) -> bytes:
    return f"event: {obj['type']}\ndata: {json.dumps(obj)}\n\n".encode()


def _stream(output_tokens: int = 55) -> bytes:
    return (_ev({"type": "message_start", "message": {"id": "msg_01", "type": "message", "role": "assistant",
                                                       "model": MODEL, "content": [], "usage": START_USAGE}})
            + _ev({"type": "ping"})
            + _ev({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta",
                                                                        "text": "a message_stop in the text"}})
            + _ev({"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                   "usage": {"input_tokens": 12, "cache_read_input_tokens": 20000, "output_tokens": output_tokens}})
            + _ev({"type": "message_stop"})
            + _ev({"type": "message_delta", "usage": {"output_tokens": 999}}))         # after the terminal: ignored


def _body(**over) -> bytes:
    """A request as Claude Code sends it: custom tools without a type, thinking and effort."""
    body = {"model": MODEL, "max_tokens": 32000, "stream": True, "messages": [{"role": "user", "content": "hi"}],
            "system": [{"type": "text", "text": "You are Claude Code."}],
            "tools": [{"name": "Bash", "description": "run", "input_schema": {"type": "object"}},
                      {"name": "Read", "type": "custom", "input_schema": {"type": "object"}}],
            "thinking": {"type": "disabled"}, "output_config": {"effort": "low"}}
    body.update(over)
    return json.dumps(body).encode()


async def _post(h, body: bytes, path: str = "/v1/messages", **headers):
    return await h.session.post(h.url("api.anthropic.com", path), data=body, headers={
        "Authorization": f"Bearer {DUMMY}", "x-api-key": "sk-agent-sent", "anthropic-beta": BETA,
        "anthropic-version": "2023-06-01", "Content-Type": "application/json", **headers})


def test_messages_meter_fields_and_cost():
    data = _stream()
    for i in range(0, len(data) + 1, 7):            # any split of the stream
        m = anthropic.AnthropicSseMeter()
        m.feed(data[:i])
        assert m.feed(data[i:]) is True
        assert (m.terminal, m.response_id, m.usage["output_tokens"]) == ("message_stop", "msg_01", 55), i
    f = anthropic.usage_fields(m.usage)
    assert f == {"input_tokens": 23012, "cached_input_tokens": 20000, "cache_write_5m_tokens": 1000,
                 "cache_write_1h_tokens": 2000, "output_tokens": 55, "reasoning_output_tokens": 0,
                 "total_tokens": 23067}
    usd = (12 * 1.0 + 1000 * 1.25 + 2000 * 2.0 + 20000 * 0.1 + 55 * 5.0) / 1e6
    assert anthropic.cost_usd(PRICE, f) == pytest.approx(usd) and anthropic.cost_usd(None, f) is None
    # writes without a breakdown are 5-minute ones (the default TTL)
    g = anthropic.usage_fields({"input_tokens": 5, "cache_creation_input_tokens": 100, "output_tokens": 1})
    assert (g["input_tokens"], g["cache_write_5m_tokens"], g["cache_write_1h_tokens"]) == (105, 100, 0)
    # an error event ends the call: what message_start reported is charged, nothing when it came first
    m = anthropic.AnthropicSseMeter()
    assert m.feed(_ev({"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}}))
    assert m.terminal == "error" and anthropic.usage_fields(m.usage)["input_tokens"] == 0
    m = anthropic.AnthropicSseMeter()
    assert m.feed(data.split(b"event: ping")[0] + _ev({"type": "error", "error": {"type": "api_error"}}))
    assert anthropic.usage_fields(m.usage)["input_tokens"] == 23012
    # a non-streaming message: llm.JsonMeter reads its top-level usage and id
    j = JsonMeter()
    j.feed(json.dumps({"id": "msg_2", "type": "message", "usage": MSG_USAGE}).encode())
    assert (j.response_id, anthropic.usage_fields(j.usage)["input_tokens"]) == ("msg_2", 30)


async def test_subscription_bearer_and_api_key_injection(make_gate):
    # key_scheme bearer: the bearer value is replaced, the OAuth beta header kept
    h = await make_gate(llm=_route())
    h.up.llm_mode = "feed"
    h.up.llm_headers = {"request-id": "req_1", "anthropic-ratelimit-unified-status": "allowed",
                        "anthropic-ratelimit-unified-5h-utilization": "0.12",
                        "anthropic-ratelimit-unified-reset": "1775037600", "anthropic-organization-id": "org-x"}
    async with await _post(h, _body()) as r:
        h.up.feed.put_nowait(_stream())
        seen = b""
        while b'"message_stop"' not in seen:
            seen += await r.content.readany()
        # the model hold (the sim clock's model rate) ends at message_stop, while the stream is still open
        await h.settle(lambda: h.gate.c.model_inflight == 0 and h.up.model_posts[-1]["count"] == 0)
        assert h.rows("http") == [] and h.gate.c.inflight == 1
        h.up.feed.put_nowait(None)
        assert r.status == 200 and seen + await r.read() == _stream()
        got = {k.lower() for k in r.headers}
        assert {"request-id", "anthropic-ratelimit-unified-status", "anthropic-ratelimit-unified-5h-utilization"} <= got
        assert not got & {"anthropic-ratelimit-unified-reset", "anthropic-organization-id"}     # wall time, identity
    up = [(k.lower(), v) for k, v in h.up.seen[0]["headers"]]
    assert [v for k, v in up if k == "authorization"] == [f"Bearer {SECRET}"] and "x-api-key" not in dict(up)
    assert dict(up)["anthropic-beta"] == BETA and dict(up)["anthropic-version"] == "2023-06-01"
    await h.settle(lambda: h.rows("http"))
    row = h.rows("http")[0]
    llm = row["llm"]
    assert (row["route"], row["outcome"], llm["model"], llm["response_id"]) == ("anthropic", "ok", MODEL, "msg_01")
    assert (llm["thinking"], llm["reasoning_effort"]) == ({"type": "disabled"}, "low")
    assert (llm["input_tokens"], llm["cached_input_tokens"], llm["cache_write_5m_tokens"],
            llm["cache_write_1h_tokens"], llm["output_tokens"], llm["usage_estimated"]) == (23012, 20000, 1000, 2000,
                                                                                         55, False)
    assert llm["usd"] == pytest.approx(0.007537)
    assert "anthropic-ratelimit-unified-reset" in dict(row["resp_headers_orig"])           # recorded, not delivered
    # count_tokens: forwarded under the same policy, never billed
    async with await _post(h, _body(stream=False), "/v1/messages/count_tokens") as r:
        assert r.status == 200 and (await r.json()) == {"input_tokens": 42}
    await h.settle(lambda: len(h.rows("http")) == 2)
    assert h.rows("http")[1]["llm"] is None and h.rows("http")[1]["outcome"] == "ok"
    stats = (await h.control("GET", "/stats"))["llm"]["anthropic"]
    assert stats["calls"] == 1 and stats["usd"] == pytest.approx(0.007537)

    # api_key: no Authorization, the key in x-api-key, the OAuth beta element dropped; a JSON answer is metered
    k = await make_gate(llm=_route(key_scheme="x-api-key"))
    async with await _post(k, _body(stream=False, thinking={"type": "enabled", "budget_tokens": 2048})) as r:
        assert r.status == 200 and (await r.json())["id"] == "msg_json"
    up = [(k_.lower(), v) for k_, v in k.up.seen[0]["headers"]]
    assert "authorization" not in dict(up) and [v for k_, v in up if k_ == "x-api-key"] == [SECRET]
    assert dict(up)["anthropic-beta"] == "claude-code-20250219,interleaved-thinking-2025-05-14"
    await k.settle(lambda: k.rows("http"))
    llm = k.rows("http")[0]["llm"]
    assert (llm["thinking"], llm["input_tokens"], llm["output_tokens"]) == ({"type": "enabled", "budget_tokens": 2048},
                                                                           30, 7)
    for g in (h, k):                                # neither the key nor the agent's dummy is written anywhere
        files = [p for p in g.tmp.rglob("*") if p.is_file()]
        assert not [p for p in files if SECRET.encode() in p.read_bytes() or DUMMY.encode() in p.read_bytes()]


def test_custom_tools_pass_and_server_tools_are_refused():
    r = Route(id="a", hosts=("api.anthropic.com",), server_header="x", target="https://api.anthropic.com",
              api="anthropic", tool_types=frozenset({"custom"}), prices={MODEL: PRICE})
    assert anthropic.check_body(r, _body())["model"] == MODEL                  # no type, and type custom
    assert anthropic.check_body(r, _body(tools=[{"name": "x", "type": None, "input_schema": {}}]))
    for tool in ("web_search_20260209", "web_fetch_20260209", "code_execution_20260521", "computer_20251124",
                 "tool_search_tool_regex_20251119", "memory_20250818", "mcp_toolset", "bash_20250124"):
        with pytest.raises(PolicyError, match="tool_type_not_allowed") as e:
            anthropic.check_body(r, _body(tools=[{"name": "Bash", "input_schema": {}}, {"type": tool, "name": "t"}]))
        assert tool in e.value.detail
    for over in ({"mcp_servers": [{"type": "url", "url": "https://mcp.example", "name": "m"}]},
                 {"container": "container_1"}):
        with pytest.raises(PolicyError, match="tool_type_not_allowed"):
            anthropic.check_body(r, _body(**over))


async def test_refusals_use_the_messages_error_shape(make_gate):
    h = await make_gate(llm=_route(budget_usd=0.0))
    cases = [(_body(tools=[{"type": "web_search_20260209", "name": "web_search"}]), "/v1/messages", 400,
              "invalid_request_error", "policy"),
             (_body(model="claude-opus-9"), "/v1/messages", 400, "invalid_request_error", "policy"),
             (_body(), "/v1/messages/batches", 404, "not_found_error", None),
             (_body(), "/v1/messages", 400, "invalid_request_error", "budget_exhausted")]    # 400: Claude Code won't retry
    for body, path, status, typ, outcome in cases:
        async with await _post(h, body, path) as r:
            got = await r.json()
            assert (r.status, got["type"], got["error"]["type"]) == (status, "error", typ), path
            assert set(got) == {"type", "error"} and set(got["error"]) == {"type", "message"}
    assert "credit balance is too low" in got["error"]["message"]
    rows = h.rows("http")
    assert [r["outcome"] for r in rows] == ["policy", "policy", "budget_exhausted"] and h.up.seen == []
    assert "web_search_20260209" in rows[0]["detail"] and rows[2]["llm"] is None
