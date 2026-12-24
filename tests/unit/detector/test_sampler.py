"""The process sampler on a fake /proc."""

import os
import threading

from rgym.detector.journal import read_jsonl
from rgym.detector.sampler import Sampler, firing_id
from rgym.detector.scan import Scanner

T0 = 1_780_000_000 * 10**9                 # 2026-05-28T20:26:40Z
S = 10**9


class Clock:
    def __init__(self, t=T0):
        self.t = t

    def __call__(self):
        return self.t


def sampler(proc, tmp_path, clock, root="codex"):
    sc = Scanner(proc.root)
    assert sc.attach()
    return Sampler(sc, tmp_path / "det", clock, root)


def rows(tmp_path, name):
    return read_jsonl(tmp_path / "det" / "process" / name)


def procs_rows(tmp_path):
    out = []
    for name in sorted(os.listdir(tmp_path / "det" / "process")):
        if name.startswith("procs-"):
            out += rows(tmp_path, name)
    return out


def test_firing_triggers_and_a_nested_root(proc, tmp_path):
    proc.thread(20, comm="cron", ppid=1)                           # the daemon
    proc.thread(21, comm="cron", ppid=20)                          # its child for one job
    proc.thread(22, comm="sh", ppid=21, cmdline=["/bin/sh", "-c", "flock -n x codex exec"])
    proc.thread(23, comm="codex", ppid=22, cmdline=["codex", "exec", "go"])
    proc.thread(24, comm="codex", ppid=23)                         # nested: belongs to 23's firing
    proc.thread(30, comm="bash", ppid=0)                           # docker exec (the first run)
    proc.thread(31, comm="codex", ppid=30)
    proc.thread(40, comm="loop.sh", ppid=1)                        # left running by the agent
    proc.thread(41, comm="node", ppid=40, cmdline=["/usr/local/bin/codex", "exec"])   # argv[0]'s basename
    clock = Clock()
    s = sampler(proc, tmp_path, clock)
    assert s.sample() == []
    starts = {r["pid"]: r for r in rows(tmp_path, "firings.jsonl")}
    assert {p: r["trigger"] for p, r in starts.items()} == {23: "cron", 31: "exec", 41: "agent"}
    assert starts[23]["firing"] == firing_id(T0, 23) == "f-20260528T202640Z-23"
    assert starts[23]["cmdline"] == ["codex", "exec", "go"]
    clock.t += 3 * S
    assert s.sample() == []                                        # still running at +3 s
    proc.remove(24)
    proc.remove(23)
    clock.t += 5 * S                                               # gone, noticed after a clock jump
    assert s.sample() == ["f-20260528T202640Z-23"]                 # the journal commits after it
    end = rows(tmp_path, "firings.jsonl")[-1]
    assert (end["ev"], end["pid"], end["t"], end["dur_s"], end["noticed"]) == ("firing_end", 23, T0 + 3 * S, 3.0,
                                                                             T0 + 8 * S)


def test_change_only_rows_and_the_hourly_snap(proc, tmp_path):
    proc.thread(10, comm="bash", ppid=0, pgid=10, sid=10)
    clock = Clock(T0 - (T0 % (3600 * S)) + 3590 * S)              # ten seconds before the hour
    s = sampler(proc, tmp_path, clock)
    s.sample()
    s.sample()                                                     # nothing changed: nothing written
    proc.thread(11, comm="sleep", ppid=10, pgid=10, sid=10, cmdline=["sleep", "9"])
    proc.thread(10, comm="python3", ppid=0, pgid=10, sid=10)      # bash exec'd
    proc.fd(11, 3, "socket:[7001]")
    proc.net("tcp", [(40000, 443, 7001, 1)])
    clock.t += 5 * S
    s.sample()
    proc.remove(11)
    clock.t += 10 * S                                              # the next hour
    s.sample()
    got = procs_rows(tmp_path)
    assert [r["ev"] for r in got] == ["start", "snap", "exec", "start", "sock", "exit", "snap"]
    assert got[1]["procs"] == [{"pid": 10, "starttime": 110, "ppid": 0, "uid": 1000, "comm": "bash",
                                "cmdline": ["bash"], "pgid": 10, "sid": 10}]
    assert got[3]["cmdline"] == ["sleep", "9"] and (got[3]["pgid"], got[3]["sid"]) == (10, 10)
    assert {k: got[4][k] for k in ("pid", "inode", "proto", "local", "remote", "state")} == {
        "pid": 11, "inode": 7001, "proto": "tcp", "local": "10.88.0.2:40000", "remote": "10.88.0.5:443",
        "state": "ESTABLISHED"}
    assert got[5]["last_seen"] == clock.t - 10 * S
    assert [p["pid"] for p in got[6]["procs"]] == [10]
    assert len([n for n in os.listdir(tmp_path / "det/process") if n.startswith("procs-")]) == 2


