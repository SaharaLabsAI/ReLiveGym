"""The OpenCode profile: its seeded home files, its firing line
and crontab, the wake it reads back, the driver-run CLI, and a shipped OpenCode config rendered end to end by the
run loader and compose. The contract every profile shares is tests/unit/profiles/test_contract.py's."""

import json
import shlex
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from rgym import manifest, harness as profiles
from rgym.manifest import Session, Wake
from rgym.harness import cron, firing, opencode

ROOT = Path(__file__).resolve().parents[3]
HOST = "openrouter.ai"
SLUG = "openai/gpt-5.6-luna"


class _Keys(dict):
    """The driver's environment with every model and credential variable set (none is read for its value)."""

    def get(self, key, default=None):
        return "sk-test" if str(key).startswith("RGYM_UPSTREAM_") or str(key).endswith("_API_KEY") else default


def _home(agent, tools=None, session=None) -> dict:
    files = dict(opencode.render_home_files(agent, tools, session))
    assert set(files) == {".config/opencode/opencode.json", ".config/opencode/service.json"}
    assert json.loads(files[".config/opencode/service.json"]) == {"disabled": True}
    text = files[".config/opencode/opencode.json"]
    assert text.endswith("\n") and text == json.dumps(json.loads(text), indent=2, sort_keys=True) + "\n"
    return json.loads(text)


def test_home_files():
    agent = SimpleNamespace(model=SLUG, reasoning_effort="medium", route_host=HOST)
    session = Session(policy="cron", first_run="setup", wakes=(
        Wake(id="setup", limit_s=10800, route_host=HOST),
        Wake(id="watch", cadence="5 */6 * * *", reasoning_effort="high", route_host=HOST),
        Wake(id="deep", cadence="0 0 * * *", model="openai/gpt-5.6-terra", route_host=HOST)))
    tools = {"mcp_servers": {"ddg": {"command": "ddg-mcp", "args": ["--q"], "env": {"K": "v"},
                                     "startup_timeout_sec": 20, "tool_timeout_sec": 0.57},
                             "bare": {"command": "bare-mcp"}}}
    cfg = _home(agent, tools, session)
    assert cfg["model"] == "openrouter/openai/gpt-5.6-luna#medium"
    assert cfg["permissions"] == [{"action": "*", "resource": "*", "effect": "allow"}]
    # one agent per named wake; a model only for a wake that sets a model or an effort, the rest the agent's
    assert cfg["agents"] == {"title": {"model": "openrouter/openai/gpt-5.6-luna#medium"},
                             "setup": {"description": "wake setup"},
                             "watch": {"description": "wake watch", "model": "openrouter/openai/gpt-5.6-luna#high"},
                             "deep": {"description": "wake deep", "model": "openrouter/openai/gpt-5.6-terra#medium"}}
    assert cfg["mcp"] == {"ddg": {"type": "local", "command": ["ddg-mcp", "--q"], "environment": {"K": "v"},
                                  "timeout": {"startup": 20000, "execution": 570}},
                          "bare": {"type": "local", "command": ["bare-mcp"]}}
    # no effort: no variant; no servers and no named wakes: neither key
    plain = _home(SimpleNamespace(model="gpt-5.6-luna", reasoning_effort=None, route_host="api.openai.com"))
    assert plain == {"model": "openai/gpt-5.6-luna", "permissions": cfg["permissions"],
                     "agents": {"title": {"model": "openai/gpt-5.6-luna"}}}
    # a wake may not take the id of an OpenCode built-in agent (its agents.<id> entry would rewrite it)
    with pytest.raises(cron.CronError):
        opencode.render_firing("2026-01-01T00:00Z", 600, "fresh", Wake(id="title", limit_s=600))
    with pytest.raises(ValueError):
        opencode.render_home_files(SimpleNamespace(model=SLUG, reasoning_effort=None, route_host="api.x.ai"))


