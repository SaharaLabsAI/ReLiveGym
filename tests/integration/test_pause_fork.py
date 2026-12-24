"""Stack tests of pausing, continuing and forking.

Opt-in: pytest -m docker tests/integration/test_pause_fork.py. Needs rgym-core:dev, rgym-agent-base:dev and
rgym-agent-codex:dev built from this tree (`rgym build`, `rgym build --harness codex`).

1. A pause while a model call is with the provider: the call finishes, then the agent's container is frozen; time
   stands still; a continue lets the run finish as if nothing had happened (no call made twice, no error).
2. A model request that arrives while the gate parks waits there and goes on when let go.
3. A checkpoint, more work, then a fork from the checkpoint: the new run has the files, their times, modes,
   owners and links, the crontab, the CLI's session files, the spend and the clock as of the checkpoint; its own
   first checkpoint stores nothing again. Then the parent is taken down and resumed in place: it comes back at the
   time it stopped, with its file times.
4. A run with `clock.at_end: pause`: paused at its window end, continued to a later end by another process,
   paused there again, then ended.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

pytestmark = pytest.mark.docker

PROMPT = "run the task"
NEW_KEY = "sk-reloaded-0123456789abcdef"
USD_PER_CALL = (100 * 1.0 + 10 * 10.0) / 10 ** 6
STAT = "stat -c '%n %Y %a %u:%g %h' a.txt b.txt old.txt d d/e/f.txt big.bin hard /bin/ls; readlink link"


def _jsonl(p: Path) -> list[dict]:
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()] if p.is_file() else []


def _wait(cond, timeout_s: float, what: str):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        got = cond()
        if got:
            return got
        time.sleep(0.2)
    pytest.fail(f"timed out after {timeout_s:.0f} s waiting for {what}")


def _states(ep) -> dict:
    return {r.get("Service"): r.get("State") for r in ep._compose.ps()}


def _script(tmp_path: Path, name: str, steps: list) -> str:
    p = tmp_path / name
    p.write_text(json.dumps(steps))
    return str(p)


def test_pause_during_a_model_call_loses_nothing(experiment, episode, kit, tmp_path):
    exp = experiment("T", image=kit.CODEX_IMAGE)
    exp.world["services"]["mockllm"]["files"] = {_script(tmp_path, "think.json", [
        {"exec": "date -u +%s > /workspace/a"},
        {"exec": "date -u +%s > /workspace/b", "think_s": 8},      # this call is with the provider for 8 s
        {"say": "done"}]): "/etc/rgym/script.json"}
    ep = episode(exp)
    result: dict = {}
    th = threading.Thread(target=lambda: result.update(res=ep.run_cli(PROMPT, model="rgym-mock", timeout_s=600)))
    th.start()
    try:
        # the slow call is under way: the mock has logged its request and the gate counts it upstream
        _wait(lambda: (ep.clock.gate_stats().get("park") or {}).get("upstream") == 1 and len(kit.mock_posts(ep)) == 2,
              120, "the slow model call to be with the provider")
        rec = ep.pause(by="test")
        q = rec["quiet"]
        assert q["drained"] and q["frozen"] and q["drain_s"] > 1.0, q         # it waited for the call to finish
        assert rec["checkpoint"].startswith("ck-pause-") and rec["restorable"], rec
        st1 = ep.clock.state()
        assert "pause" in st1["holds"]
        states = _states(ep)
        assert states["main"] == "paused" and all(states[s] == "running" for s in ("clock", "gate", "detector"))
        assert len(kit.mock_posts(ep)) == 2                                  # nothing new went to the provider
        time.sleep(3)
        st2 = ep.clock.state()
        assert 0 <= st2["v_realtime_ns"] - st1["v_realtime_ns"] < 1_000_000  # held: a creep of microseconds at most
        assert th.is_alive()                                                 # the CLI is frozen, not gone
        out = ep.cont(by="test")
        assert out["continued"] and out["paused_wall_s"] >= 3
    finally:
        if ep.pause_record() is not None:
            ep.cont()
        th.join(180)
    assert not th.is_alive()
    res = result["res"]
    assert res.exit_code == 0, res.stderr[-2000:]
    events = [json.loads(line) for line in res.stdout.splitlines() if line.strip()]
    assert events[-1]["type"] == "turn.completed"
    posts = kit.mock_posts(ep)
    assert len(posts) == 3 and not [r for r in posts if r["unexpected"]]      # three calls, none made twice
    http = kit.rows(list(ep.ledger()), ev="http", method="POST", host="api.openai.com")
    assert len(http) == 3 and all(r["status"] == 200 and r["outcome"] == "ok" for r in http), http
    assert _states(ep)["main"] == "running" and "pause" not in ep.clock.state()["holds"]
    files = ep.exec(["cat", "/workspace/a", "/workspace/b"], hold=False, timeout_s=30)
    assert files.exit_code == 0 and len(files.stdout.split()) == 2
    pauses = _jsonl(ep.dir / "pauses.jsonl")
    assert len(pauses) == 1 and pauses[0]["checkpoint"] == rec["checkpoint"]
    ck = json.loads((ep.dir / "checkpoints" / rec["checkpoint"] / "checkpoint.json").read_text())
    assert ck["restore"]["ok"] and ck["restore"]["consistent"] and ck["restore"]["procs"]["agent"] >= 1


def test_a_model_request_that_arrives_while_parked_waits(experiment, episode, kit):
    ep = episode(experiment("T", image=kit.CODEX_IMAGE, script="say_ok.json"))
    assert ep.clock.gate_park(True)["on"]
    result: dict = {}
    th = threading.Thread(target=lambda: result.update(res=ep.run_cli(PROMPT, model="rgym-mock", timeout_s=300)))
    th.start()
    try:
        _wait(lambda: ep.clock.gate_stats()["park"]["parked"] == 1, 120, "the CLI's model request to be parked")
        time.sleep(2)
        park = ep.clock.gate_stats()["park"]
        assert park == {"on": True, "parked": 1, "upstream": 0} and kit.mock_posts(ep) == []
        # new model credentials while it waits, as for a key that was replaced during the pause: the gate's own
        # command, the keys on its stdin (src/rgym/gate/keys.py)
        r = ep._compose.run("exec", "-T", "gate", "python", "-m", "rgym.gate.keys",
                            input=json.dumps({"OPENAI_API_KEY": NEW_KEY, "RGYM_NOT_A_KEY": "x" * 12}).encode(),
                            timeout=60)
        assert r.returncode == 0, r.stderr
        assert json.loads(r.stdout) == {"ok": True, "updated": ["OPENAI_API_KEY"],
                                        "unknown": ["RGYM_NOT_A_KEY"]}
    finally:
        ep.clock.gate_park(False)
        th.join(180)
    assert not th.is_alive() and result["res"].exit_code == 0, result["res"].stderr[-2000:]
    rows = list(ep.ledger())
    http = kit.rows(rows, ev="http", method="POST", host="api.openai.com")
    assert len(http) == 1 and http[0]["outcome"] == "ok" and http[0]["parked_ms"] >= 2000, http
    posts = kit.mock_posts(ep)
    assert len(posts) == 1 and posts[0]["auth"] == f"Bearer {NEW_KEY}"      # it went out with the new key
    assert [r["updated"] for r in kit.rows(rows, ev="keys_reload")] == [["OPENAI_API_KEY"]]
    assert NEW_KEY not in json.dumps(rows)                                 # and the ledger never shows it


def test_fork_from_a_checkpoint_and_resume_in_place(experiment, episode, stack, kit):
    from rgym.driver import fork as fork_mod
    exp = experiment("T", image=kit.CODEX_IMAGE, cron=True, script="say_ok.json")
    ep = episode(exp)
    assert ep.run_cli(PROMPT, model="rgym-mock", timeout_s=300).exit_code == 0     # one model call: spend to carry
    setup = kit.STAMP + """
