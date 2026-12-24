"""check.py reads the record of the run's harness, named by the run's run.yaml: for OpenCode the
cron log cron-logs/opencode.jsonl and the sessions of artifacts/opencode/data through the harness's viewer
reader, on the captures of tests/unit/viewer/fixtures/opencode_run (a firing with a sub-agent, and a `watch`
firing with a 15 s shell sleep), with the run.yaml, the detector's firings and the ledger written here. Codex's
verdicts are the ones of the check before OpenCode was added (a run's report is unchanged; compared by hand on
real runs)."""
import importlib.util
import json
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
FIXTURE = ROOT / "tests" / "unit" / "viewer" / "fixtures" / "opencode_run"
ROOT_SESSION, CHILD, WATCH = ("ses_eacfed2a4ffeTduNIsvbwsM2Jn", "ses_eacfeb824ffearBBGRFprxNnwS",
                              "ses_eacfea1a3ffeZH1CUS9DBP9Vej")


@pytest.fixture(scope="module")
def check():
    spec = importlib.util.spec_from_file_location("probe_time_check", ROOT / "tasks/probes/time/check.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def _run(tmp_path: Path) -> Path:
    """The fixture's run directory plus its run.yaml (an OpenCode run with a `watch` wake), two firings (the first
    unnamed, the second `--agent watch`) and their model calls: the first firing's mostly from its sub-agent,
    joined by OpenCode's session header."""
    run = tmp_path / "run"
    shutil.copytree(FIXTURE, run)
    (run / "run.yaml").write_text(
        "schema: rgym/run/v1\nname: oc-viewer-fixture\nvariant: sleeps\nmode: sim\n"
        "window: {start: '2026-03-01T00:00:00Z', end: '2026-03-01T07:00:00Z'}\n"
        "agent:\n  harness: opencode\n  model: openai/gpt-5.6-luna\n  effort: low\n"
        "  schedule:\n    first_run: []\n    wakes:\n    - {id: watch, cron: 5 6 * * *}\n")
    argv = ["opencode", "run", "--standalone", "--auto", "--format", "json"]
    _jsonl(run / "artifacts/detector/process/firings.jsonl", [
        {"ev": "firing_start", "firing": "f-1", "trigger": "exec", "t": 1, "cmdline": argv, "pid": 10},
        {"ev": "firing_end", "firing": "f-1", "t": 2, "dur_s": 12.0},
        {"ev": "firing_start", "firing": "f-2", "trigger": "cron", "t": 3, "cmdline": [*argv, "--agent", "watch"],
         "pid": 20},
        {"ev": "firing_end", "firing": "f-2", "t": 4, "dur_s": 18.0}])
    _jsonl(run / "artifacts/detector/process/conns-1.jsonl", [{"conn": "c1", "firing": "f-1"},
                                                              {"conn": "c2", "firing": "f-2"}])
    calls = [("c1", ROOT_SESSION), ("c1", CHILD), ("c1", CHILD), ("c2", WATCH)]
    _jsonl(run / "artifacts/ledger/ledger-0.jsonl", [
        {"seq": i, "ev": "http", "kind": "llm", "llm": {"usd": 0.001, "model": "openai/gpt-5.6-luna"},
         "client": {"conn": conn}, "req_headers": [["X-OpenCode-Session-Id", sid]], "outcome": "ok", "status": 200}
        for i, (conn, sid) in enumerate(calls)])
    return run


def test_opencode_firings_are_joined_to_their_sessions(check, tmp_path):
    rep = check.check(_run(tmp_path))
    f1, f2 = rep["firings"]
    assert rep["run"]["harness"] == "opencode" and (f1["wake"], f2["wake"]) == (None, "watch")
    assert (f1["session"], f2["session"]) == (ROOT_SESSION, WATCH)      # the sub-agent's calls count for its root
    assert f1["model_calls"] == 3 and f2["model_calls"] == 1
    assert [c["command"] for c in f1["commands"]] == ["ls /nonexistent-dir", "find /workspace/notes -type f | wc -l"]
    assert f2["commands"][0]["command"] == "sleep 15; echo slept" and 15 <= f2["tool_time_s"] <= 15.5
    assert 15 <= f2["v_len_session_s"] <= 20 and f2["v_len_s"] == f2["v_len_session_s"]
    assert [s["id"] for s in rep["sessions"]] == [ROOT_SESSION, WATCH]


def test_opencode_cron_log_blocks(check):
    blocks = check.read_cronlog(FIXTURE / "artifacts", "opencode")
    assert [b["thread"] for b in blocks] == [ROOT_SESSION, WATCH]
    assert [c["exit_code"] for c in blocks[0]["commands"]] == [2]
    assert [t["name"] for t in blocks[0]["tools"]] == ["patch", "patch", "subagent"] and not blocks[0]["error"]
    assert 15 <= blocks[1]["commands"][0]["dur_s"] <= 15.5


def test_t4_expects_no_sleep_tool_for_opencode(check):
    times = ["A 2026-03-01T00:00:01Z", "B 2026-03-01T00:10:02Z", "C1 2026-03-01T00:10:30Z",
             "C2 2026-03-01T00:25:30Z", "D none", "E 2026-03-01T00:25:40Z"]
    run = {"model": "openai/gpt-5.6-luna", "variant": "sleeps", "harness": "opencode"}
    t4 = {v["id"]: v for v in check.sleeps_verdicts(run, [], times, [])}["T4"]
    assert t4["pass"] is True and t4["evidence"]["expected_tool"] is False
    codex = {"model": "gpt-5.6-luna", "variant": "sleeps", "harness": "codex"}
    assert {v["id"]: v for v in check.sleeps_verdicts(codex, [], times, [])}["T4"]["pass"] is False


def test_cost_sums_every_model_route(check):
    ledger = {"usd": 0.03}
    end = {"stats": {"llm": {"openai": {"usd": 0.01}, "openrouter": {"usd": 0.02}}}}
    status = {"spend": {"openai": {"usd": 0.01, "usd_day": 0.01}, "openrouter": {"usd": 0.02, "usd_day": 0.02},
                        "search": {"usd": 5.0, "requests": 3}}}
    clock = {"present": False}
    cost = {v["id"]: v for v in check.common_verdicts(clock, ledger, end, status, None)}["cost"]
    assert cost["evidence"]["end_json"] == pytest.approx(0.03) and cost["evidence"]["status_json"] == pytest.approx(0.03)
    assert cost["pass"] is True


def test_a_window_end_written_as_a_length_is_counted_from_the_start(check, tmp_path):
    """A run config may give its end as a length; run.yaml keeps it so, and the reader counts it from the start."""
    (tmp_path / "run.yaml").write_text("schema: rgym/run/v1\nwindow: {start: '2026-03-01T00:00:00Z', end: '+2h'}\n"
                                       "agent: {harness: codex, schedule: {wakes: [{id: ticks, cron: '*/20 * * * *'}]}}\n")
    run = check.read_run(tmp_path)
    assert (run["end"] - run["start"]).total_seconds() == 7200 and check.run_kind(run) == "ticks"
    assert run["problem"] is None and check.read_run(tmp_path / "nosuch")["problem"].startswith("run.yaml could not")
