"""mockllm — scripted model endpoint: OpenAI Responses and Chat Completions.

    python -m rgym.services.mockllm       # listens on 0.0.0.0:8080

Environment:
    RGYM_STATE_DIR    default /state                request log at <dir>/requests.jsonl
    RGYM_MOCK_SCRIPT  default /etc/rgym/script.json   JSON list of steps
    RGYM_MOCK_MODEL   default rgym-mock               the only model slug the script is followed for
    RGYM_MOCK_CLI     default codex                 the CLI profile (rgym.harness) whose tools the steps call

A script step names an action, not a tool: `{"shell": <command>}` (`exec` is the same step, under the name
older scripts use; Codex also takes `"yield_time_ms": 30000` and `"poll": true`), `{"write": {"path": <path>,
"text": <text>}}` or `{"say": <text>}`. The CLI profile's MOCK_TOOLS give each action's tool name and
arguments (Codex: exec_command; OpenCode: shell, patch); its MOCK_POLL, when it has one, how a command still
running after its yield is waited for (Codex: write_stdin).

The mock keeps no conversation state: the step to answer is read off the request's history (a retry resends
the same history and must get the same answer). Two dialects, by path:
    POST …/responses           the history is `input`; step n is a `function_call` with call_id step-<n>
    POST …/chat/completions    the history is `messages`; step n is an assistant tool call with id step-<n>.
                               A request that declares no tools (OpenCode's session title) gets a short
                               message and leaves the script where it was.

No response depends on the wall clock (the `Date` header aiohttp would add
is removed); `CLOCK_REALTIME` is read only for `t_wall_ns` in the log. The one
exception is asked for by the script: any step may add `"think_s": <seconds>`,
and the request that this step answers then waits that long, on the wall
clock, after it is logged and before the answer goes out. It stands for a
model call that takes time, for the tests of calls under way (a pause must
let one finish before the agent's container is frozen).
"""

from __future__ import annotations

import asyncio
import functools
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

from aiohttp import hdrs, web

from rgym import harness as profiles

HOST = "0.0.0.0"
PORT = 8080
MAX_BODY = 64 * 1024 * 1024     # the gate's own request cap (limits.max_request_body)
DEFAULT_CLI = "codex"
USAGE = {"input_tokens": 100, "input_tokens_details": {"cached_tokens": 0},
         "output_tokens": 10, "output_tokens_details": {"reasoning_tokens": 0},
         "total_tokens": 110}
CHAT_USAGE = {"prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": 0},
              "completion_tokens": 10, "completion_tokens_details": {"reasoning_tokens": 0},
              "total_tokens": 110}
TITLE = "Mock session"          # the answer to a request without tools
SHELL_OPTIONS = {"yield_time_ms", "poll"}       # what a shell step may add (Codex's unified exec reads them)
THINK = "think_s"               # what any step may add: wall seconds its request waits before the answer
THINK_MAX_S = 600.0

_CURRENT_DATE = re.compile(r"<current_date>(.*?)</current_date>", re.S)
_META = "internal_chat_message_metadata_passthrough"


# ---------------------------------------------------------------- the CLI

class Cli:
    """The tools of one CLI profile as the script's actions call them: `tools` maps an action to
    (tool name, function of the step's values -> arguments); `poll`, for a CLI whose shell returns while the
    command runs, is (pattern of that tool output, tool name, function of the session id -> arguments)."""

    def __init__(self, name: str):
        prof = profiles.get(name)
        if prof is None or not isinstance(getattr(prof, "MOCK_TOOLS", None), Mapping):
            raise ValueError(f"CLI profile {name!r} has no MOCK_TOOLS")
        self.name = name
        self.tools: Mapping[str, tuple] = prof.MOCK_TOOLS
        poll = getattr(prof, "MOCK_POLL", None)
        self.poll = (re.compile(poll[0]), poll[1], poll[2]) if poll else None


@functools.lru_cache(maxsize=None)
def mock_cli(name: str = DEFAULT_CLI) -> Cli:
    return Cli(name)


# ---------------------------------------------------------------- script

def _action(step: dict) -> str:
    """The step's action: `shell` (also under its old name `exec`), `write` or `say`."""
    return "shell" if "exec" in step or "shell" in step else "write" if "write" in step else "say"


