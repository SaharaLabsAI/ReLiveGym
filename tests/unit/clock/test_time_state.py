"""The clock's time state out and in:
``GET /time_state`` with its table, and a clock that starts from the saved pair. The property that
matters: a stamp taken before the new start reads the virtual time it read under the old clock."""
import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from rgym import ctl
from rgym.clock import timestate
from rgym.clock.page import (NS, PageReader, PageWriter, Segment, initial_values, iso, read_segments, real_to_virtual,
                           virtual_to_explicit)
from rgym.clock.protocol import SEG_SIZE, SEG_STRUCT
from rgym.clock.service import ClockConfig, ClockService, RestoreError

MS = 1_000_000
CREEP = (1, 1_000_000)


def save(folder, doc, table):
    """What the driver does with the two answers: ``<folder>/clock/state.json`` and ``segments.bin``."""
    d = Path(folder) / "clock"
    d.mkdir(parents=True, exist_ok=True)
    (d / "state.json").write_bytes(doc if isinstance(doc, bytes) else json.dumps(doc).encode())
    if table is not None:
        (d / "segments.bin").write_bytes(table)
    return Path(folder)


def reads(svc, t_ns):
    """A kernel stamp as a process under the time library reads it now: the table records below the
    page's nsegments and the page record of the same snapshot."""
    reader = PageReader(svc.dir / "now", mono=svc.clocks.mono)
    try:
        page = reader.snapshot()
    finally:
        reader.close()
    got = real_to_virtual(read_segments(svc.dir / "segments", page.nsegments), t_ns, page_record=page.record())
    assert got == svc.page.file_time(t_ns)
    return got


def records(body):
    return [Segment.unpack(body, i) for i in range(0, len(body), SEG_SIZE)]