set -e
cd /workspace
echo one > a.txt; mkdir -p d/e; echo deep > d/e/f.txt; ln -s a.txt link; ln a.txt hard
chmod 640 a.txt; touch -d "2026-03-30T08:00:00Z" old.txt
dd if=/dev/zero of=big.bin bs=1M count=3 2>/dev/null
printf '0 * * * * date -u >> /workspace/ticks\\n' | crontab -
sleep 600
echo late > b.txt
stamp now
""" + STAT + "\nls ~/.codex/sessions | wc -l\n"
    r1 = ep.exec(setup, timeout_s=300)
    assert r1.exit_code == 0, r1.stderr
    spend = ep.clock.gate_stats()["llm"]["mock"]
    assert spend["calls"] == 1

    ck = ep.checkpoint(None, "manual")
    assert ck["ok"], ck["errors"]
    r = ck["restore"]
    assert r["ok"] and r["consistent"] and r["quiet"]["frozen"], r
    assert r["volumes"]["new_blobs"] > 0 and r["volumes"]["bytes"] > 3_000_000
    assert _states(ep)["main"] == "running"                                  # the quiet is over

    r2 = ep.exec("cd /workspace; echo two > a.txt; rm b.txt; echo extra > c.txt; sleep 300", timeout_s=300)
    assert r2.exit_code == 0, r2.stderr
    t_ck = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=ck["t"] // 1000)

    child = fork_mod.fork(ep.dir, at=ck["id"], end=t_ck + timedelta(hours=6), runs_dir=stack.runs_dir)
    stack._episodes.append(child)
    stack._up.add(id(child))
    st = child.clock.state()
    assert abs(st["v_realtime_ns"] - ck["t"]) < 10**9 and "boot" in st["holds"], st
    assert st.get("restored") is True
    # spend goes on from the parent's
    got = child.clock.gate_stats()["llm"]["mock"]
    assert got["calls"] == 1 and got["usd"] == pytest.approx(spend["usd"], abs=1e-9)
    r3 = child.exec(kit.STAMP + "cd /workspace\nstamp now\n" + STAT + "\nls ~/.codex/sessions | wc -l\n"
                    "echo ---; cat a.txt b.txt; ls; echo ---; crontab -l | tail -1\n", timeout_s=120)
    assert r3.exit_code == 0, r3.stderr
    head, body, tab = r3.stdout.split("---\n")
    # every file with the time, mode, owner and link count it had at the checkpoint; the session files too
    assert head.split("\n", 1)[1] == r1.stdout.split("\n", 1)[1]
    assert body.splitlines()[:2] == ["one", "late"] and "c.txt" not in body
    assert tab.strip() == "0 * * * * date -u >> /workspace/ticks"
    now = kit.stamp(head, "now")
    assert 0 <= kit.secs(ck["t"], now) < 5                                   # the child's clock: the checkpoint's
    meta = json.loads((child.dir / "episode.json").read_text())
    assert meta["parent"]["episode"] == ep.name and meta["parent"]["checkpoint"] == ck["id"]
    assert json.loads((child.dir / "first_run.json").read_text())["state"] == "inherited"
    c1 = child.checkpoint(None, "manual")
    v = c1["restore"]["volumes"]
    assert c1["restore"]["ok"] and v["new_bytes"] < 200_000, v               # the 3 MB file is its parent's

    # the parent, taken down and resumed in place: back at the time it stopped, with its file times
    before = ep.exec(kit.STAMP + "cd /workspace\nstamp now\nstat -c '%n %Y' a.txt c.txt old.txt d /bin/ls\n",
                     timeout_s=60)
    t_down = ep.clock.state()["v_realtime_ns"]
    ep.down()
    ep.resume()
    st = ep.clock.state()
    assert abs(st["v_realtime_ns"] - t_down) < 10**9 and "boot" in st["holds"] and st.get("restored") is True, st
    after = ep.exec("cd /workspace\nstat -c '%n %Y' a.txt c.txt old.txt d /bin/ls\n", timeout_s=60)
    assert after.exit_code == 0 and after.stdout == before.stdout.split("\n", 1)[1]
    assert json.loads((ep.dir / "restart.json").read_text())["state"] == "pending"


def test_a_fork_from_a_checkpoint_on_a_cron_slot_runs_that_slot(experiment, episode, stack, kit):
    """A scheduled checkpoint lands exactly on a minute, a second before cron starts that minute's jobs. A fresh
    cron takes the minute it starts in as done, so the fork's clock comes back just before the minute and lands on
    the checkpoint's time after the boot (episode.RESTART_LEAD_NS): the fork's cron runs the slot the parent's was
    about to run. A checkpoint in the minute the parent itself booted in is the other case: the parent's cron had
    skipped that slot, and so does the fork's."""
    from rgym.driver import fork as fork_mod
    from rgym.harness import codex
    exp = experiment("T", cron=True)
    ep = episode(exp)                           # held by `boot` at 09:00
    tab = "\n".join((*codex.CRONTAB_HEADER, "* * * * * date -u +\\%H:\\%M >> /workspace/ticks")) + "\n"
    assert ep.exec(["crontab", "-"], stdin=tab, user="agent", hold=False, timeout_s=30).exit_code == 0
    ck0 = ep.checkpoint(None, "manual")         # at 09:00:00, in the minute this stack booted in
    assert ck0["t_iso"] == "2026-04-01T09:00:00.000000Z" and ck0["restore"]["consistent"], ck0
    at = datetime(2026, 4, 1, 9, 5, tzinfo=timezone.utc)
    body = {"realtime_iso": "2026-04-01T09:05:00.000000Z", "timeout_s": 1.0, "hold": "ckpt", "keep": True}
    ep.clock.call("POST", "/wait_until", body)                       # as the runner waits for a checkpoint
    ep.clock.release("boot")
    _wait(lambda: ep.clock.call("POST", "/wait_until", {**body, "timeout_s": 5.0}, timeout_s=15).get("reached"),
          60, "the clock to land on 09:05:00")
    ep.clock.hold("test")                       # the parent stays at 09:05:00 after its checkpoint
    ck = ep.checkpoint(at, "scheduled", hold_held=True)
    assert ck["t_iso"] == "2026-04-01T09:05:00.000000Z" and ck["restore"]["ok"] and ck["restore"]["consistent"], ck
    before = ep._harness_cat("detector", "/workspace/ticks").decode().split()
    assert before[0] == "09:01" and before[-1] == "09:04", before    # no 09:00: a fresh cron skips its first minute;
                                                                     # the 09:05 slot has not run (cron: 09:05:01)

    child = fork_mod.fork(ep.dir, at=ck["id"], runs_dir=stack.runs_dir)
    stack._episodes.append(child)
    stack._up.add(id(child))
    st = child.clock.state()
    assert st["v_realtime_ns"] == ck["t"] and st["holds"] == ["boot"], st
    r = child.exec("sleep 90; cat /workspace/ticks", timeout_s=180)
    assert r.exit_code == 0, r.stderr
    assert r.stdout.split() == before + ["09:05", "09:06"]           # the slot at the checkpoint's minute ran

    first = fork_mod.fork(ep.dir, at=ck0["id"], runs_dir=stack.runs_dir)
    stack._episodes.append(first)
    stack._up.add(id(first))
    assert first.clock.state()["v_realtime_ns"] == ck0["t"]
    assert "land_ns" not in json.loads((first.restore_dir / "clock" / "used.state.json").read_text())
    r = first.exec("sleep 90; cat /workspace/ticks", timeout_s=180)
    assert r.exit_code == 0, r.stderr
    assert r.stdout.split() == ["09:01"]                             # as the parent: no run at 09:00