def test_firing_line_crontab_and_wake():
    watch = Wake(id="watch", cadence="5 */6 * * *", message="watch")
    line = opencode.render_firing("2026-10-06T14:00Z", 21300, "last", watch)
    assert line.startswith('cd /workspace && echo "Scheduled run at 2026-10-06T14:00Z. '
                           '$(cat /home/agent/wakes/watch.md)" | ')
    tokens = shlex.split(line)
    cli = tokens[tokens.index("opencode"):]
    assert cli[:6] == ["opencode", "run", "--standalone", "--auto", "--format", "json"]
    assert cli[6:9] == ["--agent", "watch", "-c"] and "-m" not in cli          # no agent given: no model
    # `opencode run` takes the session's model and variant from -m only: the agent's, or the wake's own
    agent = SimpleNamespace(model="openai/gpt-5.6-luna", reasoning_effort="medium", route_host="openrouter.ai")
    deep = Wake(id="deep", cadence="0 0 * * *", reasoning_effort="high", route_host="openrouter.ai")
    for w, ref in ((watch, "openrouter/openai/gpt-5.6-luna#medium"), (deep, "openrouter/openai/gpt-5.6-luna#high")):
        argv = shlex.split(opencode.render_firing("2026-10-06T14:00Z", 3300, "fresh", w, agent=agent))
        assert argv[argv.index("-m") + 1] == ref and opencode.wake_of(argv[argv.index("opencode"):]) == w.id
    tab_m = opencode.render_crontab(Session(policy="cron", wakes=(watch, deep)), agent=agent)
    assert tab_m.count(" -m 'openrouter/openai/gpt-5.6-luna#") == 2
    assert "flock -n /home/agent/.opencode-cron.lock timeout -s INT -k 120 21300 opencode run" in line
    assert line.endswith(">>/home/agent/cron-logs/opencode.jsonl 2>>/home/agent/cron-logs/opencode.stderr")
    assert opencode.wake_of(cli) == "watch"
    fresh = opencode.render_firing("2026-10-06T14:00Z", 3300, "fresh", Wake(id=None, cadence="0 * * * *"))
    assert " -c" not in fresh and "--agent" not in fresh and '14:00Z." | flock' in fresh
    # the longest wake the manifest admits, as cron runs it, stays under its line limit
    long = Wake(id="w" * 32, cadence="59 23 * * *", limit_s=86400, message="m" * 32)
    tab = opencode.render_crontab(Session(policy="cron", thread="last", wakes=(long,))).splitlines()
    assert tab[:2] == list(firing.CRONTAB_HEADER) and len(tab[2]) < manifest.MAX_FIRING_LINE
    assert opencode.wake_of(["opencode", "run", "--agent=x"]) == "x"
    assert opencode.wake_of(["opencode", "serve", "--stdio", "--port", "0"]) is None
    assert opencode.wake_of(["opencode", "run", "--agent"]) is None


def test_exec_argv_and_effort():
    argv, stdin = opencode.exec_argv("go on", model="openrouter/openai/gpt-5.6-luna#low", resume="ses_1",
                                     extra_args=["--title", "t"])
    assert argv == ["opencode", "run", "--standalone", "--auto", "--format", "json", "-m",
                    "openrouter/openai/gpt-5.6-luna#low", "-s", "ses_1", "--title", "t"]
    assert stdin == "go on" and "go on" not in argv          # the prompt goes on stdin
    assert opencode.exec_argv("-starts with a dash", model="openrouter/x")[1] == "-starts with a dash"
    for effort in (None, "none", "minimal", "low", "medium", "high", "xhigh", "max"):
        assert opencode.validate_effort(effort) is None
    assert opencode.validate_effort("ultra")                # Codex's ultra is Codex's
    assert profiles.get("opencode") is opencode and profiles.reader("opencode") is opencode.READER


def test_an_opencode_config_renders_end_to_end(tmp_path, monkeypatch):
    """The breakout news task's OpenCode config, loaded and rendered as Episode._render renders it: the
    openrouter provider alone, the seeded opencode.json with an agent for each wake and service.json, the
    folders cron reads each market's crontab from, main's seccomp line."""
    from rgym.driver import compose
    config = manifest.task_config(ROOT / "tasks" / "relivegym" / "breakout-news", "opencode")
    x = manifest.load_run(config, env=_Keys(), now=datetime(2026, 1, 1, tzinfo=timezone.utc), for_create=True)
    assert [r.id for r in x.world.routes] == ["openrouter"] and x.agent.route_host == HOST
    assert x.key_envs == ("OPENROUTER_API_KEY",)
    seeds = {target: text for _, target, text in compose.seed_configs(x)}
    cfg = json.loads(seeds[f"{compose.SEED_DIR}/home/.config/opencode/opencode.json"])
    markets = {w.id for w in x.session.wakes}
    assert cfg["model"] == f"openrouter/{SLUG}#medium" and set(cfg["agents"]) == {"title"} | markets
    assert len(markets) == 8 and f"{compose.SEED_DIR}/home/.config/opencode/service.json" in seeds
    assert seeds[f"{compose.SEED_DIR}/cron-workdirs"].splitlines() == sorted(w.workdir for w in x.session.wakes)
    assert compose.cli_seed_files(x) == []
    gate = yaml.safe_load(manifest.render_gate_yaml(x, 0))
    assert [r["id"] for r in gate["routes"]] == ["openrouter"] and gate["routes"][0]["profile_tool_types"] == []
    data = {f"{env}.{entry['name']}": str(tmp_path / "data") for _, env, entry in x.data_vars}
    doc = compose.render(x, 0, "p0", data_paths=data, seccomp=tmp_path / "seccomp.json")
    main = yaml.safe_load(doc)["services"]["main"]
    assert main["security_opt"] == [f"seccomp={tmp_path / 'seccomp.json'}"] and main["image"] == x.agent.image
    assert x.agent.image == "rgym-agent-relivegym.breakout-news-opencode:dev"
    assert yaml.safe_load(doc)["services"]["detector"]["environment"]["RGYM_FIRING_ROOT"] == "opencode"
