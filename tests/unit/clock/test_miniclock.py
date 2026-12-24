"""shim/tests/miniclock.py writes the same page and the same records as rgym.clock.

miniclock is the shim suite's stand-in clock and imports nothing from ``rgym``, so the contract is
written twice. These tests hold the two together: the record arithmetic against the shared
vector file, and a short run of the real script read back with ``rgym.clock.page``."""
import json
import os
import signal
import socket
import subprocess
import sys
import time
import types
from pathlib import Path

import rgym.clock
from rgym.clock import protocol as proto
from rgym.clock.page import NS, PageReader, read_segments, real_to_virtual

MINICLOCK = Path(__file__).resolve().parents[3] / "shim" / "tests" / "miniclock.py"
VEC = json.loads((Path(rgym.clock.__file__).parent / "testdata" / "wire_vectors.json").read_text())
START_NS = 1775034000 * NS
MS = 1_000_000


def _module():
    """The script as a module, without leaving a __pycache__ in shim/tests."""
    mod = types.ModuleType("miniclock_under_test")
    mod.__file__ = str(MINICLOCK)
    exec(compile(MINICLOCK.read_text(), str(MINICLOCK), "exec"), mod.__dict__)
    return mod


def test_miniclock_record_arithmetic_matches_the_vectors():
    mc = _module()
    assert mc.PAGE.format == proto.PAGE_STRUCT.format and mc.PAGE.size == proto.PAGE_USED
    assert (mc.OFF_A_REAL, mc.OFF_A_VIRT) == (proto.PAGE_OFF_ANCHOR_REAL, proto.PAGE_OFF_ANCHOR_VIRT)
    for v in VEC["record0"]:
        assert list(mc.record0(v["coarse_ns"], v["start_ns"])) == v["record"], v
    for v in VEC["append"]:
        got = mc.make_record(v["prev"], v["coarse_ns"], v["realtime_ns"], v["tick_ns"], v["v_realtime_ns"],
                             (v["k_num"], v["k_den"]), v["jump"])
        assert list(got) == v["record"], v


def test_miniclock_page_writes_equal_the_clocks_for_the_same_clock_readings(tmp_path):
    """The two writers driven through the same history under the same (fake) real clocks: after
    every step the 128 page bytes and the segment tables are equal."""
    from types import SimpleNamespace

    from rgym.clock.page import Clocks, PageWriter, initial_values

    mc = _module()
    tick = 1_000_000
    t = {"mono": 5 * NS + 123_456, "rt": 1_800_000_000 * NS + 300_000}
    coarse = lambda: t["rt"] // tick * tick
    mc.mono = lambda: t["mono"]
    mc.time = SimpleNamespace(CLOCK_REALTIME=0, clock_gettime_ns=lambda cid: coarse() if cid == mc.COARSE else t["rt"])
    mc.COARSE = 5                                  # any id but CLOCK_REALTIME's stand-in above

    def advance(ns):
        t["mono"] += ns
        t["rt"] += ns

    clocks = Clocks(mono=lambda: t["mono"], realtime=lambda: t["rt"], coarse=coarse, tick_ns=tick)
    (tmp_path / "rgym").mkdir()
    w = PageWriter(tmp_path / "rgym", clocks=clocks, **initial_values("sim", start_ns=START_NS, short_wait_ns=100 * MS, clocks=clocks))
    seg0, page0 = w.segments()[0], w.page()

    m = mc.MiniClock.__new__(mc.MiniClock)         # the page and table state of a started miniclock, without its sockets
    m.mm = bytearray(w.page().pack())
    m.seg_fd = os.open(tmp_path / "mini.segments", os.O_RDWR | os.O_CREAT, 0o644)
    os.pwrite(m.seg_fd, mc.SEG.pack(*mc.record0(coarse(), START_NS), 0), 0)
    m.tick, m.rt_offset, m.k = tick, page0.rt_offset_ns, (0, 1)
    m.v_base = m.anchor = page0.v_base_ns
    m.seq = m.epoch = 0
    m.nseg, m.rec, m.rec_sealed = 1, tuple(seg0), True
    m.last_append_mono, m.last_append_offset, m.segment_pending = t["mono"], START_NS - t["rt"], False
    mini_table = lambda: [mc.SEG.unpack(os.pread(m.seg_fd, 32, 32 * i))[:4] for i in range(m.nseg)]

    def same(step):
        assert bytes(m.mm) == w.page().pack() == (tmp_path / "rgym" / "now").read_bytes(), step
        assert mini_table() == [tuple(r) for r in w.segments()], step
        assert m.rec == tuple(w.page_record) and m.rec_sealed == w.page_record_sealed, step

    def both(k, target, step):
        due = w.segment_due(target, k)
        w.rewrite(k=k, target_vmono_ns=target, append_segment=due)
        m.rewrite(k, target)
        assert m.segment_pending == (not due), step
        same(step)

    same("start")
    advance(40 * MS + 250_000)
    both((1, 1_000_000), None, "release")                      # from rate 0: appended at once, starts at its instant
    advance(20 * MS + 100_000)
    both((1, 1_000_000), w.now()[0] + 300 * MS, "sub-second jump")     # thinned; starts at the coarse instant
    advance(3 * MS)
    both((2, 2), None, "creep to 1/1")                         # thinned; the jump's record is sealed first
    advance(400_000)
    both((1, 1), w.now()[0] + 3600 * NS, "jump in the tick of the rate change")       # (the services never do this)
    advance(1200 * MS)
    both((1, 1), w.now()[0] + 5 * NS, "jump a second later")
    advance(7 * MS + 1)
    both((0, 3), None, "hold")
    advance(NS)
    both((3, 2), None, "release to 3/2")
    advance(50 * MS)
    both((1, 1_000_000), None, "to creep")
    advance(NS)
    assert w.append_segment() and m.deferred_append() is None  # the 1 s timer of both
    same("deferred append")
    assert len(w.segments()) == 9 and bytes(m.mm[80:]) == bytes(48)
    os.close(m.seg_fd)
    w.close()


