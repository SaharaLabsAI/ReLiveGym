"""Stack tests of `rgym run` in real and sim mode, the first
run's environment, and resume with the journal's restart gap.

Opt-in: pytest -m docker tests/integration/test_run.py. Needs rgym-core:dev (with git) and, for the
real-mode run, rgym-agent-codex:dev. Test 1 takes about five minutes of wall time.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.docker

CORE_IMAGE = "rgym-core:dev"
BASE_IMAGE = "rgym-agent-base:dev"
CODEX_IMAGE = "rgym-agent-codex:dev"
JOURNAL = "/var/lib/rgym/detector/journal"
APPEND = [{"exec": "printf 'time_utc,coin\\n' >> /workspace/trades.csv; sleep 2; "
                   "printf '2026-10-06T00:00:00Z,BTC\\n' >> /workspace/trades.csv"},
          {"say": "done"}]


def _jsonl(p: Path) -> list[dict]:
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()] if p.is_file() else []


def _rows(d: Path, prefix: str) -> list[dict]:
    return [r for f in sorted(d.glob(prefix + "*.jsonl")) for r in _jsonl(f)]


def _volumes(project: str) -> list[str]:
    r = subprocess.run(["docker", "volume", "ls", "-q", "--filter", f"label=com.docker.compose.project={project}"],
                       capture_output=True, text=True)
    return r.stdout.split()


def _runner(stack, exp: dict, tmp_path: Path, **kw):
    """`rgym run` of the run config `exp`, from a file, with the run's own name; the task is written back first."""
    from rgym.driver.run import Runner
    exp.write()
    config = tmp_path / f"{exp.name}.yaml"
    config.write_text(yaml.safe_dump(dict(exp), sort_keys=False))
    stack.require(CORE_IMAGE)
    stack.require(exp["agent"]["image"])
    r = Runner.start(str(config), runs_dir=stack.runs_dir, episode=exp.name, **kw)
    stack._episodes.append(r.ep)                # brought down (and purged) at teardown
    return r


def test_run_real_first_run_checkpoints_and_end(experiment, stack, tmp_path):
    """Test 1: the first run, the firing and its model call joined by process, a commit at the
    firing's end, checkpoints with the environments' tars, the end with the volumes kept, then purge."""
    script = tmp_path / "append.json"
    script.write_text(json.dumps(APPEND))
    seed = tmp_path / "seed"                    # the firing template logs to /home/agent/cron-logs
    (seed / "home/agent/cron-logs").mkdir(parents=True)
    (seed / "home/agent/cron-logs/.gitkeep").write_text("")
    exp = experiment("R", image=CODEX_IMAGE, cron=True)
    exp.world["services"]["mockllm"]["files"] = {str(script): "/etc/rgym/script.json"}
    exp.task["assets"] = {"files": [str(seed)]}
    exp.task["commitments"] = [{"id": "trades", "file": "/workspace/trades.csv"}]
    exp["agent"]["schedule"] = {"first_run": "hourly",
                                "wakes": [{"id": "hourly", "cron": "0 * * * *", "message": None}]}
    exp["checkpoints"] = {"every": "1m"}
    exp["window"] = {"end": "+4m"}
    r = _runner(stack, exp, tmp_path, poll_s=5, grace_s=30, keep_volumes=True)     # as `rgym run --keep-volumes`
    ep = r.ep
    assert json.loads((ep.dir / "first_run.json").read_text())["state"] == "started"
    assert r.run() == 0

    end = json.loads((ep.dir / "end.json").read_text())
    assert end["checkpoint"] == "ck-final" and end["checkpoint_ok"], end
    cks = [c["id"] for c in _jsonl(ep.dir / "checkpoints.jsonl")]
    assert len(cks) >= 2 and cks[-1] == "ck-final"
    final = json.loads((ep.dir / "checkpoints/ck-final/checkpoint.json").read_text())
    assert set(final["envs"]) == {"echo", "web"} and all("sha256" in v for v in final["envs"].values())
    assert final["journal"]["workspace"]["commit"]

    art = ep.dir / "artifacts" / "detector"
    firings = _jsonl(art / "process" / "firings.jsonl")
    first = next(f for f in firings if f["ev"] == "firing_start")
    assert first["trigger"] == "exec"
    assert any(f["ev"] == "firing_end" and f["firing"] == first["firing"] for f in firings)
    commits = _jsonl(art / "journal" / "commits.jsonl")
    # the firing's end is committed, alone or coalesced into the next commit (commits are at most one per 60 s)
    assert any(c["reason"] == "firing_end" or first["firing"] in (c.get("firings") or []) for c in commits)
    lines = [x for x in _jsonl(art / "journal" / "lines.jsonl") if x.get("ev") == "line"]
    assert [x["line"] for x in lines][-1] == "2026-10-06T00:00:00Z,BTC"

    ledger = [json.loads(line) for f in sorted((ep.dir / "artifacts" / "ledger").glob("ledger*.jsonl"))
              for line in f.read_text().splitlines() if line.strip()]
    calls = [x for x in ledger if x.get("ev") == "http" and x.get("host") == "api.openai.com"]
    assert calls and all(x.get("client", {}).get("conn") for x in calls)
    conns = {c["conn"]: c for c in _rows(art / "process", "conns-")}
    joined = [conns.get(x["client"]["conn"]) for x in calls]
    # every call, the CLI's first one included (made before any sample saw its firing)
    assert all(c and c.get("firing") for c in joined), joined
    assert any(c.get("firing") == first["firing"] for c in joined)

    assert _volumes(ep.project), "the end keeps the volumes of a run started with --keep-volumes"
    ep.down(purge=True)                         # allowed: end.json exists
    assert not _volumes(ep.project)
    assert [x["ev"] for x in _jsonl(ep.dir / "infra.jsonl")][:4] == ["create", "up", "first_run", "attach"]


