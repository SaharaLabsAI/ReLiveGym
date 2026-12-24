"""Real mode over weeks, clock side: a restarted clock
takes its page and segment file over in place and repairs an odd seq, the clock log is
appended and rotated, a stuck page costs a reader the bound once, and the real-mode clock
does no 20 Hz scanning and writes no per-wake rows."""
import json
import os
import time
from pathlib import Path

from rgym.clock.page import (NS, SEG_FILE_SIZE, Clocks, PageReader, PageWriter, initial_values, read_segments,
                           real_to_virtual)
from rgym.clock.service import ClockConfig, ClockLog, ClockService

MS = 1_000_000


class Wall:
    def __init__(self, mono=5 * NS, rt=1_800_000_000 * NS):
        self.mono, self.rt = mono, rt
        self.clocks = Clocks(mono=lambda: self.mono, realtime=lambda: self.rt, coarse=lambda: self.rt, tick_ns=4 * MS)

    def advance(self, ns):
        self.mono += ns
        self.rt += ns


def writer(d, mode, wall, **kw):
    vals = initial_values(mode, start_ns=1775034000 * NS if mode == "sim" else None, short_wait_ns=0, clocks=wall.clocks)
    return PageWriter(d, clocks=wall.clocks, **vals, **kw)


def test_a_restarted_real_clock_takes_page_and_table_over_in_place(tmp_path):
    wall = Wall()
    w1 = writer(tmp_path, "real", wall, adopt_table=True)
    assert not w1.adopted
    reader = PageReader(tmp_path / "now", mono=wall.clocks.mono)       # a process that started before the restart
    wall.advance(3 * NS)
    wall.rt += 5 * NS                                                  # a forward step: the table gets a lagging record
    assert w1.reanchor() and w1.nsegments == 2
    stamp = wall.rt - NS                                               # a file stamped before the restart ...
    before = w1.file_time(stamp)
    inodes = [os.stat(tmp_path / n).st_ino for n in ("now", "segments")]
    w1.close()                                                         # the clock dies

    wall.advance(2 * NS)
    w2 = writer(tmp_path, "real", wall, adopt_table=True)
    assert [os.stat(tmp_path / n).st_ino for n in ("now", "segments")] == inodes      # no rename
    assert os.stat(tmp_path / "segments").st_size == SEG_FILE_SIZE                    # never truncated
    assert (w2.adopted, w2.repaired, w2.adopted_segments, w2.nsegments) == (True, False, 2, 3)
    page = reader.snapshot()                                           # the old mapping sees the new clock
    assert page.epoch == 1 and page.seq % 2 == 0 and page.nsegments == 3
    assert reader.now() == (wall.mono, wall.rt)                        # real mode resampled the wall clock
    assert w2.file_time(stamp) == before                               # ... and the file keeps its time
    assert w2.segments()[:2] == read_segments(tmp_path / "segments", 2)
    assert w2.file_time(wall.rt + NS) == wall.rt + NS                  # new stamps: identity again
    w2.close()


def test_a_restart_repairs_a_page_left_mid_write(tmp_path):
    wall = Wall()
    w1 = writer(tmp_path, "real", wall)
    reader = PageReader(tmp_path / "now", mono=wall.clocks.mono)
    w1._seq_step()                                                     # killed inside its write section
    w1.close()
    t0 = time.monotonic()
    reader.now()
    assert reader.seq_stuck == 1 and time.monotonic() - t0 >= 0.1     # the bound, once
    w2 = writer(tmp_path, "real", wall, adopt_table=True)
    assert w2.repaired and reader.snapshot().seq % 2 == 0
    stuck = reader.seq_stuck
    wall.advance(NS)
    assert reader.now() == (wall.mono, wall.rt) and reader.seq_stuck == stuck
    w2.close()


def test_a_sim_restart_keeps_the_inode_and_starts_a_fresh_table(tmp_path):
    wall = Wall()
    w1 = writer(tmp_path, "sim", wall)
    w1.rewrite(k=(1, 1), target_vmono_ns=None, append_segment=True)
    ino = os.stat(tmp_path / "now").st_ino
    w1.close()
    w2 = writer(tmp_path, "sim", wall, adopt_table=True)               # not a real-mode page: nothing adopted
    assert os.stat(tmp_path / "now").st_ino == ino and w2.adopted and w2.adopted_segments == 0
    assert w2.nsegments == 1 and w2.segments() == [w2.page_record] and w2.k == (0, 1)
    w2.close()


