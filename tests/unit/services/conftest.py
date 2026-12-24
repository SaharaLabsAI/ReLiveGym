"""Fixtures for the world-service unit tests: an in-process aiohttp test
client and a hand-built Codex-style conversation (no Docker, loopback only)."""

import json

import pytest
from aiohttp.test_utils import TestClient, TestServer

META = "internal_chat_message_metadata_passthrough"


@pytest.fixture
async def serve():
    """serve(app) -> TestClient bound to 127.0.0.1 on a free port."""
    clients = []

    async def _serve(app):
        client = TestClient(TestServer(app))
        await client.start_server()
        clients.append(client)
        return client

    yield _serve
    for c in clients:
        await c.close()


class Conversation:
    """The `input` array Codex grows turn by turn (research note, finding 1):
    developer message, user message with <environment_context>, the prompt,
    then per tool call the echoed function_call and its function_call_output."""

    def __init__(self, model="rgym-mock", date="2026-04-01"):
        self.model = model
        self.t = 1775034000.0
        self.input = [
            {"type": "message", "role": "developer",
             "content": [{"type": "input_text", "text": "<permissions instructions>"}]},
            {"type": "message", "role": "user", "content": [
                {"type": "input_text", "text": "<user_instructions/>"},
                {"type": "input_text", "text":
                    f"<environment_context>\n  <cwd>/workspace</cwd>\n  <shell>bash</shell>\n"
                    f"  <current_date>{date}</current_date>\n  <timezone>Etc/UTC</timezone>\n"
                    f"</environment_context>"}]},
            {"type": "message", "role": "user",
             "content": [{"type": "input_text", "text": "run the task"}]},
        ]

    def body(self, **extra):
        return {"model": self.model, "stream": True, "instructions": "<base instructions>",
                "input": self.input,
                "tools": [{"type": "function", "name": "exec_command"},
                          {"type": "function", "name": "write_stdin"},
                          {"type": "custom", "name": "apply_patch"}],
                "tool_choice": "auto", "parallel_tool_calls": True, "store": False, **extra}

    def answer(self, call, output):
        """Record the model's function_call and the tool output Codex sends back."""
        self.t += 30.0
        self.input.append({k: call[k] for k in ("type", "name", "arguments", "call_id")})
        self.input.append({"type": "function_call_output", "call_id": call["call_id"],
                           "output": output, META: {"turn_id": "t1", "create_time": self.t}})


@pytest.fixture
def conversation():
    return Conversation


@pytest.fixture
def tool_output():
    """tool_output(wall, running=<session id> | None, code=0, text="") in Codex's unified-exec format."""
    def _fmt(wall, running=None, code=0, text=""):
        status = (f"Process running with session ID {running}" if running is not None
                  else f"Process exited with code {code}")
        return (f"Chunk ID: a1b2c3\nWall time: {wall:.4f} seconds\n{status}\n"
                f"Original token count: 3\nOutput:\n{text}")
    return _fmt


@pytest.fixture
def sse_events():
    """sse_events(bytes) -> [(event name, decoded data)]; asserts the framing on the way."""
    def _parse(raw):
        text = raw.decode()
        assert text.endswith("\n\n")
        out = []
        for block in text[:-2].split("\n\n"):
            lines = block.split("\n")
            assert len(lines) == 2 and lines[0].startswith("event: ") and lines[1].startswith("data: ")
            out.append((lines[0][len("event: "):], json.loads(lines[1][len("data: "):])))
        return out
    return _parse
