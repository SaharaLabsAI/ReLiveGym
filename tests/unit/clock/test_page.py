"""Page, segments and arithmetic against the shared vector file.

``python tests/unit/clock/test_page.py --write`` regenerates
``src/rgym/clock/testdata/wire_vectors.json`` from the tables below with the code under test.
"""
import json
import os
import struct
import sys
import threading
import time
from pathlib import Path

import pytest

import rgym.clock
from rgym.clock import protocol as proto
from rgym.clock.page import (NS, SEG_FILE_SIZE, SEG_FULL_COUNT, Clocks, Page, PageError, PageReader, PageWriter,
                           Segment, TableError, initial_values, iso, read_now, real_deadline, real_to_virtual,
                           segment_record, sim_record0, v_mono, virtual_to_explicit, vt_real_deadline, vt_vmono)

VECTORS = Path(rgym.clock.__file__).parent / "testdata" / "wire_vectors.json"

# ---- time tables: inputs and expected values typed in here; the rows marked "B" were added later ----
# (v_base, real_anchor, k_num, k_den, real_mono, vmono)
TIME = [
    (1000000000000, 5000000000, 1, 1, 5000000123, 1000000000123),
    (1000000000000, 5000000000, 1, 1000000, 8600000000000, 1000008595000),
    (1000000000000, 5000000000, 1, 1000000, 5001999999, 1000000000001),
    (1000000000000, 5000000000, 1, 1, 4000000000, 1000000000000),
    (1000000000000, 5000000000, 0, 1, 9000000000, 1000000000000),
    (0, 0, 3, 2, 7, 10),
    (0, 0, 1000000, 1000000, 10000000000000, 10000000000000),
    (0, 0, 1, 1, 4611686018427387904, 4611686018427387904),
    (5, 10, 1000, 1, 133, 123005),                                   # B: rate above 1
]
# (v_base, real_anchor, k_num, k_den, T, real_now, real_deadline)
DEADLINE = [
    (1000000000000, 5000000000, 1, 1000000, 1000000001000, 5000000000, 6000000000),
    (1000000000000, 5000000000, 1, 1, 1000000001000, 5000000000, 5000001000),
    (0, 0, 3, 2, 10, 0, 7),
    (0, 5000000000, 1, 1000000, 10000000000000, 5000000000, 86405000000000),
    (0, 0, 1, 1000000000, 9007199254740992, 1000, 86400000001000),
    (1000000000000, 5000000000, 1, 1, 999999999999, 6000000000, 5000000000),      # B: T <= v_base
    (0, 0, 1, 1000000, 86399999, 0, 86399999000000),                               # B: just under the cap
    (1000, 2000, 1, 3, 1010, 2500, 2030),                                          # B: real_now past the anchor
]
RECORDS = [[1000000, 400000, 1, 1000], [2000000, 900000, 1, 1], [2500000, 1200000, 0, 1]]
R2V = [(0, 0), (999000, 399000), (1000000, 400000), (1500000, 400500), (1999999, 400999),
       (2100000, 1000000), (2400000, 1200000), (3000000, 1200000)]      # 2400000 is capped at the next record's start
