"""Rolling scan: early-out, supersession, TCP, diagnostic pass, and the HTTP surface."""

import asyncio

from aiohttp.test_utils import TestClient, TestServer

from rgym.detector.scan import Detector, Scanner
from rgym.detector.service import make_app


def detector(proc, on_sleep=None, **kw):
    """A detector whose inter-snapshot sleep is a hook that edits the tree."""
    sc = Scanner(proc.root, arch="aarch64")
    assert sc.attach()
    sleeps = []

    async def sleep(seconds, wake):
        sleeps.append(seconds)
        if on_sleep:
            on_sleep(len(sleeps))

    return Detector(sc, sleep=sleep, **kw), sleeps


async def test_quiet_tree_is_quiescent_after_one_pair(proc):
    proc.thread(10)
    proc.thread(10, 11)
    det, sleeps = detector(proc)
    a = await det.scan(1, delta_ms=5, max_wait_ms=50)
    assert a["quiescent"] and a["reason"] == "quiescent" and not a["superseded"]
    assert a["n_threads"] == 2 and a["n_snapshots"] == 2 and a["states"] == {"S": 2}
    assert a["missing"] == [] and a["ran"] == [] and a["scan_id"] == 1
    assert len(sleeps) == 1 and 0 < sleeps[0] <= 0.005


async def test_rolling_scan_rides_out_a_parking_thread(proc):
    proc.thread(10)
    proc.thread(10, 11, state="R")

    def park(n):                                     # the sibling parks during the first gap
        if n == 1:
            proc.thread(10, 11, state="S", run_ns=9000, pcount=12)

    det, sleeps = detector(proc, park)
    a = await det.scan(1, delta_ms=5, max_wait_ms=1000)
    assert a["quiescent"] and a["n_snapshots"] == 3 and len(sleeps) == 2


async def test_early_out_and_deadline(proc):
    proc.thread(10)
    proc.thread(10, 11, state="R", comm="busy")
    det, sleeps = detector(proc)
    a = await det.scan(1, delta_ms=5, max_wait_ms=1000, early_out=True)
    assert not a["quiescent"] and a["reason"] == "thread_state" and a["n_snapshots"] == 1 and sleeps == []
    assert a["ran"] == [{"pid": 10, "tid": 11, "comm": "busy", "state": "R", "exempt": False}]
    # without early_out the scan keeps rolling until max_wait_ms, then gives the last reason
    b = await det.scan(2, delta_ms=5, max_wait_ms=0)
    assert not b["quiescent"] and b["reason"] == "thread_state" and b["n_snapshots"] == 2
    # early_out with every thread asleep still needs one pair; a moved counter ends it
    proc.thread(10, 11, state="S")
    det2, sleeps2 = detector(proc, lambda n: proc.thread(10, 11, run_ns=5, pcount=99))
    c = await det2.scan(1, delta_ms=5, max_wait_ms=1000, early_out=True)
    assert c["reason"] == "thread_ran" and c["n_snapshots"] == 2 and len(sleeps2) == 1
    # a thread in uninterruptible sleep (D) ends an early-out scan at the first snapshot
    proc.thread(10, 11, state="D", comm="fsync", run_ns=5, pcount=99)
    d = await det2.scan(2, delta_ms=5, max_wait_ms=1000, early_out=True)
    assert d["reason"] == "thread_state" and d["n_snapshots"] == 1 and len(sleeps2) == 1
    assert d["ran"] == [{"pid": 10, "tid": 11, "comm": "fsync", "state": "D", "exempt": False}]


async def test_watch_missing_answers_before_sleeping(proc):
    proc.thread(10, starttime=111)
    det, sleeps = detector(proc)
    a = await det.scan(1, watch=[[10, 111], [44, 5]])
    assert not a["quiescent"] and a["reason"] == "watch_missing" and a["missing"] == [44] and sleeps == []
    ok = await det.scan(2, watch=[[10, 111]])
    assert ok["quiescent"] and ok["missing"] == []


async def test_tcp_in_flight_blocks_a_quiet_pair(proc):
    proc.thread(10)
    proc.tcp([0, 1448])
    det, _ = detector(proc, lambda n: proc.tcp([0, 0]) if n == 3 else None)   # n counts gaps of both scans
    a = await det.scan(1, delta_ms=5, max_wait_ms=0)
    assert not a["quiescent"] and a["reason"] == "tcp_in_flight"
    b = await det.scan(2, delta_ms=5, max_wait_ms=1000)        # drains during its second gap
    assert b["quiescent"] and b["n_snapshots"] == 3


