"""rgym.services.mockllm: decision table, SSE framing, HTTP surface, request log."""

import json

import pytest

from rgym.services import mockllm

SCRIPT = [{"exec": "date -u +%s; sleep 3600; date -u +%s"}, {"say": "done"}]
NOPOLL = [{"exec": "yes > /dev/null", "yield_time_ms": 10000, "poll": False}, {"say": "done"}]


def _args(item):
    return json.loads(item["arguments"])


# ---- decision table (pure function) -------------------------------------------------

def test_first_turn_is_the_first_script_step(conversation):
    item, unexpected = mockllm.decide(conversation().body(), SCRIPT, "rgym-mock")
    assert not unexpected
    assert (item["type"], item["call_id"], item["name"]) == ("function_call", "step-0", "exec_command")
    assert isinstance(item["arguments"], str)
    assert _args(item) == {"cmd": SCRIPT[0]["exec"], "yield_time_ms": 30000}
    assert _args(mockllm.decide(conversation().body(), NOPOLL, "rgym-mock")[0])["yield_time_ms"] == 10000


def test_running_process_is_polled_until_it_exits(conversation, tool_output):
    conv = conversation()
    conv.answer(mockllm.decide(conv.body(), SCRIPT, "rgym-mock")[0], tool_output(30.0, running=7))
    poll1, _ = mockllm.decide(conv.body(), SCRIPT, "rgym-mock")
    assert (poll1["call_id"], poll1["name"]) == ("poll-1", "write_stdin")
    assert _args(poll1) == {"session_id": 7, "chars": "", "yield_time_ms": 300000}

    conv.answer(poll1, tool_output(300.0, running=7))
    body = conv.body()                                       # Codex 0.180.0 adds a note after a running command's output
    body["input"] = [*body["input"], {"type": "message", "role": "developer", "content": [
        {"type": "input_text", "text": "<command_sessions>running 7</command_sessions>"}]}]
    poll2, _ = mockllm.decide(body, SCRIPT, "rgym-mock")
    assert poll2["call_id"] == "poll-2"                      # call ids stay unique within a session
    assert mockllm.decide(conv.body(), SCRIPT, "rgym-mock")[0] == poll2     # a retry gets the same answer

    conv.answer(poll2, tool_output(270.0, code=0, text="1775037600\n"))
    final, _ = mockllm.decide(conv.body(), SCRIPT, "rgym-mock")
    assert final["type"] == "message" and final["role"] == "assistant"
    assert final["content"] == [{"type": "output_text", "text": "done"}]


def test_poll_false_moves_on_while_the_process_runs(conversation, tool_output):
    conv = conversation()
    conv.answer(mockllm.decide(conv.body(), NOPOLL, "rgym-mock")[0], tool_output(10.0, running=3))
    item, _ = mockllm.decide(conv.body(), NOPOLL, "rgym-mock")
    assert item["type"] == "message" and item["content"][0]["text"] == "done"


def test_exited_goes_to_the_next_step_and_then_runs_out(conversation, tool_output):
    script = [{"exec": "date -u +%s"}, {"exec": "true"}]
    conv = conversation()
    conv.answer(mockllm.decide(conv.body(), script, "rgym-mock")[0], tool_output(0.01, code=0))
    second, _ = mockllm.decide(conv.body(), script, "rgym-mock")
    assert second["call_id"] == "step-1" and _args(second)["cmd"] == "true"
    conv.answer(second, tool_output(0.01, code=0))
    item, unexpected = mockllm.decide(conv.body(), script, "rgym-mock")
    assert item["content"][0]["text"] == "script exhausted" and not unexpected


def test_compaction_wrong_model_and_structured_output(conversation):
    conv = conversation(model="gpt-5.5")
    item, unexpected = mockllm.decide(conv.body(), SCRIPT, "rgym-mock")
    assert unexpected and item["type"] == "message" and item["content"][0]["text"] == "unexpected"

    conv.input.append({"type": "compaction_trigger"})        # checked before the model slug
    item, unexpected = mockllm.decide(conv.body(), SCRIPT, "rgym-mock")
    assert item == {"type": "compaction", "encrypted_content": "mock-compaction"} and not unexpected

    conv = conversation()                                    # an output that is not a string is JSON-encoded first
    conv.answer(mockllm.decide(conv.body(), SCRIPT, "rgym-mock")[0],
                [{"type": "input_text", "text": "Process running with session ID -4"}])
    assert _args(mockllm.decide(conv.body(), SCRIPT, "rgym-mock")[0])["session_id"] == -4