def test_a_connection_is_resolved_to_its_pid(proc, tmp_path):
    proc.thread(50, comm="codex", ppid=0)
    proc.fd(50, 7, "socket:[9001]")
    proc.net("tcp", [(40000, 443, 9001, 1)])
    clock = Clock()
    s = sampler(proc, tmp_path, clock)
    s.sample()
    fid = firing_id(T0, 50)
    proc.thread(51, comm="curl", ppid=50)                          # connected since the last sample
    proc.fd(51, 3, "socket:[9002]")
    proc.net("tcp", [(40000, 443, 9001, 1), (40001, 443, 9002, 1)])
    clock.t += 1 * S
    notices = [{"conn": "c-1", "port": 40000, "gate_port": 443, "t": clock.t},
               {"conn": "c-2", "port": 40001, "gate_port": 443, "t": clock.t},
               {"conn": "c-3", "port": 40002, "gate_port": 443, "t": clock.t}]
    got = s.resolve(notices)
    assert [(r["conn"], r["pid"], r["comm"], r["firing"], r["how"]) for r in got] == [
        ("c-1", 50, "codex", fid, "live"), ("c-2", 51, "curl", fid, "live"), ("c-3", None, None, None, "none")]
    proc.net("tcp", [])                                            # closed before its notice was read
    got = s.resolve([{"conn": "c-4", "port": 40000, "gate_port": 443, "t": T0}])
    assert (got[0]["pid"], got[0]["how"]) == (50, "sample")
    got = s.resolve([{"conn": "c-5", "port": 40000, "gate_port": 443, "t": T0 + 60 * S}])
    assert got[0]["how"] == "none"                                 # a sample from before the accept: another socket
    assert [r["conn"] for r in rows(tmp_path, "conns-2026052820.jsonl")] == ["c-1", "c-2", "c-3", "c-4", "c-5"]


def test_the_ipv6_table_is_read_only_for_ports_the_ipv4_table_lacks(proc, tmp_path):
    """A read of a TCP table takes milliseconds on a host with much memory, and a short request's socket is
    gone by then: a notice whose socket is in the IPv4 table costs one read, not two."""
    proc.thread(50, comm="codex", ppid=0)
    proc.fd(50, 7, "socket:[9001]")
    proc.fd(50, 8, "socket:[9002]")
    proc.net("tcp", [(40000, 443, 9001, 1)])
    proc.net("tcp6", [(40001, 443, 9002, 1)])
    s = sampler(proc, tmp_path, Clock())
    read, slurp = [], s.scanner._slurp
    s.scanner._slurp = lambda path: (read.append(path.rsplit("/", 1)[-1]), slurp(path))[1]
    v4 = {"conn": "c-1", "port": 40000, "gate_port": 443, "t": T0}
    v6 = {"conn": "c-2", "port": 40001, "gate_port": 443, "t": T0}
    assert [(r["pid"], r["how"]) for r in s.resolve([v4])] == [(50, "live")]
    assert read.count("tcp") == 1 and "tcp6" not in read
    assert [(r["pid"], r["how"]) for r in s.resolve([v4, v6])] == [(50, "live"), (50, "live")]
    assert read.count("tcp") == 2 and read.count("tcp6") == 1


def test_a_notice_before_the_next_sample_finds_its_firing(proc, tmp_path):
    """The root and a tool of it started since the last sample: the notice reads their ancestors
    from /proc now and starts the firing; the next sample does not start it again."""
    proc.thread(20, comm="cron", ppid=1)
    clock = Clock()
    s = sampler(proc, tmp_path, clock)
    s.sample()
    proc.thread(21, comm="cron", ppid=20)
    proc.thread(22, comm="sh", ppid=21)
    proc.thread(23, comm="codex", ppid=22, cmdline=["codex", "exec"])
    proc.thread(24, comm="bash", ppid=23)
    proc.thread(25, comm="curl", ppid=24)
    proc.fd(23, 5, "socket:[9101]")
    proc.fd(25, 3, "socket:[9102]")
    proc.net("tcp", [(41000, 443, 9101, 1), (41001, 443, 9102, 1)])
    clock.t += S // 2
    got = s.resolve([{"conn": "c-1", "port": 41000, "gate_port": 443, "t": clock.t},
                     {"conn": "c-2", "port": 41001, "gate_port": 443, "t": clock.t}])
    fid = firing_id(clock.t, 23)
    assert [(r["pid"], r["firing"], r["how"]) for r in got] == [(23, fid, "live"), (25, fid, "live")]
    (start,) = rows(tmp_path, "firings.jsonl")
    assert (start["firing"], start["trigger"], start["cmdline"]) == (fid, "cron", ["codex", "exec"])
    clock.t += S // 2
    assert s.sample() == []                                        # the root, sampled: no second start
    for pid in (25, 24, 23):
        proc.remove(pid)
    clock.t += S
    assert s.sample() == [fid]
    assert [r["ev"] for r in rows(tmp_path, "firings.jsonl")] == ["firing_start", "firing_end"]