def _until(cond, what, timeout=10.0):
    end = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < end, what
        time.sleep(0.002)


def test_miniclock_page_and_segments_read_back_with_the_clocks_reader(kit):
    d = kit.short_dir()
    vt, pidfile = d / "vt", d / "pid"
    # the script names socket.SOCK_CLOEXEC, which only Linux has (Python sockets are close-on-exec anyway)
    run = ("import runpy, socket, sys; socket.SOCK_CLOEXEC = getattr(socket, 'SOCK_CLOEXEC', 0); "
           "sys.argv = sys.argv[1:]; runpy.run_path(sys.argv[0], run_name='__main__')")
    proc = subprocess.Popen([sys.executable, "-c", run, str(MINICLOCK), "--dir", str(vt), "--start", "2026-04-01T09:00:00Z",
                             "--rate", "1/1000000", "--short-wait-ms", "100", "--log", str(d / "clock.jsonl"),
                             "--pidfile", str(pidfile)], stderr=subprocess.PIPE)
    try:
        _until(lambda: pidfile.exists() or proc.poll() is not None, "miniclock did not come up")
        assert proc.poll() is None, proc.stderr.read().decode()
        reader = PageReader(vt / "now")
        look = lambda: (lambda page: (page, read_segments(vt / "segments", page.nsegments)))(reader.snapshot())

        page, recs = look()                        # held at the start instant; the page record is record 0
        assert (vt / "now").read_bytes()[80:] == bytes(48) and (page.k_num, page.k_den, page.nsegments) == (0, 1, 1)
        assert page.record() == recs[0] and recs[0][1:] == (START_NS, 0, 1)
        assert (recs[0].real_realtime_start_ns - START_NS) % NS == 0 and 0 <= time.time_ns() - recs[0].real_realtime_start_ns < 60 * NS
        assert real_to_virtual(recs, 1_663_687_647 * NS, page_record=page.record()) % NS == 0     # image files keep .000000000
        assert real_to_virtual(recs, time.time_ns(), page_record=page.record()) == START_NS        # written under the hold

        t_release = time.monotonic()
        os.kill(proc.pid, signal.SIGUSR2)          # release: a change from rate 0 is appended at once, whatever the thinning
        _until(lambda: reader.snapshot().k_num != 0, "no release")
        page, recs = look()
        assert page.nsegments == 2 and page.record() == recs[1] and recs[1][1:] == (START_NS, 1, 1_000_000)
        assert recs[1].real_realtime_start_ns >= recs[0].real_realtime_start_ns

        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(str(vt / "sock"))
        sock.settimeout(10)
        v0 = reader.now()[0]
        sock.sendall(proto.pack_wait(kind=proto.KIND_SLEEP, id=1, deadline_vmono_ns=v0 + 300 * MS, pid=os.getpid(), tid=1))
        wake = proto.unpack(sock.recv(32))
        assert (wake.op, wake.id) == (proto.OP_WAKE, 1) and wake.deadline_vmono_ns >= v0 + 300 * MS
        sock.sendall(proto.pack_cancel(1))
        page, recs = look()
        stamp, now = time.time_ns(), reader.now()[1]
        mapped = real_to_virtual(recs, stamp, page_record=page.record())
        jump_record = page.record()
        assert 0 <= now - mapped < 50 * MS         # a file written now is stamped now ...
        thinned = time.monotonic() - t_release < 0.8 and page.nsegments == 2
        if thinned:
            # ... although the jump moved the offset by 0.3 s within a second of the last record: thinned
            assert jump_record != recs[-1] and jump_record.virt_realtime_start_ns >= START_NS + 300 * MS
            assert now - real_to_virtual(recs, stamp) >= 299 * MS                      # the table alone is 0.3 s behind

        epoch = page.epoch
        os.kill(proc.pid, signal.SIGUSR1)          # hold: a change to rate 0 is appended at once and seals the page record
        _until(lambda: reader.snapshot().k_num == 0 and reader.snapshot().epoch > epoch, "no hold")
        page, recs = look()
        held = reader.now()[1]
        assert page.record() == recs[-1] and recs[-1][2:] == (0, 1) and recs[-1].virt_realtime_start_ns == held
        assert all(a[0] <= b[0] and a[1] <= b[1] for a, b in zip(recs, recs[1:]))      # the table is monotone
        assert real_to_virtual(recs, time.time_ns(), page_record=page.record()) == held
        # the jump's record went to the table before the hold replaced it on the page: the file keeps its mtime
        assert jump_record in recs and (not thinned or len(recs) == 4)
        assert real_to_virtual(recs, stamp, page_record=page.record()) == mapped == real_to_virtual(recs, stamp)
        sock.close()
    finally:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    assert proc.returncode == 0, proc.stderr.read().decode()
