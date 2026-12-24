"""The shared stack fixture without Docker: the agent image `episode` requires for each shape of run it takes, a
SmokeRun of the time-smoke probe and a task's own run config (test_price_check.py passes the price check task's
tests/configs/timeprobe.yaml as a plain mapping, which names no image)."""

from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
PRICE_CHECK = ROOT / "tasks" / "relivegym" / "price-check"


def test_episode_takes_a_smoke_run_and_a_task_config(agent_image, experiment):
    config = yaml.safe_load((PRICE_CHECK / "tests" / "configs" / "timeprobe.yaml").read_text())
    config.update(task_path=str(PRICE_CHECK), name="cpc-fixture")
    assert "image" not in config["agent"]
    assert agent_image(config) == "rgym-agent-relivegym.price-check-command:dev"     # the task's layer
    assert agent_image(experiment("T")) == "rgym-agent-base:dev"