def test_run_sim_checkpoints_at_their_exact_times(experiment, stack, tmp_path):
    """Test 2: sim, held at each checkpoint's time; the window end in seconds of wall time."""
    exp = experiment("T")                       # 09:00 to 12:00 on the page
    exp["checkpoints"] = {"every": "1h"}
    r = _runner(stack, exp, tmp_path, poll_s=5, grace_s=5)
    t0 = time.monotonic()
    assert r.run() == 0
    assert time.monotonic() - t0 < 120
    rows = _jsonl(r.ep.dir / "checkpoints.jsonl")
    assert [(c["sched_iso"], c["t_iso"][:19]) for c in rows if c["kind"] == "scheduled"] == [
        ("2026-04-01T10:00:00Z", "2026-04-01T10:00:00"), ("2026-04-01T11:00:00Z", "2026-04-01T11:00:00")]
    assert rows[-1]["id"] == "ck-final" and (r.ep.dir / "end.json").is_file()


def test_a_cron_slot_at_the_window_end_fires_and_the_next_does_not(experiment, episode):
    """The end instant belongs to the run: a cron job scheduled at the window's end runs, under the end hold in
    sim, before cron is stopped; the next minute's job never does. Two earlier runs had scheduled their close-out
    at the stated end and lost it."""
    from rgym.driver.run import Runner
    from rgym.harness import codex
    exp = experiment("T", cron=True)
    exp["window"]["end"] = "2026-04-01T09:03:00Z"
    exp.task["commitments"] = [{"id": "endslot", "file": "/workspace/endslot"}]
    ep = episode(exp)                           # held by `boot` at 09:00: the crontab goes in before time runs
    tab = "\n".join((*codex.CRONTAB_HEADER,
                     "3 9 * * * date -u >> /workspace/endslot",
                     "4 9 * * * echo AFTER >> /workspace/endslot")) + "\n"
    r = ep.exec(["crontab", "-"], stdin=tab, user="agent", hold=False, timeout_s=30)
    assert r.exit_code == 0, r.stderr
    runner = Runner(ep, poll_s=5, grace_s=5)
    assert runner.run() == 0
    end = json.loads((ep.dir / "end.json").read_text())
    assert end["cron_stopped"]
    jumps = [(r["v_realtime_iso"][11:19], r["target"]) for r in _jsonl(ep.dir / "artifacts" / "clock" / "clock.jsonl")
             if r.get("ev") == "jump"]
    # cron is woken at :01 of the end minute, then time reaches the cap (end + slack) and holds
    assert jumps[-2:] == [("09:03:01", "waiter"), ("09:03:05", "window_end")], jumps
    lines = [x["line"] for x in _jsonl(ep.dir / "artifacts" / "detector" / "journal" / "lines.jsonl")
             if x.get("ev") == "line" and x.get("file", "").endswith("endslot")]
    assert len(lines) == 1 and "09:03:01" in lines[0], lines   # the end slot ran; the 09:04 slot never