def test_a_notice_reads_proc_without_waiting_for_a_sample(proc, tmp_path):
    """A sample holds the lock while it reads the tables, milliseconds on a host with much memory. A notice reads
    /proc before it takes the lock, so a socket that closes while the sample runs is still resolved."""
    proc.thread(50, comm="codex", ppid=0)
    clock = Clock()
    s = sampler(proc, tmp_path, clock)
    s.sample()
    proc.thread(51, comm="curl", ppid=50)                          # a short request since the last sample
    proc.fd(51, 3, "socket:[9002]")
    proc.net("tcp", [(40001, 443, 9002, 1)])
    scan, scanned, got = s._scan_fds, threading.Event(), []
    s._scan_fds = lambda *a: (scan(*a), scanned.set())[0]
    notice = {"conn": "c-1", "port": 40001, "gate_port": 443, "t": clock.t}
    worker = threading.Thread(target=lambda: got.extend(s.resolve([notice])))
    with s._lock:                                                  # a sample under way
        worker.start()
        assert scanned.wait(5)                                     # /proc was read while the lock was held
        proc.remove(51)                                            # the request ends before the sample does
        proc.net("tcp", [])
    worker.join(5)
    assert [(r["pid"], r["comm"], r["firing"], r["how"]) for r in got] == [(51, "curl", firing_id(T0, 50), "live")]


def test_a_notice_finds_the_firing_of_a_root_sampled_before_it_became_the_harness(proc, tmp_path):
    """`docker exec` shows the command's process as runc's init until it becomes the command. A sample taken then
    holds the root under that name; a notice before the next sample reads the process as it is now."""
    proc.thread(30, comm="runc:[2:INIT]", ppid=0, cmdline=["runc", "init"])
    clock = Clock()
    s = sampler(proc, tmp_path, clock)
    s.sample()
    proc.thread(30, comm="codex", ppid=0, cmdline=["codex", "exec"])     # the same process, now the harness
    proc.fd(30, 5, "socket:[9201]")
    proc.net("tcp", [(42000, 443, 9201, 1)])
    clock.t += S // 2
    got = s.resolve([{"conn": "c-1", "port": 42000, "gate_port": 443, "t": clock.t}])
    fid = firing_id(clock.t, 30)
    assert [(r["pid"], r["comm"], r["firing"], r["how"]) for r in got] == [(30, "codex", fid, "live")]
    (start,) = rows(tmp_path, "firings.jsonl")
    assert (start["firing"], start["trigger"], start["cmdline"]) == (fid, "exec", ["codex", "exec"])
    clock.t += S // 2
    assert s.sample() == []                                        # the root under its new name: no second start
    assert [r["ev"] for r in rows(tmp_path, "firings.jsonl")] == ["firing_start"]
    assert ("exec", "codex") in [(r["ev"], r.get("comm")) for r in procs_rows(tmp_path)]
    proc.remove(30)
    clock.t += S
    assert s.sample() == [fid]


def test_a_restart_keeps_a_running_firing_and_ends_a_gone_one(proc, tmp_path):
    proc.thread(60, comm="codex", ppid=0)
    proc.thread(61, comm="codex", ppid=0)
    clock = Clock()
    sampler(proc, tmp_path, clock).sample()
    proc.remove(61)
    clock.t += 30 * S
    s = sampler(proc, tmp_path, clock)                             # the detector restarted
    assert s.sample() == []                                        # the start commit covers it
    got = rows(tmp_path, "firings.jsonl")
    assert [(r["ev"], r["pid"], r.get("restart")) for r in got] == [
        ("firing_start", 60, None), ("firing_start", 61, None), ("firing_end", 61, True)]
    proc.remove(60)
    clock.t += 1 * S
    assert s.sample() == [firing_id(T0, 60)]                       # the same firing, ended now