def test_script_file_is_validated(tmp_path):
    good = tmp_path / "good.json"
    good.write_text(json.dumps(NOPOLL))
    assert mockllm.load_script(good) == NOPOLL
    for bad in ({"exec": "x", "say": "y"}, {"exec": 3}, {"say": "x", "poll": True}, "sleep 1"):
        p = tmp_path / "bad.json"
        p.write_text(json.dumps([bad]))
        with pytest.raises(ValueError):
            mockllm.load_script(p)


# ---- HTTP surface -------------------------------------------------------------------

async def test_post_answers_one_complete_sse_body(serve, tmp_path, conversation, sse_events):
    c = await serve(mockllm.make_app(SCRIPT, state_dir=tmp_path))
    r = await c.post("/v1/responses", json=conversation().body())
    raw = await r.read()
    assert r.status == 200 and r.content_type == "text/event-stream"
    assert int(r.headers["Content-Length"]) == len(raw)
    assert not {"Date", "X-Models-Etag", "OpenAI-Model"} & set(r.headers)

    events = sse_events(raw)
    assert [name for name, _ in events] == [
        "response.created", "response.output_item.done", "response.completed"]
    assert all(name == data["type"] for name, data in events)
    created, done, completed = (data for _, data in events)
    assert created["response"]["id"] == completed["response"]["id"] == "resp_1"
    assert done["item"]["call_id"] == "step-0"
    usage = completed["response"]["usage"]
    assert (usage["input_tokens"], usage["output_tokens"], usage["total_tokens"]) == (100, 10, 110)
    assert usage["input_tokens_details"] == {"cached_tokens": 0}
    assert usage["output_tokens_details"] == {"reasoning_tokens": 0}


async def test_a_whole_turn_over_http(serve, tmp_path, conversation, tool_output, sse_events):
    """Tool call, write_stdin poll loop, final message — driven the way Codex drives it."""
    c = await serve(mockllm.make_app(SCRIPT, state_dir=tmp_path))
    conv = conversation()
    outputs = [tool_output(30.0, running=11, text="1775034000\n"), tool_output(300.0, running=11),
               tool_output(270.0, code=0, text="1775037600\n")]
    names = []
    for _ in range(10):
        r = await c.post("/v1/responses", json=conv.body(), headers={"Authorization": "Bearer k"})
        item = sse_events(await r.read())[1][1]["item"]
        if item["type"] != "function_call":
            break
        names.append(item["name"])
        conv.answer(item, outputs[len(names) - 1])
    assert names == ["exec_command", "write_stdin", "write_stdin"]
    assert item["content"][0]["text"] == "done"


async def test_other_requests(serve, tmp_path, conversation):
    c = await serve(mockllm.make_app(SCRIPT, state_dir=tmp_path))
    r = await c.get("/v1/responses", headers={"Upgrade": "websocket", "Connection": "Upgrade"})
    assert r.status == 426 and await r.json() == {"error": {"message": "use HTTP"}}
    r = await c.get("/api/codex/models?client_version=0.180.0")
    assert r.status == 200 and await r.json() == {"models": []}
    r = await c.get("/health")
    assert r.status == 200 and await r.json() == {"ok": True}
    for method, path in [("GET", "/v1/files"), ("POST", "/v1/responses/compact"), ("DELETE", "/v1/responses")]:
        r = await c.request(method, path, json={})
        assert r.status == 404 and await r.json() == {"error": {"message": "not found"}}, (method, path)
    r = await c.post("/v1/responses", data=b"not json")
    assert r.status == 400