def test_first_run_environment_is_a_cron_jobs(experiment, episode):
    """Test 3: the variable names of a cron job and of the first run's command line are the same."""
    from rgym.harness import codex, cron
    ep = episode(experiment("R", cron=True))
    tab = "\n".join((*codex.CRONTAB_HEADER, "* * * * * env > /tmp/cronenv")) + "\n"
    ep.exec(["crontab", "-"], stdin=tab, user="agent", hold=False, timeout_s=30)
    argv = cron.job_argv("env > /tmp/firstenv", codex.CRONTAB_HEADER)
    r = ep._compose.run("exec", "-d", "-T", "-u", "agent", "-w", "/workspace", "main", *argv, timeout=60)
    assert r.returncode == 0, r.stderr

    def names(path):
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            res = ep.exec(["cat", path], user="root", hold=False, timeout_s=30)
            if res.exit_code == 0 and res.stdout.strip():
                return {line.split("=", 1)[0] for line in res.stdout.splitlines() if "=" in line}
            time.sleep(3)
        pytest.fail(f"{path} never appeared")
    ignore = {"PWD", "SHLVL", "_", "OLDPWD"}
    assert names("/tmp/firstenv") - ignore == names("/tmp/cronenv") - ignore


def test_resume_keeps_volumes_and_the_journal_shows_the_gap(experiment, episode):
    """Test 4: a line written while the detector was stopped carries `after` from before the stop;
    down then resume keeps the workspace and continues the ledger."""
    exp = experiment("R")
    exp.task["commitments"] = [{"id": "trades", "file": "/workspace/trades.csv"}]
    ep = episode(exp)
    ep.exec("printf 'h\\na\\n' >> /workspace/trades.csv", hold=False, timeout_s=30)
    time.sleep(7)                               # the journal sees it (inotify; 5 s rescan at worst)
    stopped = time.time_ns()                    # real mode: the journal's times are on this clock
    ep._compose.run("stop", "detector", timeout=60)
    # not ep.exec: its launch sequence asks the detector for /ps
    r = ep._compose.run("exec", "-T", "-u", "agent", "main", "sh", "-c", "printf 'b\\n' >> /workspace/trades.csv",
                        timeout=60)
    assert r.returncode == 0, r.stderr
    ep._compose.run("start", "detector", timeout=60)
    deadline = time.monotonic() + 60
    rows = []
    while time.monotonic() < deadline:
        try:
            rows = [json.loads(x) for x in ep._harness_cat("detector", f"{JOURNAL}/lines.jsonl").decode().splitlines()]
        except Exception:
            rows = []
        if any(x.get("line") == "b" for x in rows):
            break
        time.sleep(2)
    a = next(x for x in rows if x.get("line") == "a")
    b = next(x for x in rows if x.get("line") == "b")
    # `after` is the start of the last read without the line: the read that found `a`, or one more read a tenth
    # of a second later, which finds nothing new, when the inotify events of that write came in two batches.
    # Either way it is from before the detector was stopped, and the gap of the stopped detector lies between it
    # and `t`
    assert b["after"] is not None and b["after"] <= a["t"] + 1_000_000_000 and a["t"] < b["t"]
    assert b["after"] < stopped < b["t"] and b["t"] - b["after"] > 2_000_000_000

    seq = ep.clock.gate_flush()["seq"]
    ep.down()                                   # volumes kept
    ep.resume()
    assert ep.exec(["cat", "/workspace/trades.csv"], hold=False, timeout_s=30).stdout == "h\na\nb\n"
    assert ep.clock.gate_flush()["seq"] >= seq
    assert "resume" in [json.loads(x)["ev"] for x in (ep.dir / "infra.jsonl").read_text().splitlines()]
