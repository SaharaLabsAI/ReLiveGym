"""Stack tests of the OpenCode harness: OpenCode 2.0.32 through the
gate against `mockllm`, on the smoke task's provider that answers openrouter.ai (Chat Completions,
RGYM_MOCK_CLI=opencode; the conftest's experiment(harness="opencode")).

Opt-in, one test at a time: pytest -m docker tests/integration/test_opencode_stack.py -k <name>. Needs
rgym-core:dev with this tree's mock (`rgym build --only core`) and rgym-agent-opencode:dev (`rgym build --harness
opencode`). Every model call costs 100 input and 10 output tokens at the rgym-mock price, as in test_codex.py.

OpenCode asks for a session title as well, with the run's model (the harness seeds `agents.title.model`), which
the mock answers without moving its script (a request without tools). Every call must reach the mock: the gate
refuses nothing.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.docker

PROMPT = "run the task"
USD_PER_CALL = (100 * 1.0 + 10 * 10.0) / 10 ** 6
MARKER = "WAKE-SETUP-OC: set things up, 100% of it."        # `%` is special in crontab lines, not in the prompt
STEPS = [{"shell": "date -u +%s"}, {"write": {"path": "/workspace/oc.md", "text": "alpha"}}, {"say": "done"}]


def _jsonl(p: Path) -> list[dict]:
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()] if p.is_file() else []


def _model_ref(kit) -> str:
    """`-m` of a driver-run OpenCode: the run's slug under the provider of its host."""
    from rgym.harness import opencode
    return opencode.model_ref(kit.OPENCODE_MODEL, None, "openrouter.ai")


def _calls(kit, ledger: list[dict]) -> list[dict]:
    """The model calls, every one of which reached the mock (none refused, the title's included); no other
    name is looked up."""
    posts = kit.rows(ledger, ev="http", method="POST", host="openrouter.ai")
    ok = [r for r in posts if r["status"] == 200 and r["outcome"] == "ok"]
    assert ok and ok == posts, posts
    assert not kit.rows(ledger, ev="refused")
    assert {r["qname"] for r in kit.rows(ledger, ev="dns")} <= {"openrouter.ai"}
    return ok


def _efforts(calls: list[dict]) -> set:
    """The reasoning efforts the gate read off the calls' bodies: the run's, carried by the firing's -m."""
    return {(r.get("llm") or {}).get("reasoning_effort") for r in calls}


def test_a_held_run_cli_sleeps_an_hour_of_virtual_time(episode, experiment, kit):
    """Test 1: sim, a driver-held `opencode run` (the prompt on stdin) whose `shell` call runs
    `date -u +%s; sleep 3600; date -u +%s` with OpenCode's timeout off: 3,600 virtual s."""
    ep = episode(experiment("T", harness="opencode", script="sleep_date.json"))
    res = ep.run_cli(PROMPT, model=_model_ref(kit), timeout_s=900)
    assert res.exit_code == 0, res.stderr[-2000:]
    events = [json.loads(line) for line in res.stdout.splitlines() if line.strip()]
    tools = [e["part"] for e in events if e.get("type") == "tool_use"]
    assert [(t["tool"], t["state"]["status"]) for t in tools] == [("shell", "completed")], tools
    assert any(e.get("type") == "text" and e["part"].get("text") == "done" for e in events)

    ledger = list(ep.ledger())
    calls = _calls(kit, ledger)
    mock = kit.mock_posts(ep)
    assert len(mock) == len(calls) and not [r for r in mock if r["unexpected"]]
    assert all(r["auth"] == f"Bearer {kit.UPSTREAM_KEY}" and r["path"] == "/api/v1/chat/completions" for r in mock)
    assert any("shell" in r["tool_names"] for r in mock)
    llm = ep.clock.gate_stats()["llm"]["mockrouter"]
    assert llm["calls"] == len(calls) and llm["usd"] == pytest.approx(len(calls) * USD_PER_CALL, abs=1e-9)

    # time as OpenCode's shell saw it: the hour ran to its end (no 2-minute tool timeout), in virtual time
    outputs = next(r["tool_outputs"] for r in reversed(mock) if r["tool_outputs"])
    t1, t2 = kit.epoch_lines(outputs[0]["output"])
    assert 3600 <= t2 - t1 <= 3601 and kit.START_S <= t1 <= kit.START_S + 300
    print(f"opencode: an idle virtual hour took {res.wall_s:.1f} s of wall time")
    assert res.wall_s <= 600                    # measured once: 8.5 s under the shim's mini clock
    kit.jumps_are_sound(ep.clock.log())


# ------------------------------------------------------------------ the first run of a named wake

def _cron_experiment(experiment, preset: str, tmp_path: Path) -> dict:
    """One declared wake, `setup`, fired once by the first run; the script runs a shell command, writes a
    file and answers."""
    script = tmp_path / "steps.json"
    script.write_text(json.dumps(STEPS))
    seed = tmp_path / "seed"                    # the firing template logs to /home/agent/cron-logs
    (seed / "home/agent/cron-logs").mkdir(parents=True)
    (seed / "home/agent/cron-logs/.gitkeep").write_text("")
    (tmp_path / "setup.md").write_text(MARKER + "\n")
    exp = experiment(preset, harness="opencode", cron=True)
    exp.world["services"]["mockllm"]["files"] = {str(script): "/etc/rgym/script.json"}
    exp.task["assets"] = {"files": [str(seed)], "wake_messages": {"setup": str(tmp_path / "setup.md")}}
    exp.task["commitments"] = [{"id": "notes", "file": "/workspace/oc.md"}]
    exp["agent"]["schedule"] = {"first_run": "setup", "wakes": [{"id": "setup", "limit": "10m"}]}
    return exp