def test_pause_at_the_window_end_then_continue_to_a_later_end(experiment, episode, capsys):
    from rgym.driver import cli
    from rgym.driver.run import STOP_REQUEST, Runner
    from rgym.harness import codex
    exp = experiment("T", cron=True)
    exp["window"]["end"] = "2026-04-01T09:10:00Z"
    exp["clock"]["at_end"] = "pause"
    ep = episode(exp)                           # held by `boot` at 09:00: the crontab goes in before time runs
    # a % in a crontab line ends the command: escaped
    tab = "\n".join((*codex.CRONTAB_HEADER, "* * * * * date -u +\\%H:\\%M >> /workspace/ticks")) + "\n"
    assert ep.exec(["crontab", "-"], stdin=tab, user="agent", hold=False, timeout_s=30).exit_code == 0
    runner = Runner(ep, poll_s=2, grace_s=5, no_grade=True)
    seen: dict = {}

    def ticks() -> list[str]:                   # through the detector: nothing can be run in a frozen container
        return ep._harness_cat("detector", "/workspace/ticks").decode().split()

    def other_process():
        try:
            _wait(lambda: (ep.dir / "pause.json").is_file() and "checkpoint" in (ep.pause_record() or {})
                  and ep.pause_record().get("checkpoint"), 180, "the pause at the window end")
            seen["first"] = ep.pause_record()
            seen["state1"] = ep.clock.state()
            seen["main1"] = _states(ep)["main"]
            seen["ticks1"] = ticks()
            time.sleep(3)
            seen["ticks1b"] = ticks()
            # `rgym continue` as another process runs it: with a runner attached it leaves a request, and the runner
            # moves the end, gives the clock its next stop and lets time go
            seen["exit"] = cli.main(["--runs-dir", str(ep.dir.parent), "continue", ep.name, "--end", "+10m",
                                     "--by", "t", "--timeout", "60"])
            _wait(lambda: len(_jsonl(ep.dir / "pauses.jsonl")) == 1 and (ep.dir / "pause.json").is_file()
                  and (ep.pause_record() or {}).get("checkpoint"), 180, "the pause at the later end")
            seen["second"] = ep.pause_record()
            seen["ticks2"] = ticks()
        except BaseException as e:              # noqa: BLE001 -- reported after the runner has returned
            seen["error"] = e
        finally:
            (ep.dir / STOP_REQUEST).write_text(json.dumps({"by": "test"}))

    th = threading.Thread(target=other_process)
    th.start()
    assert runner.run() == 0
    th.join(30)
    if "error" in seen:
        raise seen["error"]
    assert seen["first"]["at_end"] and seen["first"]["t_iso"].startswith("2026-04-01T09:10:05")
    assert seen["state1"]["ended"] and {"window_end", "pause"} <= set(seen["state1"]["holds"])
    assert seen["main1"] == "paused" and seen["ticks1"] == seen["ticks1b"]   # nothing moves while paused
    assert seen["ticks1"][-1] == "09:10"
    answer = json.loads(capsys.readouterr().out)                      # +10m from the window end, not from 09:10:05
    assert seen["exit"] == 0 and answer["continued"] and answer["moved_end"]["to_iso"] == "2026-04-01T09:20:00Z"
    assert seen["second"]["t_iso"].startswith("2026-04-01T09:20:05")
    assert seen["ticks2"][-1] == "09:20" and len(seen["ticks2"]) == len(seen["ticks1"]) + 10   # cron ran on
    end = json.loads((ep.dir / "end.json").read_text())
    assert end["checkpoint"] == "ck-final" and end["checkpoint_ok"] and end["stop_request"]["by"] == "test"
    events = [x["ev"] for x in _jsonl(ep.dir / "infra.jsonl")]
    assert events.count("pause") == 2 and "extend" in events and events.count("continue") == 2   # the end thaws


