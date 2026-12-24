"""Stack test of web filing tracking (relivegym/filing-tracking): the scripted config tests/configs/scripted.yaml end to
end under `rgym run` (a program run by the `command` harness, no model): Chromium in the agent container on the
virtual clock reads nothing from the future, records NFLX's 10-Q through the sheet's form, and `rgym grade` scores the
window's one filing 1.0. A curl write first must be refused by the browser rule (env.yaml writes.require_browser).

Opt-in: pytest -m docker tests/integration/test_filing_tracking.py. Needs the task's layer for the `command` harness
(rgym-agent-relivegym.filing-tracking-command:dev, `rgym build --harness command --task relivegym/filing-tracking`),
rgym-grader-relivegym.filing-tracking:dev, and the two artifacts linked (`rgym debug data link relivegym-edgar-snapshot-20260916-v1 …`, `… relivegym-edgar-truth-v1 …`). The refusal is
checked only when rgym-core:dev carries src/rgym/env/browser.py (the `writes.require_browser` rule); on an older harness the test ends
skipped with that reason after the grade passes. Whatever the outcome, the run is purged at the end (`rgym debug down
--purge --force`): its containers, its volumes and its image pins.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.docker

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "tasks" / "relivegym" / "filing-tracking" / "tests" / "configs" / "scripted.yaml"
IMAGES = ("rgym-agent-relivegym.filing-tracking-command:dev", "rgym-grader-relivegym.filing-tracking:dev", "rgym-core:dev")
ARTIFACTS = ("relivegym-edgar-snapshot-20260916-v1-547d2e0ea082", "relivegym-edgar-truth-v1-99bb7e010173")
NAME = "wf-stack"


def _docker_ok(*args: str) -> bool:
    return subprocess.run(["docker", *args], capture_output=True).returncode == 0


def _rgym(runs_dir: Path, *args: str, **kw) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "rgym.driver.cli", "--runs-dir", str(runs_dir), *args], cwd=ROOT,
                          capture_output=True, text=True, **kw)


@pytest.fixture
def runs_dir(tmp_path):
    """The test's runs folder; the run in it, when there is one, is purged afterwards, ended or not."""
    yield tmp_path
    if (tmp_path / NAME).is_dir():
        down = _rgym(tmp_path, "debug", "down", NAME, "--purge", "--force", timeout=600)
        assert down.returncode == 0, down.stderr[-2000:]


def test_the_scripted_client_scores_one_and_curl_is_refused(runs_dir):
    for img in IMAGES:
        if not _docker_ok("image", "inspect", img):
            pytest.skip(f"{img} is not built")
    data_root = Path(os.environ.get("RGYM_DATA_ROOT") or "~/.cache/rgym/data").expanduser()
    for a in ARTIFACTS:
        if not (data_root / a).exists():
            pytest.skip(f"{a} is not linked under {data_root}")
    # The config names no model, so the run keeps each of the task's providers whose key is set. The program calls
    # no model: any value serves on a machine that has no key.
    env = dict(os.environ)
    for var in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY"):
        env[var] = env.get(var) or "unused"
    run = _rgym(runs_dir, "run", str(CONFIG), "--name", NAME, env=env, timeout=1800)
    assert run.returncode == 0, run.stderr[-2000:]
    ep = runs_dir / NAME
    reward = json.loads((ep / "grades" / "ck-final" / "verifier" / "reward.json").read_text())
    assert (reward["score"], reward["metrics"]["status_counts"]["ok"], reward["counts"]["events"]) == (1.0, 1, 1)
    lines = (ep / "artifacts" / "workspace" / "scripted.log").read_text().splitlines()
    saved = json.loads(next(x for x in lines if x.startswith("SAVED")).split(" ", 2)[2])
    assert saved["ok"]
    curl = json.loads(next(x for x in lines if x.startswith("CURL-POST")).split(" ", 2)[2])["status"]
    if not _docker_ok("run", "--rm", "--entrypoint", "python", "rgym-core:dev", "-c", "import rgym.env.browser"):
        pytest.skip(f"rgym-core:dev predates writes.require_browser: the curl write got {curl}; rebuild the harness")
    assert curl == 403 and reward["metrics"]["refused_writes"] == 1