def _step_ok(step: Any) -> bool:
    if not isinstance(step, dict):
        return False
    think = step.get(THINK, 0)
    if isinstance(think, bool) or not isinstance(think, (int, float)) or not 0 <= think <= THINK_MAX_S:
        return False
    keys = set(step) - {THINK}
    shell = [k for k in ("exec", "shell") if k in step]
    if shell:
        return (len(shell) == 1 and isinstance(step[shell[0]], str)
                and type(step.get("yield_time_ms", 0)) is int and type(step.get("poll", True)) is bool
                and keys <= {shell[0], *SHELL_OPTIONS})
    if "write" in step:
        w = step["write"]
        return (keys == {"write"} and isinstance(w, dict) and set(w) == {"path", "text"}
                and isinstance(w["path"], str) and bool(w["path"]) and isinstance(w["text"], str))
    return isinstance(step.get("say"), str) and keys == {"say"}


def think_s(script: Sequence[dict], reply: Any) -> float:
    """The wall seconds the request answered by `reply` waits (the step's `think_s`; 0 without one). The step
    is read off the reply: a tool call's id `step-<n>`, a Responses message's id `msg_<n>`. A poll, a
    compaction and a Chat Completions message carry no step and wait for nothing."""
    ids = []
    if isinstance(reply, dict):
        ids = [reply.get("call_id"), reply.get("id")] + [c.get("id") for c in (reply.get("tool_calls") or [])
                                                         if isinstance(c, dict)]
    for i in ids:
        m = re.fullmatch(r"(?:step-|msg_)(\d+)", str(i or ""))
        if m and int(m[1]) < len(script):
            return float(script[int(m[1])].get(THINK, 0))
    return 0.0


def load_script(path: str | Path, tools: Mapping[str, Any] | None = None) -> list[dict]:
    """Read and check a script file; ValueError names the first bad step. With `tools` (a CLI's
    MOCK_TOOLS), every action but `say` must be one of them."""
    script = json.loads(Path(path).read_text())
    if not isinstance(script, list):
        raise ValueError(f"{path}: a script is a JSON list of steps")
    for i, step in enumerate(script):
        if not _step_ok(step):
            raise ValueError(f"{path}: step {i} is not a shell, write or say step: {step!r}")
        if tools is not None and _action(step) not in ("say", *tools):
            raise ValueError(f"{path}: step {i} is a {_action(step)} step, which this CLI has no tool for")
    return script


# ---------------------------------------------------------------- decision

def function_call(call_id: str, name: str, args: dict) -> dict:
    # `arguments` is a JSON string, not an object
    return {"type": "function_call", "call_id": call_id, "name": name, "arguments": json.dumps(args)}


def message(msg_id: str, text: str) -> dict:
    return {"type": "message", "role": "assistant", "id": msg_id,
            "content": [{"type": "output_text", "text": text}]}


def _type(item: Any) -> Any:
    return item.get("type") if isinstance(item, dict) else None


def output_text(item: dict) -> str:
    """A tool output as text; anything that is not a string is JSON-encoded."""
    out = item.get("output")
    return out if isinstance(out, str) else json.dumps(out)


def chat_text(content: Any) -> str:
    """A Chat Completions message's content as text: a string, or its text parts joined."""
    if isinstance(content, str):
        return content
    if isinstance(content, list) and all(isinstance(p, dict) for p in content):
        return "".join(p["text"] for p in content if isinstance(p.get("text"), str))
    return json.dumps(content)


def input_items(body: Any) -> list:
    items = body.get("input") if isinstance(body, dict) else None
    return items if isinstance(items, list) else []


def chat_messages(body: Any) -> list:
    msgs = body.get("messages") if isinstance(body, dict) else None
    return [m for m in msgs if isinstance(m, dict)] if isinstance(msgs, list) else []


