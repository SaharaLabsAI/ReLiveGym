"""A session's row states two durations: how far the run's clock moved, and the real time of its model calls."""
import json

from rgym.viewer.index import Record

T0, SECOND = 1_772_323_200_000_000_000, 1_000_000_000          # 2026-03-01T00:00:00Z


def _lines(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def test_a_session_states_its_time_on_the_clock_and_the_real_time_of_its_model_calls(tmp_path):
    process = tmp_path / "artifacts/detector/process"
    _lines(process / "firings.jsonl", [
        {"t": T0, "ev": "firing_start", "firing": "f1", "pid": 7, "trigger": "cron", "cmdline": ["agent"]},
        {"t": T0 + SECOND, "ev": "firing_end", "firing": "f1", "pid": 7}])
    _lines(process / "conns-2026030100.jsonl", [
        {"t": T0, "conn": f"c{i}", "firing": "f1", "pid": 7, "how": "live"} for i in range(1, 4)])
    _lines(tmp_path / "artifacts/ledger/ledger.jsonl", [
        {"seq": i, "ev": "http", "t_wall_ns": T0 + i, "v_realtime_ns": T0 + i, "rid": f"r{i}", "leg": "agent",
         "kind": kind, "host": "h", "method": "POST", "path": "/", "status": 200, "dur_wall_ms": ms,
         "client": {"conn": f"c{i}"}} for i, (kind, ms) in enumerate([("llm", 5900.0), ("env", 40.0), ("llm", 1600.0)], 1)])
    rec = Record(tmp_path, None, follow=False)
    rec.step()
    row = rec.index.session_row("f1", None)
    assert (row["duration_s"], row["model_wall_s"]) == (1.0, 7.5)
