"""Every shipped config of the task loads and renders its seed through its harness."""
from pathlib import Path

import pytest

from rgym import manifest, harness as profiles

TASK = Path(__file__).resolve().parents[3] / "tasks" / "relivegym" / "filing-tracking"
CONFIGS = sorted([*(p for n, p in manifest.task_configs(TASK).items() if n != "command"),
                  *(TASK / "tests" / "configs").glob("*.yaml")])
ENV = {"OPENAI_API_KEY": "sk-1", "ANTHROPIC_API_KEY": "sk-ant-1", "OPENROUTER_API_KEY": "sk-or-1"}


@pytest.mark.parametrize("path", CONFIGS, ids=[p.relative_to(TASK).as_posix() for p in CONFIGS])
def test_config_loads_and_renders(path):
    x = manifest.load_run(path, env=ENV, for_create=True)
    if x.agent.profile != "command":
        profiles.get(x.agent.profile).render_home_files(x.agent, x.world.agent.tools, x.session)
    assert {e.name for e in x.world.environments} >= {"edgar", "portfolio", "usage"}
    if x.variant != "scripted":
        tools = x.world.agent.tools["mcp_servers"]["playwright"]
        assert tools["command"] == "/usr/local/bin/playwright-mcp" and "--idle-timeout" in tools["args"]
