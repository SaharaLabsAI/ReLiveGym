"""Stack test of declared wakes: two wakes on the mock model, the
first run firing one and the crontab line the other, each with its own effort and message.

Opt-in: pytest -m docker tests/integration/test_wakes.py. Needs rgym-core:dev and rgym-agent-codex:dev
built with the boot of this change. The mock answers under a catalog slug (gpt-6-luna), for which
Codex sends `reasoning.effort`; the script is one message, so no tool protocol is involved.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.docker

CODEX_IMAGE = "rgym-agent-codex:dev"
MODEL = "gpt-6-luna"


def _wait_turns(ep, n: int, timeout_s: float = 240) -> None:
    """Until the cron log holds n finished turns (the firing template appends `codex exec --json`)."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        r = ep.exec(["cat", "/home/agent/cron-logs/codex.jsonl"], user="root", hold=False, timeout_s=30)
        if r.stdout.count('"turn.completed"') + r.stdout.count('"turn.failed"') >= n:
            return
        time.sleep(3)
    pytest.fail(f"fewer than {n} finished turns in the cron log")


def _efforts(ep, since: int) -> tuple[int, set]:
    rows = [r for r in ep.ledger(since) if r.get("ev") == "http" and r.get("host") == "api.openai.com"
            and r.get("llm")]                   # not the WebSocket upgrade the gate answers 426
    return (max((r.get("seq", since) for r in rows), default=since),
            {((r.get("llm") or {}).get("model"), (r.get("llm") or {}).get("reasoning_effort")) for r in rows})


def test_two_wakes_fire_with_their_own_effort_and_message(experiment, episode, tmp_path):
    from rgym.harness import codex, cron
    script = tmp_path / "say.json"
    script.write_text(json.dumps([{"say": "done"}]))
    seed = tmp_path / "seed"                    # the firing template logs to /home/agent/cron-logs
    (seed / "home/agent/cron-logs").mkdir(parents=True)
    (seed / "home/agent/cron-logs/.gitkeep").write_text("")
    (tmp_path / "setup.md").write_text("Marker WAKE-SETUP-1: set things up.\n")
    (tmp_path / "hourly.md").write_text("Marker WAKE-HOURLY-1: review, 100% of it.\n")
    exp = experiment("R", image=CODEX_IMAGE, cron=True)
    world = exp.world
    world["services"]["mockllm"]["files"] = {str(script): "/etc/rgym/script.json"}
    world["services"]["mockllm"]["env"]["RGYM_MOCK_MODEL"] = MODEL
    world["providers"]["mock"]["prices"][MODEL] = {"input": 0.1, "cached_input": 0.01, "output": 0.5}
    exp.task["assets"] = {"files": [str(seed)],
                          "wake_messages": {"setup": str(tmp_path / "setup.md"), "hourly": str(tmp_path / "hourly.md")}}
    exp["agent"].update(model=MODEL, effort="medium")
    exp["agent"]["schedule"] = {"first_run": "setup",
                                "wakes": [{"id": "setup", "limit": "5m"},          # no keys: an empty profile file
                                          {"id": "hourly", "cron": "0 * * * *", "effort": "low"}]}
    ep = episode(exp)

    # the seeded files are the agent's, 0600 in 0700 directories
    r = ep.exec(["stat", "-c", "%n %U %a %F", "/home/agent/.codex", "/home/agent/.codex/config.toml",
                 "/home/agent/.codex/setup.config.toml", "/home/agent/wakes", "/home/agent/wakes/hourly.md"],
                user="root", hold=False, timeout_s=30)
    assert [line.split(None, 3)[1:] for line in r.stdout.splitlines()] == [
        ["agent", "700", "directory"], ["agent", "600", "regular file"], ["agent", "600", "regular file"],
        ["agent", "700", "directory"], ["agent", "600", "regular file"]], r.stdout
    tab = ep.exec(["crontab", "-l"], user="agent", hold=False, timeout_s=30).stdout
    sched = [line for line in tab.splitlines() if line and not line.startswith("#") and "=" not in line.split()[0]]
    assert len(sched) == 1 and " -p hourly " in sched[0]

    rec = ep.first_run()                        # the setup wake
    assert (rec["state"], rec["wake"]) == ("started", "setup")
    _wait_turns(ep, 1)
    seq, setup = _efforts(ep, 0)
    assert setup == {(MODEL, "medium")}, setup     # the agent's, through the empty profile file

    # the hourly line, run as cron would (cron turns `\%` into `%`), synchronously
    line = sched[0].split(" ", 5)[5].replace("\\%", "%")
    argv = cron.job_argv(line, codex.CRONTAB_HEADER)
    res = ep._compose.run("exec", "-T", "-u", "agent", "-w", "/workspace", "main", *argv, timeout=240)
    assert res.returncode == 0, res.stderr
    _wait_turns(ep, 2)
    _, hourly = _efforts(ep, seq)
    assert hourly == {(MODEL, "low")}, hourly

    # each wake's message reached its session's prompt, `%` included (Codex's own rollouts)
    for marker in ("WAKE-SETUP-1: set things up.", "WAKE-HOURLY-1: review, 100% of it."):
        found = ep.exec(["grep", "-rlF", marker, "/home/agent/.codex/sessions"], user="root", hold=False,
                        timeout_s=30)
        assert found.exit_code == 0 and found.stdout.strip(), marker
