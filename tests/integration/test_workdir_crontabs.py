"""Stack test: `agent.schedule.workdir_crontabs: true`, in sim mode. Two
sessions in their own workdirs each keep a `crontab` file; boot's crontab-merge installs them together as the agent's
crontab, and both fire on the virtual clock. The agent cannot use the crontab command; a line cron could not read
and a NAME=value line are skipped and named in that directory's crontab.status; and when one session breaks its file,
only its own lines stop (with one shared crontab, a session's clean-up wiped every other session's
lines).

Opt-in: pytest -m docker tests/integration/test_workdir_crontabs.py. Needs rgym-core:dev and an
rgym-agent-codex:dev built with crontab-merge.
"""

from __future__ import annotations

import json
import time

import pytest

pytestmark = pytest.mark.docker

CODEX_IMAGE = "rgym-agent-codex:dev"
MODEL = "gpt-6-luna"
A, B = "/workspace/markets/a", "/workspace/markets/b"
LINE = "*/5 * * * * date -u +\\%H:\\%M >> {d}/cron.out"


def _write(ep, path: str, text: str) -> None:
    r = ep.exec(["sh", "-c", f"cat > {path} <<'EOF'\n{text}EOF\n"], user="agent", hold=False, timeout_s=30)
    assert r.exit_code == 0, r


def _read(ep, path: str) -> str:
    return ep.exec(["cat", path], user="root", hold=False, timeout_s=30).stdout


def _turns(ep) -> int:
    out = _read(ep, "/home/agent/cron-logs/codex.jsonl")
    return out.count('"turn.completed"') + out.count('"turn.failed"')


def test_each_workdir_keeps_its_own_crontab(experiment, episode, tmp_path):
    script = tmp_path / "say.json"
    script.write_text(json.dumps([{"say": "done"}]))
    seed = tmp_path / "seed"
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
    exp["agent"]["schedule"] = {"workdir_crontabs": True, "first_run": ["a", "b"], "wakes": [
        {"id": "a", "limit": "30m", "message": "start", "workdir": A},
        {"id": "b", "limit": "30m", "message": "start", "workdir": B}]}
    ep = episode(exp)

    # through a shell, as the CLIs run their commands (a bare `docker exec -u agent crontab` still holds the
    # exec's capabilities when the binary is opened)
    denied = ep.exec(["bash", "-lc", "crontab -l"], user="agent", hold=False, timeout_s=30)
    assert denied.exit_code != 0 and "Permission denied" in denied.stdout + denied.stderr, denied
    _write(ep, f"{A}/crontab", LINE.format(d=A) + "\n")
    _write(ep, f"{B}/crontab", LINE.format(d=B) + "\nSHELL=/bin/bash\n61 * * * * echo never\n")
    rec = ep.first_run()
    assert rec["state"] == "started", rec
    deadline = time.monotonic() + 240
    while _turns(ep) < 2 and time.monotonic() < deadline:
        time.sleep(3)

    ep.exec("sleep 960")                           # 16 virtual minutes: three or four slots each
    table = ep.exec(["crontab", "-u", "agent", "-l"], user="root", hold=False, timeout_s=30).stdout
    log = _read(ep, "/var/log/crontab-merge.log")
    a_slots, b_slots = _read(ep, f"{A}/cron.out").split(), _read(ep, f"{B}/cron.out").split()
    ctx = f"table:\n{table}\nmerge log:\n{log}"
    assert len(a_slots) >= 3 and all(t[-1] in "05" for t in a_slots), (a_slots, ctx)
    assert len(b_slots) >= 3 and all(t[-1] in "05" for t in b_slots), (b_slots, ctx)
    status = _read(ep, f"{B}/crontab.status")
    assert "1 line(s) of this file installed" in status and "line 2:" in status and "line 3:" in status, status
    assert f"# {A}/crontab" in table and f"# {B}/crontab" in table and "SHELL" not in table, table

    _write(ep, f"{A}/crontab", "this is not a crontab line\n")      # a breaks its own file
    ep.exec("sleep 600")
    a_after, b_after = _read(ep, f"{A}/cron.out").split(), _read(ep, f"{B}/cron.out").split()
    assert len(b_after) >= len(b_slots) + 2, (b_after, ctx)
    assert len(a_after) <= len(a_slots) + 1, (a_after, ctx)       # at most a slot that was due as it broke
    assert "line 1:" in _read(ep, f"{A}/crontab.status")