EXPLICIT = [(300000, 900000), (400000, 1000000), (5000000, 3155760000005600000)]   # (v, t)
G = 3155760000 * NS
# the mapping rules of real_to_virtual: (name, records, page record or None, [(t, v)], [(v, t)] explicit)
MAPPING = [
    # a rate-0 record (a hold) maps to its own start (the hold instant), not to 1 ns before the next record's
    ("hold", [[1000000, 400000, 1, 1], [2000000, 1400000, 0, 1], [3000000, 1400000, 1, 2], [4000000, 1900000, 1, 1]], None,
     [(0, 0), (999999, 399999), (1000000, 400000), (1999999, 1399999), (2000000, 1400000), (2999999, 1400000),
      (3000000, 1400000), (3000001, 1400000), (3999999, 1899999), (5000000, 2900000)], []),
    # the same for a record of any rate whose successor starts at the same virtual instant (creep, then flow)
    ("equal_start", [[1000000, 400000, 1, 1000000], [1500000, 400000, 1, 1]], None,
     [(1200000, 400000), (1499999, 400000), (1500000, 400000), (1500100, 400100)], []),
    # the page record is ahead of the table (a jump that thinning did not append)
    ("page", [[1000000, 400000, 1, 1], [2000000, 1400000, 1, 1]], [2600000, 5000000, 1, 2],
     [(0, 0), (999000, 399000), (1000000, 400000), (1500000, 900000), (2599999, 1999999), (2600000, 5000000),
      (2600003, 5000001), (3600000, 5500000)],
     [(300000, 900000), (400000, 1000000), (450000, G + 1050000), (5000000, G + 5600000)]),
    # the last table record would run past the page record's start: it stops there
    ("page_cap", [[1000000, 400000, 1, 1]], [3000000, 1000000, 0, 1],
     [(1500000, 900000), (1600000, 1000000), (2000000, 1000000), (2999999, 1000000), (3000000, 1000000), (9000000, 1000000)], []),
    # the page record is the table's last record (sealed): both give the same values
    ("page_sealed", [[1000000, 400000, 0, 1], [2000000, 400000, 1, 1]], [2000000, 400000, 1, 1],
     [(1500000, 400000), (1999999, 400000), (2000000, 400000), (2000500, 400500)], []),
    # a page record that starts at real_start_0: the stamp real_start_0 itself is still "older than the episode"
    # (rule 3 comes first), which keeps the explicit round trip of v = virt_start_0 exact
    ("page_at_start", [[1000000, 400000, 0, 1]], [1000000, 700000, 1, 1],
     [(999999, 399999), (1000000, 400000), (1000001, 700001)], [(400000, 1000000), (400001, G + 1000001)]),
]
# sim record 0: (coarse, RGYM_START, real_start_0); D = real_start_0 - RGYM_START is whole seconds
RECORD0 = [
    (1799999999997000000, 1775034000000000000, 1799999999000000000),
    (1791101176416687008, 1933400400000000000, 1791101176000000000),               # start after the real date (D < 0)
    (1775034005000000000, 1775034000000000000, 1775034005000000000),               # already a whole number of seconds
]
# record construction (segment_record):
# (prev or None, coarse, realtime, tick, v_realtime, k_num, k_den, jump, record)
APPEND = [
    (None, 1000, 1003, 4, 500000, 1, 1, False, [1000, 499997, 1, 1]),                                  # record 0 by formula
    # jumps: the record starts at the coarse instant, lag * k below V
    ([1000000, 400000, 1, 1], 2000000, 2000900, 1000, 4000000, 1, 1, True, [2000000, 3999100, 1, 1]),
    ([1000000, 400000, 1, 1], 2000000, 2005000, 1000, 4000000, 1, 1, True, [2000000, 3999000, 1, 1]),  # lag clamps to the tick
    ([1000000, 400000, 1, 1], 2000000, 1999990, 1000, 4000000, 1, 1, True, [2000000, 4000000, 1, 1]),  # negative lag clamps to 0
    ([1000000, 400000, 1, 1], 2000000, 2000900, 1000, 4000000, 1, 1000000, True, [2000000, 3999999, 1, 1000000]),  # to creep: rounded down
    ([1000000, 400000, 1, 1], 2000000, 2000900, 1000, 4000000, 0, 1, True, [2000000, 4000000, 0, 1]),  # into a hold
    ([1000000, 400000, 1, 1], 2000000, 2000900, 1000, 4000000, 3, 2, True, [2000000, 3998650, 3, 2]),  # rate 3/2
    # a jump smaller than the lag: the coarse instant would lie below the old line, so as a rate change
    ([1000000, 400000, 1, 1000000], 2000000, 2000900, 1000, 400500, 1, 1, True, [2000900, 400500, 1, 1]),
    # rate changes: virtual time is continuous, the record starts at the instant of the write
    ([2000000, 5000000, 0, 1], 3000000, 3000900, 1000, 5000000, 1, 1, False, [3000900, 5000000, 1, 1]),            # a release
    ([2000000, 4000000, 1, 1], 3000000, 3000900, 1000, 5000900, 0, 1, False, [3000900, 5000900, 0, 1]),            # a hold
    ([2000000, 4000000, 1, 1000000], 3000000, 3000900, 1000, 4000001, 1, 1, False, [3000900, 4000001, 1, 1]),      # creep to 1/1
    ([2000000, 4000000, 1, 1], 3000000, 3000900, 1000, 5000900, 1, 1000000, False, [3000900, 5000900, 1, 1000000]),  # 1/1 to creep
    # the previous record starts after the coarse instant (a release earlier in this tick): the record moves along its line
    ([3000600, 5000000, 1, 1], 3000000, 3000800, 1000, 9000000, 1, 1, True, [3000600, 8999800, 1, 1]),
    # the two orders that cannot happen (realtime stepped back, virtual time behind the table): the table stays monotone
    ([3000500, 100, 1, 1], 3000000, 3000000, 1000, 9000, 1, 1, False, [3000500, 9500, 1, 1]),
    ([2000000, 100, 0, 1], 3000000, 3000900, 1000, 90, 0, 1, False, [3000900, 100, 0, 1]),
]
A0, AV0 = 1799999999000000000, 1775034000000000000   # record 0 of the sim initial page, coarse R0 = 1799999999997000000
PAGES = [   # (fields, hex of the first 64 bytes typed in here, or None for later additions)
    (dict(magic=0x4D49544F, version=1, seq=0, mode=1, v_base_ns=5000000000, real_anchor_ns=5000000000,
          rt_offset_ns=1775033995000000000, k_num=0, k_den=1, epoch=0, nsegments=1, short_wait_ns=100000000,
          anchor_realtime_coarse_ns=0, anchor_virt_realtime_ns=0),                   # no page record: layout of bytes 0..63
     "4f54494d 01000000 00000000 01000000 00f2052a01000000 00f2052a01000000"
     "00ae37900330a218 00000000 01000000 00000000 01000000 00e1f50500000000"),
    (dict(magic=0x4D49544F, version=1, seq=2, mode=1, v_base_ns=5000000123, real_anchor_ns=6000000000,
          rt_offset_ns=1775033995000000000, k_num=1, k_den=1000000, epoch=1, nsegments=2, short_wait_ns=100000000,
          anchor_realtime_coarse_ns=0, anchor_virt_realtime_ns=0),
     None),
    # the sim initial page as the clock writes it (the page record is record 0) ...
    (dict(magic=0x4D49544F, version=1, seq=0, mode=1, v_base_ns=5000000000, real_anchor_ns=5000000000,
          rt_offset_ns=1775033995000000000, k_num=0, k_den=1, epoch=0, nsegments=1, short_wait_ns=100000000,
          anchor_realtime_coarse_ns=A0, anchor_virt_realtime_ns=AV0),
     "4f54494d 01000000 00000000 01000000 00f2052a01000000 00f2052a01000000"
     "00ae37900330a218 00000000 01000000 00000000 01000000 00e1f50500000000"
     "0036195876e2fa18 00a03dba0430a218"),
    # ... and a page after a jump of one hour that thinning did not append (the record is 0.9 ms of coarse lag behind V)
    (dict(magic=0x4D49544F, version=1, seq=6, mode=1, v_base_ns=3605000000000, real_anchor_ns=6000000000,
          rt_offset_ns=1775033995000000000, k_num=1, k_den=1, epoch=3, nsegments=2, short_wait_ns=100000000,
          anchor_realtime_coarse_ns=1800000001000000000, anchor_virt_realtime_ns=1775037599999100000),
     None),
]
MESSAGES = [
    (dict(op=1, kind=1, id=1, deadline_vmono_ns=3605000000000, pid=100, tid=100),
     "01000000 01000000 0100000000000000 0092be5a47030000 64000000 64000000"),
    (dict(op=2, kind=0, id=1, deadline_vmono_ns=0, pid=0, tid=0),
     "02000000 00000000 0100000000000000 0000000000000000 00000000 00000000"),
    (dict(op=3, kind=0, id=1, deadline_vmono_ns=3605000000000, pid=0, tid=0),
     "03000000 00000000 0100000000000000 0092be5a47030000 00000000 00000000"),
    (dict(op=1, kind=0x80000005, id=7, deadline_vmono_ns=1000020000000, pid=4242, tid=4250), None),   # B: SHORT bit
]


def build() -> dict:
    """The vector document, every output recomputed by rgym.clock.{page,protocol}."""
    return {
        "version": 1,
        "time": [dict(v_base_ns=b, real_anchor_ns=a, k_num=n, k_den=d, real_mono_ns=m, vmono_ns=vt_vmono(b, a, n, d, m))
                 for b, a, n, d, m, _ in TIME],
        "deadline": [dict(v_base_ns=b, real_anchor_ns=a, k_num=n, k_den=d, T=T, real_now_ns=now,
                          real_deadline_ns=vt_real_deadline(b, a, n, d, T, now)) for b, a, n, d, T, now, _ in DEADLINE],
        "segments": {"records": RECORDS,
                     "r2v": [dict(t_ns=t, v_ns=real_to_virtual(RECORDS, t)) for t, _ in R2V],
                     "explicit": [dict(v_ns=v, t_ns=virtual_to_explicit(RECORDS, v)) for v, _ in EXPLICIT]},
        "mapping": [dict(name=name, records=recs, page_record=pr,
                         r2v=[dict(t_ns=t, v_ns=real_to_virtual(recs, t, page_record=pr)) for t, _ in r2v],
                         explicit=[dict(v_ns=v, t_ns=virtual_to_explicit(recs, v)) for v, _ in exp])
                    for name, recs, pr, r2v, exp in MAPPING],
        "record0": [dict(coarse_ns=c, start_ns=st, record=list(sim_record0(c, st))) for c, st, _ in RECORD0],
        "append": [dict(prev=prev, coarse_ns=c, realtime_ns=f, tick_ns=tick, v_realtime_ns=v, k_num=n, k_den=d, jump=j,
                        record=list(segment_record(prev, c, f, tick, v, n, d, jump=j)))
                   for prev, c, f, tick, v, n, d, j, _ in APPEND],
        "page": [dict(hex=Page(**f).pack().hex(), fields=f) for f, _ in PAGES],
        "message": [dict(hex=proto.pack(f["op"], **{k: v for k, v in f.items() if k != "op"}).hex(), fields=f)
                    for f, _ in MESSAGES],
    }