async def test_supersession(proc):
    proc.thread(10)
    proc.thread(10, 11, state="R")                   # never quiet: the scan rolls until max_wait_ms
    sc = Scanner(proc.root)
    assert sc.attach()
    det = Detector(sc)                               # real sleeps
    first = asyncio.ensure_future(det.scan(5, delta_ms=200, max_wait_ms=5000))
    await asyncio.sleep(0.02)
    proc.thread(10, 11, state="S")
    second = await asyncio.wait_for(det.scan(6, delta_ms=1, max_wait_ms=50), 2)
    old = await asyncio.wait_for(first, 2)           # woken from its 200 ms sleep at once
    assert old["superseded"] and old["reason"] == "superseded" and not old["quiescent"]
    assert old["scan_ms"] < 150
    assert second["quiescent"] and not second["superseded"]
    stale = await det.scan(6)                        # not higher than the newest seen
    assert stale["superseded"] and stale["n_snapshots"] == 0


async def test_diagnostic_list_only_when_the_pass_ran(proc):
    proc.thread(10, comm="napper", syscall="101 0xffff10 0x0 0x0 0x0 0x0 0x0 0xfffff0 0xaaaa00")
    t = [0]
    det, _ = detector(proc, now=lambda: t[0])
    a = await det.scan(1)
    assert a["unregistered_timed_waits"] == [{"pid": 10, "tid": 10, "comm": "napper", "syscall": "nanosleep"}]
    t[0] += 400_000_000
    assert (await det.scan(2))["unregistered_timed_waits"] is None     # at most once per second
    t[0] += 700_000_000
    assert (await det.scan(3))["unregistered_timed_waits"] is not None


NANOSLEEP = "101 0xffff10 0x0 0x0 0x0 0x0 0x0 0xfffff0 0xaaaa00"
SIGTIMEDWAIT = "137 0xffff10 0x0 0xffff30 0x8 0x0 0x0 0xfffff0 0xaaaa00"
SIGWAIT = "137 0xffff10 0x0 0x0 0x8 0x0 0x0 0xfffff0 0xaaaa00"
PPOLL_UNTIMED = "73 0xffff10 0x1 0x0 0x0 0x8 0x0 0xfffff0 0xaaaa00"


async def test_timed_waits_flag_lists_them_with_every_quiet_pair(proc):
    # the clock holds its jump on this list, so a scan that asks for it gets it with
    # every quiet pair, not once per second
    proc.thread(10, comm="sigwaiter", syscall=SIGTIMEDWAIT)
    proc.thread(10, 11, comm="idle", syscall=PPOLL_UNTIMED)
    proc.thread(12, comm="sigwait", syscall=SIGWAIT)             # the same call without a timeout
    t = [0]
    det, _ = detector(proc, now=lambda: t[0])
    want = [{"pid": 10, "tid": 10, "comm": "sigwaiter", "syscall": "rt_sigtimedwait"}]
    for scan_id in (1, 2, 3):                                    # no time passes between them
        a = await det.scan(scan_id, timed_waits=True)
        assert a["quiescent"] and a["unregistered_timed_waits"] == want
    assert (await det.scan(4))["unregistered_timed_waits"] is None           # not asked: once per second
    assert (await det.scan(5, timed_waits=True, early_out=True))["unregistered_timed_waits"] == want
    # exempt threads (registered slice-loop waiters) are left out, as before
    a = await det.scan(6, exempt=[[10, 10]], timed_waits=True)
    assert a["quiescent"] and a["unregistered_timed_waits"] == []
    # an answer given before any gap has no list: nothing was read
    proc.thread(10, 11, comm="idle", state="R")
    a = await det.scan(7, timed_waits=True, early_out=True)
    assert a["reason"] == "thread_state" and a["n_snapshots"] == 1 and a["unregistered_timed_waits"] is None
    a = await det.scan(8, watch=[[99, 1]], timed_waits=True)
    assert a["reason"] == "watch_missing" and a["unregistered_timed_waits"] is None


async def test_timed_waits_list_is_the_one_of_the_quiet_pair(proc):
    # a rolling scan: during its first gap a thread wakes up and goes into a timed wait. The
    # answer is for the pair after that, and the list must be the one read in that pair's gap.
    proc.thread(10, comm="late", syscall=PPOLL_UNTIMED)
    proc.thread(10, 11, comm="napper", syscall=NANOSLEEP)

    def park(n):
        if n == 1:
            proc.thread(10, comm="late", run_ns=3000, pcount=12, syscall=SIGTIMEDWAIT)
            proc.thread(10, 11, comm="napper", run_ns=3000, pcount=12, syscall=PPOLL_UNTIMED)

    det, sleeps = detector(proc, park)
    a = await det.scan(1, delta_ms=5, max_wait_ms=1000, timed_waits=True)
    assert a["quiescent"] and a["n_snapshots"] == 3 and len(sleeps) == 2
    assert a["unregistered_timed_waits"] == [{"pid": 10, "tid": 10, "comm": "late", "syscall": "rt_sigtimedwait"}]
    # a quiet pair with bytes in flight is answered with the list too
    proc.tcp([7])
    b = await det.scan(2, delta_ms=5, max_wait_ms=0, timed_waits=True)
    assert b["reason"] == "tcp_in_flight" and len(b["unregistered_timed_waits"]) == 1


