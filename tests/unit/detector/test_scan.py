"""Snapshot, pair comparison, watch, TCP check, diagnostic pass."""

import os

import pytest

from rgym.detector.scan import (Scanner, compare, parse_syscall, probe_counters, watch_missing)


def scanner(proc, **kw):
    sc = Scanner(proc.root, **kw)
    assert sc.attach()
    return sc


def test_target_set_and_quiet_pair(proc):
    a = proc.thread(10)
    b = proc.thread(10, 11)
    proc.thread(20, cgroup="0::/\n")                 # the detector's own cgroup: not a target
    sc = scanner(proc)
    s1, s2 = sc.snapshot(), sc.snapshot()
    assert set(s1.threads) == {a, b}                 # pid 1 and pid 20 are excluded
    assert s1.threads[a] == ("S", 1000, 10, b"worker") and not s1.torn
    cmp = compare(s1, s2)
    assert cmp.quiet and cmp.reason == "quiescent" and cmp.ran == []
    sc.close()


def test_running_thread_and_thread_that_ran_between_snapshots(proc):
    proc.thread(10)
    proc.thread(10, 11)
    sc = scanner(proc)
    s1 = sc.snapshot()
    proc.thread(10, 11, state="R")
    s2 = sc.snapshot()
    cmp = compare(s1, s2)
    assert not cmp.quiet and cmp.reason == "thread_state"
    assert [(r["pid"], r["tid"], r["state"], r["exempt"]) for r in cmp.ran] == [(10, 11, "R", False)]
    assert compare(s2, s2).reason == "thread_state"  # D or R at either reading is enough
    # asleep at both readings, but the counters moved in between
    proc.thread(10, 11, state="S", run_ns=1000, pcount=10)
    s3 = sc.snapshot()
    proc.thread(10, 11, state="S", run_ns=4000, pcount=11)
    s4 = sc.snapshot()
    cmp = compare(s3, s4)
    assert not cmp.quiet and cmp.reason == "thread_ran" and cmp.ran[0]["tid"] == 11


def test_uninterruptible_thread_is_not_asleep(proc):
    # state D (blocked in disk I/O, a vfork parent) with counters that do not move: only the
    # state can make the pair non-quiet, at the first reading, at the second or at both
    proc.thread(10)
    proc.thread(10, 11)
    sc = scanner(proc)
    s_s = sc.snapshot()
    proc.thread(10, 11, state="D")
    s_d = sc.snapshot()
    assert s_s.threads[(10, 11, 111)][1:3] == s_d.threads[(10, 11, 111)][1:3]
    for a, b in ((s_s, s_d), (s_d, s_s), (s_d, s_d)):
        cmp = compare(a, b)
        assert not cmp.quiet and cmp.reason == "thread_state", (a.states(), b.states())
        assert [(r["tid"], r["exempt"]) for r in cmp.ran] == [(11, False)]
    assert compare(s_s, s_d, exempt={(10, 11)}).reason == "thread_state"     # exempt threads too
    assert [(r["tid"], r["state"]) for r in s_d.awake()] == [(11, "D")]
    assert s_s.awake() == [] and compare(s_s, s_s).quiet
    sc.close()


def test_thread_set_change_tid_reuse_and_read_error(proc):
    proc.thread(10)
    old = proc.thread(10, 11, starttime=500)
    sc = scanner(proc)
    s1 = sc.snapshot()
    proc.thread(10, 12)                              # a new thread
    s2 = sc.snapshot()
    assert compare(s1, s2).reason == "thread_set_changed"
    proc.remove(10, 12)
    s3 = sc.snapshot()
    assert compare(s1, s3).quiet                     # back to the same set
    new = proc.thread(10, 11, starttime=900)         # same tid, another thread
    s4 = sc.snapshot()
    cmp = compare(s3, s4)
    assert cmp.reason == "thread_set_changed" and old in s3.threads and new in s4.threads
    os.remove(os.path.join(proc.root, "10/task/11/schedstat"))
    sc.close()                                       # drop the cached fds: the next read must open
    s5 = sc.snapshot()
    assert s5.torn and compare(s5, s5).reason == "thread_set_changed"


def test_reused_pid_is_reclassified(proc):
    proc.thread(30, cgroup="0::/\n", starttime=5)    # e.g. the detector's healthcheck process
    sc = scanner(proc)
    assert sc.snapshot().threads == {}
    ident = proc.thread(30, starttime=77)            # the pid now belongs to an agent process
    assert set(sc.snapshot().threads) == {ident}


