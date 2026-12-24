"""Following a live record: rows once each across
a ledger rotation and complete lines only."""

import json
import os
from pathlib import Path

from rgym.viewer.index import Record


def _http(seq: int) -> str:
    return json.dumps({"seq": seq, "ev": "http", "t_wall_ns": seq, "v_realtime_ns": 10 * seq, "rid": f"r{seq}",
                       "leg": "agent", "kind": "env", "host": "h", "method": "GET", "path": "/", "status": 200,
                       "outcome": "ok", "client": {"conn": f"c{seq}"}}) + "\n"


def _append(path: Path, text: str) -> None:
    with open(path, "a") as f:
        f.write(text)


def _requests(events):
    return [k["seq"] for t, k in events if t == "request"]


def test_rows_once_each_across_a_rotation_and_the_manifest(tmp_path):
    run, vol = tmp_path / "run", tmp_path / "vol"
    run.mkdir()
    led = vol / "ledger"
    led.mkdir(parents=True)
    _append(led / "ledger.jsonl", _http(1) + _http(2))
    rec = Record(run, vol, follow=True)
    seen = _requests(rec.step())
    _append(led / "ledger.jsonl", _http(3))
    os.replace(led / "ledger.jsonl", led / "ledger-2026100707.jsonl")     # the gate's rotation
    _append(led / "ledger.jsonl", _http(4))
    seen += _requests(rec.step())                       # the old file read to its end, then the new one
    _append(led / "manifest.jsonl", json.dumps({"file": "ledger-2026100707.jsonl", "rows": 3, "first_seq": 1,
                                                "last_seq": 3}) + "\n")
    _append(led / "ledger.jsonl", _http(5))
    seen += _requests(rec.step())
    assert seen == [1, 2, 3, 4, 5]
    # a viewer started after the rotation reads the manifest's file, then the current one
    late = Record(run, vol, follow=True)
    assert _requests(late.step()) == [1, 2, 3, 4, 5] and _requests(late.step()) == []
    assert [c["seq"] for c in late.index.requests] == [1, 2, 3, 4, 5]


def test_a_partial_line_waits_for_its_newline(tmp_path):
    run, vol = tmp_path / "run", tmp_path / "vol"
    run.mkdir()
    (vol / "ledger").mkdir(parents=True)
    line = _http(1)
    _append(vol / "ledger" / "ledger.jsonl", line[:40])
    rec = Record(run, vol, follow=True)
    assert _requests(rec.step()) == []
    _append(vol / "ledger" / "ledger.jsonl", line[40:])
    assert _requests(rec.step()) == [1]