def dump(doc: dict) -> str:
    row = lambda x: json.dumps(x, separators=(", ", ": "))
    rows = lambda xs, pad: "[\n" + ",\n".join(pad + row(x) for x in xs) + "\n" + pad[:-1] + "]" if xs else "[]"
    seg = doc["segments"]
    case = lambda m: ('{"name": %s, "records": %s, "page_record": %s,\n   "r2v": %s,\n   "explicit": %s}') % (
        row(m["name"]), row(m["records"]), row(m["page_record"]), rows(m["r2v"], " " * 4), rows(m["explicit"], " " * 4))
    return ('{"version": %d,\n "time": %s,\n "deadline": %s,\n "segments": {"records": %s,\n'
            '              "r2v": %s,\n              "explicit": %s},\n "mapping": [\n  %s\n ],\n'
            ' "record0": %s,\n "append": %s,\n "page": %s,\n "message": %s}\n') % (
        doc["version"], rows(doc["time"], "  "), rows(doc["deadline"], "  "), row(seg["records"]),
        rows(seg["r2v"], " " * 15), rows(seg["explicit"], " " * 15), ",\n  ".join(case(m) for m in doc["mapping"]),
        rows(doc["record0"], "  "), rows(doc["append"], "  "), rows(doc["page"], "  "), rows(doc["message"], "  "))


VEC = json.loads(VECTORS.read_text()) if VECTORS.exists() else None


class FakeClocks:
    """Settable real clocks: monotonic, realtime, and a coarse clock lagging by ``lag``."""

    def __init__(self, mono=5_000_000_000, rt=1_800_000_000 * NS, lag=0, tick=4_000_000):
        self.mono, self.rt, self.lag = mono, rt, lag
        self.clocks = Clocks(mono=lambda: self.mono, realtime=lambda: self.rt,
                             coarse=lambda: self.rt - self.lag, tick_ns=tick)

    def advance(self, ns):
        self.mono += ns
        self.rt += ns


# ---- vector groups ---------------------------------------------------------------------
def test_vector_file_is_what_the_code_computes_and_holds_the_spec_values():
    doc = build()
    assert VEC == doc and VECTORS.read_text() == dump(doc)
    assert [v["vmono_ns"] for v in doc["time"]] == [row[-1] for row in TIME]
    assert [v["real_deadline_ns"] for v in doc["deadline"]] == [row[-1] for row in DEADLINE]
    assert [v["v_ns"] for v in doc["segments"]["r2v"]] == [v for _, v in R2V]
    assert [v["t_ns"] for v in doc["segments"]["explicit"]] == [t for _, t in EXPLICIT]
    for got, (_, _, _, r2v, exp) in zip(doc["mapping"], MAPPING):            # the values typed in above
        assert [v["v_ns"] for v in got["r2v"]] == [v for _, v in r2v], got["name"]
        assert [v["t_ns"] for v in got["explicit"]] == [t for _, t in exp], got["name"]
    assert [v["record"] for v in doc["record0"]] == [[real, st, 0, 1] for _, st, real in RECORD0]
    assert [v["record"] for v in doc["append"]] == [row[-1] for row in APPEND]
    for group, table, size in (("page", PAGES, 128), ("message", MESSAGES, 32)):
        for entry, (_, spec_hex) in zip(doc[group], table):
            assert len(entry["hex"]) == 2 * size and entry["hex"] == entry["hex"].lower()
            if spec_hex is not None:
                assert entry["hex"] == spec_hex.replace(" ", "").ljust(2 * size, "0")


def test_time_vectors():
    for v in VEC["time"]:
        page = Page(proto.MAGIC, 1, 0, 1, v["v_base_ns"], v["real_anchor_ns"], 0, v["k_num"], v["k_den"], 0, 1, 0)
        assert v_mono(page, v["real_mono_ns"]) == v["vmono_ns"], v


def test_deadline_vectors_and_rate_zero():
    for v in VEC["deadline"]:
        page = Page(proto.MAGIC, 1, 0, 1, v["v_base_ns"], v["real_anchor_ns"], 0, v["k_num"], v["k_den"], 0, 1, 0)
        got = real_deadline(page, v["T"], v["real_now_ns"])
        assert got == v["real_deadline_ns"], v
        assert got <= v["real_now_ns"] + 86400 * NS
    with pytest.raises(ValueError):
        vt_real_deadline(0, 0, 0, 1, 10, 0)


def test_segment_vectors():
    recs = VEC["segments"]["records"]
    typed = [Segment(*r) for r in recs]
    for v in VEC["segments"]["r2v"]:
        assert real_to_virtual(recs, v["t_ns"]) == v["v_ns"], v
        assert real_to_virtual(typed, v["t_ns"], explicit=True) == v["v_ns"], v      # ordinary stamps are unaffected
    for v in VEC["segments"]["explicit"]:
        assert virtual_to_explicit(typed, v["v_ns"]) == v["t_ns"], v
        assert real_to_virtual(typed, v["t_ns"], explicit=True) == v["v_ns"], v
    assert all(Segment.unpack(s.pack()) == s and len(s.pack()) == 32 for s in typed)


def test_mapping_vectors_with_and_without_a_page_record():
    """The rules of real_to_virtual in order, over a table alone and over a table plus the page record."""
    assert [m["name"] for m in VEC["mapping"]] == ["hold", "equal_start", "page", "page_cap", "page_sealed", "page_at_start"]
    for m in VEC["mapping"]:
        recs, pr = [Segment(*r) for r in m["records"]], m["page_record"]
        page = None if pr is None else Page(proto.MAGIC, 1, 0, 1, 0, 0, 0, pr[2], pr[3], 0, len(recs), 0, pr[0], pr[1])
        assert (page.record() if page else None) == (Segment(*pr) if pr else None)
        last = 0
        for v in m["r2v"]:
            for explicit in (False, True):
                got = real_to_virtual(recs, v["t_ns"], explicit=explicit, page_record=page.record() if page else None)
                assert got == v["v_ns"], (m["name"], v)
            assert v["v_ns"] >= last, (m["name"], v)                      # monotone in t across records and the page record
            last = v["v_ns"]
        for v in m["explicit"]:
            assert virtual_to_explicit(recs, v["v_ns"]) == v["t_ns"], (m["name"], v)
            assert real_to_virtual(recs, v["t_ns"], explicit=True, page_record=pr) == v["v_ns"], (m["name"], v)
    by = {m["name"]: m for m in VEC["mapping"]}
    # what the rules replaced: the next record's start minus 1 ns under a hold, and the table alone when the page is ahead
    assert {v["t_ns"]: v["v_ns"] for v in by["hold"]["r2v"]}[2999999] == 1400000
    assert real_to_virtual(by["page"]["records"], 2600000) == 2000000 != 5000000
    # a page that carries no page record (anchor 0) maps with the table alone
    assert Page(proto.MAGIC, 1, 0, 1, 0, 0, 0, 1, 1, 0, 1, 0).record() is None