def test_a_process_seen_before_it_joins_the_detectors_cgroup_leaves_the_target_set(proc):
    # `docker exec` into the detector's container: the runtime's init process is in the pid
    # namespace a few ms before it is moved into the container's cgroup, and keeps its pid and
    # starttime when it execs the command
    agent = proc.thread(10)
    clock = [0]
    sc = scanner(proc, now=lambda: clock[0])
    transit = proc.thread(40, cgroup="0::/../..\n", comm="runc:[2:INIT]")
    assert set(sc.snapshot().threads) == {agent, transit}        # not the detector's cgroup yet
    proc.thread(40, cgroup="0::/\n", comm="python")
    clock[0] += 5_000_000
    assert set(sc.snapshot().threads) == {agent}                 # read again: it is one of ours
    # a pid that has been a target for RECLASSIFY_NS is settled: its cgroup is not read again
    clock[0] += 2_000_000_000
    assert set(sc.snapshot().threads) == {agent}
    proc.write("10/cgroup", "0::/\n")
    clock[0] += 5_000_000
    assert set(sc.snapshot().threads) == {agent}
    sc.close()


def test_exempt_thread_within_and_beyond_budget(proc):
    proc.thread(10)
    proc.thread(10, 11, run_ns=0, pcount=0)
    clock = iter(range(0, 10**12, 5_000_000))        # each snapshot spans 5 ms: up to 16 wake-ups a pair
    sc = scanner(proc, now=lambda: next(clock))
    s1 = sc.snapshot()
    proc.thread(10, 11, run_ns=300_000, pcount=3)    # 3 slices, 100 µs each
    s2 = sc.snapshot()
    assert compare(s1, s2).reason == "thread_ran"    # not exempt: any movement counts
    assert compare(s1, s2, exempt={(10, 11)}).quiet
    proc.thread(10, 11, run_ns=5_300_000, pcount=5)  # 2.5 ms per wake-up: over the 200 µs budget
    s3 = sc.snapshot()
    cmp = compare(s2, s3, exempt={(10, 11)})
    assert cmp.reason == "thread_ran" and cmp.ran[0]["exempt"] is True
    proc.thread(10, 11, run_ns=5_300_100, pcount=500)  # far more wake-ups than slices fit
    s4 = sc.snapshot()
    assert compare(s3, s4, exempt={(10, 11)}).reason == "thread_ran"
    proc.thread(10, 11, state="R", run_ns=5_300_100, pcount=500)
    assert compare(s4, sc.snapshot(), exempt={(10, 11)}).reason == "thread_state"


def test_watch_missing_replaced_zombie(proc):
    proc.thread(10, starttime=111)
    proc.thread(20, starttime=222)
    proc.thread(30, starttime=333, state="Z")        # an unreaped zombie
    sc = scanner(proc)
    snap = sc.snapshot()
    assert watch_missing(snap, [(10, 111), (20, 222)]) == []
    assert watch_missing(snap, [(10, 111), (20, 999), (30, 333), (40, 444)]) == [20, 30, 40]


def test_watched_process_whose_main_thread_exited_is_missing_only_when_no_thread_is_left(proc):
    # main thread ended with pthread_exit: a zombie leader, the process runs on in its other
    # threads and its parent cannot reap it
    proc.thread(30, starttime=333, state="Z")
    proc.thread(30, 31)
    proc.thread(30, 32, state="R")
    sc = scanner(proc)
    watch = [(30, 333)]
    assert watch_missing(sc.snapshot(), watch) == []
    proc.thread(30, 32, state="Z")                   # one worker has exited, one still sleeps
    assert watch_missing(sc.snapshot(), watch) == []
    proc.thread(30, 31, state="X")                   # every thread is dead
    assert watch_missing(sc.snapshot(), watch) == [30]
    proc.remove(30, 31)
    proc.remove(30, 32)                              # only the zombie leader is left in /proc
    assert watch_missing(sc.snapshot(), watch) == [30]
    assert watch_missing(sc.snapshot(), [(30, 999)]) == [30]     # replaced: whatever its threads do
    sc.close()


