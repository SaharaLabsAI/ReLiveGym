"""Stack test of a run with several sessions, on the mock model: cron running with no crontab, two first runs at
once, each in its own directory with its own instruction, and a crontab line the agent adds later firing.

Opt-in: pytest -m docker tests/integration/test_workdir_sessions.py. Needs rgym-core:dev and rgym-agent-codex:dev built
from this tree (boot seeds the workdirs and the wakes' instructions).
"""

from __future__ import annotations

import json
import time

import pytest

pytestmark = pytest.mark.docker

CODEX_IMAGE = "rgym-agent-codex:dev"
MODEL = "gpt-6-luna"
DIRS = ("/workspace/markets/m1", "/workspace/markets/m2")


def _turns(ep) -> int:
    r = ep.exec(["cat", "/home/agent/cron-logs/codex.jsonl"], user="root", hold=False, timeout_s=30)
    return r.stdout.count('"turn.completed"') + r.stdout.count('"turn.failed"')


def test_no_crontab_two_first_runs_in_their_workdirs_and_an_agent_line_fires(experiment, episode, tmp_path):
    script = tmp_path / "pwd.json"              # each first run: write where it runs, then finish
    script.write_text(json.dumps([{"exec": "pwd > here.txt && head -1 AGENTS.md >> here.txt"}, {"say": "done"}]))
    seed = tmp_path / "seed"                    # the firing template logs to /home/agent/cron-logs
    (seed / "home/agent/cron-logs").mkdir(parents=True)
    (seed / "home/agent/cron-logs/.gitkeep").write_text("")
    (tmp_path / "start.md").write_text("This is the first run of the task in your instructions.\n")
    for m in ("m1", "m2"):
        (tmp_path / f"{m}.md").write_text(f"Agent {m} works in {{{{workdir}}}}; runs start with {{{{run}}}}.\n")
    exp = experiment("R", image=CODEX_IMAGE, cron=True)
    world = exp.world
    world["services"]["mockllm"]["files"] = {str(script): "/etc/rgym/script.json"}
    world["services"]["mockllm"]["env"]["RGYM_MOCK_MODEL"] = MODEL
    world["providers"]["mock"]["prices"][MODEL] = {"input": 0.1, "cached_input": 0.01, "output": 0.5}
    exp.task["assets"] = {"files": [str(seed)], "wake_messages": {"start": str(tmp_path / "start.md")}}
    exp["agent"].update(model=MODEL, effort="medium")
    exp["agent"]["schedule"] = {"first_run": ["m1", "m2"],
                                "wakes": [{"id": m, "limit": "30m", "message": "start", "workdir": d,
                                           "instruction": str(tmp_path / f"{m}.md")} for m, d in zip(("m1", "m2"), DIRS)]}
    ep = episode(exp)

    # cron runs, but the agent has no crontab; each workdir holds its own rendered instruction, /workspace none
    tab = ep.exec(["crontab", "-l"], user="agent", hold=False, timeout_s=30)
    assert tab.exit_code != 0 and "no crontab" in (tab.stdout + tab.stderr).lower(), tab
    assert ep.exec(["pgrep", "-x", "cron"], user="root", hold=False, timeout_s=30).exit_code == 0
    for m, d in zip(("m1", "m2"), DIRS):
        r = ep.exec(["sh", "-c", f"stat -c '%U' {d}/AGENTS.md && cat {d}/AGENTS.md"], user="root", hold=False,
                    timeout_s=30)
        assert r.stdout.startswith("agent\n") and f"Agent {m} works in {d}; runs start with /usr/local/bin/codex" \
            in r.stdout, r.stdout
    assert ep.exec(["test", "-e", "/workspace/AGENTS.md"], user="root", hold=False, timeout_s=30).exit_code != 0

    # both first runs start at once and each runs in its own directory, reading its own instruction
    rec = ep.first_run()
    assert rec["state"] == "started" and [r["wake"] for r in rec["runs"]] == ["m1", "m2"], rec
    deadline = time.monotonic() + 240
    while _turns(ep) < 2 and time.monotonic() < deadline:
        time.sleep(3)
    assert _turns(ep) >= 2
    for m, d in zip(("m1", "m2"), DIRS):
        here = ep.exec(["cat", f"{d}/here.txt"], user="root", hold=False, timeout_s=30).stdout.splitlines()
        assert here[:2] == [d, f"Agent {m} works in {d}; runs start with "
                               f"/usr/local/bin/codex exec --skip-git-repo-check "
                               f"--dangerously-bypass-approvals-and-sandbox."], here

    # a line the agent adds, as the how-to says, fires on the virtual clock
    add = ("flock /home/agent/.crontab.lock sh -c "
           "'(crontab -l 2>/dev/null; echo \"*/5 * * * * date -u +\\%H:\\%M >> /workspace/cron.out\") | crontab -'")
    assert ep.exec(["sh", "-c", add], user="agent", hold=False, timeout_s=30).exit_code == 0
    ep.exec("sleep 960")                        # 16 virtual minutes: three or four slots
    out = ep.exec(["cat", "/workspace/cron.out"], user="root", hold=False, timeout_s=30).stdout.split()
    assert len(out) >= 3 and all(t[-1] in "05" for t in out), out