def test_a_reader_spends_the_stuck_bound_once(tmp_path):
    wall = Wall()
    w = writer(tmp_path, "real", wall)
    reader = PageReader(tmp_path / "now", mono=wall.clocks.mono)
    w._seq_step()                                                      # odd, and stays odd
    reader.now()
    t0 = time.monotonic()
    for _ in range(50):
        reader.now()
    assert time.monotonic() - t0 < 0.05 and reader.seq_stuck == 51
    w._seq_step()                                                      # readable again
    reader.now()
    assert reader.seq_stuck == 51
    w.close()


def test_clock_log_appends_across_restarts_and_rotates(tmp_path):
    path = tmp_path / "clock.jsonl"
    log = ClockLog(path)
    assert [log.write({"ev": e}) for e in "ab"] == [1, 2]
    log.close()
    with open(path, "ab") as f:
        f.write(b'{"seq":3,"ev":"to')                                  # a row torn by the kill
    log = ClockLog(path)
    assert log.write({"ev": "c"}) == 3                                 # seq continues after the last whole row
    assert log.read_raw(0, 10) == ([b'{"seq":3,"ev":"c"}'], 3)         # served: this process's rows
    assert log.rotate() == tmp_path / "clock.jsonl.1" and log.write({"ev": "d"}) == 4
    log.rotate()
    log.write({"ev": "e"})
    log.close()
    assert ClockLog(path).seq == 5
    rows = []
    for p in [tmp_path / "clock.jsonl.1", tmp_path / "clock.jsonl.2", path]:
        rows += [json.loads(x) for x in p.read_bytes().split(b"\n") if x.startswith(b'{"seq"') and x.endswith(b"}")]
    assert [(r["seq"], r["ev"]) for r in rows] == [(1, "a"), (2, "b"), (3, "c"), (4, "d"), (5, "e")]


async def test_real_mode_rotates_instead_of_dropping_and_does_no_sim_work(kit):
    svc = await kit.start(mode="real", log_max_mb=0.002)                # about 2 KiB per file
    a = kit.shim(svc)
    for i in range(1, 41):                                             # forty waits, each woken by flow
        a.wait(i, svc.V() + 50 * MS)
        svc.drain_all()
        svc.service()
        x, _ = svc.flow_timer_target()
        assert x == svc.V() + 50 * MS                                  # no near-deadline stage
        assert "tick" not in svc._timers                               # no 20 Hz scanning
        svc.wall.advance(50 * MS)
        assert len(a.wakes()) == 1
        a.cancel(i)
        svc.hold(f"h{i}")                                              # rows that are logged in real mode too
    assert kit.rows(svc, "flow") == [] and svc.state()["flow_wakes"] == 40
    assert svc.log_dropped == 0 and svc.log_rotations >= 2 and svc.log.size < 4096
    rows = []
    for p in [*svc.log.rotated(), svc.log.path]:
        rows += [json.loads(x) for x in Path(p).read_text().splitlines()]
    assert [r["seq"] for r in rows] == list(range(1, len(rows) + 1))
    assert len([r for r in rows if r["ev"] == "hold"]) == 40 and kit.rows(svc, "log_rotated")

    sim = await kit.start(rate_tools=(1, 1))
    sim.release("boot")
    b = kit.shim(sim)
    b.wait(1, sim.V() + 10 * NS)
    sim.drain_all()
    sim.service()
    assert "tick" in sim._timers and sim.flow_timer_target()[0] == sim.V() + 10 * NS - 100 * MS


async def test_a_restarted_service_appends_its_log_and_adopts_the_page(kit):
    d = kit.short_dir()
    wall = kit.FakeWall()

    async def start():
        cfg = ClockConfig(mode="real", vtime_dir=d, clock_log=d / "clock.jsonl", quiescence="registered-only")
        svc = ClockService(cfg, kit.FakeProvider(), clocks=wall.clocks, call_at=wall.call_at)
        svc.start(run_advance=False)
        return svc

    first = await start()
    first.hold("x")
    last = first.log.seq
    await first.stop()
    second = await start()
    try:
        row = second.log.read(0, 10)[0]
        assert row["ev"] == "start" and row["seq"] == last + 1 and row["page_adopted"]
        assert second.state()["page"] == {"adopted": True, "repaired": False, "segments_adopted": 1}
    finally:
        await second.stop()