def test_zombie_leader_in_a_torn_snapshot_is_decided_by_the_next_one(proc):
    proc.thread(30, starttime=333, state="Z")
    proc.thread(30, 31)
    sc = scanner(proc)
    assert watch_missing(sc.snapshot(), [(30, 333)]) == []
    os.remove(os.path.join(proc.root, "30/task/31/schedstat"))
    sc.close()                                       # drop the cached fds: the worker's read now fails
    torn = sc.snapshot()
    assert torn.torn and (30, 31, 131) not in torn.threads
    assert watch_missing(torn, [(30, 333)]) == []    # not "every thread is dead": the reading is incomplete
    assert watch_missing(torn, [(30, 999), (40, 4)]) == [30, 40]   # gone and replaced are still reported
    proc.remove(30, 31)
    whole = sc.snapshot()
    assert not whole.torn and watch_missing(whole, [(30, 333)]) == [30]


def test_counter_fallback_to_status(proc):
    ident = proc.thread(10, run_ns=0, pcount=0, switches=(5, 1))
    sc = scanner(proc, counters="status")
    s1 = sc.snapshot()
    assert s1.threads[ident][1:3] == (6, 6)
    proc.thread(10, run_ns=0, pcount=0, switches=(6, 1))   # schedstat is constant; status moved
    s2 = sc.snapshot()
    assert compare(s1, s2).reason == "thread_ran"
    assert compare(s2, sc.snapshot()).quiet


def test_counter_probe_selects_status_when_schedstat_is_constant(proc, monkeypatch):
    assert probe_counters(proc.root, spin_ms=0.2) == "status"       # file absent
    monkeypatch.setattr("threading.get_native_id", lambda: 4242)
    proc.write("self/task/4242/schedstat", "0 0 0\n")              # a kernel without sched info
    assert probe_counters(proc.root, spin_ms=0.2) == "status"


def test_tcp_tx_queue(proc):
    sc = scanner(proc)
    assert sc.tcp_check and not sc.tcp_in_flight()
    proc.tcp([0, 0x2A])
    assert sc.tcp_in_flight()
    proc.tcp([0, 0])
    proc.tcp([1], name="tcp6")
    assert sc.tcp_in_flight()
    os.remove(os.path.join(proc.root, "1/net/tcp"))  # unreadable at start-up: the check is off
    off = scanner(proc)
    assert off.tcp_check is False and not off.tcp_in_flight()


