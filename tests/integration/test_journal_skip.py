"""Stack test: the journal leaves the harness's record directories out. A Codex run's RECORD_PATHS are
~/.codex/sessions and ~/cron-logs; every firing adds a transcript there or grows a log, and committing each
version cost Codex runs of the breakout news task up to 1.3 GB of home.git and 30 minutes of commits. Here a cron line
stands in for the CLI: every 10 virtual minutes it writes a session file, appends to a cron log and to a file of
the agent's own, and rewrites a database and its write-ahead log (Codex's JOURNAL_SKIP glob). The home journal
holds the agent's file and the database only; `collect` still copies the records whole.

Opt-in: pytest -m docker tests/integration/test_journal_skip.py. Needs rgym-core:dev and rgym-agent-codex:dev.
"""

from __future__ import annotations

import json
import subprocess

import pytest

pytestmark = pytest.mark.docker

CODEX_IMAGE = "rgym-agent-codex:dev"
END_ISO = "2026-04-01T11:00:00Z"                 # the window starts at 2026-04-01T09:00Z: 12 slots


def test_record_directories_stay_out_of_the_home_journal(experiment, episode, stack):
    from rgym.driver.run import Runner
    from rgym.harness import codex
    exp = experiment("T", image=CODEX_IMAGE, cron=True)
    exp["window"]["end"] = END_ISO
    ep = episode(exp)
    line = ("*/10 * * * * mkdir -p /home/agent/.codex/sessions /home/agent/cron-logs"
            " && date +\\%s > /home/agent/.codex/sessions/s-$(date +\\%H\\%M).jsonl"
            " && echo run >> /home/agent/cron-logs/runs.log && date +\\%H:\\%M >> /home/agent/notes.txt"
            " && date +\\%s > /home/agent/.codex/state_9.sqlite && date +\\%s > /home/agent/.codex/state_9.sqlite-wal")
    r = ep.exec(["crontab", "-"], stdin="\n".join((*codex.CRONTAB_HEADER, line)) + "\n", user="agent", hold=False,
                timeout_s=30)
    assert r.exit_code == 0, r.stderr
    assert Runner(ep, grace_s=5, poll_s=2).run() == 0
    stack._collected[id(ep)] = ep.dir / "artifacts"       # the end procedure collected; the stack is down
    art = ep.dir / "artifacts"

    repo = art / "detector" / "journal" / "home.git"
    names = subprocess.run(["git", f"--git-dir={repo}", "ls-tree", "-r", "--name-only", "HEAD"],
                           capture_output=True, text=True, check=True).stdout.split()
    assert {"notes.txt", ".codex/state_9.sqlite"} <= set(names), names
    assert not any(n.startswith((".codex/sessions/", "cron-logs/")) or n.endswith("-wal") for n in names), names
    rows = [json.loads(x) for x in (art / "detector" / "journal" / "commits.jsonl").read_text().splitlines()]
    assert rows[0]["reason"] == "start" and rows[0]["skip"] == {"home": [
        ".codex/*.sqlite-shm", ".codex/*.sqlite-wal", ".codex/sessions", ".codex/thread_history_*.sqlite",
        "cron-logs"]}, rows[0]

    slots = len((art / "cron-logs" / "runs.log").read_text().split())
    assert slots >= 10, slots
    assert len(list((art / "codex" / "sessions").glob("s-*.jsonl"))) == slots    # collected whole