def test_a_fork_that_loses_the_race_for_its_subnet_keeps_the_restored_files(experiment, episode, stack, monkeypatch):
    """Two stacks created in the same second pick the same network range, and the second `up` fails; the driver
    then takes the stack down and brings it up on another range. A fork's volumes were filled from the checkpoint
    before that first `up`: they must survive the retry (once they did not, and the fork ran on empty volumes
    with the checkpoint's clock). The fork's own checks, the environments' and the files', are what would say so."""
    import subprocess

    from rgym import manifest
    from rgym.driver import fork as fork_mod
    ep = episode(experiment("T", cron=True))
    r = ep.exec("printf 'kept\\n' > /workspace/kept.txt; mkdir -p ~/d; printf 'home\\n' > ~/d/h.txt", hold=False,
                timeout_s=30)
    assert r.exit_code == 0, r.stderr
    ck = ep.checkpoint(None, "manual")
    assert ck["restore"]["ok"] and ck["restore"]["consistent"], ck

    blocks: list[str] = []
    real_prepare = fork_mod._prepare

    def prepare_then_lose_the_subnet(child, parent, rec, restore):
        counts = real_prepare(child, parent, rec, restore)             # the volumes are filled...
        name = f"rgym-test-block-{child.project}"
        made = subprocess.run(["docker", "network", "create", "--subnet", manifest.episode_subnets(child._x)[0], name],
                              capture_output=True, timeout=60)         # ...and another stack takes the range
        assert made.returncode == 0, made.stderr
        blocks.append(name)
        return counts
    monkeypatch.setattr(fork_mod, "_prepare", prepare_then_lose_the_subnet)
    try:
        child = fork_mod.fork(ep.dir, at=ck["id"], runs_dir=stack.runs_dir)
        stack._episodes.append(child)
        stack._up.add(id(child))
        events = [json.loads(x) for x in (child.dir / "infra.jsonl").read_text().splitlines()]
        row = [e for e in events if e["ev"] == "fork"][0]
        assert row["restored"]["verified"]["differ"] == 0, row
        assert all(v["state"] == "ok" for v in row["environments"].values()), row["environments"]
        got = child.exec("cat /workspace/kept.txt ~/d/h.txt", hold=False, timeout_s=30)
        assert got.exit_code == 0 and got.stdout.split() == ["kept", "home"], (got.stdout, got.stderr)
        nets = subprocess.run(["docker", "network", "inspect", blocks[0], "-f", "{{range .IPAM.Config}}{{.Subnet}}{{end}}"],
                              capture_output=True, timeout=60).stdout.decode().strip()
        meta = json.loads((child.dir / "episode.json").read_text())
        assert nets and nets != manifest.episode_subnets(meta["subnet_x"])[0]       # it did move to another range
    finally:
        for name in blocks:
            subprocess.run(["docker", "network", "rm", name], capture_output=True, timeout=60)