def _check_the_firing(art: Path, kit) -> None:
    """The record of the first run: one firing, rooted at `opencode run --agent setup` and labelled `setup`
    (the CLI's `serve --stdio` child is nested in it, never a firing of its own); every model call joined to
    it by process; OpenCode's store, collected, read by the profile's reader."""
    from rgym import harness as profiles
    from rgym.viewer.reader import validate_item
    firings = _jsonl(art / "detector" / "process" / "firings.jsonl")
    starts = [f for f in firings if f["ev"] == "firing_start"]
    assert len(starts) == 1, starts
    first = starts[0]
    assert first["trigger"] == "exec" and "serve" not in first["cmdline"], first
    assert profiles.wake_of("opencode", first["cmdline"]) == "setup", first
    assert any(f["ev"] == "firing_end" and f["firing"] == first["firing"] for f in firings)

    ledger = [row for f in sorted((art / "ledger").glob("ledger*.jsonl")) for row in _jsonl(f)]
    calls = _calls(kit, ledger)
    assert _efforts(calls) == {"low"}, calls             # the run's effort reached every call, title included
    conns = {c["conn"]: c for f in sorted((art / "detector" / "process").glob("conns-*.jsonl")) for c in _jsonl(f)}
    joined = [conns.get((r.get("client") or {}).get("conn")) for r in calls]
    assert all(c and c.get("firing") == first["firing"] for c in joined), joined

    assert (art / "opencode" / "data" / "opencode.db").is_file()
    reader = profiles.reader("opencode")
    refs = reader.sessions({"opencode/data": art / "opencode" / "data"})
    items = [it for ref in refs for it in reader.read(ref, None)[0]]
    assert refs and items and not [p for it in items for p in validate_item(it)]
    assert {"session", "prompt", "command", "file_change", "message", "model_call"} <= {it["kind"] for it in items}
    assert any(MARKER in (it.get("text") or "") for it in items if it["kind"] == "prompt")
    command = next(it for it in items if it["kind"] == "command")
    assert command["argv"] == [STEPS[0]["shell"]] and kit.epoch_lines(command["output"] or "")


def test_a_sim_first_run_of_a_named_wake(experiment, stack, kit, tmp_path):
    """Test 2: sim under `rgym run`: the first run fires the `setup` wake at the window's start, then the window
    runs to its end and the run is collected."""
    from rgym.driver.run import Runner
    exp = _cron_experiment(experiment, "T", tmp_path)
    exp.write()
    config = tmp_path / f"{exp.name}.yaml"
    config.write_text(yaml.safe_dump(dict(exp), sort_keys=False))
    stack.require(kit.CORE_IMAGE)
    stack.require(exp["agent"]["image"])
    r = Runner.start(str(config), runs_dir=stack.runs_dir, episode=exp.name, poll_s=5, grace_s=5)
    stack._episodes.append(r.ep)                # brought down (and purged) at teardown
    rec = json.loads((r.ep.dir / "first_run.json").read_text())
    assert (rec["state"], rec["wake"]) == ("started", "setup") and "--agent setup" in rec["line"]
    assert r.run() == 0
    art = r.ep.dir / "artifacts"
    _check_the_firing(art, kit)
    lines = [x for x in _jsonl(art / "detector" / "journal" / "lines.jsonl") if x.get("ev") == "line"]
    assert [x["line"] for x in lines if x.get("file", "").endswith("oc.md")] == ["alpha"]


def _wait_for_the_end(ep, timeout_s: float = 240) -> None:
    """Until the cron log holds the script's last answer and no `opencode` process is left, then two of the
    detector's samples more (RGYM_SAMPLE_S, 1 s: the firing's end is written at the first sample after it)."""
    probe = ("for p in /proc/[0-9]*; do [ \"$(cat $p/comm 2>/dev/null)\" = opencode ] && exit 3; done; "
             "cat /home/agent/cron-logs/opencode.jsonl")
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        r = ep.exec(["sh", "-c", probe], user="root", hold=False, timeout_s=30)
        lines = r.stdout.splitlines() if r.exit_code == 0 else []
        events = [json.loads(line) for line in lines if line.startswith("{")]
        if any(e.get("type") == "text" and (e.get("part") or {}).get("text") == "done" for e in events):
            time.sleep(3)
            return
        time.sleep(3)
    pytest.fail("the first run did not finish: no final answer in cron-logs/opencode.jsonl, or opencode still runs")


def test_a_real_first_run_of_a_named_wake(experiment, episode, artifacts, kit, tmp_path):
    """Test 3: real mode, the first run of the `setup` wake fired by the driver, to its end."""
    ep = episode(_cron_experiment(experiment, "R", tmp_path))
    rec = ep.first_run()
    assert (rec["state"], rec["wake"]) == ("started", "setup")
    _wait_for_the_end(ep)
    _check_the_firing(artifacts(ep), kit)
