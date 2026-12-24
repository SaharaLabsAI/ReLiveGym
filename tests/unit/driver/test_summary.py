"""`rgym summary`: the run report of a small
hand-written run directory, laid out as a pulled one (no Docker, no experiment load)."""

import json
from datetime import datetime, timezone

from rgym.driver import cli, summary

T0 = datetime(2026, 6, 1, 1, tzinfo=timezone.utc)
NS = 1_000_000_000


def _ns(s):
    return (int(T0.timestamp()) + s) * NS


def _iso(s):
    return datetime.fromtimestamp(int(T0.timestamp()) + s, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _lines(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join((r if isinstance(r, str) else json.dumps(r, separators=(",", ":"))) + "\n" for r in rows))


def _start(fid, s, pid, wake, trigger="cron"):
    return {"t": _ns(s), "ev": "firing_start", "firing": fid, "pid": pid, "starttime": 1, "trigger": trigger,
            "cmdline": ["/bin/bash", "/usr/local/bin/program", "--wake", wake, "Scheduled run."]}


def _end(fid, s, pid, dur):
    return {"t": _ns(s), "ev": "firing_end", "firing": fid, "pid": pid, "starttime": 1, "dur_s": dur}


def _ledger(seq, ev, **kw):
    return {"seq": seq, "ev": ev, "t_wall_ns": 1, "v_realtime_ns": _ns(seq), "v_realtime_iso": _iso(seq),
            "episode": "r-1", "agent": "a0", **kw}


def _run_dir(d):
    (d / "episode.json").parent.mkdir(parents=True)
    (d / "episode.json").write_text(json.dumps({"episode": "r-1", "mode": "sim"}))
    (d / "run.yaml").write_text("schema: rgym/run/v1\nname: r-1\nagent: {id: a0, harness: command}\n")
    (d / "end.json").write_text(json.dumps({"checkpoint": "ck-final", "checkpoint_ok": True}))
    (d / "first_run.json").write_text(json.dumps({"state": "started", "wake": "setup", "pid": 99}))
    (d / "status.json").write_text(json.dumps({"spend": {"openai": {"usd": 0.1}}, "problems": []}))
    _lines(d / "checkpoints.jsonl", [{"id": "ck-a", "ok": True}, {"id": "ck-final", "ok": False}])
    _lines(d / "artifacts/detector/process/firings.jsonl", [
        _start("f-1", 0, 100, "setup", "exec"), _end("f-1", 300, 100, 300.0),
        _start("f-2", 3601, 200, "bar"), _end("f-2", 3605, 200, 4.0),
        _start("f-3", 7201, 100, "bar"),                         # pid 100 again, still running at the end
    ])
    log = ["rgym-firing begin pid=100 wake=setup t=" + _iso(0), "some output",
           "rgym-firing end pid=100 rc=0 t=" + _iso(300),
           "rgym-firing begin pid=200 wake=bar t=" + _iso(3601), "Traceback ...",
           "no newline at the end: rgym-firing end pid=200 rc=1 t=" + _iso(3605),   # the program's last line, unended
           # a firing too short for the sampler: no firing row, only its markers
           "rgym-firing begin pid=300 wake=bar t=" + _iso(5400), "rgym-firing end pid=300 rc=2 t=" + _iso(5400),
           "rgym-firing begin pid=100 wake=bar t=" + _iso(7201)] + ["x" * 99] * 50 + ["the last line"]
    _lines(d / "artifacts/cron-logs/program.log", log)
    _lines(d / "artifacts/ledger/ledger-2026060101.jsonl", [
        _ledger(1, "dns", qname="proxy-papertrade.internal", rcode="NOERROR"),
        _ledger(2, "http_begin", leg="agent", host="proxy-papertrade.internal"),
        _ledger(3, "http", leg="agent", host="proxy-papertrade.internal", status=200),
        _ledger(4, "http", leg="world", host="upstream.example", status=200),
        _ledger(5, "dns", qname="api.exchange.example", rcode="NXDOMAIN"),
        _ledger(6, "refused", stage="dns", host="api.exchange.example", reason="unclaimed"),
        _ledger(7, "refused", stage="egress", host="-", reason="not_allowed"),      # an environment's, not the agent's
    ])
    _lines(d / "artifacts/ledger/ledger.jsonl", [
        _ledger(8, "http", leg="agent", host="proxy-papertrade.internal", status=200),
        _ledger(9, "http", leg="agent", host="proxy-datalake.internal", status=200, provenance="live",
                provenance_check="mode"),                                           # a label flagged by its runtime
        _ledger(10, "refused", stage="http", host="api.exchange.example", reason="no_host"),
        _ledger(11, "stream_unhandled", rid="r-1", env="news", frames=2, held_ms=2000.0),     # push failures
        _ledger(12, "stream_slow_consumer", rid="r-2", env="news", written=900, wait_s=2.0),
        '{"seq":13,"ev":"http","t_wa',                                              # the row being written
    ])
    clock = {"t_wall_ns": 1, "vmono_ns": 1, "v_realtime_iso": _iso(0), "rate": [1, 1]}
    _lines(d / "artifacts/clock/clock.jsonl.1", [{"seq": 1, "ev": "rate", "cause": "tools", **clock},
                                                 {"seq": 2, "ev": "unvirtualized", "comm": "run", "syscall": "ppoll",
                                                  **clock}])
    _lines(d / "artifacts/clock/clock.jsonl", [{"seq": 3, "ev": "rate", "cause": "near", **clock},
                                               {"seq": 4, "ev": "rate", "cause": "tools", **clock},
                                               {"seq": 5, "ev": "jump", **clock},
                                               {"seq": 6, "ev": "env_hold_timeout", "env": "news", "held_ms": 5001.0,
                                                **clock},
                                               {"seq": 7, "ev": "env_timer_error", "env": "news", "errors": 3,
                                                "new": 3, **clock}])
    reward = d / "grades/ck-final/verifier/reward.json"
    reward.parent.mkdir(parents=True)
    reward.write_text(json.dumps({"score": 0.0092, "return_pct": 0.92, "max_drawdown_pct": -1.41, "fees_usdc": 38.2,
                                  "trades": 198, "account": {"big": True},
                                  "scorecard": {"headline": {"name": "return_over_drawdown", "value": 0.65}}}))
    return d


def test_summarize_a_small_run_directory(tmp_path):
    s = summary.summarize(_run_dir(tmp_path / "r-1"))
    assert (s["episode"], s["ended"], s["end_ok"], s["first_run"]) == ("r-1", True, True,
                                                                       {"state": "started", "wake": "setup"})
    got = [(f["id"], f["wake"], f["trigger"], f["start_iso"], f["pid"], f["exit"]) for f in s["firings"]]
    assert got == [("f-1", "setup", "exec", _iso(0), 100, 0), ("f-2", "bar", "cron", _iso(3601), 200, 1),
                   (None, "bar", None, _iso(5400), 300, 2), ("f-3", "bar", "cron", _iso(7201), 100, None)]
    assert (s["firings"][0]["end_iso"], s["firings"][0]["dur_s"], s["firings"][3]["end_iso"]) == (_iso(300), 300.0,
                                                                                                  None)
    assert s["firing_counts"] == {"setup": 1, "bar": 3}
    assert [(f["wake"], f["exit"]) for f in s["firing_failures"]] == [("bar", 1), ("bar", 2)]
    assert s["refused"] == {"api.exchange.example": 2} and s["nxdomain"] == {"api.exchange.example": 1}
    assert s["requests"] == {"proxy-papertrade.internal": 2, "proxy-datalake.internal": 1}
    assert s["unvirtualized"] == [{"comm": "run", "syscall": "ppoll"}]
    assert s["rate_causes"] == {"tools": 2, "near": 1}
    assert s["push_failures"] == {"env_hold_timeout": 1, "env_timer_error": 3, "stream_unhandled": 2,
                                  "stream_slow_consumer": 1}
    assert s["provenance_mismatches"] == {"live:mode": 1}
    assert s["checkpoints"] == {"ok": 1, "total": 2, "restorable": 0}
    assert (s["spend"], s["problems"]) == ({"openai": {"usd": 0.1}}, [])
    assert s["reward"] == {"score": 0.0092, "return_pct": 0.92, "max_drawdown_pct": -1.41, "fees_usdc": 38.2,
                           "trades": 198, "scorecard": {"headline": {"name": "return_over_drawdown", "value": 0.65}}}
    assert s["log_tail"].endswith("the last line\n") and len(s["log_tail"].encode()) <= summary.LOG_TAIL_BYTES
    json.dumps(s)                                       # what --json prints


def test_a_missing_file_gives_an_empty_part_and_the_cli_prints_both_views(tmp_path, monkeypatch, capsys):
    s = summary.summarize(tmp_path)
    assert (s["episode"], s["ended"], s["end_ok"], s["first_run"], s["checkpoints"]) == (
        tmp_path.name, False, None, None, None)
    assert (s["firings"], s["firing_counts"], s["firing_failures"], s["refused"], s["nxdomain"], s["requests"],
            s["unvirtualized"], s["rate_causes"], s["problems"], s["push_failures"]) == ([], {}, [], {}, {}, {}, [], {},
                                                                                       [], {})
    assert (s["spend"], s["reward"], s["log_tail"], s["provenance_mismatches"]) == (None, None, None, {})
    assert (s["parent"], s["pauses"], s["restart"], s["extends"]) == (
        None, {"count": 0, "wall_s": None, "paused_now": False}, None, [])

    monkeypatch.setattr(cli.dotenv, "load", lambda: None)
    d = _run_dir(tmp_path / "runs" / "r-1")
    assert cli.main(["--runs-dir", str(tmp_path / "runs"), "debug", "summary", "r-1", "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["firing_counts"] == {"setup": 1, "bar": 3}
    # the command prints the report's keys in the command line's words
    assert shown["run"] == "r-1" and "label_mismatches" in shown and not {"episode", "provenance_mismatches"} & set(shown)
    assert cli.main(["debug", "summary", str(d)]) == 0
    out = capsys.readouterr().out
    assert out.startswith("r-1: ended") and "firing failures: 2" in out and "env_hold_timeout 1" in out
    assert cli.main(["--runs-dir", str(tmp_path / "runs"), "debug", "summary", "nope"]) == 2    # no such run


def test_a_firing_the_hang_guard_killed_is_a_failure_and_a_running_one_is_not(tmp_path):
    d = tmp_path / "r-2"
    _lines(d / "artifacts/detector/process/firings.jsonl", [
        _start("f-1", 0, 100, "bar"), _end("f-1", 3540 + 120, 100, 3660.0),     # INT outlived, KILL 120 s later
        _start("f-2", 7200, 200, "bar"),                                          # still running (or cut off)
    ])
    _lines(d / "artifacts/cron-logs/program.log", ["rgym-firing begin pid=100 wake=bar t=" + _iso(0), "looping",
                                                   "rgym-firing begin pid=200 wake=bar t=" + _iso(7200)])
    s = summary.summarize(d)
    assert [(f["id"], f["exit"]) for f in s["firings"]] == [("f-1", summary.KILLED_EXIT), ("f-2", None)]
    assert [(f["id"], f["exit"]) for f in s["firing_failures"]] == [("f-1", summary.KILLED_EXIT)]


def test_the_reward_is_the_graders_own_scalars_whatever_the_task(tmp_path):
    reward = tmp_path / "r-3/grades/ck-final/verifier/reward.json"
    reward.parent.mkdir(parents=True)
    reward.write_text(json.dumps({"score": 0.4, "digest_acc": 0.5, "provisional": False, "checkpoint": "ck-final",
                                  "missing": None, "per_day": [1, 2], "audit": {"ok": True}}))
    s = summary.summarize(tmp_path / "r-3")
    assert s["reward"] == {"score": 0.4, "digest_acc": 0.5, "provisional": False, "checkpoint": "ck-final",
                           "missing": None}
    assert "digest_acc 0.5" in summary.text(s)


def test_a_paused_fork_with_a_restart_and_a_moved_end(tmp_path):
    """A paused fork's summary: the parent, the pauses, the restart, the window end's moves and the
    checkpoints a fork can start from, in the JSON and the text view."""
    d = _run_dir(tmp_path / "r-1")
    (d / "episode.json").write_text(json.dumps({"episode": "r-1", "mode": "sim", "parent": {
        "episode": "r-0", "checkpoint": "ck-a", "t": _ns(60), "t_iso": _iso(60), "dir": "/runs/r-0",
        "lost_processes": ["python3"]}, "lineage": []}))
    _lines(d / "checkpoints.jsonl", [{"id": "ck-a", "ok": True, "restore": {"ok": True, "consistent": True}},
                                     {"id": "ck-b", "ok": True, "restore": {"ok": True, "consistent": False}},
                                     {"id": "ck-pause-20260601T020000Z", "ok": True, "restore": None}])
    _lines(d / "pauses.jsonl", [{"t": _ns(100), "by": "cli", "paused_wall_s": 30.5},
                                {"t": _ns(200), "by": "cli", "paused_wall_s": 12, "lost": "fork"}])
    (d / "pause.json").write_text(json.dumps({"t": _ns(300), "t_iso": _iso(300), "at_end": True}))
    (d / "restart.json").write_text(json.dumps({"state": "started", "reason": "fork", "wake": "restart", "pid": 7}))
    _lines(d / "infra.jsonl", [{"ev": "create"}, {"ev": "extend", "from_iso": _iso(0), "to_iso": _iso(9000)},
                               {"ev": "pause", "note": "extend"}])
    s = summary.summarize(d)
    assert s["parent"] == {"episode": "r-0", "checkpoint": "ck-a", "t_iso": _iso(60)}
    assert s["pauses"] == {"count": 2, "wall_s": 42.5, "paused_now": True}
    assert s["restart"] == {"state": "started", "reason": "fork", "wake": "restart"}
    assert s["extends"] == [{"from_iso": _iso(0), "to_iso": _iso(9000)}]
    assert s["checkpoints"] == {"ok": 3, "total": 3, "restorable": 1}
    out = summary.text(s)
    for part in ("r-0", "ck-a", "1 restorable", _iso(9000)):
        assert part in out
    plain = summary.text(summary.summarize(_run_dir(tmp_path / "plain")))     # none of it: no new line
    assert len(plain.splitlines()) == len(out.splitlines()) - 4
