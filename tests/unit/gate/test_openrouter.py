"""An OpenRouter model route: OpenCode's openrouter provider
through the gate. Chat Completions on OpenRouter's path, a slug with a slash, SSE comment lines, the usage chunk
with OpenRouter's extra fields, the provider's own headers, and the two body fields the gate refuses there."""

import json

import pytest

from rgym.gate.proxy import _POLICY_MESSAGES

# conftest.py is loaded by pytest, not importable by name under --import-mode=importlib
SECRET = "sk-upstream-test-9f3a7c"
DUMMY = "sk-or-local-0000000000000000"
SLUG = "openai/gpt-5.6-luna"
PRICE = {"input": 0.20, "cached_input": 0.02, "output": 1.20}
PATH = "/api/v1/chat/completions"
ROUTE = {"id": "openrouter", "hosts": ["openrouter.ai"], "allow": [{"method": "POST", "path": PATH}],
         "tool_types": ["function"], "prices": {SLUG: PRICE}}
USAGE = {"prompt_tokens": 4000, "completion_tokens": 50, "total_tokens": 4050, "cost": 0.0001, "is_byok": False,
         "prompt_tokens_details": {"cached_tokens": 1000, "cache_write_tokens": 0},
         "completion_tokens_details": {"reasoning_tokens": 20}}
OPENCODE_HEADERS = {"HTTP-Referer": "https://opencode.ai/", "X-Title": "opencode",
                    "x-opencode-session-id": "ses_0123456789abcdef"}


def _body(**over) -> bytes:
    """A request as OpenCode 2.0.32's openrouter provider sends it."""
    body = {"model": SLUG, "stream": True, "stream_options": {"include_usage": True}, "usage": {"include": True},
            "store": False, "messages": [{"role": "user", "content": "hi"}],
            "tools": [{"type": "function", "function": {"name": "shell", "parameters": {}}}]}
    body.update(over)
    return json.dumps(body).encode()


async def _post(h, body: bytes):
    return await h.session.post(h.url("openrouter.ai", PATH), data=body, headers={
        "Authorization": f"Bearer {DUMMY}", "Content-Type": "application/json", **OPENCODE_HEADERS})


def _chunk(**fields) -> bytes:
    chunk = {"id": "gen-1", "object": "chat.completion.chunk", "model": SLUG, **fields}
    return f"data: {json.dumps(chunk)}\n\n".encode()


async def test_a_streamed_chat_completion_is_metered_and_keyed(make_gate):
    h = await make_gate(llm=ROUTE)
    stream = [b": OPENROUTER PROCESSING\n\n",
              _chunk(choices=[{"index": 0, "delta": {"role": "assistant", "content": "hi"}, "finish_reason": None}]),
              b": OPENROUTER PROCESSING\n\n",
              _chunk(choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}]),
              _chunk(choices=[], usage=USAGE), b"data: [DONE]\n\n"]
    h.up.llm_mode = "feed"
    for part in stream:
        h.up.feed.put_nowait(part)
    h.up.feed.put_nowait(None)
    async with await _post(h, _body()) as r:
        assert r.status == 200 and await r.read() == b"".join(stream)        # comments and all, as received
    await h.settle(lambda: h.rows("http") and h.gate.c.model_inflight == 0)

    seen = h.up.seen[0]
    up = {k.lower(): v for k, v in seen["headers"]}
    assert seen["path"] == PATH and up["authorization"] == f"Bearer {SECRET}"
    assert [k.lower() for k, _ in seen["headers"]].count("authorization") == 1
    assert DUMMY not in json.dumps(seen["headers"])
    assert {k: up[k.lower()] for k in OPENCODE_HEADERS} == OPENCODE_HEADERS

    row = h.rows("http")[0]
    assert (row["route"], row["host"], row["outcome"], row["status"]) == ("openrouter", "openrouter.ai", "ok", 200)
    llm = row["llm"]
    assert (llm["model"], llm["response_id"], llm["input_tokens"], llm["cached_input_tokens"], llm["output_tokens"],
            llm["reasoning_output_tokens"], llm["usage_estimated"]) == (SLUG, "gen-1", 4000, 1000, 50, 20, False)
    usd = (3000 * PRICE["input"] + 1000 * PRICE["cached_input"] + 50 * PRICE["output"]) / 1e6
    assert llm["usd"] == pytest.approx(usd)                   # the route's price, not OpenRouter's `cost`
    stats = (await h.control("GET", "/stats"))["llm"]
    assert set(stats) == {"openrouter"} and stats["openrouter"]["usd"] == pytest.approx(usd)


async def test_provider_plugins_and_model_fallback_are_refused(make_gate):
    h = await make_gate(llm=ROUTE)
    cases = [(_body(plugins=[{"id": "web", "max_results": 3}]), "plugin_not_allowed"),
             (_body(plugins=[{"id": "file-parser"}]), "plugin_not_allowed"),
             (_body(plugins={"id": "auto-router"}), "plugin_not_allowed"),
             (_body(models=["openai/gpt-5.6-terra"]), "model_fallback_not_allowed")]
    for body, code in cases:
        async with await _post(h, body) as r:
            err = (await r.json())["error"]
            assert (r.status, err["code"]) == (400, code), body
    assert {code for _, code in cases} <= set(_POLICY_MESSAGES)
    rows = h.rows("http")
    assert [r["outcome"] for r in rows] == ["policy"] * 4 and "web" in rows[0]["detail"]
    assert h.up.seen == []
    # empty lists ask for nothing and pass
    h.up.llm_mode = "feed"
    h.up.feed.put_nowait(_chunk(choices=[], usage=USAGE) + b"data: [DONE]\n\n")
    h.up.feed.put_nowait(None)
    async with await _post(h, _body(plugins=[], models=[])) as r:
        assert r.status == 200 and await r.read()