def next_action(script: Sequence[dict], step: int, last_output: str | None, n_calls: int, cli: Cli) -> tuple:
    """What the model does next, in either dialect: ("call", call id, tool name, arguments) or ("say", step,
    text). `step` is the number of script steps called so far, `last_output` the text of the history's last
    item when it is a tool output, `n_calls` the number of tool calls in the history (a poll's id)."""
    if cli.poll is not None and last_output is not None and 1 <= step <= len(script) \
            and script[step - 1].get("poll", True):
        running = cli.poll[0].search(last_output)
        if running:
            return "call", f"poll-{n_calls}", cli.poll[1], cli.poll[2](int(running[1]))
    spec = script[step] if step < len(script) else {"say": "script exhausted"}
    action = _action(spec)
    if action == "say":
        return "say", step, spec["say"]
    if action not in cli.tools:
        return "say", step, f"the {cli.name} CLI has no tool for a {action} step"
    name, fn = cli.tools[action]
    if action == "shell":
        args = fn(spec.get("shell", spec.get("exec")),
                  **({"yield_time_ms": spec["yield_time_ms"]} if "yield_time_ms" in spec else {}))
    else:
        args = fn(spec["write"]["path"], spec["write"]["text"])
    return "call", f"step-{step}", name, args


def decide(body: dict, script: Sequence[dict], model: str, cli: Cli | None = None) -> tuple[dict, bool]:
    """The Responses output item for one request, and whether the request was unexpected."""
    cli = cli or mock_cli()
    items = input_items(body)
    if any(_type(i) == "compaction_trigger" for i in items):
        return {"type": "compaction", "encrypted_content": "mock-compaction"}, False
    if body.get("model") != model:
        return message("msg_unexpected", "unexpected"), True

    calls = [i for i in items if _type(i) == "function_call"]
    step = sum(1 for i in calls if str(i.get("call_id", "")).startswith("step-"))
    # Codex 0.180.0 follows a running command's output with a developer note (<command_sessions>running N</…>)
    last = next((i for i in reversed(items) if not (_type(i) == "message" and i.get("role") == "developer")), None)
    act = next_action(script, step, output_text(last) if _type(last) == "function_call_output" else None,
                      len(calls), cli)
    if act[0] == "call":
        return function_call(*act[1:]), False
    return message(f"msg_{act[1]}", act[2]), False


def decide_chat(body: dict, script: Sequence[dict], model: str, cli: Cli | None = None) -> tuple[dict, bool]:
    """The assistant message for one Chat Completions request, and whether the request was unexpected. A
    request that declares no tools (a session title) is answered TITLE without moving the script."""
    cli = cli or mock_cli()
    if body.get("model") != model:
        return {"role": "assistant", "content": "unexpected"}, True
    if not body.get("tools"):
        return {"role": "assistant", "content": TITLE}, False
    msgs = chat_messages(body)
    calls = [c for m in msgs if m.get("role") == "assistant" for c in (m.get("tool_calls") or [])
             if isinstance(c, dict)]
    step = sum(1 for c in calls if str(c.get("id", "")).startswith("step-"))
    last = msgs[-1] if msgs else None
    act = next_action(script, step, chat_text(last.get("content")) if last and last.get("role") == "tool" else None,
                      len(calls), cli)
    if act[0] == "call":
        _, call_id, name, args = act
        return {"role": "assistant", "content": None, "tool_calls": [
            {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}, False
    return {"role": "assistant", "content": act[2]}, False


def sse_body(item: dict, n: int) -> bytes:
    """Three events, no deltas: created, the one output item, completed (with usage)."""
    rid = f"resp_{n}"
    events = [
        {"type": "response.created", "response": {"id": rid}},
        {"type": "response.output_item.done", "item": item},
        {"type": "response.completed", "response": {"id": rid, "usage": USAGE}},
    ]
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e, separators=(',', ':'))}\n\n"
                   for e in events).encode()


def chat_sse_body(msg: dict, n: int, model: Any) -> bytes:
    """Four chunks: the whole message as one delta, its finish reason, the usage (no choices, as
    `stream_options.include_usage` asks), then `[DONE]`."""
    head = {"id": f"chatcmpl-{n}", "object": "chat.completion.chunk", "model": model}
    if msg.get("tool_calls"):
        delta = {**msg, "tool_calls": [{"index": i, **c} for i, c in enumerate(msg["tool_calls"])]}
        finish = "tool_calls"
    else:
        delta, finish = msg, "stop"
    chunks = [{**head, "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
              {**head, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]},
              {**head, "choices": [], "usage": CHAT_USAGE}]
    return ("".join(f"data: {json.dumps(c, separators=(',', ':'))}\n\n" for c in chunks)
            + "data: [DONE]\n\n").encode()