def test_record0_and_append_vectors():
    for v in VEC["record0"]:
        rec = sim_record0(v["coarse_ns"], v["start_ns"])
        assert list(rec) == v["record"], v
        assert (rec.real_realtime_start_ns - rec.virt_realtime_start_ns) % NS == 0          # D is whole seconds
        assert 0 <= v["coarse_ns"] - rec.real_realtime_start_ns < NS
    for v in VEC["append"]:
        rec = segment_record(v["prev"], v["coarse_ns"], v["realtime_ns"], v["tick_ns"], v["v_realtime_ns"], v["k_num"], v["k_den"],
                             jump=v["jump"])
        assert list(rec) == v["record"], v
        if v["prev"] is not None:                                              # the table stays monotone
            assert rec.real_realtime_start_ns >= v["prev"][0] and rec.virt_realtime_start_ns >= v["prev"][1], v
        # never to the future: a stamp at or after the samples maps to no more than the state's own line gives
        lag = min(max(v["realtime_ns"] - v["coarse_ns"], 0), v["tick_ns"])
        if v["v_realtime_ns"] >= rec.virt_realtime_start_ns:
            for dt in (0, 1, 999, 123456):
                t = v["coarse_ns"] + lag + dt
                line = v["v_realtime_ns"] + (dt // v["k_den"]) * v["k_num"] + ((dt % v["k_den"]) * v["k_num"]) // v["k_den"]
                assert real_to_virtual([Segment(0, 0, 0, 1)], t, page_record=rec) <= line, (v, dt)


def test_page_and_message_vectors():
    for v in VEC["page"]:
        raw = bytes.fromhex(v["hex"])
        page = Page.unpack(raw)
        assert len(raw) == 128 and raw[80:] == bytes(48)
        assert raw[64:80] == bytes(16) or page.record() is not None                 # bytes 64..79: the page record
        assert {k: getattr(page, k) for k in v["fields"]} == v["fields"] and page.pack() == raw and page.valid()
    for v in VEC["message"]:
        raw = bytes.fromhex(v["hex"])
        msg = proto.unpack(raw)
        assert msg._asdict() == v["fields"]
        assert proto.pack(msg.op, kind=msg.kind, id=msg.id, deadline_vmono_ns=msg.deadline_vmono_ns,
                          pid=msg.pid, tid=msg.tid) == raw
    wait, cancel, wake = (bytes.fromhex(v["hex"]) for v in VEC["message"][:3])
    assert proto.pack_wait(kind=proto.KIND_SLEEP, id=1, deadline_vmono_ns=3605000000000, pid=100, tid=100) == wait
    assert proto.pack_cancel(1) == cancel and proto.pack_wake(1, 3605000000000) == wake
    with pytest.raises(ValueError):
        proto.unpack(raw[:31])


# ---- writer and reader --------------------------------------------------------------------
def test_writer_creates_page_and_segments_with_initial_values(tmp_path):
    start = 1775034000 * NS
    fc = FakeClocks(mono=5_000_000_000, lag=3_000_000)
    w = PageWriter(tmp_path, clocks=fc.clocks, **initial_values("sim", start_ns=start, short_wait_ns=100_000_000, clocks=fc.clocks))
    raw = (tmp_path / "now").read_bytes()
    assert raw.hex() == VEC["page"][2]["hex"]                                         # the sim initial page
    assert raw[:64] == bytes.fromhex(VEC["page"][0]["hex"])[:64]                      # bytes 0..63: as typed in above
    assert not (tmp_path / "now.tmp").exists()
    assert os.stat(tmp_path / "now").st_mode & 0o777 == 0o644 == os.stat(tmp_path / "segments").st_mode & 0o777
    assert os.stat(tmp_path / "segments").st_size == SEG_FILE_SIZE == 33_554_432
    # {coarse R0 rounded down to a whole number of seconds from S, S, 0, 1}: here coarse R0 = rt - 3 ms
    assert w.segments() == [Segment(fc.rt - NS, start, 0, 1)] == [w.page_record] and w.page_record_sealed
    assert Page.unpack(raw).record() == w.page_record
    assert real_to_virtual(w.segments(), 1_663_687_647 * NS) % NS == 0                # an image file keeps .000000000
    fc.advance(7 * NS)                                                                # held: time stands still
    assert PageReader(tmp_path / "now", mono=fc.clocks.mono).now() == (5_000_000_000, start) == w.now()
    w.close()

    real = tmp_path / "real"
    real.mkdir()
    w = PageWriter(real, clocks=fc.clocks, **initial_values("real", short_wait_ns=0, clocks=fc.clocks))
    page = w.page()
    assert (page.k_num, page.k_den, page.epoch, page.nsegments, page.seq, page.mode) == (1, 1, 0, 1, 0, 1)
    assert page.v_base_ns == page.real_anchor_ns == fc.mono and page.rt_offset_ns == fc.rt - fc.mono
    coarse = fc.rt - 3_000_000
    assert w.segments() == [Segment(coarse, coarse, 1, 1)] == [w.page_record]         # identity
    assert (page.anchor_realtime_coarse_ns, page.anchor_virt_realtime_ns) == (coarse, coarse)
    fc.advance(5 * NS)
    assert PageReader(real / "now", mono=fc.clocks.mono).now() == (fc.mono, fc.rt)    # V equals the real clocks
    assert real_to_virtual(w.segments(), fc.rt - 123) == fc.rt - 123
    with pytest.raises(ValueError):
        initial_values("sim", short_wait_ns=0, clocks=fc.clocks)


def test_rewrite_changes_rate_and_jumps_without_moving_time_backwards(tmp_path):
    fc = FakeClocks()
    t0, start = fc.mono, 1775034000 * NS
    w = PageWriter(tmp_path, clocks=fc.clocks, **initial_values("sim", start_ns=start, short_wait_ns=0, clocks=fc.clocks))
    reader = PageReader(tmp_path / "now", mono=fc.clocks.mono)

    fc.advance(2 * NS)
    assert w.rewrite(k=(2, 2), target_vmono_ns=None, append_segment=False) == (t0 + 2 * NS, t0)   # release: V unmoved
    fc.advance(NS)
    assert reader.now() == (t0 + NS, start + NS)
    assert w.rewrite(k=(0, 5), target_vmono_ns=None, append_segment=False) == (fc.mono, t0 + NS)  # hold keeps V(now)
    fc.advance(NS)
    assert reader.now()[0] == t0 + NS
    # a target behind V never moves time back; a target ahead becomes the new base
    assert w.rewrite(k=(1, 1_000_000), target_vmono_ns=t0, append_segment=False)[1] == t0 + NS
    assert w.rewrite(k=(1, 1_000_000), target_vmono_ns=t0 + 3600 * NS, append_segment=False) == (fc.mono, t0 + 3600 * NS)
    page = reader.snapshot()
    assert page == w.page() == Page.unpack((tmp_path / "now").read_bytes())
    # four page writes (two seq steps each); the page records of the first three were sealed into the table when the
    # next write replaced them (two more seq steps each: the section that raises nsegments), the fourth is on the page
    assert (page.k_num, page.k_den, page.epoch, page.seq, page.nsegments) == (1, 1_000_000, 4, 8 + 6, 4)
    assert [r[2:] for r in w.segments()] == [(0, 1), (1, 1), (0, 1), (1, 1_000_000)]
    assert page.rt_offset_ns == start - t0 and (tmp_path / "now").read_bytes()[80:] == bytes(48)
    # bytes 64..79: the page record of the state just written (no coarse lag here, so it starts at V_realtime)
    assert page.record() == Segment(fc.rt, start + 3600 * NS, 1, 1_000_000) == w.page_record and not w.page_record_sealed
    with pytest.raises(ValueError):
        w.rewrite(k=(1, 0), target_vmono_ns=None, append_segment=False)
    assert reader.snapshot().seq == 14                                               # a refused write leaves the page alone
    assert w.append_segment() and reader.snapshot().seq == 16 and w.nsegments == 5
    before = (tmp_path / "now").read_bytes()
    with pytest.raises(struct.error):                                # virtual realtime 2^63: beyond the i64 fields
        w.rewrite(k=(1, 1), target_vmono_ns=(1 << 63) - page.rt_offset_ns, append_segment=True)
    after = (tmp_path / "now").read_bytes()
    assert after[:8] == before[:8] and after[12:] == before[12:] and reader.snapshot().seq == 18   # only seq moved
    assert w.page() == reader.snapshot() and w.nsegments == 5 and w.now()[0] == t0 + 3600 * NS


def test_segment_appends_thinning_hooks_and_file_time_mapping(tmp_path):
    fc = FakeClocks(lag=3_000_000)
    start = 1775034000 * NS
    w = PageWriter(tmp_path, clocks=fc.clocks, **initial_values("sim", start_ns=start, short_wait_ns=0, clocks=fc.clocks))
    reader = PageReader(tmp_path / "now", mono=fc.clocks.mono)
    born = fc.mono

    fc.advance(200_000_000)
    assert not w.segment_due()                                     # < 1 s since record 0, offset moved by 0.2 s
    assert w.segment_timer_ns == born + NS
    w.rewrite(k=(1, 1), target_vmono_ns=None, append_segment=False)                  # thinned: caller defers
    assert reader.snapshot().nsegments == 1
    released = w.page_record                                       # on the page only, so far
    assert released == Segment(fc.rt, start, 1, 1) and reader.snapshot().record() == released

    fc.advance(5_000_000)
    target = w.now()[0] + 3600 * NS
    assert w.segment_due(target)                                   # a jump moves the offset by >= 1 s
    w.rewrite(k=(1, 1), target_vmono_ns=target, append_segment=True)
    # the deferred record went to the table when its page record was replaced (thinning never drops a
    # record), then the jump's own
    assert reader.snapshot().nsegments == 3 == w.nsegments and w.segments()[1] == released
    # the jump's record starts at the coarse instant; its virtual start is 3 ms (the coarse lag) before V_realtime(now)
    assert w.segments()[2] == Segment(fc.rt - 3_000_000, start + 5_000_000 + 3600 * NS - 3_000_000, 1, 1)
    assert w.segment_timer_ns == fc.mono + NS and not w.segment_due()

    fc.advance(NS)
    assert w.segment_due()                                         # the deferred-append timer instant
    w.rewrite(k=(1, 1000), target_vmono_ns=None, append_segment=False)
    assert w.append_segment() and reader.snapshot().nsegments == 4 and reader.snapshot().epoch == 3
    fc.advance(10 * NS)
    recs = w.segments()
    assert recs == [Segment.unpack((tmp_path / "segments").read_bytes()[:128], i * 32) for i in range(4)]
    assert [r.k_den for r in recs] == [1, 1, 1, 1000]
    assert all(a.real_realtime_start_ns <= b.real_realtime_start_ns and a.virt_realtime_start_ns <= b.virt_realtime_start_ns
               for a, b in zip(recs, recs[1:]))
    # a file stamped now (coarse clock) maps to the virtual time of that instant, never to the future
    stamp = fc.rt - 3_000_000
    assert 0 <= reader.now()[1] - real_to_virtual(recs, stamp) <= 3_000_000
    # image files older than the episode keep their age relative to the virtual start
    assert real_to_virtual(recs, recs[0].real_realtime_start_ns - 86400 * NS) == start - 86400 * NS

    w._nseg = SEG_FULL_COUNT                                       # 95 % of capacity: appends stop, the clock runs on
    assert SEG_FULL_COUNT == 996_147 and not w.append_segment() and w.segments_full
    w.rewrite(k=(1, 1), target_vmono_ns=None, append_segment=True)
    assert w.nsegments == SEG_FULL_COUNT and reader.snapshot().epoch == 4


def file_time(w, reader, t_ns):
    """A stamp mapped the way a reader of the page maps it: the table records below ``nsegments``
    plus the page record of the same snapshot."""
    page = reader.snapshot()
    recs = w.segments()[:page.nsegments]
    assert page.record() == w.page_record
    return real_to_virtual(recs, t_ns, page_record=page.record())


def test_stamps_since_the_last_page_write_map_through_the_page_record(tmp_path):
    """A regression: a file written after a jump that thinning did not append read up to 1 s before the clock."""
    fc = FakeClocks(lag=600_000, tick=1_000_000)
    start = 1775034000 * NS
    w = PageWriter(tmp_path, clocks=fc.clocks, **initial_values("sim", start_ns=start, short_wait_ns=0, clocks=fc.clocks))
    reader = PageReader(tmp_path / "now", mono=fc.clocks.mono)
    fc.advance(2 * NS)
    w.rewrite(k=(1, 1), target_vmono_ns=None, append_segment=w.segment_due(k=(1, 1)))       # release
    assert w.nsegments == 2 and w.page_record_sealed
    seen = []                                                      # (stamp, what its first stat read)
    for i in range(3):                                             # three sleeps of 0.3 s, each ended by a jump
        fc.advance(50_000_000)
        target = w.now()[0] + 300_000_000
        assert not w.segment_due(target, (1, 1))                   # < 1 s since the append, offset moved by < 1 s
        w.rewrite(k=(1, 1), target_vmono_ns=target, append_segment=False)
        assert w.nsegments == 2 + i and not w.page_record_sealed   # this jump's record is on the page only
        fc.advance(200_000)                                        # the woken program writes a file ...
        stamp, v_now = fc.rt - fc.lag, reader.now()[1]             # ... the kernel stamps it with the coarse clock
        mapped = file_time(w, reader, stamp)
        assert 0 <= v_now - mapped <= fc.lag + 200_000             # never in the future, at most the coarse lag behind
        assert v_now - real_to_virtual(w.segments(), stamp) >= 300_000_000         # the table alone is one jump behind
        seen.append((stamp, mapped))
        # a file keeps the mtime its first stat read: the page record it was mapped through went to the table
        # when the next jump replaced it (thinning defers a record, it never drops one)
        assert [file_time(w, reader, t) for t, _ in seen] == [v for _, v in seen]
    # the deferred append seals the page record itself: the table then gives the same values, and keeps giving them
    fc.advance(NS)
    assert w.append_segment() and w.nsegments == 5 and w.page_record_sealed and w.segments()[-1] == w.page_record
    assert [real_to_virtual(w.segments(), t) for t, _ in seen] == [v for _, v in seen]
    w.rewrite(k=(1, 1_000_000), target_vmono_ns=w.now()[0] + 7200 * NS, append_segment=True)
    assert [file_time(w, reader, t) for t, _ in seen] == [v for _, v in seen]      # a later jump moves no old stamp
    assert w.append_segment() and w.nsegments == 6                 # nothing to seal: no duplicate record


def test_holds_and_releases_always_append_and_never_map_to_the_future(tmp_path):
    """Stamps taken under a hold read the hold instant; after the release a
    stamp never lies ahead of the clock (the record of a release starts on the new line)."""
    fc = FakeClocks(lag=900_000, tick=1_000_000)
    start = 1775034000 * NS
    w = PageWriter(tmp_path, clocks=fc.clocks, **initial_values("sim", start_ns=start, short_wait_ns=0, clocks=fc.clocks))
    reader = PageReader(tmp_path / "now", mono=fc.clocks.mono)
    boot_stamp = fc.rt - fc.lag + 400_000_000                      # a file written under the boot hold
    fc.advance(500_000_000)
    assert file_time(w, reader, boot_stamp) == start               # the hold instant, not start - 1 ns
    assert w.segment_due(k=(1, 1)) and not w.segment_due()         # to a rate above 0: due whatever the thinning says
    w.rewrite(k=(1, 1), target_vmono_ns=None, append_segment=True)
    assert w.nsegments == 2 and file_time(w, reader, boot_stamp) == start == real_to_virtual(w.segments(), boot_stamp)
    release = w.segments()[1]
    assert release == Segment(fc.rt, start, 1, 1)                  # starts where the new line passes the hold instant
    for dt in (0, 100_000, 1_000_000, 3_300_000):                  # files written dt after the release
        fc.advance(dt)
        mapped = file_time(w, reader, fc.rt - fc.lag)
        assert start <= mapped <= reader.now()[1], dt              # A.2's old formula gave start + dt + lag - ...: the future
        assert mapped == real_to_virtual(w.segments(), fc.rt - fc.lag)
    fc.advance(100_000_000)
    assert not w.segment_due(k=(1, 1_000_000)) and w.segment_due(k=(0, 1)) and w.segment_due(k=(0, 7))   # to rate 0: due
    v_hold = w.now()[1]
    w.rewrite(k=(0, 1), target_vmono_ns=None, append_segment=True)
    assert w.nsegments == 3 and w.segments()[2] == Segment(fc.rt, v_hold, 0, 1)      # from the instant of the hold
    tick_stamp = fc.rt - fc.lag                                    # the tick in progress stays on the old record:
    assert v_hold - fc.lag == file_time(w, reader, tick_stamp)     # a file of that tick is not moved by the hold
    fc.advance(177_000_000)                                        # the first milliseconds of a command run under the hold
    held_stamp = fc.rt - fc.lag
    assert file_time(w, reader, held_stamp) == v_hold == reader.now()[1]
    w.rewrite(k=(1, 1), target_vmono_ns=None, append_segment=w.segment_due(k=(1, 1)))
    assert w.nsegments == 4 and file_time(w, reader, held_stamp) == v_hold      # still the hold instant, not 1 ns less
    assert real_to_virtual(w.segments(), held_stamp) == v_hold


def test_a_realtime_step_takes_a_new_page_record(tmp_path):
    fc = FakeClocks(lag=0)
    w = PageWriter(tmp_path, clocks=fc.clocks, **initial_values("real", short_wait_ns=0, clocks=fc.clocks))
    reader = PageReader(tmp_path / "now", mono=fc.clocks.mono)
    fc.advance(3 * NS)
    assert file_time(w, reader, fc.rt) == reader.now()[1] == fc.rt
    fc.rt += 5 * NS                                                # the host's wall clock stepped forward
    assert file_time(w, reader, fc.rt) == reader.now()[1] + 5 * NS            # the old page record is 5 s off ...
    assert w.reanchor() and w.nsegments == 2 and w.page_record_sealed
    assert file_time(w, reader, fc.rt) == reader.now()[1] == fc.rt - 5 * NS   # ... the new one is on the virtual timeline
    assert reader.snapshot().epoch == 0                            # the time function did not change
    recs = w.segments()
    w._nseg = SEG_FULL_COUNT                                       # a full table: the page record is renewed all the same
    fc.rt += 2 * NS
    assert not w.reanchor() and w.segments_full and reader.snapshot().record() == w.page_record
    assert real_to_virtual(recs, fc.rt, page_record=w.page_record) == reader.now()[1]


def test_random_histories_map_every_stamp_once_exactly_and_never_ahead_of_the_clock(tmp_path):
    """Holds, rate changes, jumps and thinned appends in random order under a coarse clock that
    really ticks. Every file stamp reads, at its first stat, at most two ticks behind the clock
    of its write and never ahead of it; every later stat reads the same value, through the page
    record or through the table alone; and stamps map in order."""
    import random
    rates = [(0, 1), (1, 1), (1, 1_000_000), (1, 2), (3, 2), (10, 1)]
    start = 1775034000 * NS
    for seed in range(30):
        rng = random.Random(seed)
        tick = rng.choice([1_000_000, 4_000_000])
        t = {"mono": 5 * NS + rng.randrange(NS), "rt": 1_800_000_000 * NS + rng.randrange(NS)}
        clocks = Clocks(mono=lambda: t["mono"], realtime=lambda: t["rt"], coarse=lambda: t["rt"] // tick * tick, tick_ns=tick)

        def advance(ns):
            t["mono"] += ns
            t["rt"] += ns

        d = tmp_path / str(seed)
        d.mkdir()
        w = PageWriter(d, clocks=clocks, **initial_values("sim", start_ns=start, short_wait_ns=0, clocks=clocks))
        reader = PageReader(d / "now", mono=clocks.mono)
        files, pending, last_file_rt, slack = [], False, 0, 2 * tick * 10 + 2

        def check():
            page, now = reader.snapshot(), w.now()[1]
            recs = w.segments()[:page.nsegments]
            for stamp, first in files:
                got = real_to_virtual(recs, stamp, page_record=page.record())
                assert got == first and got <= now, (seed, stamp, got, first, now)

        for _ in range(150):
            advance(rng.choice([rng.randrange(1, 3000), rng.randrange(1000, 5 * tick), rng.randrange(tick, 3 * NS)]))
            op = rng.random()
            if op < 0.45:                                          # a program writes a file and stats it
                stamp, true = clocks.coarse(), w.now()[1]
                first = file_time(w, reader, stamp)
                assert true - slack <= first <= true, (seed, stamp, first, true)
                files.append((stamp, first))
                last_file_rt = t["rt"]
            elif op < 0.72:                                        # hold, release, or another rate
                k = rng.choice([r for r in rates if r != w.k])
                due = w.segment_due(k=k)
                assert due or (k[0] and w.k[0])                    # to or from rate 0: never thinned
                w.rewrite(k=k, target_vmono_ns=None, append_segment=due)
                pending = not due
            elif op < 0.9 and w.k[0]:                              # a jump, after two quiet ticks ...
                advance(max(0, (last_file_rt // tick + 3) * tick - t["rt"]))
                if w.tick_taken():                                 # ... and never in the tick of a rate change
                    advance((t["rt"] // tick + 1) * tick - t["rt"])
                assert not w.tick_taken()
                target = w.now()[0] + rng.choice([rng.randrange(1, 2000), 300_000_000, 3 * NS, 3600 * NS])
                k = rng.choice([w.k, w.k, (0, 1), (1, 1)])
                due = w.segment_due(target, k)
                w.rewrite(k=k, target_vmono_ns=target, append_segment=due)
                pending = not due
            elif pending and t["mono"] >= w.segment_timer_ns:      # the deferred-append timer
                assert w.append_segment()
                pending = False
            check()
        assert w.append_segment() and w.page_record_sealed
        recs = w.segments()
        assert all(a[0] <= b[0] and a[1] <= b[1] for a, b in zip(recs, recs[1:])), seed          # a monotone table
        assert [real_to_virtual(recs, st) for st, _ in files] == [first for _, first in files], seed
        ordered = [first for _, first in sorted(files)]
        assert ordered == sorted(ordered), seed
        w.close()
        reader.close()


def test_a_writer_started_from_a_saved_table_keeps_the_value_of_every_earlier_stamp(tmp_path):
    """The saved time state of pausing and forking, over random histories. ``table()`` alone reproduces every
    mapping. A writer given it on another host (other clocks, a later date) starts at the saved
    virtual time, and a stamp before its first record reads ``min(old value, saved time)``: the old
    value for every stamp taken up to the save, and for every stamp whatever when the table was saved
    at rate 0 (under a hold). Explicit times keep their encoding: record 0 is the saved one."""
    import random
    rates = [(0, 1), (1, 1), (1, 1_000_000), (1, 2), (3, 2), (10, 1)]
    start = 1775034000 * NS
    for seed in range(40):
        rng = random.Random(seed)
        tick = rng.choice([1_000_000, 4_000_000])
        t = {"mono": 5 * NS + rng.randrange(NS), "rt": 1_800_000_000 * NS + rng.randrange(NS)}
        clocks = Clocks(mono=lambda: t["mono"], realtime=lambda: t["rt"], coarse=lambda: t["rt"] // tick * tick, tick_ns=tick)

        def advance(ns, t=t):
            t["mono"] += ns
            t["rt"] += ns

        d = tmp_path / f"a{seed}"
        d.mkdir()
        w = PageWriter(d, clocks=clocks, **initial_values("sim", start_ns=start, short_wait_ns=0, clocks=clocks))
        files, last_file_rt = [], 0
        for _ in range(rng.randrange(1, 60)):
            advance(rng.choice([rng.randrange(1, 3000), rng.randrange(1000, 5 * tick), rng.randrange(tick, 3 * NS)]))
            op = rng.random()
            if op < 0.4:                                           # a program writes a file
                files.append(clocks.coarse())
                last_file_rt = t["rt"]
            elif op < 0.7:                                         # hold, release, or another rate
                k = rng.choice([r for r in rates if r != w.k])
                w.rewrite(k=k, target_vmono_ns=None, append_segment=w.segment_due(k=k))
            elif w.k[0]:                                           # a jump, after two quiet ticks, thinned or not
                advance(max(0, (last_file_rt // tick + 3) * tick - t["rt"]))
                if w.tick_taken():
                    advance((t["rt"] // tick + 1) * tick - t["rt"])
                target = w.now()[0] + rng.choice([rng.randrange(1, 2000), 300_000_000, 3600 * NS])
                w.rewrite(k=w.k, target_vmono_ns=target, append_segment=w.segment_due(target, w.k))
        held = seed % 2 == 0
        if held and w.k[0]:
            w.rewrite(k=(0, 1), target_vmono_ns=None, append_segment=True)     # the driver's hold
        advance(rng.randrange(tick, 2 * NS))
        files.append(clocks.coarse())                              # a file written just before the save
        body, v_saved, saved_at = w.table(), w.now()[1], clocks.coarse()
        recs = [Segment.unpack(body, i) for i in range(0, len(body), 32)]
        assert len(recs) == w.nsegments + (0 if w.page_record_sealed else 1) and recs[-1] == w.page_record, seed
        spread = set(files) | {recs[0][0] - 86400 * NS, t["rt"] + 1, t["rt"] + NS}
        spread |= {r[0] + dt for r in recs for dt in (-1, 0, 1, 999_999)}
        old = {s: w.file_time(s) for s in spread}
        assert all(real_to_virtual(recs, s) == v for s, v in old.items()), seed       # the body alone
        explicit = [virtual_to_explicit(recs, v) for v in (start - 5, start + 1, v_saved + 86400 * NS)]
        w.close()

        t2 = {"mono": 77 * NS + rng.randrange(NS), "rt": t["rt"] + rng.choice([tick, 5 * NS, 3 * 86400 * NS])}
        clocks2 = Clocks(mono=lambda t2=t2: t2["mono"], realtime=lambda t2=t2: t2["rt"],
                         coarse=lambda t2=t2: t2["rt"] // tick * tick, tick_ns=tick)
        d2 = tmp_path / f"b{seed}"
        d2.mkdir()
        w2 = PageWriter(d2, clocks=clocks2, table=body,
                        **initial_values("sim", start_ns=v_saved, short_wait_ns=0, clocks=clocks2))
        first = w2.page_record
        assert w2.now()[1] == v_saved and w2.k == (0, 1) and w2.restored_segments == len(recs), seed
        assert w2.segments() == [*recs, first] and first[1] >= v_saved and first[0] >= recs[-1][0], seed
        advance(3 * NS, t2)                                        # the new clock runs on: a release, then a jump
        w2.rewrite(k=(1, 1), target_vmono_ns=None, append_segment=True)
        advance(2 * NS, t2)
        w2.rewrite(k=(1, 1), target_vmono_ns=w2.now()[0] + 7200 * NS, append_segment=True)
        for s, v in old.items():
            if s < first.real_realtime_start_ns:
                got = w2.file_time(s)
                assert got == min(v, first.virt_realtime_start_ns), (seed, s)
                assert got == v or not (held or s <= saved_at), (seed, s)
        assert [virtual_to_explicit(w2.segments(), v) for v in (start - 5, start + 1, v_saved + 86400 * NS)] == explicit
        assert 0 <= w2.now()[1] - w2.file_time(clocks2.coarse()) <= 2 * tick * 10 + 2, seed    # new stamps: the new timeline
        w2.close()

    # a host whose clock is behind the table's last record, and bodies that are no tables: refused, nothing written
    for i, (table, rt) in enumerate(((body, recs[-1][0] - 1), (b"", t2["rt"]), (body[:-1], t2["rt"]))):
        other = FakeClocks(rt=rt, tick=tick)
        d3 = tmp_path / f"c{i}"
        d3.mkdir()
        with pytest.raises(TableError):
            PageWriter(d3, clocks=other.clocks, table=table,
                       **initial_values("sim", start_ns=v_saved, short_wait_ns=0, clocks=other.clocks))
        assert not (d3 / "now").exists()
        if (d3 / "segments").exists():
            with open(d3 / "segments", "rb") as f:
                assert f.read(64) == bytes(64)


def test_seqlock_reader_is_consistent_under_a_writer_thread(tmp_path):
    w = PageWriter(tmp_path, **initial_values("real", short_wait_ns=0))
    reader = PageReader(tmp_path / "now")
    reader.STUCK_NS = 30 * NS                      # a loaded machine may park the writer inside its section
    stop = threading.Event()

    def writer():
        i = 0
        while not stop.is_set():
            i += 1
            w.rewrite(k=(1, 1 + i % 2), target_vmono_ns=None, append_segment=False)   # k_den tied to epoch parity

    old = sys.getswitchinterval()
    sys.setswitchinterval(1e-5)
    thread = threading.Thread(target=writer)
    thread.start()
    try:
        last_v, epochs, n, give_up = 0, set(), 0, time.monotonic() + 20
        while n < 20_000 or (len(epochs) <= 20 and time.monotonic() < give_up):
            n += 1
            page, r = reader.read()
            assert page.seq % 2 == 0 and page.k_den == 1 + page.epoch % 2 and page.real_anchor_ns <= r
            v = v_mono(page, r)
            assert v >= last_v                                     # no read ever goes back across rewrites
            last_v = v
            epochs.add(page.epoch)
    finally:
        stop.set()
        thread.join()
        sys.setswitchinterval(old)
    assert len(epochs) > 20 and reader.seq_stuck == 0              # the writer really interleaved


def test_reader_between_the_writers_sample_and_its_stores_never_sees_time_go_back(tmp_path):
    """1/1 -> 0/1: the writer samples the real clock after ``seq`` went odd, so a reader that validated
    the old page (its own clock sample is older) never returned more than the new ``v_base``."""
    fc = FakeClocks()
    seen = []

    def writer_mono():
        if w is not None and w._seq & 1:           # inside the seqlock section
            seen.append(struct_seq())              # what a reader arriving now would find
            sample = fc.mono
            fc.advance(3_000_000)                  # the writer is descheduled between its sample and its stores
            return sample
        return fc.mono

    w = None
    clocks = Clocks(mono=writer_mono, realtime=lambda: fc.rt, coarse=lambda: fc.rt, tick_ns=4_000_000)
    w = PageWriter(tmp_path, clocks=clocks, **initial_values("real", short_wait_ns=0, clocks=clocks))
    reader = PageReader(tmp_path / "now", mono=lambda: fc.mono)
    struct_seq = lambda: int.from_bytes((tmp_path / "now").read_bytes()[8:12], "little")
    fc.advance(NS)
    v_before = reader.now()[0]                     # the last read that validated the old page
    _, base = w.rewrite(k=(0, 1), target_vmono_ns=None, append_segment=False)
    assert seen and all(s & 1 for s in seen)       # a reader inside the section cannot validate
    assert base == v_before                        # V_old at the writer's sample, not at its stores
    assert reader.now()[0] == base >= v_before and struct_seq() % 2 == 0
    fc.advance(NS)
    assert reader.now()[0] == base                 # held


def test_reader_rejects_an_invalid_page_and_survives_a_stuck_writer(tmp_path):
    bad = tmp_path / "bad"
    bad.write_bytes(bytes.fromhex(VEC["page"][0]["hex"]).replace(b"OTIM", b"XTIM"))
    with pytest.raises(PageError):
        PageReader(bad)
    with pytest.raises(FileNotFoundError):
        PageReader(tmp_path / "absent")
    fc = FakeClocks()
    w = PageWriter(tmp_path, clocks=fc.clocks, **initial_values("real", short_wait_ns=0, clocks=fc.clocks))
    reader = PageReader(tmp_path / "now", mono=fc.clocks.mono)
    w._seq_step()                                                  # a writer that died inside its section
    fc.advance(NS)
    assert reader.now()[0] == fc.mono and reader.seq_stuck == 1    # last good snapshot, as the shim does


def test_real_clocks_on_this_platform(tmp_path):
    """macOS and Linux: the real clock is time.clock_gettime_ns(CLOCK_MONOTONIC)."""
    w = PageWriter(tmp_path, **initial_values("real", short_wait_ns=100_000_000))
    before = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
    vmono, vrt = read_now(tmp_path / "now")
    after = time.clock_gettime_ns(time.CLOCK_MONOTONIC)
    assert before <= vmono <= after                                # real mode: V_mono is the kernel clock
    assert abs(vrt - time.time_ns()) < 50_000_000
    time.sleep(0.02)
    assert 20_000_000 <= read_now(tmp_path / "now")[0] - vmono < 2 * NS
    rec = w.segments()[0]
    assert rec.real_realtime_start_ns == rec.virt_realtime_start_ns and abs(rec.real_realtime_start_ns - time.time_ns()) < NS


def test_iso_is_utc_microseconds_truncated():
    assert iso(1775034000 * NS) == "2026-04-01T09:00:00.000000Z"
    assert iso(1775034000 * NS + 999_999_999) == "2026-04-01T09:00:00.999999Z"
    assert iso(0) == "1970-01-01T00:00:00.000000Z"


if __name__ == "__main__" and sys.argv[1:] == ["--write"]:
    VECTORS.parent.mkdir(parents=True, exist_ok=True)
    VECTORS.write_text(dump(build()))
    print(f"wrote {VECTORS}")