@pytest.mark.parametrize("arch,line,expect", [
    ("aarch64", "115 0x0 0x0 0xffffd0 0x0 0x0 0x0 0xfffff0 0xaaaa00", ("clock_nanosleep", True)),
    ("aarch64", "73 0xffff10 0x1 0xffff20 0x0 0x8 0x0 0xfffff0 0xaaaa00", ("ppoll", True)),
    ("aarch64", "73 0xffff10 0x1 0x0 0x0 0x8 0x0 0xfffff0 0xaaaa00", ("ppoll", False)),
    ("aarch64", "22 0x4 0xffff10 0x400 0xffffffffffffffff 0x0 0x8 0xfffff0 0xaaaa00", ("epoll_pwait", False)),
    ("aarch64", "22 0x4 0xffff10 0x400 0x1388 0x0 0x8 0xfffff0 0xaaaa00", ("epoll_pwait", True)),
    ("aarch64", "98 0xaaaa10 0x189 0x0 0xffff30 0x0 0xffffffff 0xfffff0 0xaaaa00", ("futex", True)),
    ("aarch64", "98 0xaaaa10 0x80 0x2 0x0 0x0 0x0 0xfffff0 0xaaaa00", ("futex", False)),
    ("aarch64", "98 0xaaaa10 0x81 0x1 0xffff30 0x0 0x0 0xfffff0 0xaaaa00", ("futex", False)),   # FUTEX_WAKE
    ("aarch64", "63 0x0 0xffff10 0x1000 0x0 0x0 0x0 0xfffff0 0xaaaa00", ("read", False)),
    ("x86_64", "7 0x7ffc10 0x1 0x3e8 0x0 0x0 0x0 0x7ffc00 0x7f0000", ("poll", True)),
    ("x86_64", "7 0x7ffc10 0x1 0xffffffff 0x0 0x0 0x0 0x7ffc00 0x7f0000", ("poll", False)),
    ("x86_64", "35 0x7ffc10 0x0 0x0 0x0 0x0 0x0 0x7ffc00 0x7f0000", ("nanosleep", True)),
    ("x86_64", "23 0x5 0x7ffc10 0x0 0x0 0x7ffc20 0x0 0x7ffc00 0x7f0000", ("select", True)),
    ("x86_64", "202 0x7f0010 0x80 0x0 0x7ffc30 0x0 0x0 0x7ffc00 0x7f0000", ("futex", True)),
    ("x86_64", "232 0x4 0x7ffc10 0x40 0xffffffff 0x0 0x0 0x7ffc00 0x7f0000", ("epoll_wait", False)),
    ("x86_64", "running", ("running", False)),
    # message queues and SysV semaphores: the timeout pointer decides
    ("aarch64", "183 0x3 0xffff10 0x40 0x0 0xffff30 0x0 0xfffff0 0xaaaa00", ("mq_timedreceive", True)),
    ("aarch64", "183 0x3 0xffff10 0x40 0x0 0x0 0x0 0xfffff0 0xaaaa00", ("mq_timedreceive", False)),
    ("aarch64", "182 0x3 0xffff10 0x40 0x0 0xffff30 0x0 0xfffff0 0xaaaa00", ("mq_timedsend", True)),
    ("aarch64", "192 0x0 0xffff10 0x1 0xffff30 0x0 0x0 0xfffff0 0xaaaa00", ("semtimedop", True)),
    ("aarch64", "192 0x0 0xffff10 0x1 0x0 0x0 0x0 0xfffff0 0xaaaa00", ("semtimedop", False)),
    ("aarch64", "137 0xffff10 0x0 0x0 0x8 0x0 0x0 0xfffff0 0xaaaa00", ("rt_sigtimedwait", False)),   # sigwait
    ("aarch64", "137 0xffff10 0x0 0xffff30 0x8 0x0 0x0 0xfffff0 0xaaaa00", ("rt_sigtimedwait", True)),
    ("x86_64", "243 0x3 0x7ffc10 0x40 0x0 0x7ffc30 0x0 0x7ffc00 0x7f0000", ("mq_timedreceive", True)),
    ("x86_64", "242 0x3 0x7ffc10 0x40 0x0 0x0 0x0 0x7ffc00 0x7f0000", ("mq_timedsend", False)),
    ("x86_64", "220 0x0 0x7ffc10 0x1 0x7ffc30 0x0 0x0 0x7ffc00 0x7f0000", ("semtimedop", True)),
    ("x86_64", "128 0x7ffc10 0x0 0x7ffc30 0x8 0x0 0x0 0x7ffc00 0x7f0000", ("rt_sigtimedwait", True)),
    ("aarch64", "-1 0xfffff0 0xaaaa00", (None, False)),
])
def test_parse_syscall(arch, line, expect):
    assert parse_syscall(line, arch) == expect


def test_diagnostic_pass(proc):
    sleep = "115 0x0 0x0 0xffffd0 0x0 0x0 0x0 0xfffff0 0xaaaa00"
    untimed = "73 0xffff10 0x1 0x0 0x0 0x8 0x0 0xfffff0 0xaaaa00"
    proc.thread(10, comm="napper", syscall=sleep)
    proc.thread(10, 11, comm="slicer", syscall=sleep)          # exempt: skipped
    proc.thread(10, 12, comm="waiter", syscall=untimed)
    proc.thread(10, 13, comm="spinner", state="R", syscall="running")
    proc.thread(20, comm="timers")
    proc.write("20/fdinfo/3", "pos:\t0\nflags:\t02\nclockid: 1\nticks: 0\nit_value: (0, 49406829)\nit_interval: (1, 0)\n")
    proc.write("20/fdinfo/4", "pos:\t0\nflags:\t02\nclockid: 1\nticks: 0\nit_value: (0, 0)\nit_interval: (0, 0)\n")
    proc.write("20/fdinfo/5", "pos:\t0\nflags:\t02\nmnt_id:\t9\n")
    proc.write("20/timers", "ID: 0\nsignal: 14/0000000000000000\nnotify: signal/pid.20\nClockID: 0\n")
    sc = scanner(proc, arch="aarch64")
    got = sc.diagnostic(sc.snapshot(), exempt={(10, 11)})
    assert sorted((d["pid"], d["tid"], d["comm"], d["syscall"]) for d in got) == [
        (10, 10, "napper", "clock_nanosleep"), (20, 20, "timers", "posix_timer"), (20, 20, "timers", "timerfd")]