async def test_a_clock_started_from_a_saved_state_maps_every_earlier_stamp_as_before(kit, api):
    wall = kit.FakeWall(coarse_ticks=True)
    old = await kit.start(wall=wall, rate_tools=(1, 1))
    files = []                                     # stamps the kernel gave files of the agent
    touch = lambda: files.append(wall.clocks.coarse())
    touch()                                        # under the boot hold
    wall.advance(2 * NS + 300_000)
    old.release("boot")                            # a rate change from 0
    wall.advance(700 * MS)
    touch()
    a = kit.shim(old)
    a.wait(1, old.V() + 3600 * NS)
    wall.advance(5 * MS)                           # quiet ticks: that file was written before the jump
    await old.advance_once()                       # a jump of an hour
    a.cancel(1)
    wall.advance(250_000)
    touch()                                        # written in the tick of the jump
    old.set_model_inflight(1, 1)                   # a rate change that thinning keeps on the page for a while
    wall.advance(400 * MS)
    touch()
    old.set_model_inflight(0, 2)
    wall.advance(30 * MS)
    a.wait(2, old.V() + 300 * MS)
    await old.advance_once()                       # a jump of less than a second
    a.cancel(2)
    wall.advance(3 * MS)
    touch()
    old.hold("ckpt")                               # the driver's hold: the state is saved under it
    wall.advance(177 * MS)
    touch()                                        # the agent's programs still run, at the held instant
    assert old.jumps == 2 and old.page.k == (0, 1)

    c = await api(old)
    st = await (await c.get("/time_state")).json()
    r = await c.get("/time_state/segments")
    body = await r.read()
    assert r.status == 200 and r.content_type == "application/octet-stream"
    assert len(body) == st["segments_bytes"] == SEG_SIZE * st["nsegments"] and st["nsegments"] >= 6
    assert hashlib.sha256(body).hexdigest() == st["segments_sha256"]
    assert (st["version"], st["mode"], st["holds"], st["ended"], st["end_iso"]) == (1, "sim", ["ckpt"], False, None)
    assert st["v_realtime_ns"] == old.state()["v_realtime_ns"] and st["v_realtime_iso"] == iso(st["v_realtime_ns"])
    assert st["t_wall_ns"] == wall.rt
    saved = records(body)
    kinds = [(r.k_num, r.k_den) for r in saved]
    assert kinds[0] == (0, 1) and kinds[-1] == (0, 1) and (1, 1) in kinds and CREEP in kinds     # hold, flow, creep, hold

    # a spread of stamps: the files, an image file older than the episode, every record's edges, the save, later
    spread = set(files) | {saved[0][0] - 86400 * NS, saved[0][0] - 1, wall.rt, wall.rt + 1, wall.rt + 3600 * NS}
    for rec in saved:
        spread |= {rec[0] - 1, rec[0], rec[0] + 1, rec[0] + 999_999, rec[0] + 5 * MS}
    spread |= {(x[0] + y[0]) // 2 for x, y in zip(saved, saved[1:])}
    before = {t: reads(old, t) for t in sorted(spread)}
    assert all(real_to_virtual(saved, t) == v for t, v in before.items())      # the body alone gives every value
    assert len(set(before.values())) > 12 and max(before.values()) == st["v_realtime_ns"]

    # another host, three days later: its monotonic clock has nothing in common with the first one's
    restore = save(kit.short_dir(), st, body)
    wall2 = kit.FakeWall(mono=77 * NS, rt=wall.rt + 3 * 86400 * NS + 123_456_789, coarse_ticks=True)
    new = await kit.start(wall=wall2, rate_tools=(1, 1), restore_dir=restore)
    state = new.state()
    assert state["v_realtime_ns"] == st["v_realtime_ns"] and state["start_iso"] == st["v_realtime_iso"]   # not RGYM_START
    assert (state["holds"], state["rate"], state["restored"], state["ended"]) == (["boot"], [0, 1], True, False)
    assert kit.rows(new, "start")[0]["restored"] == {"v_realtime_iso": st["v_realtime_iso"], "segments": st["nsegments"]}
    table = new.page.segments()
    assert table[:-1] == saved and len(table) == st["nsegments"] + 1                 # the saved records, then one
    first = table[-1]                                                                # the record of the new state
    assert first == new.page.page_record and (first.k_num, first.k_den) == (0, 1)
    assert first.virt_realtime_start_ns == st["v_realtime_ns"] and first.real_realtime_start_ns > max(spread)
    assert {t: reads(new, t) for t in before} == before

    # the new clock runs on: old stamps keep their values, new ones are on the new timeline
    wall2.advance(1500 * MS)
    new.release("boot")
    b = kit.shim(new)
    b.wait(1, new.V() + 600 * NS)
    wall2.advance(5 * MS)
    await new.advance_once()
    assert new.jumps == 1 and new.state()["v_realtime_ns"] >= st["v_realtime_ns"] + 600 * NS
    wall2.advance(250_000)
    now = new.state()["v_realtime_ns"]
    assert now - MS < reads(new, wall2.clocks.coarse()) <= now
    assert {t: reads(new, t) for t in before} == before
    # a file restored between the save and the new start (its change time) reads the saved instant
    assert reads(new, first.real_realtime_start_ns - 60 * NS) == st["v_realtime_ns"]
    # explicit times (touch -d) are encoded against record 0, which is the saved one
    later = now + 86400 * NS
    assert virtual_to_explicit(new.page.segments(), later) == virtual_to_explicit(saved, later)
    assert new.page.file_time(virtual_to_explicit(saved, later), explicit=True) == later


async def test_time_state_carries_a_page_record_the_table_has_not_sealed_and_a_clock_starts_from_it(kit, api):
    svc = await kit.start(rate_tools=(1, 1), end_ns=kit.START_NS + 3600 * NS)
    c = await api(svc)
    svc.wall.advance(2 * NS)
    svc.release("boot")
    svc.wall.advance(200 * MS)
    svc.set_model_inflight(1, 1)                   # thinned: the record of this state is on the page only
    assert svc.page.nsegments == 2 and not svc.page.page_record_sealed
    st = await (await c.get("/time_state")).json()
    body = await (await c.get("/time_state/segments")).read()
    assert st["nsegments"] == 3 and len(body) == st["segments_bytes"] == 96
    assert records(body) == [*svc.page.segments(), svc.page.page_record]
    assert st["segments_sha256"] == hashlib.sha256(body).hexdigest()
    assert (st["mode"], st["holds"], st["ended"], st["end_iso"]) == ("sim", [], False, "2026-04-01T10:00:00.000000Z")
    stamp = svc.wall.rt                            # the instant of the save, with no hold: the clock creeps on
    taken = [stamp - 86400 * NS, stamp - 2 * NS, stamp - 150 * MS, stamp]
    before = [svc.page.file_time(t) for t in taken]
    assert real_to_virtual(records(body), stamp) == before[-1] == st["v_realtime_ns"]
    svc.wall.advance(NS)                           # the deferred append seals that record: the body is the same
    assert svc.page.nsegments == 3 and svc.page.page_record_sealed
    again = await (await c.get("/time_state")).json()
    assert again["segments_sha256"] == st["segments_sha256"] and again["v_realtime_ns"] > st["v_realtime_ns"]
    assert await (await c.get("/time_state/segments")).read() == body

    # a clock started from the first answer: the unsealed record is a table record there
    wall2 = kit.FakeWall(mono=3 * NS, rt=stamp + 30 * NS)
    new = await kit.start(wall=wall2, rate_tools=(1, 1), restore_dir=save(kit.short_dir(), st, body))
    assert new.state()["v_realtime_ns"] == st["v_realtime_ns"] and new.page.segments()[:3] == records(body)
    assert [new.page.file_time(t) for t in taken] == before          # every stamp taken up to the save
    # a stamp between the save and this start: the saved table alone runs on at its last rate, the new clock
    # reads the saved instant (nothing reads ahead of the clock)
    assert real_to_virtual(records(body), stamp + 10 * NS) == st["v_realtime_ns"] + 10_000
    assert new.page.file_time(stamp + 10 * NS) == st["v_realtime_ns"]


async def test_a_real_clock_adopts_the_saved_table_and_a_live_page_comes_first(kit):
    wall = kit.FakeWall()
    first = await kit.start(mode="real", wall=wall)
    wall.advance(1500 * MS)
    wall.rt += 5 * NS                              # the host's clock stepped forward: a second record, 5 s behind
    wall.advance(NS)
    assert first.page.nsegments == 2
    stamps = [wall.rt - 86400 * NS, wall.rt - 6 * NS - 400 * MS, wall.rt - 500 * MS, wall.rt]
    before = [first.page.file_time(t) for t in stamps]
    assert before[-1] == wall.rt - 5 * NS == first.state()["v_realtime_ns"]
    st = first.time_state()
    restore = save(kit.short_dir(), st, first.page.table())

    d = kit.short_dir()
    wall2 = kit.FakeWall(mono=9 * NS, rt=wall.rt + 3600 * NS)
    made = []

    async def start():
        cfg = ClockConfig(mode="real", vtime_dir=d, clock_log=d / "clock.jsonl", quiescence="registered-only",
                          restore_dir=restore)
        svc = ClockService(cfg, kit.FakeProvider(), clocks=wall2.clocks, call_at=wall2.call_at)
        svc.start(run_advance=False)
        made.append(svc)
        return svc

    try:
        second = await start()                     # the stack came back: no page, so the saved table is used
        assert second.state()["restored"] and second.page.restored_segments == 2 and second.page.nsegments == 3
        assert second.state()["v_realtime_ns"] == wall2.rt             # real mode starts on the wall clock, as always
        assert [second.page.file_time(t) for t in stamps] == before
        assert second.page.file_time(wall2.rt + NS) == wall2.rt + NS   # new stamps: the identity again
        assert second.log.read(0, 10)[0]["restored"] == {"v_realtime_iso": st["v_realtime_iso"], "segments": 2}
        await second.stop()
        wall2.advance(2 * NS)
        third = await start()                      # an in-place restart: the live page's table is the newer one
        assert not third.state()["restored"] and third.page.restored_segments == 0
        assert third.state()["page"] == {"adopted": True, "repaired": False, "segments_adopted": 3}
        assert third.log.read(0, 10)[0]["restored"] is None
        assert [third.page.file_time(t) for t in stamps] == before
    finally:
        for svc in made:
            await svc.stop()


async def test_a_state_saved_at_the_window_end_starts_ended_unless_rgym_end_is_later(kit):
    end = kit.START_NS + 3600 * NS
    old = await kit.start(rate_tools=CREEP, end_ns=end)
    old.release("boot")
    a = kit.shim(old)
    a.wait(1, old.V() + 7200 * NS)
    await old.advance_once()                       # stands at its end, as at an episode's final checkpoint
    st = old.time_state()
    assert st["ended"] and st["holds"] == ["window_end"] and st["end_iso"] == iso(end) == st["v_realtime_iso"]
    restore = save(kit.short_dir(), st, old.page.table())

    wall = kit.FakeWall(rt=old.wall.rt + 60 * NS)
    same = await kit.start(wall=wall, rate_tools=CREEP, end_ns=end, restore_dir=restore)       # RGYM_END as it was
    assert same.ended and same.state()["holds"] == ["boot", "window_end"] and same.state()["v_realtime_ns"] == end
    assert kit.rows(same, "end") and same.set_window_end(end + 60 * NS)["holds"] == ["boot"] and not same.ended
    # the state's own end is information: a fork with a later RGYM_END runs on from the saved time
    fork = await kit.start(wall=kit.FakeWall(rt=wall.rt), rate_tools=CREEP, end_ns=end + 3600 * NS, restore_dir=restore)
    st2 = fork.state()
    assert (st2["ended"], st2["holds"], st2["v_realtime_ns"], st2["end_iso"]) == (False, ["boot"], end, iso(end + 3600 * NS))
    fork.release("boot")
    b = kit.shim(fork)
    b.wait(1, fork.V() + 600 * NS)
    await fork.advance_once()
    assert len(b.wakes()) == 1 and fork.state()["v_realtime_ns"] == end + 600 * NS


async def test_an_unusable_state_stops_the_start_and_no_state_starts_as_always(kit):
    src = await kit.start(rate_tools=CREEP)
    src.wall.advance(2 * NS)
    src.release("boot")
    src.wall.advance(NS)
    src.hold("ckpt")
    st, body = src.time_state(), src.page.table()
    assert timestate.load(save(kit.short_dir(), st, body), "sim").table == body

    def described(table):
        return dict(st, nsegments=len(table) // SEG_SIZE, segments_bytes=len(table),
                    segments_sha256=hashlib.sha256(table).hexdigest())

    no_den = body[:-SEG_SIZE] + SEG_STRUCT.pack(*records(body)[-1][:2], 1, 0, 0)       # a reader divides by k_den
    unordered = body + records(body)[0].pack()
    cases = {"version": (dict(st, version=2), body), "mode": (dict(st, mode="real"), body),
             "time": (dict(st, v_realtime_ns="2026-04-01"), body), "not json": (b"{", body),
             "hash": (st, body[:-1] + bytes([body[-1] ^ 1])), "length": (st, body + body[-SEG_SIZE:]),
             "torn": (described(body[:-1]), body[:-1]), "count": (dict(st, nsegments=st["nsegments"] + 1), body),
             "no table": (st, None), "rate": (described(no_den), no_den), "order": (described(unordered), unordered)}
    for name, (doc, table) in cases.items():
        try:
            timestate.load(save(kit.short_dir(), doc, table), "sim")
        except RestoreError:
            continue
        pytest.fail(f"a state with a wrong {name} was loaded")

    async def refused(restore, wall):
        d = kit.short_dir()
        cfg = ClockConfig(mode="sim", start_ns=kit.START_NS, vtime_dir=d, clock_log=d / "clock.jsonl",
                          quiescence="registered-only", restore_dir=restore)
        svc = ClockService(cfg, kit.FakeProvider(), clocks=wall.clocks, call_at=wall.call_at)
        with pytest.raises(RestoreError):
            svc.start(run_advance=False)
        assert not svc.ready and svc.page is None
        assert not any((d / name).exists() for name in ("now", "sock", "clock.jsonl"))

    await refused(save(kit.short_dir(), dict(st, version=2), body), kit.FakeWall(rt=src.wall.rt + NS))
    behind = kit.FakeWall(rt=records(body)[-1].real_realtime_start_ns - 1)           # this host's clock is behind the table
    await refused(save(kit.short_dir(), st, body), behind)

    # no directory, an empty one, or one with another service's files only: the clock starts as it always did
    other = kit.short_dir()
    (other / "gate").mkdir()
    for restore in (None, kit.short_dir() / "absent", kit.short_dir(), other):
        svc = await kit.start(rate_tools=CREEP, restore_dir=restore)
        assert svc.state()["v_realtime_ns"] == kit.START_NS and not svc.state()["restored"]
        assert kit.rows(svc, "start")[0]["restored"] is None and svc.page.nsegments == 1


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_the_process_exits_2_on_an_unusable_state_and_serves_from_a_usable_one(kit, tmp_path):
    start = 1775034000 * NS                        # 2026-04-01T09:00:00Z
    w = PageWriter(tmp_path, **initial_values("sim", start_ns=start, short_wait_ns=0))       # this host's real clocks
    w.rewrite(k=(1, 1), target_vmono_ns=w.now()[0] + 7200 * NS, append_segment=True)
    w.rewrite(k=(0, 1), target_vmono_ns=None, append_segment=True)
    body, v_saved = w.table(), w.now()[1]
    w.close()
    doc = timestate.describe(mode="sim", v_realtime_ns=v_saved, t_wall_ns=time.time_ns(), holds=["ckpt"], ended=False,
                             end_ns=None, table=body)
    assert v_saved >= start + 7200 * NS and doc["nsegments"] == 3

    def run(restore, vtime, port):
        env = {**os.environ, "RGYM_MODE": "sim", "RGYM_START": "2026-04-01T09:00:00Z", "RGYM_QUIESCENCE": "registered-only",
               "RGYM_VTIME_DIR": str(vtime), "RGYM_CLOCK_LOG": str(vtime / "state" / "clock.jsonl"),
               "RGYM_RESTORE_DIR": str(restore)}
        return subprocess.Popen([sys.executable, "-m", "rgym.clock", "--host", "127.0.0.1", "--port", str(port)],
                                env=env, stderr=subprocess.PIPE)

    d = kit.short_dir()
    bad = run(save(d / "bad", dict(doc, version=7), body), d / "v1", _free_port())
    err = bad.communicate(timeout=20)[1].decode().strip().splitlines()
    assert bad.returncode == 2 and len(err) == 1 and "state.json" in err[0]       # one line that names the file
    assert not (d / "v1" / "now").exists()

    port = _free_port()
    proc = run(save(d / "good", doc, body), d / "v2", port)
    url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                if ctl.request("GET", url + "/health", None, 1)[0] == 200:
                    break
            except OSError:
                pass
            assert proc.poll() is None and time.monotonic() < deadline, "clock did not come up"
            time.sleep(0.02)
        st = json.loads(ctl.request("GET", url + "/state", None, 5)[1])
        assert (st["v_realtime_ns"], st["holds"], st["rate"], st["restored"]) == (v_saved, ["boot"], [0, 1], True)
        ts = json.loads(ctl.request("GET", url + "/time_state", None, 5)[1])
        table = ctl.request("GET", url + "/time_state/segments", None, 5)[1]
        assert ts["nsegments"] == 4 and table[:len(body)] == body and ts["v_realtime_ns"] == v_saved
    finally:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    assert proc.returncode == 0, proc.stderr.read().decode()