async def test_a_scan_whose_gap_is_used_up_still_lets_a_newer_scan_in(proc):
    # every reading of the clock is 10 ms later, so no time is left to sleep in any 5 ms gap;
    # the scan must still give way between two snapshots
    proc.thread(10)
    proc.thread(10, 11, state="R")                   # never quiet
    t = [0]

    def now():
        t[0] += 10_000_000
        return t[0]

    sc = Scanner(proc.root, arch="aarch64", now=now)
    assert sc.attach()
    det = Detector(sc, now=now)
    first = asyncio.ensure_future(det.scan(1, delta_ms=5, max_wait_ms=5000, timed_waits=True))
    await asyncio.sleep(0)                           # the scan starts and reaches its first gap
    assert not first.done()
    second = asyncio.ensure_future(det.scan(2, delta_ms=5, max_wait_ms=0))
    old = await asyncio.wait_for(first, 2)
    assert old["superseded"] and old["n_snapshots"] <= 3
    assert (await asyncio.wait_for(second, 2))["reason"] == "thread_state"


async def test_http_surface(proc):
    import os
    pid1_cgroup = os.path.join(proc.root, "1/cgroup")
    os.rename(pid1_cgroup, pid1_cgroup + ".hidden")
    proc.thread(10, comm="sleep", cmdline=["sleep", "infinity"], starttime=321)
    sc = Scanner(proc.root, arch="aarch64")
    async with TestClient(TestServer(make_app(Detector(sc)))) as c:
        r = await c.get("/health")
        assert r.status == 503 and (await r.json())["error"] == "no_target"
        assert (await c.post("/scan", json={"scan_id": 1})).status == 503
        os.rename(pid1_cgroup + ".hidden", pid1_cgroup)
        r = await c.get("/health")
        body = await r.json()
        assert r.status == 200 and {k: body[k] for k in ("ok", "counters", "tcp_check")} == {
            "ok": True, "counters": "schedstat", "tcp_check": True}
        assert not body["journal"]["ok"] and not body["sampler"]["ok"]     # no recorder: both off

        r = await c.post("/scan", json={"scan_id": 1, "exempt": [], "watch": [[10, 321]], "delta_ms": 1,
                                        "max_wait_ms": 20, "early_out": False})
        body = await r.json()
        assert r.status == 200 and body["quiescent"] and body["n_threads"] == 1
        assert set(body) == {"scan_id", "superseded", "quiescent", "reason", "missing", "n_threads",
                             "n_snapshots", "scan_ms", "ran", "states", "unregistered_timed_waits"}
        for bad in ({"exempt": []}, {"scan_id": "7"}, {"scan_id": 9, "delta_ms": 0},
                    {"scan_id": 9, "max_wait_ms": 6000}, {"scan_id": 9, "watch": [[1]]},
                    {"scan_id": 9, "early_out": "yes"}, {"scan_id": 9, "timed_waits": 1}):
            r = await c.post("/scan", json=bad)
            assert r.status == 400 and set(await r.json()) == {"error", "detail"}, bad
        assert (await c.post("/scan", data=b"not json")).status == 400
        proc.thread(10, comm="sleep", cmdline=["sleep", "infinity"], starttime=321, run_ns=2000, pcount=11,
                    syscall="115 0x0 0x0 0xffffd0 0x0 0x0 0x0 0xfffff0 0xaaaa00")
        for scan_id in (11, 12):                     # the flag: a list with every quiet pair
            r = await c.post("/scan", json={"scan_id": scan_id, "delta_ms": 1, "max_wait_ms": 20,
                                            "timed_waits": True})
            assert (await r.json())["unregistered_timed_waits"] == [
                {"pid": 10, "tid": 10, "comm": "sleep", "syscall": "clock_nanosleep"}]

        procs = (await (await c.get("/ps")).json())["procs"]
        assert [(p["pid"], p["ppid"], p["uid"], p["cmdline"], p["starttime"]) for p in procs] == [
            (10, 0, 1000, ["sleep", "infinity"], 321)]
        assert "threads" not in procs[0]
        procs = (await (await c.get("/ps?threads=1")).json())["procs"]
        assert procs[0]["threads"][0]["tid"] == 10
        r = await c.post("/threads", json={"ids": [[10, 10], [10, 99]]})
        assert [t["state"] for t in (await r.json())["threads"]] == ["S", "missing"]
