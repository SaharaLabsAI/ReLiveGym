"""Hourly packs of the gate's stored bodies (src/rgym/bodypack.py): what collect does to `artifacts/ledger/bodies/`."""

import hashlib
import json

import pytest

from rgym import bodypack


def _body(bodies, data: bytes) -> str:
    sha = hashlib.sha256(data).hexdigest()
    (bodies / sha).write_bytes(data)
    return sha


def _row(f, req=None, resp=None, iso="2026-03-01T05:30:00.000000Z"):
    with open(f, "a") as fh:
        fh.write(json.dumps({"ev": "http", "v_realtime_iso": iso, "kind": "llm", "req_sha256": req,
                             "resp_sha256": resp}) + "\n")


@pytest.fixture
def ledger(tmp_path):
    d = tmp_path / "run" / "artifacts" / "ledger"
    (d / "bodies").mkdir(parents=True)
    return d


def test_pack_read_and_unpack_round_trip(ledger):
    b = ledger / "bodies"
    prompt = b"system prompt and tools " * 2000
    r1, a1 = _body(b, prompt + b"turn 1"), _body(b, b"answer 1")
    r2, a2 = _body(b, prompt + b"turn 1 answer 1 turn 2"), _body(b, b"answer 2")
    lone, now = _body(b, b"named by no row"), _body(b, b"named in the current hour")
    _row(ledger / "ledger-2026030100.jsonl", r1, a1)
    _row(ledger / "ledger-2026030101.jsonl", r1, None)        # named again later: stays in the first hour
    _row(ledger / "ledger-2026030101.1.jsonl", r2, a2)        # a second file of the same hour
    _row(ledger / "ledger.jsonl", now, iso="2026-03-01T02:10:00.000000Z")    # the current hour: its page time
    originals = {s: (b / s).read_bytes() for s in (r1, a1, r2, a2, lone, now)}

    st = bodypack.pack(ledger.parent.parent)                  # a run directory works as well as the ledger's
    assert st["bodies"] == 6 and st["packs"] == 4 and st["packed_bytes"] < st["raw_bytes"] / 10
    assert sorted(p.name for p in b.iterdir()) == sorted(
        ["packs.jsonl", "pack-2026030100.zst", "pack-2026030101.zst", "pack-2026030102.zst", "pack-other.zst"])
    index = bodypack.load_index(b)
    assert [index[s]["pack"] for s in (r1, a1, r2, a2, now, lone)] == [
        "pack-2026030100.zst", "pack-2026030100.zst", "pack-2026030101.zst", "pack-2026030101.zst",
        "pack-2026030102.zst", "pack-other.zst"]
    for sha, data in originals.items():
        assert bodypack.read(b, sha, 10**9) == (data, len(data))
    assert bodypack.read(b, r2, 10) == (originals[r2][:10], len(originals[r2]))
    with pytest.raises(FileNotFoundError):
        bodypack.read(b, "0" * 64, 10)

    assert bodypack.unpack(ledger) == 6
    assert {p.name: p.read_bytes() for p in b.iterdir()} == originals


def test_packing_again_adds_a_pack_and_drops_raw_copies_of_packed_bodies(ledger):
    b = ledger / "bodies"
    s1 = _body(b, b"first collect")
    _row(ledger / "ledger-2026030100.jsonl", s1)
    bodypack.pack(ledger)
    _body(b, b"first collect")                                # a second collect copies the volume again
    s2 = _body(b, b"after the first collect")
    _row(ledger / "ledger-2026030100.jsonl", s2)
    st = bodypack.pack(ledger)
    assert st["removed_duplicates"] == 1 and st["bodies"] == 1 and st["packs"] == 1
    assert bodypack.load_index(b)[s2]["pack"] == "pack-2026030100.1.zst"
    assert bodypack.read(b, s1, 100)[0] == b"first collect" and bodypack.read(b, s2, 100)[0] == b"after the first collect"
    assert bodypack.pack(ledger)["bodies"] == 0                # nothing raw left: nothing to do
