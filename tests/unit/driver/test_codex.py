"""The Codex profile, its driver-run `codex exec` argv and its CLI features. The contract every profile meets is
tests/unit/profiles/test_contract.py's."""

import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from rgym import harness as profiles
from rgym.harness import codex as profile
from rgym.harness import cron, firing

ROOT = Path(__file__).resolve().parents[3]
AGENT = SimpleNamespace(model="gpt-5.6-luna", reasoning_effort="medium")
TOOLS = {"mcp_servers": {"ddg-search": {"command": "duckduckgo-mcp-server", "args": [],
                                        "env": {"DDG_ALLOW_PRIVATE_URLS": "1"},
                                        "startup_timeout_sec": 30, "tool_timeout_sec": 120}}}


def test_seed_config_has_the_c3_content():
    cfg = tomllib.loads(profile.render_seed_config(AGENT, TOOLS))
    assert (cfg["model"], cfg["model_reasoning_effort"]) == ("gpt-5.6-luna", "medium")
    assert (cfg["approval_policy"], cfg["sandbox_mode"], cfg["web_search"]) == ("never", "danger-full-access", "disabled")
    assert cfg["check_for_update_on_startup"] is False and cfg["cli_auth_credentials_store"] == "file"
    assert cfg["analytics"] == {"enabled": False} and cfg["feedback"] == {"enabled": False}
    assert set(cfg["otel"].values()) == {"none"}
    assert cfg["projects"]["/workspace"] == {"trust_level": "trusted"}
    assert cfg["mcp_servers"]["ddg-search"] == {**TOOLS["mcp_servers"]["ddg-search"],
                                                "default_tools_approval_mode": "approve"}
    assert "model_auto_compact_token_limit" not in cfg
    # unset model and effort are left out; `thread: last` adds the compaction limit
    bare = tomllib.loads(profile.render_seed_config(SimpleNamespace(model=None, reasoning_effort=None), None,
                                                  SimpleNamespace(thread="last")))
    assert "model" not in bare and "mcp_servers" not in bare and bare["model_auto_compact_token_limit"] > 0
    assert tomllib.loads(profile.render_seed_config(SimpleNamespace(model='a"b\\c', reasoning_effort=None)))[
        "model"] == 'a"b\\c'


def test_feature_keys_file_is_the_single_source(tmp_path):
    keys = profile.feature_keys()
    assert keys == (ROOT / "images/agent/codex/feature_keys.txt").read_text().split() and "goals" in keys
    assert tomllib.loads(profile.render_seed_config(AGENT))["features"] == {k: False for k in keys}
    # the baked requirements only name keys that the list has
    req = tomllib.loads((ROOT / "images/agent/codex/requirements.toml").read_text())
    assert set(req["features"]) <= set(keys) and req["allowed_web_search_modes"] == ["disabled"]
    f = tmp_path / "keys.txt"
    f.write_text("plugins\n\napps  # comment\n")
    assert profile.feature_keys(f) == ["plugins", "apps"]


def _tick(cadence: str, thread: str = "fresh") -> SimpleNamespace:
    """A schedule of one wake, `tick`, with the cron `cadence` and the time only as its message."""
    return SimpleNamespace(wakes=(SimpleNamespace(id="tick", cadence=cadence, limit_s=None, message=None),),
                           thread=thread)


def test_crontab_from_a_wake_s_cron():
    tab = profile.render_crontab(_tick("0 * * * *"))
    lines = tab.splitlines()
    assert lines[:2] == ["SHELL=/bin/bash", "PATH=/usr/local/bin:/usr/bin:/bin"] and tab.endswith("\n")
    line = lines[2]
    assert line.startswith("0 * * * * cd /workspace && flock -n /home/agent/.codex-cron.lock ")
    assert "timeout -s INT -k 120 3300 codex exec --json --skip-git-repo-check" in line and " -p tick " in line
    assert '"Scheduled run at $(date -u +\\%Y-\\%m-\\%dT\\%H:\\%MZ)."' in line
    assert line.endswith("</dev/null >>/home/agent/cron-logs/codex.jsonl 2>>/home/agent/cron-logs/codex.stderr")
    assert " resume --last " in profile.render_crontab(_tick("*/30 * * * *", "last"))
    # the first run comes from the same template, with the time filled in
    first = profile.render_firing("2026-10-06T14:00Z", 3300, "fresh", _tick("0 * * * *").wakes[0])
    assert first == line.split(" ", 5)[5].replace(profile.CRON_WHEN, "2026-10-06T14:00Z")
    with pytest.raises(cron.CronError):
        profile.render_crontab(_tick("*/5 * * * *"))                    # no room for the guard


@pytest.mark.parametrize("expr,period", [
    ("0 * * * *", 3600), ("*/15 * * * *", 900), ("0 0 * * *", 86400), ("@hourly", 3600),
    ("0 9,17 * * 1-5", 8 * 3600), ("30 2 1 * *", 28 * 86400), ("0 0 29 2 *", 1461 * 86400),
])
def test_cron_period(expr, period):
    assert cron.period_s(expr) == period


def test_cron_rejects_malformed_expressions():
    for bad in ("0 * * *", "61 * * * *", "0 * * jan *", "5/10 * * * *", "@reboot", "0 0 31 2 *"):
        with pytest.raises(cron.CronError):
            cron.period_s(bad)


def test_profiles_registry():
    assert profiles.get(None) is None and profiles.get("codex") is profile
    assert profiles.gate_contributions("codex") == (("tool_search",), ("x-codex-turn-state",))
    assert profiles.gate_contributions(None) == ((), ())
    with pytest.raises(ValueError):
        profiles.get("no-such-cli")


def test_exec_argv():
    """The prompt is the last argv element; Codex reads nothing on stdin."""
    head = ["codex", "exec", "--json", "--dangerously-bypass-approvals-and-sandbox", "-m", "rgym-mock"]
    assert profile.exec_argv("run the task", model="rgym-mock") == (head + ["run the task"], None)
    assert profile.exec_argv("go on", model="rgym-mock", resume="t-1") == (head + ["resume", "t-1", "go on"], None)
    assert profile.exec_argv("p", model="rgym-mock", extra_args=["--strict-config"], resume="t") == \
        (head + ["--strict-config", "resume", "t", "p"], None)
    with pytest.raises(ValueError):
        profile.exec_argv("--help", model="rgym-mock")
    with pytest.raises(ValueError):
        profile.exec_argv("", model="rgym-mock")


def test_the_moved_firing_helpers_are_the_shared_ones():
    """The generic parts live in src/rgym/harness/firing.py; tests and tasks still import them from here."""
    assert (profile.CRONTAB_HEADER, profile.CRON_WHEN, profile.HANG_MARGIN_S) == (
        firing.CRONTAB_HEADER, firing.CRON_WHEN, firing.HANG_MARGIN_S)
    assert profile.wake_limit_s is firing.wake_limit_s and profile._wakes is firing.wakes
    assert profile.hang_limit_s("0 * * * *") == 3300


def test_sleep_tool_feature_renders_the_project_config():
    """`agent.cli_features: [sleep_tool]` is a /workspace project config turning the tool on."""
    ((path, text),) = profile.render_seed_files(["sleep_tool"])
    assert path == "/workspace/.codex/config.toml"
    assert tomllib.loads(text)["features"]["sleep_tool"] == {"enabled": True, "mode": "always_on"}
    assert profile.render_seed_files([]) == []
    with pytest.raises(ValueError):
        profile.render_seed_files(["sleep_plugin"])
