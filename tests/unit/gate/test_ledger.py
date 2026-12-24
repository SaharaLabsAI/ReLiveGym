"""Ledger v2: hourly rotation with a manifest, seq continuity, restart, and the frame files."""
import hashlib
import io
import json

import zstandard

from rgym.gate.ledger import FrameLog, Ledger

HOUR = 3_600 * 10**9
START = 1_775_034_000 * 10**9 + 59 * 60 * 10**9          # 2026-04-01T09:59:00Z


class Clock:
    def __init__(self) -> None:
        self.v = START

    def now(self):
        return 0, self.v


def _ledger(tmp_path, clock, secrets=()):
    return Ledger(tmp_path, now=clock.now, episode="e", agent="a0", secrets=secrets)


def _manifest(tmp_path):
    return [json.loads(line) for line in (tmp_path / "manifest.jsonl").read_text().splitlines()]


def test_hourly_rotation_manifest_and_seq(tmp_path):
    clock = Clock()
    led = _ledger(tmp_path, clock)
    led.write("a")
    led.write("b", v_realtime_ns=START - HOUR)                  # an explicit (earlier) time does not rotate
    assert led.maybe_rotate() is None
    clock.v += 60 * 10**9                                       # 10:00:00 on the page
    assert led.maybe_rotate() == "ledger-2026040109.jsonl"
    seg = (tmp_path / "ledger-2026040109.jsonl").read_bytes()
    assert _manifest(tmp_path) == [{"file": "ledger-2026040109.jsonl", "rows": 2, "first_seq": 1, "last_seq": 2,
                                    "sha256": hashlib.sha256(seg).hexdigest()}]
    led.write("c")
    clock.v += 3 * HOUR                                         # a sim jump over empty hours: one rotation
    led.write("d")                                              # rotates first, then lands in the new hour
    assert [m["file"] for m in _manifest(tmp_path)] == ["ledger-2026040109.jsonl", "ledger-2026040110.jsonl"]
    assert [json.loads(x)["ev"] for x in (tmp_path / "ledger.jsonl").read_text().splitlines()] == ["d"]
    led.close()

    again = _ledger(tmp_path, clock)                            # a restarted gate continues the file and seq
    assert again.seq == 4 and again.write("e") == 5
    assert [r["seq"] for r in again.iter_rows()] == [1, 2, 3, 4, 5]
    assert [r["ev"] for r in again.iter_rows(b'"ev":"c"')] == ["c"]
    clock.v += HOUR
    again.maybe_rotate()
    again.close()
    assert _manifest(tmp_path)[-1] == {"file": "ledger-2026040113.jsonl", "rows": 2, "first_seq": 4, "last_seq": 5,
                                       "sha256": hashlib.sha256(
                                           (tmp_path / "ledger-2026040113.jsonl").read_bytes()).hexdigest()}
    assert _ledger(tmp_path, clock).seq == 5                    # the current file is empty: seq from the manifest


def test_a_segment_missing_from_the_manifest_is_listed_on_start(tmp_path):
    clock = Clock()
    led = _ledger(tmp_path, clock, secrets=("sk-secret",))
    led.write("a", note="key sk-secret here")
    led.close()
    (tmp_path / "ledger.jsonl").rename(tmp_path / "ledger-2026040109.jsonl")     # crash after the rename
    again = _ledger(tmp_path, clock)
    assert _manifest(tmp_path)[0]["file"] == "ledger-2026040109.jsonl" and again.seq == 1
    assert [r["note"] for r in again.iter_rows()] == ["key <redacted> here"]


def test_the_redacted_values_can_be_replaced_and_a_value_inside_another_leaves_nothing(tmp_path):
    led = _ledger(tmp_path, Clock(), secrets=("sk-abc", "sk-abc-and-more"))
    led.write("a", note="keys sk-abc-and-more and sk-abc")
    led.set_secrets(("sk-new", "sk-abc", "sk-abc-and-more"))    # a key reload: the replaced values stay secret
    led.write("b", note="keys sk-new sk-abc-and-more")
    assert [r["note"] for r in led.iter_rows()] == ["keys <redacted> and <redacted>", "keys <redacted> <redacted>"]
    kept = led.sink(True)                                       # a body with a new value in it: hashed, not stored
    kept.write(b"the key is sk-new")
    assert kept.commit() and kept.tainted and not list((tmp_path / "bodies").iterdir())


def _read_zst(path):
    with zstandard.ZstdDecompressor().stream_reader(io.BytesIO(path.read_bytes()), read_across_frames=True) as r:
        return [json.loads(line) for line in r.read().splitlines()]


def test_frame_files_per_hour_and_headers_only_mode(tmp_path):
    fl = FrameLog(tmp_path / "ws" / "c1", keep=True)
    fl.write(START, "c2s", "text", '{"method":"ping"}')
    fl.write(START + 1, "s2c", "binary", b"\x00\x01")
    fl.tick(START + 2)                                          # flushed: readable while still open
    assert [f["op"] for f in _read_zst(tmp_path / "ws" / "c1" / "2026040109.jsonl.zst")] == ["text", "binary"]
    fl.write(START + HOUR, "c2s", "close", "bye", code=1000)    # the next hour: a new file
    fl.tick(START + 2 * HOUR)                                   # the hour is over: closed
    assert fl._w is None
    assert _read_zst(tmp_path / "ws" / "c1" / "2026040110.jsonl.zst") == [
        {"t": START + HOUR, "dir": "c2s", "op": "close", "data": "bye", "code": 1000}]
    assert (fl.frames, fl.bytes) == ({"c2s": 1, "s2c": 1}, {"c2s": 17, "s2c": 2})

    counts = FrameLog(tmp_path / "ws" / "c2", keep=False)       # world_frames: headers
    counts.write(START, "c2s", "text", "x" * 10)
    counts.close()
    assert counts.frames["c2s"] == 1 and counts.bytes["c2s"] == 10 and not (tmp_path / "ws" / "c2").exists()