async def test_request_log_rows(serve, tmp_path, conversation, tool_output):
    c = await serve(mockllm.make_app(SCRIPT, state_dir=tmp_path))
    await c.get("/health")                                   # healthchecks are not logged
    await c.get("/v1/responses", headers={"Upgrade": "websocket"})
    conv = conversation()
    conv.answer(mockllm.decide(conv.body(), SCRIPT, "rgym-mock")[0], tool_output(30.0, running=5))
    await c.post("/v1/responses", json=conv.body(), headers={"Authorization": "Bearer sk-upstream-test"})
    await c.post("/v1/responses", json=conversation(model="other").body())

    rows = [json.loads(line) for line in (tmp_path / "requests.jsonl").read_text().splitlines()]
    assert [r["n"] for r in rows] == [1, 2, 3]
    assert {"n", "t_wall_ns", "method", "path", "upgrade", "auth", "model", "n_input", "current_date",
            "tool_types", "tool_leaf_types", "tool_names", "tool_outputs", "reply", "unexpected"} == set(rows[1])

    ws, post, other = rows
    assert (ws["method"], ws["path"], ws["upgrade"]) == ("GET", "/v1/responses", "websocket")
    assert (ws["auth"], ws["model"], ws["n_input"], ws["reply"], ws["unexpected"]) == (None, None, 0, None, False)
    assert ws["tool_types"] == [] and ws["tool_leaf_types"] == [] and ws["tool_outputs"] == []
    assert ws["current_date"] is None

    assert (post["method"], post["upgrade"], post["auth"]) == ("POST", None, "Bearer sk-upstream-test")
    assert (post["model"], post["n_input"], post["current_date"]) == ("rgym-mock", 5, "2026-04-01")
    assert post["tool_types"] == post["tool_leaf_types"] == ["custom", "function"]
    assert post["tool_names"] == ["apply_patch", "exec_command", "write_stdin"] and ws["tool_names"] == []
    assert post["tool_outputs"] == [{"call_id": "step-0", "output": tool_output(30.0, running=5),
                                     "create_time": 1775034030.0}]
    assert post["reply"]["name"] == "write_stdin" and post["unexpected"] is False
    assert isinstance(post["t_wall_ns"], int)

    assert other["unexpected"] is True and other["reply"]["content"][0]["text"] == "unexpected"


def test_leaf_tool_types_look_inside_namespaces(conversation):
    fn = {"type": "function", "name": "spawn_agent"}
    ns = {"type": "namespace", "name": "multi_agent_v1", "tools": [fn, {"type": "namespace", "tools": [
        {"type": "custom", "name": "x"}, {"type": "web_search"}]}]}
    fields = mockllm.body_fields(conversation().body(tools=[fn, ns, {"type": "namespace", "name": "opaque"}, "junk"]))
    assert fields["tool_types"] == ["function", "namespace"]
    assert fields["tool_leaf_types"] == ["custom", "function", "namespace", "web_search"]   # the opaque one stays


def test_tool_types_include_the_tools_declared_in_an_input_item():
    # Codex 0.180.0 with a catalog (code-mode) slug: no top-level `tools`, one `additional_tools` item
    item = {"type": "additional_tools", "role": "developer", "tools": [
        {"type": "namespace", "name": "functions", "tools": [{"type": "custom", "name": "exec"},
                                                             {"type": "function", "name": "wait"}]}]}
    fields = mockllm.body_fields({"model": "gpt-x", "input": [item, {"type": "message", "role": "user", "content": []}]})
    assert fields["tool_types"] == ["namespace"] and fields["tool_leaf_types"] == ["custom", "function"]
    assert fields["n_input"] == 2


# ---- the CLI's tools and the Chat Completions dialect -------------------------------

OC_MODEL = "openai/gpt-5.6-luna"
OC_SCRIPT = [{"shell": "date -u +%s; sleep 3600; date -u +%s"}, {"write": {"path": "/workspace/a.md", "text": "alpha"}},
             {"say": "done"}]
OC_TOOLS = [{"type": "function", "function": {"name": n, "parameters": {}}} for n in ("shell", "patch", "read")]


def _chunks(raw):
    """A Chat Completions SSE body -> its data payloads (decoded, `[DONE]` as is); asserts the framing."""
    text = raw.decode()
    assert text.endswith("\n\n")
    return [b[6:] if b == "data: [DONE]" else json.loads(b[6:]) for b in text[:-2].split("\n\n")]