def test_ps_and_thread_states(proc):
    proc.thread(10, comm="bash", ppid=0, uid=1000, cmdline=["bash", "-c", "sleep 5\nexit $?"], starttime=4242,
                pgid=10, sid=10)
    proc.thread(12, comm="sleep", ppid=10, uid=1000, cmdline=["sleep", "5"],
                syscall="115 0x0 0x0 0xffffd0 0x0 0x0 0x0 0xfffff0 0xaaaa00")
    proc.thread(12, 13, comm="helper", state="R")
    proc.thread(20, cgroup="0::/\n")
    sc = scanner(proc, arch="aarch64")
    procs = sc.ps()["procs"]
    assert [p["pid"] for p in procs] == [10, 12]
    assert procs[0] == {"pid": 10, "ppid": 0, "uid": 1000, "comm": "bash", "state": "S", "nthreads": 1,
                        "cmdline": ["bash", "-c", "sleep 5\nexit $?"], "starttime": 4242, "pgid": 10, "sid": 10}
    assert procs[1]["ppid"] == 10 and procs[1]["nthreads"] == 2 and "threads" not in procs[1]
    full = sc.ps(threads=True)
    assert full["procs"][1]["threads"] == [
        {"tid": 12, "comm": "sleep", "state": "S", "syscall": "clock_nanosleep"},
        {"tid": 13, "comm": "helper", "state": "R", "syscall": None}]
    assert [d["syscall"] for d in full["unregistered_timed_waits"]] == ["clock_nanosleep"]
    states = sc.thread_states([(12, 13), (12, 99), (77, 77)])
    assert [(t["pid"], t["tid"], t["state"]) for t in states] == [(12, 13, "R"), (12, 99, "missing"), (77, 77, "missing")]


SLEEP = "115 0x0 0x0 0xffffd0 0x0 0x0 0x0 0xfffff0 0xaaaa00"            # clock_nanosleep
SIGTIMEDWAIT = "137 0xffff10 0x0 0xffff30 0x8 0x0 0x0 0xfffff0 0xaaaa00"
UNTIMED = "73 0xffff10 0x1 0x0 0x0 0x8 0x0 0xfffff0 0xaaaa00"           # ppoll, no timeout
TIMERFD = "pos:\t0\nflags:\t02\nclockid: 1\nticks: 0\nit_value: ({}, {})\nit_interval: (0, 0)\n"


def reads(sc, monkeypatch):
    """Paths the scanner opens outside the cached thread files, in order."""
    seen = []
    slurp = sc._slurp

    def counting(path):
        if not path.endswith("/cgroup"):             # the snapshot's own read of a young pid
            seen.append(path[len(sc.root) + 1:])
        return slurp(path)

    monkeypatch.setattr(sc, "_slurp", counting)
    return seen


def waits(sc, **kw):
    return sorted((d["pid"], d["tid"], d["syscall"]) for d in sc.diagnostic(sc.snapshot(), **kw))


def test_diagnostic_pass_reads_a_thread_again_only_after_it_ran(proc, monkeypatch):
    # the pass runs on every quiet pair: a thread whose counters did not move since the
    # last pass has not run, so it is in the same system call and is not read again
    proc.thread(10, comm="napper", syscall=SLEEP)
    proc.thread(10, 11, comm="waiter", syscall=UNTIMED)
    proc.thread(10, 12, comm="slicer", syscall=SLEEP)
    sc = scanner(proc, arch="aarch64")
    seen = reads(sc, monkeypatch)
    assert waits(sc, exempt={(10, 12)}) == [(10, 10, "clock_nanosleep")]
    assert seen == ["10/task/10/syscall", "10/task/11/syscall", "10/timers"]      # exempt: not read
    del seen[:]
    assert waits(sc, exempt={(10, 12)}) == [(10, 10, "clock_nanosleep")]
    assert seen == []
    # the untimed waiter woke up and now sits in a 5 s sigtimedwait; the sleeper went on to an
    # untimed wait: both ran, so both are read again, and the process with them
    proc.thread(10, 11, comm="waiter", run_ns=2000, pcount=11, syscall=SIGTIMEDWAIT)
    proc.thread(10, comm="napper", run_ns=1500, pcount=11, syscall=UNTIMED)
    assert waits(sc, exempt={(10, 12)}) == [(10, 11, "rt_sigtimedwait")]
    assert seen == ["10/task/10/syscall", "10/task/11/syscall", "10/timers"]
    # a thread that is running is not asked, and what it did before is not remembered
    del seen[:]
    proc.thread(10, 11, comm="waiter", state="R", run_ns=2000, pcount=11, syscall="running")
    assert waits(sc, exempt={(10, 12)}) == []
    proc.thread(10, 11, comm="waiter", state="S", run_ns=2600, pcount=12, syscall=SLEEP)
    assert waits(sc, exempt={(10, 12)}) == [(10, 11, "clock_nanosleep")]
    assert seen.count("10/task/11/syscall") == 1 and "10/task/10/syscall" not in seen
    # the exempt set is per call: without it the slice-loop thread is read and listed
    assert waits(sc) == [(10, 11, "clock_nanosleep"), (10, 12, "clock_nanosleep")]
    # a new thread under the tid of a dead one is another identity
    proc.thread(10, 11, comm="other", starttime=900, run_ns=2600, pcount=12, syscall=UNTIMED)
    assert waits(sc) == [(10, 12, "clock_nanosleep")]
    assert set(sc._waits) == set(sc.snapshot().threads)                           # the dead one is forgotten
    sc.close()


