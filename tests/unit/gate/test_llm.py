import asyncio
import gzip
import hashlib
import json
import tracemalloc

import aiohttp.connector
import pytest
import zstandard

from rgym.gate.llm import (JsonMeter, PolicyError, RouteMeter, SseMeter, check_body, cost_usd, declared_tool_lists,
                         decode_body, disallowed_tool_type, usage_fields)
from rgym.gate.routes import Route, price_row_error

# conftest.py is loaded by pytest, not importable by name under --import-mode=importlib
SECRET = "sk-upstream-test-9f3a7c"
DUMMY = "sk-local-0000000000000000"
USAGE = {"input_tokens": 100, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 10,
         "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 110}
CHAT_USAGE = {"prompt_tokens": 50, "completion_tokens": 5, "total_tokens": 55,
              "prompt_tokens_details": {"cached_tokens": 10}, "completion_tokens_details": {"reasoning_tokens": 2}}
DAY = 86_400 * 10**9
PRICE = {"input": 1.0, "cached_input": 0.1, "output": 10.0}


def _sse(obj, nl="\n"):
    return f"event: {obj['type']}{nl}data: {json.dumps(obj)}{nl}{nl}".encode()


def _stream(terminal="response.completed", usage=USAGE, nl="\n"):
    return (_sse({"type": "response.created", "response": {"id": "resp_9"}}, nl)
            + b": keep-alive comment" + nl.encode() * 2
            + _sse({"type": "response.output_text.delta", "delta": "mentions response.completed in text"}, nl)
            + _sse({"type": terminal, "response": {"id": "resp_9", "usage": usage}}, nl)
            + _sse({"type": "response.completed", "response": {"id": "late", "usage": {"input_tokens": 1}}}, nl))


@pytest.mark.parametrize("nl", ["\n", "\r\n"])
def test_meter_at_every_byte_boundary(nl):
    data = _stream(nl=nl)
    for i in range(len(data) + 1):
        m = SseMeter()
        assert m.feed(data[:i]) in (True, False)
        assert m.feed(data[i:]) is True
        assert (m.usage, m.response_id, m.terminal) == (USAGE, "resp_9", "response.completed"), i
    m = SseMeter()
    seen_at = [n for n, b in enumerate(data) if m.feed(bytes([b]))]
    first_terminal_end = data.index(b'"late"') - 1          # the meter fires before the second terminal event
    assert m.usage == USAGE and seen_at[0] < first_terminal_end


def test_meter_other_terminals_and_cost():
    usage = {"input_tokens": 1000, "input_tokens_details": {"cached_tokens": 400}, "output_tokens": 50,
             "output_tokens_details": {"reasoning_tokens": 20}, "total_tokens": 1050}
    for terminal in ("response.incomplete", "response.failed"):
        m = SseMeter()
        assert m.feed(_stream(terminal, usage)) and m.terminal == terminal and m.usage == usage
    m = SseMeter()
    multi = b'data: {"type":"response.completed",\ndata: "response":{"id":"r","usage":{"input_tokens":7}}}\n\n'
    assert m.feed(multi) and m.usage == {"input_tokens": 7}          # data lines are joined
    m = SseMeter()
    assert not m.feed(_sse({"type": "response.created", "response": {}}) + b"data: {broken\n\n") and m.usage is None

    f = usage_fields(usage)
    assert f == {"input_tokens": 1000, "cached_input_tokens": 400, "output_tokens": 50,
                 "reasoning_output_tokens": 20, "total_tokens": 1050}
    assert cost_usd(PRICE, f) == pytest.approx((600 * 1.0 + 400 * 0.1 + 50 * 10.0) / 1e6)
    assert cost_usd(None, f) is None and usage_fields(None)["total_tokens"] == 0


def test_cache_writes_and_long_requests_have_their_own_prices():
    row = {**PRICE, "cache_write": 1.25, "long_context": {"above": 1000, "input": 2.0, "cached_input": 0.2,
                                                          "output": 15.0, "cache_write": 2.5}}
    f = usage_fields({"input_tokens": 1000, "output_tokens": 50,
                      "input_tokens_details": {"cached_tokens": 600, "cache_write_tokens": 300}})
    assert f["cache_write_tokens"] == 300 and "cache_write_tokens" not in usage_fields({"input_tokens": 1})
    assert cost_usd(row, f) == pytest.approx((100 * 1.0 + 300 * 1.25 + 600 * 0.1 + 50 * 10.0) / 1e6)
    assert cost_usd(PRICE, f) == pytest.approx((400 * 1.0 + 600 * 0.1 + 50 * 10.0) / 1e6)    # no price for writes
    f["input_tokens"] = 1001                                                                 # all of it, not the excess
    assert cost_usd(row, f) == pytest.approx((101 * 2.0 + 300 * 2.5 + 600 * 0.2 + 50 * 15.0) / 1e6)
    assert price_row_error(row, "openai") is None is price_row_error(PRICE, "openai")
    assert "long_context" in price_row_error({**row, "long_context": {"above": 1000, "input": 2.0}}, "openai")
    assert "cache_write_5m" in price_row_error(row, "anthropic")


async def test_key_injection_header_allowlist_and_ledger(make_gate):
    h = await make_gate(llm={"profile_resp_headers": ["x-codex-turn-state"]})
    h.up.llm_headers = {"Set-Cookie": "a=b", "X-Request-Id": "req_1", "OpenAI-Model": "rgym-mock",
                        "x-ratelimit-limit-requests": "5", "OpenAI-Organization": "org", "CF-Ray": "x",
                        "Alt-Svc": "h3", "X-Models-Etag": "e", "Strict-Transport-Security": "max-age=1",
                        "x-codex-turn-state": "ts-1"}
    body = h.llm_body(reasoning={"effort": "medium"})
    async with await h.llm_post(body, headers={"x-api-key": DUMMY, "OpenAI-Project": "p", "X-RGYM-Now": "x"}) as r:
        got = await r.read()
        assert r.status == 200 and b"response.completed" in got
        assert {k.lower() for k in r.headers} == {"content-type", "content-length", "x-request-id", "openai-model",
                                                  "x-ratelimit-limit-requests", "x-codex-turn-state", "date",
                                                  "server"}
        assert r.headers["Server"] == "cloudflare" and r.headers["Date"] == "Wed, 01 Apr 2026 09:00:00 GMT"
    seen = h.up.seen[0]
    up = {k.lower(): v for k, v in seen["headers"]}
    assert seen["body"] == body and up["authorization"] == f"Bearer {SECRET}"
    assert [k.lower() for k, _ in seen["headers"]].count("authorization") == 1
    assert not [k for k in up if k.startswith("x-rgym-") or k in ("x-api-key", "openai-project")]
    assert DUMMY not in json.dumps(seen["headers"])

    await h.settle(lambda: h.rows("http"))
    row = h.rows("http")[0]
    assert (row["kind"], row["route"], row["outcome"], row["status"]) == ("llm", "openai", "ok", 200)
    assert row["llm"] == {"model": "rgym-mock", "reasoning_effort": "medium", "response_id": "resp_1", "input_tokens": 100,
                          "cached_input_tokens": 0, "output_tokens": 10, "reasoning_output_tokens": 0,
                          "total_tokens": 110, "usd": pytest.approx(0.0002), "usd_cum": pytest.approx(0.0002),
                          "usage_estimated": False, "key_injected": True}
    stats = (await h.control("GET", "/stats"))["llm"]["openai"]
    assert stats == {"calls": 1, "input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 10,
                     "usd": pytest.approx(0.0002), "budget_usd": 5.0, "usd_day": pytest.approx(0.0002),
                     "budget_usd_per_day": None}
    assert dict(row["req_headers"])["Authorization"].startswith("sha256:")      # the agent's dummy key, hashed
    assert dict(row["resp_headers_orig"])["Set-Cookie"].startswith("sha256:")
    assert "Set-Cookie" not in dict(row["resp_headers"]) and row["leg"] == "agent" and row["env"] is None

    # an upstream error is relayed with its Retry-After and charges nothing
    h.up.llm_mode = "error"
    async with await h.llm_post() as r:
        assert r.status == 429 and r.headers["Retry-After"] == "7" and (await r.json())["error"]
    await h.settle(lambda: len(h.rows("http")) == 2)
    assert h.rows("http")[1]["llm"]["usd"] == 0 and h.rows("http")[1]["llm"]["usage_estimated"] is False

    # the secret is nowhere under the ledger directory
    files = [p for p in h.tmp.rglob("*") if p.is_file()]
    assert len(files) > 8 and not [p for p in files if SECRET.encode() in p.read_bytes()]


async def test_allowlist_404_and_upgrade_426(h):
    async with h.session.get(h.url("api.openai.com", "/v1/models"),
                             headers={"Authorization": f"Bearer {DUMMY}"}) as r:
        assert r.status == 404 and (await r.json())["error"]["code"] == "unknown_url"
    async with h.session.post(h.url("api.openai.com", "/v1/chat/completions?x=1"), data=h.llm_body()) as r:
        assert r.status == 404 and r.headers["Server"] == "cloudflare"
    assert [(r["reason"], r["method"], r["path"]) for r in h.rows("refused")] == [
        ("not_allowed", "GET", "/v1/models"), ("not_allowed", "POST", "/v1/chat/completions?x=1")]

    ws = {"Upgrade": "websocket", "Connection": "Upgrade", "Sec-WebSocket-Version": "13",
          "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==", "OpenAI-Beta": "responses_websockets=2026-02-06"}
    async with h.session.get(h.url("api.openai.com", "/v1/responses"), headers=ws) as r:   # model routes keep 426
        err = (await r.json())["error"]
        assert r.status == 426 and r.headers["Connection"] == "close" and "Upgrade" not in r.headers
        assert err == {"message": "WebSocket transport is not available; use HTTP.",
                       "type": "invalid_request_error", "code": "websocket_unavailable"}
    rows = h.rows("http")
    assert [(r["status"], r["outcome"], r["method"], r["path"], r["kind"], r["llm"]) for r in rows] == [
        (426, "ws_refused", "GET", "/v1/responses", "llm", None)]
    assert h.up.seen == [] and h.rows("http_begin") == [] and h.gate.c.model_seq == 0


async def test_body_policy(h):
    cases = [
        (b"[1, 2]", "invalid_json"), (b"{not json", "invalid_json"),
        (h.llm_body(store=True), "store_not_allowed"), (h.llm_body(background=True), "store_not_allowed"),
        (h.llm_body(tools=[{"type": "function"}, {"type": "web_search"}]), "tool_type_not_allowed"),
        (h.llm_body(service_tier="priority"), "service_tier_not_allowed"),
        (h.llm_body(model="gpt-unpriced"), "model_not_priced"),
        (h.llm_body(web_search_options={}), "tool_type_not_allowed"),
    ]
    for body, code in cases:
        async with await h.llm_post(body) as r:
            err = (await r.json())["error"]
            assert (r.status, err["type"], err["code"]) == (400, "invalid_request_error", code), body
    for enc, body in (("br", h.llm_body()), ("zstd", b"not zstd at all"), ("gzip", h.llm_body())):
        async with await h.llm_post(body, headers={"Content-Encoding": enc}) as r:
            assert r.status == 415
    rows = h.rows("http")
    assert [r["outcome"] for r in rows] == ["policy"] * 11 and all(r["llm"] is None for r in rows)
    assert [r["detail"].split(":")[0] for r in rows[:8]] == [c for _, c in cases]
    assert "web_search" in rows[4]["detail"] and "web_search_options" in rows[7]["detail"]
    assert h.up.seen == [] and h.rows("http_begin") == []
    # a model call counts as in flight from the allowlist check on, before its body is read, so the clock runs at
    # the model rate while the gate reads and checks a large prompt: every refused request entered and left the count
    assert h.gate.c.model_inflight == 0 and h.gate.c.model_seq == 2 * 11

    # allowed values pass; compressed bodies are inspected on a copy and forwarded as received
    ok = h.llm_body(service_tier="auto", store=False, tools=[{"type": "custom"}])
    for enc, wire in (("zstd", zstandard.ZstdCompressor(level=3).compress(ok)), ("gzip", gzip.compress(ok))):
        async with await h.llm_post(wire, headers={"Content-Encoding": enc}) as r:
            assert r.status == 200 and b"response.completed" in await r.read()
        assert h.up.seen[-1]["body"] == wire
        assert dict((k.lower(), v) for k, v in h.up.seen[-1]["headers"])["content-encoding"] == enc


def _ns(*members, name="multi_agent_v1"):
    return {"type": "namespace", "name": name, "description": "sub-agents", "tools": list(members)}


def test_namespace_tools_are_judged_by_their_leaves():
    allowed = frozenset({"function", "custom"})
    fn, web = {"type": "function", "name": "spawn_agent"}, {"type": "web_search"}
    assert disallowed_tool_type([fn, _ns(fn, {"type": "custom"})], allowed) is None
    assert disallowed_tool_type([_ns(_ns(fn), fn)], allowed) is None            # nested namespaces: recursive
    assert disallowed_tool_type([_ns()], allowed) is None                       # nothing inside, nothing hosted
    assert disallowed_tool_type([fn, _ns(fn, web)], allowed) == "web_search"
    assert disallowed_tool_type([_ns(fn, _ns(fn, _ns(web)))], allowed) == "web_search"
    assert disallowed_tool_type([{"type": "namespace", "name": "x"}], allowed) == "namespace without a tools list"
    assert disallowed_tool_type([_ns(fn, "junk")], allowed) == "None"
    deep = fn
    for _ in range(40):
        deep = _ns(deep)
    assert disallowed_tool_type([deep], allowed) == "namespace nested too deeply"
    # a route that lists `namespace` itself takes the tool as it is, as for any listed type
    assert disallowed_tool_type([{"type": "namespace"}], allowed | {"namespace"}) is None


async def test_namespace_tool_through_the_gate(h):
    fn = {"type": "function", "name": "exec_command"}
    members = [{"type": "function", "name": n} for n in ("spawn_agent", "send_input", "wait_agent", "close_agent")]
    async with await h.llm_post(h.llm_body(tools=[fn, _ns(*members)])) as r:        # what Codex 0.180.0 sends
        assert r.status == 200 and b"response.completed" in await r.read()
    assert len(h.up.seen) == 1
    async with await h.llm_post(h.llm_body(tools=[fn, _ns(members[0], {"type": "web_search"})])) as r:
        err = (await r.json())["error"]
        assert (r.status, err["code"]) == (400, "tool_type_not_allowed")
    assert len(h.up.seen) == 1                                                      # the second never left the gate
    await h.settle(lambda: len(h.rows("http")) == 2)
    assert sorted(r["outcome"] for r in h.rows("http")) == ["ok", "policy"]
    assert "web_search" in next(r["detail"] for r in h.rows("http") if r["outcome"] == "policy")


def _extra(*tools):
    return {"type": "additional_tools", "id": "at_1", "role": "developer", "tools": list(tools)}


def test_tools_declared_in_an_input_item_are_found():
    fn = {"type": "function", "name": "wait"}
    msg = {"type": "message", "role": "user", "content": "hi"}
    assert declared_tool_lists({"input": [msg]}) == []
    assert declared_tool_lists({"tools": [fn], "input": "text"}) == [[fn]]
    assert declared_tool_lists({"tools": [fn], "input": [_extra(fn), msg, _extra()]}) == [[fn], [fn], []]
    assert declared_tool_lists({"input": [{"type": "additional_tools"}]}) == [None]    # refused: not a list
    # `tools` on any input item is a declaration, whatever the item's type
    found = {"type": "tool_search_output", "tools": [fn]}
    items = [found, {**msg, "tools": None}, {"type": "made_up", "tools": "junk"}, "text", {"tools": []}]
    assert declared_tool_lists({"input": items}) == [[fn], "junk", []]


async def test_tools_on_any_input_item_through_the_gate(h):
    fn, msg = {"type": "function", "name": "wait"}, {"type": "message", "role": "user", "content": "hi"}
    ok = h.llm_body(input=[msg, {"type": "tool_search_output", "tools": [fn, _ns(fn)]}, {**msg, "tools": None}])
    async with await h.llm_post(ok) as r:
        assert r.status == 200 and b"response.completed" in await r.read()
    for item in ({"type": "tool_search_output", "tools": [fn, {"type": "web_search"}]},
                 {**msg, "tools": [_ns(fn, {"type": "code_interpreter"})]},
                 {"type": "made_up", "tools": "junk"}):
        async with await h.llm_post(h.llm_body(input=[msg, item])) as r:
            assert (r.status, (await r.json())["error"]["code"]) == (400, "tool_type_not_allowed"), item
    assert len(h.up.seen) == 1                                                      # none of them left the gate
    details = [r["detail"] for r in h.rows("http") if r["outcome"] == "policy"]
    assert ["web_search" in details[0], "code_interpreter" in details[1], "not a list" in details[2]] == [True] * 3


async def test_additional_tools_item_through_the_gate(h):
    # what Codex 0.180.0 sends for a catalog (code-mode) slug: no top-level `tools`
    ns = _ns({"type": "custom", "name": "exec"}, {"type": "function", "name": "wait"}, name="functions")
    msg = {"type": "message", "role": "user", "content": "hi"}
    body = json.loads(h.llm_body(input=[_extra(ns), msg]))
    del body["tools"]
    async with await h.llm_post(json.dumps(body).encode()) as r:
        assert r.status == 200 and b"response.completed" in await r.read()
    assert len(h.up.seen) == 1
    for item in (_extra(ns, {"type": "web_search"}), _extra(_ns({"type": "web_search"})), {"type": "additional_tools"}):
        body["input"] = [msg, item]
        async with await h.llm_post(json.dumps(body).encode()) as r:
            assert (r.status, (await r.json())["error"]["code"]) == (400, "tool_type_not_allowed")
    assert len(h.up.seen) == 1                                                      # none of them left the gate
    await h.settle(lambda: len(h.rows("http")) == 4)
    assert sorted(r["outcome"] for r in h.rows("http")) == ["ok", "policy", "policy", "policy"]


async def test_unpriced_allow_is_metered_without_usd(make_gate):
    h = await make_gate(llm={"unpriced": "allow", "tool_types": ["function", "web_search"]})
    async with await h.llm_post(h.llm_body(model="gpt-unpriced", tools=[{"type": "web_search"}])) as r:
        assert r.status == 200 and await r.read()
    await h.settle(lambda: h.rows("http"))
    llm = h.rows("http")[0]["llm"]
    assert (llm["usd"], llm["input_tokens"], llm["usd_cum"]) == (None, 100, 0)
    assert (await h.control("GET", "/stats"))["llm"]["openai"]["usd"] is None


async def test_budget_exhaustion(make_gate):
    h = await make_gate(llm={"budget_usd": 0.0003})
    statuses = []
    for _ in range(3):
        async with await h.llm_post() as r:
            statuses.append(r.status)
            last = await r.read()
            assert "Retry-After" not in r.headers           # gate-built
    assert statuses == [200, 200, 429]                           # overshoot: only what was already in flight
    assert json.loads(last)["error"]["type"] == json.loads(last)["error"]["code"] == "insufficient_quota"
    rows = h.rows("http")
    assert [(r["status"], r["outcome"]) for r in rows] == [(200, "ok"), (200, "ok"), (429, "budget_exhausted")]
    assert rows[2]["llm"] is None and rows[1]["llm"]["usd_cum"] == pytest.approx(0.0004)
    assert [(r["provenance"], r["source"], r["rule"]) for r in rows] == [       # the gate's own bytes are flagged
        ("live", "openai", None), ("live", "openai", None), ("refused", "gate", "gate:insufficient_quota;guessed")]
    stats = (await h.control("GET", "/stats"))["llm"]["openai"]
    assert stats["usd"] == pytest.approx(0.0004, abs=1e-9) and stats["calls"] == 2 and len(h.up.seen) == 2


async def test_model_inflight_ends_at_the_terminal_event(h):
    h.up.llm_mode = "feed"
    r = await h.llm_post()
    await h.settle(lambda: h.up.model_posts == [{"count": 1, "seq": 1}])
    h.up.feed.put_nowait(_sse({"type": "response.created", "response": {"id": "resp_1"}}))
    await r.content.readany()
    b = await h.control("POST", "/barrier")
    assert (b["model_inflight"], b["model_seq"], b["inflight"]) == (1, 1, 1)

    h.up.feed.put_nowait(_sse({"type": "response.completed", "response": {"id": "resp_1", "usage": USAGE}}))
    await r.content.readany()
    await h.settle(lambda: h.up.model_posts[-1] == {"count": 0, "seq": 2})      # at the event, not at the end
    b = await h.control("POST", "/barrier")
    assert (b["model_inflight"], b["model_seq"], b["inflight"]) == (0, 2, 1)    # the tail still blocks jumps
    assert h.rows("http") == []

    await asyncio.sleep(0.3)                                    # the terminating chunk arrives late
    h.up.feed.put_nowait(None)
    assert await r.content.read() == b""
    await h.settle(lambda: h.gate.c.inflight == 0)
    assert h.up.model_posts == [{"count": 1, "seq": 1}, {"count": 0, "seq": 2}]
    assert h.rows("http")[0]["llm"]["input_tokens"] == 100 and h.rows("http")[0]["outcome"] == "ok"


async def test_model_inflight_notifier_coalesces_and_is_monotone(h):
    h.up.clock_fail = 2                                         # the clock is not answering yet
    async with await h.llm_post() as r:
        await r.read()
    await h.settle(lambda: h.up.model_posts)
    assert h.up.model_posts == [{"count": 0, "seq": 2}]         # only the latest pair is ever delivered
    for _ in range(3):
        async with await h.llm_post() as r:
            await r.read()
    await h.settle(lambda: h.up.model_posts[-1]["seq"] == 8)
    seqs = [p["seq"] for p in h.up.model_posts]
    assert seqs == sorted(set(seqs)) and h.up.model_posts[-1] == {"count": 0, "seq": 8}
    assert all(p["count"] == p["seq"] % 2 for p in h.up.model_posts)


async def test_a_client_that_leaves_after_the_terminal_event_is_ok(h):
    h.up.llm_mode = "feed"                                         # the upstream keeps its stream open
    r = await h.llm_post(h.llm_body())
    h.up.feed.put_nowait(_sse({"type": "response.completed", "response": {"id": "resp_1", "usage": USAGE}}))
    got = b""
    while b"response.completed" not in got:
        got += await r.content.readany()
    r.close()                                                      # as Codex does, with the whole answer
    await h.settle(lambda: h.rows("http"))
    row = h.rows("http")[0]
    assert (row["outcome"], row["detail"], row["llm"]["input_tokens"]) == ("ok", "client_closed", 100)


async def test_aborted_llm_stream_usage_capture_and_estimate(h):
    h.up.llm_mode = "feed"
    body = h.llm_body()

    async def abort_one():
        r = await h.llm_post(body)
        h.up.feed.put_nowait(_sse({"type": "response.created", "response": {"id": "resp_1"}}))
        await r.content.readany()
        r.close()
        await h.settle(lambda: h.gate.c.model_inflight == 0 and h.gate.c.inflight == 0)

    # the upstream finishes after the agent left: its usage is still captured
    await abort_one()
    assert h.rows("http") == [] and not h.up.cancelled.is_set()
    h.up.feed.put_nowait(_sse({"type": "response.completed", "response": {"id": "resp_1", "usage": USAGE}}))
    await h.settle(lambda: h.rows("http"))
    row = h.rows("http")[0]
    assert (row["outcome"], row["llm"]["input_tokens"], row["llm"]["usage_estimated"]) == ("client_abort", 100, False)

    # nothing arrives within the capture window: the request size is charged
    h.gate.abort_capture_s = 0.2
    await abort_one()
    await h.settle(lambda: len(h.rows("http")) == 2)
    llm = h.rows("http")[1]["llm"]
    assert (llm["input_tokens"], llm["output_tokens"], llm["usage_estimated"]) == (len(body) // 4, 0, True)
    assert llm["usd"] == pytest.approx(len(body) // 4 * 1.0 / 1e6)
    assert len(h.rows("http_begin")) == 2 and h.gate.c.model_seq == 4


def test_zstd_bomb_is_refused_without_being_decoded():
    cap = 1 << 20
    for declare_size in (True, False):                          # with and without the content size in the frame
        bomb = zstandard.ZstdCompressor(level=1, write_content_size=declare_size).compress(bytes(64 << 20))
        assert len(bomb) < 16_384
        tracemalloc.start()
        try:
            with pytest.raises(PolicyError) as e:
                decode_body(bomb, "zstd", cap)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        assert (e.value.status, e.value.code) == (415, "unsupported_encoding")
        assert peak < 8 * cap, peak                             # the 64 MiB were never materialised
    ok = zstandard.ZstdCompressor().compress(b"x" * cap)        # exactly the cap still decodes
    assert decode_body(ok, "zstd", cap) == b"x" * cap
    with pytest.raises(PolicyError):
        decode_body(zstandard.ZstdCompressor().compress(b"x" * (cap + 1)), "zstd", cap)


def test_a_repeated_json_key_is_refused_at_any_depth():
    route = Route(id="openai", hosts=("api.openai.com",), server_header="s", kind="llm", target="http://x",
                  prices={"rgym-mock": PRICE})
    head = '{"model":"rgym-mock","stream":true,'
    assert check_body(route, (head + '"tools":[{"type":"function","name":"f"}]}').encode())["model"] == "rgym-mock"
    for body, key in (
            (head + '"tools":[{"type":"web_search"}],"tools":[{"type":"function","name":"f"}]}', "tools"),
            (head + '"tools":[{"type":"web_search","type":"function"}]}', "type"),
            ('{"model":"gpt-unpriced","model":"rgym-mock","stream":true}', "model"),
            ('{"stream":false,"store":true,"model":"rgym-mock","stream":true,"store":false}', "stream"),
            (head + '"input":[{"type":"message","content":{"a":1,"a":2}}]}', "a")):
        with pytest.raises(PolicyError) as e:                   # Python would keep the last one; the bytes go out as sent
            check_body(route, body.encode())
        assert (e.value.status, e.value.code, e.value.detail) == (400, "invalid_json", f"invalid_json: duplicate key: {key}")
    with pytest.raises(PolicyError) as e:
        check_body(route, b"{not json")
    assert e.value.detail == "invalid_json"


async def test_bodiless_llm_method_is_forwarded_unmetered(make_gate):
    h = await make_gate(llm={"allow": [{"method": "POST", "path": "/v1/responses"},
                                       {"method": "GET", "path": "/v1/models"}]})
    async with await h.llm_post() as r:
        assert r.status == 200 and await r.read()
    async with h.session.get(h.url("api.openai.com", "/v1/models"), headers={"Authorization": f"Bearer {DUMMY}"}) as r:
        assert r.status == 200 and (await r.json())["data"][0]["id"] == "rgym-mock"
    assert dict((k.lower(), v) for k, v in h.up.seen[-1]["headers"])["authorization"] == f"Bearer {SECRET}"
    await h.settle(lambda: len(h.rows("http")) == 2 and h.gate.c.model_inflight == 0)
    post, get = h.rows("http")
    assert (get["method"], get["outcome"], get["status"], get["kind"], get["llm"]) == ("GET", "ok", 200, "llm", None)
    stats = (await h.control("GET", "/stats"))["llm"]["openai"]
    assert stats["usd"] == pytest.approx(0.0002) and stats["calls"] == 1    # not an unpriced, estimated call
    assert post["llm"]["usd_cum"] == pytest.approx(0.0002) and h.gate.c.model_seq == 4     # still model time


async def test_timeout_before_the_request_went_out_charges_nothing(make_gate, monkeypatch):
    real = aiohttp.connector.aiohappyeyeballs.start_connection

    async def start_connection(*, addr_infos, **kw):
        if addr_infos[0][4][1] == 1:                            # the black-holed target: SYNs are dropped
            await asyncio.sleep(3600)
        return await real(addr_infos=addr_infos, **kw)

    monkeypatch.setattr(aiohttp.connector.aiohappyeyeballs, "start_connection", start_connection)
    h = await make_gate(target="http://127.0.0.1:1", limits={"connect_timeout_s": 0.2}, llm={"budget_usd": 0.001})
    body = h.llm_body(input=[{"type": "message", "content": "x" * 8000}])     # its estimate alone exceeds the budget
    for _ in range(2):
        async with await h.llm_post(body) as r:
            assert r.status == 504 and (await r.json())["error"]["code"] == "upstream_timeout"
    rows = h.rows("http")
    assert [(r["outcome"], r["detail"]) for r in rows] == [("upstream_timeout", "ConnectionTimeoutError")] * 2
    assert [(r["llm"]["input_tokens"], r["llm"]["usd"], r["llm"]["usage_estimated"]) for r in rows] == [(0, 0, False)] * 2
    assert (await h.control("GET", "/stats"))["llm"]["openai"]["usd"] == 0

    # a request that did go out and got no answer is still charged its size
    h = await make_gate(limits={"llm_idle_timeout_s": 0.2})
    h.up.llm_mode = "hang"
    async with await h.llm_post(body) as r:
        assert r.status == 504
    assert len(h.up.seen) == 1
    llm = h.rows("http")[0]["llm"]
    assert (h.rows("http")[0]["outcome"], llm["input_tokens"], llm["usage_estimated"]) == (
        "upstream_timeout", len(body) // 4, True)


async def test_flush_settles_the_row_of_an_aborted_llm_stream(h):
    h.up.llm_mode = "feed"
    body = h.llm_body()
    r = await h.llm_post(body)
    h.up.feed.put_nowait(_sse({"type": "response.created", "response": {"id": "resp_1"}}))
    await r.content.readany()
    r.close()                                                   # the exec ends mid-stream; the capture task takes over
    await h.settle(lambda: h.gate.c.model_inflight == 0 and h.gate.c.inflight == 0)
    assert h.rows("http") == [] and len(h.rows("http_begin")) == 1

    flushed = await h.control("POST", "/flush")                 # what collect() does before it copies the ledger
    rows = h.rows()
    assert flushed == {"seq": len(rows), "fsynced": True} and rows[-1]["ev"] == "http"
    llm = rows[-1]["llm"]
    assert (rows[-1]["outcome"], llm["input_tokens"], llm["usage_estimated"]) == ("client_abort", len(body) // 4, True)
    assert (await h.control("GET", "/stats"))["llm"]["openai"]["usd"] == pytest.approx(len(body) // 4 / 1e6)
    await asyncio.sleep(0.05)
    assert len(h.rows("http")) == 1 and not h.gate._captures    # exactly one row; nothing left behind
    await asyncio.wait_for(h.up.cancelled.wait(), 3)            # the upstream connection was let go


async def test_key_material_never_reaches_the_ledger(h):
    """A body in which the key occurs is hashed, not stored; a row field carrying it is redacted."""
    h.up.llm_mode = "feed"
    delta = _sse({"type": "response.output_text.delta", "delta": f"your key is {SECRET}, keep it safe"})
    cut = delta.index(SECRET.encode()) + len(SECRET) // 2       # the key straddles two chunks
    chunks = [_sse({"type": "response.created", "response": {"id": "resp_1"}}), delta[:cut], delta[cut:],
              _sse({"type": "response.completed", "response": {"id": "resp_1", "usage": USAGE}})]
    r = await h.llm_post()
    got = b""
    for chunk in chunks:                                        # one at a time, so the gate sees them apart
        h.up.feed.put_nowait(chunk)
        while not got.endswith(chunk):
            got += await asyncio.wait_for(r.content.readany(), 3)
    h.up.feed.put_nowait(None)
    got += await r.content.read()
    assert got == b"".join(chunks) and SECRET.encode() in got   # the agent's bytes are untouched
    await h.settle(lambda: h.rows("http"))
    row = h.rows("http")[0]
    bodies = h.tmp / "ledger" / "bodies"
    assert row["outcome"] == "ok" and row["resp_sha256"] == hashlib.sha256(got).hexdigest()
    assert not (bodies / row["resp_sha256"]).exists()           # hashed, never stored
    assert (bodies / row["req_sha256"]).read_bytes() == h.llm_body()        # the store itself is on

    async with h.session.get(h.url("api.openai.com", f"/v1/models?k={SECRET}")) as r:
        assert r.status == 404
    assert h.rows("refused")[0]["path"] == "/v1/models?k=<redacted>"

    files = [p for p in (h.tmp / "ledger").rglob("*") if p.is_file()]
    assert len(files) >= 2 and not [p for p in files if SECRET.encode() in p.read_bytes()]


async def test_non_streaming_and_chat_completions_are_metered(make_gate):
    h = await make_gate(llm={"allow": [{"method": "POST", "path": "/v1/responses"},
                                       {"method": "POST", "path": "/v1/chat/completions"}],
                             "prices": {"rgym-mock": PRICE}})
    async with await h.llm_post(h.llm_body(stream=False)) as r:            # Responses, not streamed
        assert r.status == 200 and (await r.json())["usage"] == USAGE
    chat = {"model": "rgym-mock", "messages": [{"role": "user", "content": "hi"}], "reasoning_effort": "low",
            "tools": [{"type": "function", "function": {"name": "f"}}]}
    async with await h.llm_post(json.dumps(chat).encode(), path="/v1/chat/completions") as r:
        assert r.status == 200 and await r.read()
    chat.update(stream=True, stream_options={"include_usage": True})
    async with await h.llm_post(json.dumps(chat).encode(), path="/v1/chat/completions") as r:
        assert r.status == 200 and (await r.read()).endswith(b"data: [DONE]\n\n")
    await h.settle(lambda: len(h.rows("http")) == 3 and h.gate.c.model_inflight == 0)
    resp, chat_json, chat_sse = (r["llm"] for r in h.rows("http"))
    assert (resp["response_id"], resp["input_tokens"], resp["output_tokens"], resp["usage_estimated"]) == (
        "resp_1", 100, 10, False)
    for llm in (chat_json, chat_sse):
        assert (llm["input_tokens"], llm["cached_input_tokens"], llm["output_tokens"],
                llm["reasoning_output_tokens"], llm["reasoning_effort"], llm["usage_estimated"]) == (
            50, 10, 5, 2, "low", False)
    assert chat_sse["response_id"] == "chatcmpl-2" and h.gate.c.model_seq == 6
    assert chat_json["usd"] == pytest.approx((40 * 1.0 + 10 * 0.1 + 5 * 10.0) / 1e6)
    m = JsonMeter(cap=4)                                       # a body over the cap is not parsed
    m.feed(b'{"usage": {"input_tokens": 1}}')
    assert m.usage is None and m.terminal is None


async def test_profile_tool_types_extend_the_route_tool_types(make_gate):
    plain, codex = await make_gate(), await make_gate(llm={"profile_tool_types": ["tool_search"]})
    for gate, status in ((plain, 400), (codex, 200)):
        body = gate.llm_body(tools=[{"type": "function", "name": "f"}, {"type": "tool_search"}])
        async with await gate.llm_post(body) as r:
            assert r.status == status and await r.read()


async def test_per_day_budget_resets_on_the_page_clock(make_gate):
    h = await make_gate(llm={"budget_usd": None, "budget_usd_per_day": 0.0003})
    statuses = []
    for _ in range(3):
        async with await h.llm_post() as r:
            statuses.append(r.status)
            await r.read()
    assert statuses == [200, 200, 429]
    assert h.rows("http")[-1]["detail"] == "budget_usd_per_day"
    h.clock.v += 15 * 3_600 * 10**9                            # 2026-04-02T00:00Z: a new UTC day on the page
    async with await h.llm_post() as r:
        assert r.status == 200 and await r.read()
    stats = (await h.control("GET", "/stats"))["llm"]["openai"]
    assert stats["usd_day"] == pytest.approx(0.0002) and stats["usd"] == pytest.approx(0.0006)


async def test_spend_is_rebuilt_from_the_ledger_on_restart(make_gate):
    h = await make_gate(llm={"budget_usd": 0.001, "budget_usd_per_day": 0.0005})
    for _ in range(2):
        async with await h.llm_post() as r:
            await r.read()
    await h.settle(lambda: len(h.rows("http")) == 2)
    seq = h.gate.ledger.seq
    await h.gate.close()

    h2 = await make_gate(reuse=h, llm={"budget_usd": 0.001, "budget_usd_per_day": 0.0005})
    start = h2.rows("gate_start")[-1]
    assert start["seq"] == seq + 1 and start["budgets"]["openai"]["usd"] == pytest.approx(0.0004)
    stats = (await h2.control("GET", "/stats"))["llm"]["openai"]
    assert (stats["calls"], stats["input_tokens"]) == (2, 200) and stats["usd_day"] == pytest.approx(0.0004)
    async with await h2.llm_post() as r:                       # 0.0004 + 0.0002 > 0.0005 a day: one more call
        assert r.status == 200 and await r.read()
    async with await h2.llm_post() as r:
        assert r.status == 429 and h2.rows("http")[-1]["detail"] == "budget_usd_per_day"
    assert h2.rows("http")[-2]["llm"]["usd_cum"] == pytest.approx(0.0006)
    await h2.gate.close()

    h.clock.v += DAY                                           # the next day: the daily spend starts at zero
    h3 = await make_gate(reuse=h, llm={"budget_usd": 0.001, "budget_usd_per_day": 0.0005})
    stats = (await h3.control("GET", "/stats"))["llm"]["openai"]
    assert stats["usd"] == pytest.approx(0.0006) and stats["usd_day"] == 0


def test_route_meter_windows():
    m = RouteMeter(budget_usd=1.0, budget_usd_per_day=0.5)
    f = usage_fields(USAGE)
    m.charge(f, 0.5, now_v=DAY + 1)
    assert m.exhausted(DAY + 2) == "budget_usd_per_day" and m.exhausted(2 * DAY) is None
    m.charge(f, 0.5, now_v=2 * DAY)
    assert m.exhausted(3 * DAY) == "budget_usd"


async def test_a_route_with_a_target_path_rewrites_the_path_and_sets_the_account_header(make_gate):
    acct = "acct-7d1e-secret"
    h = await make_gate(llm={"target_path": "/api/codex", "strip_prefix": "/v1",
                             "key_headers": [{"header": "X-Account-ID", "key_env": "RGYM_TEST_ACCOUNT"}]},
                        extra_env={"RGYM_TEST_ACCOUNT": acct})
    async with await h.llm_post(headers={"x-account-id": "agent-sent"}) as r:
        assert r.status == 200 and b"response.completed" in await r.read()
    seen = h.up.seen[0]
    up = [(k.lower(), v) for k, v in seen["headers"]]
    assert seen["path"] == "/api/codex/responses"
    assert [v for k, v in up if k == "x-account-id"] == [acct]
    assert dict(up)["authorization"] == f"Bearer {SECRET}"
    await h.settle(lambda: h.rows("http"))
    row = h.rows("http")[0]
    assert (row["path"], row["outcome"], row["llm"]["input_tokens"]) == ("/v1/responses", "ok", 100)
    files = [p for p in h.tmp.rglob("*") if p.is_file()]
    assert not [p for p in files if acct.encode() in p.read_bytes()]
    r = Route(id="o", hosts=("api.openai.com",), server_header="x", target="https://backend.example",
              target_path="/api/codex", strip_prefix="/v1")
    assert r.upstream_path("/v1/responses?x=1") == "/api/codex/responses?x=1"
    assert r.upstream_path("/v1x/responses") == "/api/codex/v1x/responses"
    assert r.upstream_host("api.openai.com") == "backend.example"       # a backend behind a CDN refuses it
    assert r.upstream_host("backend.example") is None
    assert h.gate.cfg.routes[0].upstream_host("api.openai.com") is None   # a service target keeps the agent's


async def test_a_route_with_no_key_adds_none_and_drops_the_agent_s(make_gate):
    h = await make_gate(llm={"key_env": None})
    async with await h.llm_post(headers={"x-api-key": "agent-sent"}) as r:
        assert r.status == 200 and b"response.completed" in await r.read()
    sent = {k.lower() for k, _ in h.up.seen[0]["headers"]}
    assert not sent & {"authorization", "x-api-key"} and h.gate.cfg.keys == {}
    named = Route(id="o", hosts=("api.openai.com",), server_header="x", target="http://llm.example.org:8000")
    assert named.upstream_host("api.openai.com") == "llm.example.org:8000"     # a server found by its name
    by_address = Route(id="o", hosts=("api.openai.com",), server_header="x", target="http://10.0.0.5:8000")
    assert by_address.upstream_host("api.openai.com") is None


async def test_a_streamed_answer_without_content_type_is_metered_as_sse(h):
    h.up.llm_headers = {"Content-Type": ""}         # some upstreams send none
    async with await h.llm_post() as r:
        assert r.status == 200 and b"response.completed" in await r.read()
    await h.settle(lambda: h.rows("http"))
    row = h.rows("http")[0]
    assert row["llm"]["usage_estimated"] is False and row["llm"]["output_tokens"] == 10 and row["outcome"] == "ok"


async def test_usage_is_the_route_meters_at_the_page_instant(make_gate):
    h = await make_gate(llm={"budget_usd": 0.001, "budget_usd_per_day": 0.0005})
    async with await h.llm_post() as r:
        assert r.status == 200 and await r.read()
    (route,) = (await h.control("GET", "/usage"))["routes"]
    assert (route["id"], route["hosts"], route["calls"], route["budget_usd"]) == ("openai", ["api.openai.com"], 1, 0.001)
    assert route["usd"] == pytest.approx(0.0002) and route["usd_day"] == pytest.approx(0.0002)
    h.clock.v += DAY                                           # no call yet on the next day: its spend is zero
    usage = await h.control("GET", "/usage")
    assert usage["routes"][0]["usd_day"] == 0 and usage["routes"][0]["usd"] == pytest.approx(0.0002)
    assert usage["v_realtime_ns"] == h.gate.page.now()[1]