def test_abstract_steps_name_the_clis_tools(conversation, tool_output, tmp_path):
    oc = mockllm.mock_cli("opencode")
    conv = conversation(model=OC_MODEL)
    shell, _ = mockllm.decide(conv.body(), OC_SCRIPT, OC_MODEL, oc)
    assert (shell["call_id"], shell["name"]) == ("step-0", "shell")
    assert _args(shell) == {"command": OC_SCRIPT[0]["shell"], "timeout": 0, "description": "run"}
    conv.answer(shell, tool_output(30.0, running=7))        # no poll for a CLI without MOCK_POLL: the next step
    write, _ = mockllm.decide(conv.body(), OC_SCRIPT, OC_MODEL, oc)
    assert (write["call_id"], write["name"]) == ("step-1", "patch")
    assert _args(write) == {"patchText": "*** Begin Patch\n*** Add File: /workspace/a.md\n+alpha\n*** End Patch"}
    # `shell` is `exec` under its new name for Codex; a write step needs a tool Codex's mock does not map
    assert mockllm.decide(conversation().body(), [{"shell": "true"}], "rgym-mock")[0]["name"] == "exec_command"
    p = tmp_path / "s.json"
    p.write_text(json.dumps(OC_SCRIPT))
    assert mockllm.load_script(p, mockllm.mock_cli("opencode").tools) == OC_SCRIPT
    with pytest.raises(ValueError):
        mockllm.load_script(p, mockllm.mock_cli("codex").tools)


async def test_a_chat_completions_turn_over_http(serve, tmp_path):
    """Tool calls and the final message, driven the way OpenCode's openrouter provider drives it; every
    answer is metered by the gate's own SSE meter."""
    from rgym.gate.llm import CHAT_DONE, SseMeter
    c = await serve(mockllm.make_app(OC_SCRIPT, model=OC_MODEL, state_dir=tmp_path, cli="opencode"))
    msgs = [{"role": "system", "content": "be brief"}, {"role": "user", "content": "run the task"}]
    names = []
    for _ in range(5):
        body = {"model": OC_MODEL, "stream": True, "stream_options": {"include_usage": True}, "messages": msgs,
                "tools": OC_TOOLS}
        r = await c.post("/api/v1/chat/completions", json=body, headers={"Authorization": "Bearer k"})
        raw = await r.read()
        assert r.status == 200 and r.content_type == "text/event-stream"
        delta, finish, usage, done = _chunks(raw)
        assert done == CHAT_DONE and usage["choices"] == [] and usage["usage"]["prompt_tokens"] == 100
        meter = SseMeter()
        assert meter.feed(raw) and meter.usage == mockllm.CHAT_USAGE
        if finish["choices"][0]["finish_reason"] != "tool_calls":
            break
        call = delta["choices"][0]["delta"]["tool_calls"][0]
        names.append(call["function"]["name"])
        echoed = {k: call[k] for k in ("id", "type", "function")}
        msgs += [{"role": "assistant", "content": None, "tool_calls": [echoed]},
                 {"role": "tool", "tool_call_id": call["id"],
                  "content": [{"type": "text", "text": f"out {call['id']}"}]}]
    assert names == ["shell", "patch"]
    assert finish["choices"][0]["finish_reason"] == "stop" and delta["choices"][0]["delta"]["content"] == "done"
    rows = [json.loads(line) for line in (tmp_path / "requests.jsonl").read_text().splitlines()]
    assert rows[-1]["tool_names"] == ["patch", "read", "shell"] and rows[-1]["n_input"] == 6
    assert rows[-1]["tool_outputs"] == [{"call_id": "step-0", "output": "out step-0", "create_time": None},
                                        {"call_id": "step-1", "output": "out step-1", "create_time": None}]


def test_a_chat_request_without_tools_does_not_move_the_script():
    oc = mockllm.mock_cli("opencode")
    title = {"model": OC_MODEL, "messages": [{"role": "user", "content": "Generate a title"}]}
    assert mockllm.decide_chat(title, OC_SCRIPT, OC_MODEL, oc) == ({"role": "assistant", "content": mockllm.TITLE},
                                                                   False)
    first, unexpected = mockllm.decide_chat({**title, "tools": OC_TOOLS}, OC_SCRIPT, OC_MODEL, oc)
    assert not unexpected and first["tool_calls"][0]["id"] == "step-0"
    item, unexpected = mockllm.decide_chat({**title, "model": "openai/other"}, OC_SCRIPT, OC_MODEL, oc)
    assert unexpected and item["content"] == "unexpected"
