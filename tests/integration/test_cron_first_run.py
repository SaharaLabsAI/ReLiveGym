"""Stack test: a crontab line the agent adds in the episode's first virtual second, in sim mode, fires on the
virtual clock. A first run's model calls freeze the clock, so
an agent's `crontab -` in its first run lands in the same virtual second as cron's start at boot; cron must still
load it. The line is added here by exec while `boot` holds the clock at the window's start (the mock model's tools
vary with the Codex build; the second is what matters), then the first run only answers. Both ways a run starts:
with no crontab until the agent writes one (`none`), and with a crontab installed at boot (`seeded`, the setup in
which an agent's line was once seen never to fire; a crontab is installed only when the schedule has a line, so
the run config brings one that never fires inside the window).

Opt-in: pytest -m docker tests/integration/test_cron_first_run.py. Needs rgym-core:dev and rgym-agent-codex:dev.
"""

from __future__ import annotations

import json
import time

import pytest

pytestmark = pytest.mark.docker

CODEX_IMAGE = "rgym-agent-codex:dev"
MODEL = "gpt-6-luna"
ADD = ("(crontab -l 2>/dev/null; echo '*/5 * * * * date -u +\\%H:\\%M >> /workspace/cron.out') | crontab - && "
       "date -u +%s.%N > /workspace/added.txt")
STAT = ("date -u +%s.%N; stat -c '%n %Y %y' /var/spool/cron/crontabs /var/spool/cron/crontabs/agent /etc/crontab "
        "/etc/cron.d 2>&1; crontab -u agent -l 2>&1 | tail -2; cat /workspace/added.txt 2>&1")


def _turns(ep) -> int:
    r = ep.exec(["cat", "/home/agent/cron-logs/codex.jsonl"], user="root", hold=False, timeout_s=30)
    return r.stdout.count('"turn.completed"') + r.stdout.count('"turn.failed"')


@pytest.mark.parametrize("crontab", ["none", "seeded"])
def test_a_line_added_in_the_first_run_fires(experiment, episode, tmp_path, crontab):
    script = tmp_path / "add.json"                 # the first run adds the line, then finishes
    script.write_text(json.dumps([{"say": "done"}]))
    seed = tmp_path / "seed"                       # the firing template logs to /home/agent/cron-logs
    (seed / "home/agent/cron-logs").mkdir(parents=True)
    (seed / "home/agent/cron-logs/.gitkeep").write_text("")
    (tmp_path / "start.md").write_text("This is the first run of the task in your instructions.\n")
    exp = experiment("T", image=CODEX_IMAGE, cron=True)
    world = exp.world
    world["services"]["mockllm"]["files"] = {str(script): "/etc/rgym/script.json"}
    world["services"]["mockllm"]["env"]["RGYM_MOCK_MODEL"] = MODEL
    world["providers"]["mock"]["prices"][MODEL] = {"input": 0.1, "cached_input": 0.01, "output": 0.5}
    exp.task["assets"] = {"files": [str(seed)], "wake_messages": {"start": str(tmp_path / "start.md")}}
    exp["agent"].update(model=MODEL, effort="medium")
    exp["agent"]["schedule"] = {"first_run": "start", "wakes": [{"id": "start", "limit": "30m", "message": "start"}]}
    if crontab == "seeded":
        exp["agent"]["schedule"]["crontab"] = ["0 0 1 1 * true"]
    ep = episode(exp)

    add = ep.exec(["sh", "-c", ADD], user="agent", hold=False, timeout_s=30)    # at the start, as boot holds
    assert add.exit_code == 0, add
    rec = ep.first_run()
    assert rec["state"] == "started", rec
    deadline = time.monotonic() + 240
    while _turns(ep) < 1 and time.monotonic() < deadline:
        time.sleep(3)
    assert _turns(ep) >= 1
    before = ep.exec(["sh", "-c", STAT], user="root", hold=False, timeout_s=30).stdout

    ep.exec("sleep 960")                           # 16 virtual minutes: three or four slots
    out = ep.exec(["cat", "/workspace/cron.out"], user="root", hold=False, timeout_s=30)
    after = ep.exec(["sh", "-c", STAT], user="root", hold=False, timeout_s=30).stdout
    slots = out.stdout.split()
    assert len(slots) >= 3 and all(t[-1] in "05" for t in slots), (
        f"crontab={crontab}: cron.out {out.stdout!r} {out.stderr!r}\n-- after the first run:\n{before}\n"
        f"-- 16 virtual min later:\n{after}")