def test_diagnostic_pass_timerfds_and_posix_timers(proc, monkeypatch):
    proc.thread(20, comm="timers", syscall=UNTIMED)
    proc.thread(20, 21, comm="timers", syscall=UNTIMED)
    proc.fd(20, 0, "/dev/null", "pos:\t0\nflags:\t02\n")
    proc.fd(20, 3, "anon_inode:[timerfd]", TIMERFD.format(0, 49406829))
    proc.fd(20, 4, "anon_inode:[timerfd]", TIMERFD.format(0, 0))                   # not armed
    proc.fd(20, 5, "anon_inode:[eventpoll]", "pos:\t0\nflags:\t02\ntfd: 3 events: 19 data: 0\n")
    sc = scanner(proc, arch="aarch64")
    seen = reads(sc, monkeypatch)
    assert waits(sc) == [(20, 20, "timerfd")]
    assert "20/timers" in seen and "20/fdinfo/0" not in seen and "20/fdinfo/5" not in seen
    # whether a timer is armed is read on every pass: it runs out, or is armed through a
    # descriptor shared with another process, without any thread of this one running
    del seen[:]
    proc.write("20/fdinfo/3", TIMERFD.format(0, 0))
    proc.write("20/fdinfo/4", TIMERFD.format(2, 0))
    assert waits(sc) == [(20, 20, "timerfd")]
    proc.write("20/fdinfo/3", TIMERFD.format(1, 5))
    assert waits(sc) == [(20, 20, "timerfd"), (20, 20, "timerfd")]
    assert sorted(set(seen)) == ["20/fdinfo/3", "20/fdinfo/4"]                    # nothing else was read
    # the descriptors and the POSIX timers are looked up again once a thread of the process ran
    proc.fd(20, 6, "anon_inode:[timerfd]", TIMERFD.format(9, 0))
    proc.write("20/timers", "ID: 0\nsignal: 14/0000000000000000\nnotify: signal/pid.20\nClockID: 0\n"
                            "ID: 1\nsignal: 14/0000000000000000\nnotify: signal/pid.20\nClockID: 1\n")
    assert waits(sc) == [(20, 20, "timerfd"), (20, 20, "timerfd")]                 # nobody ran: as before
    proc.thread(20, 21, comm="timers", run_ns=1200, pcount=11, syscall=UNTIMED)
    assert waits(sc) == [(20, 20, "posix_timer")] * 2 + [(20, 20, "timerfd")] * 3
    # while a thread of the process is running nothing about it is remembered
    proc.thread(20, 21, comm="timers", state="R", run_ns=1200, pcount=11)
    waits(sc)
    del seen[:]
    waits(sc)
    assert "20/timers" in seen
    sc.close()


def test_diagnostic_list_keeps_waits_in_progress_ahead_of_posix_timers(proc):
    # the list is cut at DIAG_MAX entries; the clock holds for threads and timerfds and only
    # logs POSIX timers, so those go last
    from rgym.detector.scan import DIAG_MAX
    proc.thread(20, comm="timers", syscall=UNTIMED)
    proc.write("20/timers", "".join(f"ID: {i}\nsignal: 14/0\n" for i in range(DIAG_MAX + 5)))
    proc.fd(20, 3, "anon_inode:[timerfd]", TIMERFD.format(3, 0))
    proc.thread(30, comm="napper", syscall=SIGTIMEDWAIT)
    sc = scanner(proc, arch="aarch64")
    got = sc.diagnostic(sc.snapshot())
    assert len(got) == DIAG_MAX
    assert [(d["pid"], d["syscall"]) for d in got[:3]] == [(30, "rt_sigtimedwait"), (20, "timerfd"), (20, "posix_timer")]
    sc.close()