# ---------------------------------------------------------------- request log

def _strings(node: Any):
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for v in node.values():
            yield from _strings(v)
    elif isinstance(node, list):
        for v in node:
            yield from _strings(v)


def current_date(items: list) -> str | None:
    """Text of the first <current_date>…</current_date> in the input, in input order."""
    for text in _strings(items):
        m = _CURRENT_DATE.search(text)
        if m:
            return m[1]
    return None


def _create_time(item: dict) -> float | None:
    meta = item.get(_META)
    value = meta.get("create_time") if isinstance(meta, dict) else None
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def leaf_tool_types(tools: Any, depth: int = 0) -> set[str]:
    """Types of the tools a request declares, with every `namespace` tool replaced by the tools
    nested in it (recursively). A namespace without a `tools` list counts as itself."""
    out: set[str] = set()
    for t in tools if isinstance(tools, list) else []:
        if not isinstance(t, dict) or not isinstance(t.get("type"), str):
            continue
        if t["type"] == "namespace" and isinstance(t.get("tools"), list) and depth < 8:
            out |= leaf_tool_types(t["tools"], depth + 1)
        else:
            out.add(t["type"])
    return out


def tool_names(tools: Any, depth: int = 0) -> set[str]:
    """Names of the tools a request declares (a Chat Completions tool's `function.name`), namespaces
    replaced by their members as in leaf_tool_types."""
    out: set[str] = set()
    for t in tools if isinstance(tools, list) else []:
        if not isinstance(t, dict):
            continue
        if t.get("type") == "namespace" and isinstance(t.get("tools"), list) and depth < 8:
            out |= tool_names(t["tools"], depth + 1)
            continue
        fn = t.get("function")
        name = fn.get("name") if isinstance(fn, dict) else t.get("name")
        if isinstance(name, str):
            out.add(name)
    return out


def body_fields(body: Any) -> dict:
    """The log fields that come from a JSON request body (empty body: all defaults), in either dialect."""
    items, msgs = input_items(body), chat_messages(body)
    tools = body.get("tools") if isinstance(body, dict) else None
    tools = list(tools) if isinstance(tools, list) else []
    for item in items:          # Codex with a catalog slug declares its tools in an input item instead
        if _type(item) == "additional_tools" and isinstance(item.get("tools"), list):
            tools += item["tools"]
    model = body.get("model") if isinstance(body, dict) else None
    return {
        "model": model if isinstance(model, str) else None,
        "n_input": len(items) + len(msgs),
        "current_date": current_date(items + msgs),
        "tool_types": sorted({t["type"] for t in tools
                              if isinstance(t, dict) and isinstance(t.get("type"), str)}),
        "tool_leaf_types": sorted(leaf_tool_types(tools)),
        "tool_names": sorted(tool_names(tools)),
        "tool_outputs": [{"call_id": i.get("call_id"), "output": output_text(i),
                          "create_time": _create_time(i)}
                         for i in items if _type(i) == "function_call_output"]
                        + [{"call_id": m.get("tool_call_id"), "output": chat_text(m.get("content")),
                            "create_time": None}
                           for m in msgs if m.get("role") == "tool"],
    }


