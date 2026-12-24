"""The Claude Code profile's own facts; the shared contract is
test_contract.py's."""

import json
from types import SimpleNamespace

from rgym.manifest import Session, Wake
from rgym.harness import claude

HOST = "api.anthropic.com"


def test_thinking_off_and_effort_in_the_seeded_settings():
    session = Session(policy="cron", first_run="setup", wakes=(
        Wake(id="setup", limit_s=3600, route_host=HOST),
        Wake(id="watch", cadence="5 * * * *", model="claude-sonnet-5-5", reasoning_effort="max", route_host=HOST)))
    agent = SimpleNamespace(model="claude-haiku-4-5", reasoning_effort="none", route_host=HOST)
    files = dict(claude.render_home_files(agent, None, session))
    settings = json.loads(files[".claude/settings.json"])
    assert settings["model"] == "claude-haiku-4-5" and settings["alwaysThinkingEnabled"] is False
    assert "env" not in settings
    state = json.loads(files[".claude.json"])
    assert state["hasCompletedOnboarding"] is True and state["projects"]["/workspace"]["hasTrustDialogAccepted"]
    assert json.loads(files[".claude/wakes/setup.json"]) == {}          # labels the firing, sets nothing
    assert json.loads(files[".claude/wakes/watch.json"]) == {
        "model": "claude-sonnet-5-5", "alwaysThinkingEnabled": True, "env": {"CLAUDE_CODE_EFFORT_LEVEL": "max"}}


def test_validate_effort():
    assert all(claude.validate_effort(e) is None for e in (None, "none", "low", "medium", "high", "xhigh", "max"))
    assert "harness claude-code takes" in claude.validate_effort("minimal")


def test_wake_of_reads_the_wake_file_only():
    argv = ["/usr/local/bin/claude", "-p", "x", "--settings", "/home/agent/.claude/wakes/watch.json"]
    assert claude.wake_of(argv) == "watch"
    assert claude.wake_of(["claude", "--settings=/home/agent/.claude/wakes/a-1.json"]) == "a-1"
    assert claude.wake_of(["claude", "--settings", '{"model": "x"}']) is None
    assert claude.wake_of(["claude", "--settings", "/workspace/mine.json"]) is None
    assert claude.wake_of(["claude", "-p", "x"]) is None


def test_run_command_and_firing_agree():
    line = claude.render_firing("2026-03-01T00:00Z", 900, "last", Wake(id="w", cadence="*/20 * * * *")).split()
    assert set(claude.run_command(resume=True).split()) <= set(line)
    assert claude.run_command() == "/usr/local/bin/claude -p --dangerously-skip-permissions"
