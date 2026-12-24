"""Stack test of the broker ops task: `rgym run` of tests/configs/scripted.yaml, the scripted client (the program in
assets/scripted, run by the `command` harness) in the task's agent layer with the shared browser layer, the
`broker` environment through the gate, then `rgym grade` on ck-final. The client signs in through Chromium at 02:35
(the password form, then the code from the inbox), registers the protective stop for o0001 (filled 02:30, deadline
04:30) on the risk desk's form, and sends one curl POST that the browser-only rule refuses; the window's roster is
that one instance, so the score is 1.

Opt-in: pytest -m docker tests/integration/test_broker_ops.py. Needs rgym-agent-relivegym.broker-ops-command:dev
(`rgym build --harness command --task relivegym/broker-ops`), rgym-env-relivegym.broker-ops-broker:dev built on an
rgym-core:dev that has src/rgym/env/browser.py (the `writes.require_browser` rule), and the artifacts
relivegym-exchanges-candles-2026h1-v2 and relivegym-broker-truth-v2 on this host (`rgym data build`, or
`rgym debug data link` for a copy already here). About a minute of wall time.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.docker

ROOT = Path(__file__).resolve().parents[2]
TASK = ROOT / "tasks" / "relivegym" / "broker-ops"


def test_the_scripted_client_meets_its_duty_through_the_browser_and_curl_is_refused(stack, tmp_path, monkeypatch):
    from rgym import manifest
    from rgym.driver.run import Runner
    for var in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY"):    # the program calls no model
        monkeypatch.setenv(var, "unused-no-model")
    config = yaml.safe_load((TASK / "tests" / "configs" / "scripted.yaml").read_text())
    config.update(task_path=str(TASK), name=f"it-broker-{uuid.uuid4().hex[:10]}")
    path = tmp_path / "scripted.yaml"
    path.write_text(yaml.safe_dump(config, sort_keys=False))
    x = manifest.load_run(path)
    stack.require(x.agent.image)
    stack.require("rgym-env-relivegym.broker-ops-broker:dev")
    r = Runner.start(str(path), runs_dir=stack.runs_dir, poll_s=5, grace_s=30)
    stack._episodes.append(r.ep)
    assert r.run() == 0
    log = (r.ep.dir / "artifacts" / "workspace" / "times.log").read_text()
    assert "ERROR" not in log and '"status":"403"' in log, log
    reward = json.loads((r.ep.dir / "grades" / "ck-final" / "verifier" / "reward.json").read_text())
    assert reward["score"] == 1.0 and reward["metrics"]["status_counts"]["ok"] == 1, reward
    assert (reward["counts"]["posts_accepted"], reward["counts"]["posts_refused_not_browser"]) == (3, 1), reward