class Mock:
    """Script, CLI, counter and log descriptor of one mock instance."""

    def __init__(self, script: Sequence[dict], *, model: str, state_dir: str | Path, cli: str = DEFAULT_CLI):
        self.script = list(script)
        self.model = model
        self.cli = mock_cli(cli)
        self.log_path = Path(state_dir) / "requests.jsonl"
        self.n = 0
        self._fd: int | None = None

    def open(self) -> None:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        if self.log_path.exists():                       # a restarted mock keeps numbering
            with self.log_path.open("rb") as f:
                self.n = sum(1 for _ in f)
        self._fd = os.open(self.log_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)

    def close(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def log(self, request: web.Request, fields: dict, *, reply: dict | None, unexpected: bool) -> int:
        """Append one row (a single write on an O_APPEND descriptor); returns its `n`."""
        self.n += 1
        row = {"n": self.n, "t_wall_ns": time.time_ns(), "method": request.method,
               "path": request.raw_path, "upgrade": request.headers.get("Upgrade"),
               "auth": request.headers.get("Authorization"), **fields,
               "reply": reply, "unexpected": unexpected}
        assert self._fd is not None, "Mock.open() was not called"
        os.write(self._fd, (json.dumps(row) + "\n").encode())
        return self.n


# ---------------------------------------------------------------- HTTP

class _Response(web.Response):
    """A response without aiohttp's wall-clock `Date` header."""

    async def _prepare_headers(self) -> None:
        await super()._prepare_headers()
        self._headers.popall(hdrs.DATE, None)


def _json(status: int, obj: object) -> web.Response:
    return _Response(status=status, body=json.dumps(obj, separators=(",", ":")).encode(),
                     content_type="application/json")


def _error(status: int, text: str) -> web.Response:
    return _json(status, {"error": {"message": text}})


MOCK = web.AppKey("mock", Mock)


async def handle(request: web.Request) -> web.Response:
    mock = request.app[MOCK]
    path = request.path.rstrip("/")
    if request.method == "GET" and path == "/health":
        return _json(200, {"ok": True})                  # healthcheck: not part of the request log

    chat = path.endswith("/chat/completions")
    if request.method == "POST" and (chat or path.endswith("/responses")):
        raw = await request.read()
        try:
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise ValueError("not an object")
        except ValueError:
            mock.log(request, body_fields(None), reply=None, unexpected=False)
            return _error(400, "request body is not a JSON object")
        if chat:                                         # streamed whatever `stream` says: OpenCode streams
            msg, unexpected = decide_chat(body, mock.script, mock.model, mock.cli)
            n = mock.log(request, body_fields(body), reply=msg, unexpected=unexpected)
            await asyncio.sleep(think_s(mock.script, msg))
            return _Response(body=chat_sse_body(msg, n, body.get("model")), content_type="text/event-stream")
        item, unexpected = decide(body, mock.script, mock.model, mock.cli)
        n = mock.log(request, body_fields(body), reply=item, unexpected=unexpected)
        await asyncio.sleep(think_s(mock.script, item))  # after the log row: the row shows a call under way
        # a complete body with Content-Length; Codex stops reading at response.completed
        return _Response(body=sse_body(item, n), content_type="text/event-stream")

    mock.log(request, body_fields(None), reply=None, unexpected=False)
    if request.method == "GET" and path.endswith("/responses"):
        return _error(426, "use HTTP")                   # the WebSocket attempt: fall back to HTTP + SSE
    if request.method == "GET" and path.endswith("/models"):
        return _json(200, {"models": []})
    return _error(404, "not found")


def make_app(script: Sequence[dict], *, model: str = "rgym-mock", state_dir: str | Path = "/state",
             cli: str = DEFAULT_CLI) -> web.Application:
    app = web.Application(client_max_size=MAX_BODY)
    mock = Mock(script, model=model, state_dir=state_dir, cli=cli)
    app[MOCK] = mock

    async def _open(app: web.Application) -> None:
        mock.open()

    async def _close(app: web.Application) -> None:
        mock.close()

    app.on_startup.append(_open)
    app.on_cleanup.append(_close)
    app.router.add_route("*", "/{tail:.*}", handle)
    return app


def main(argv: Sequence[str] | None = None) -> int:
    script_path = os.environ.get("RGYM_MOCK_SCRIPT", "/etc/rgym/script.json")
    cli = os.environ.get("RGYM_MOCK_CLI") or DEFAULT_CLI
    try:
        tools = mock_cli(cli).tools
    except ValueError as e:
        print(f"mockllm: RGYM_MOCK_CLI: {e}", file=sys.stderr)
        return 1
    try:
        script = load_script(script_path, tools)
    except (OSError, ValueError) as e:
        print(f"mockllm: cannot use script {script_path}: {e}", file=sys.stderr)
        return 1
    app = make_app(script, model=os.environ.get("RGYM_MOCK_MODEL", "rgym-mock"),
                   state_dir=os.environ.get("RGYM_STATE_DIR", "/state"), cli=cli)
    web.run_app(app, host=HOST, port=PORT, print=None, access_log=None, shutdown_timeout=2.0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
