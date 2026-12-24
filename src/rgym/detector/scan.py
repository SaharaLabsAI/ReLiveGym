"""Reading ``/proc``: snapshots, the pair comparison, the rolling scan.

Nothing here imports aiohttp; the only asyncio use is the
sleep between two snapshots of a rolling scan. Every function that touches
the filesystem goes through a ``Scanner``, whose proc root is a parameter.

Vocabulary
    identity   (pid, tid, starttime)        starttime = field 22 of task/<tid>/stat
    thread     (state, run_ns, pcount, comm)
    snapshot   the threads of the target set, read once
    target set every pid except pid 1 and the pids in the detector's own cgroup
"""

from __future__ import annotations

import asyncio
import errno
import os
import platform
import sys
import threading
import time
from typing import Callable, Iterable, NamedTuple

SLEEPING = frozenset("SIZTtXP")          # R and D are not sleeping
# Known limit, not fixed: a thread that waits for the
# completion of asynchronous disk I/O (Linux AIO `io_getevents`; io_uring is refused by Docker's
# default seccomp profile) sleeps interruptibly, so it is S with unchanged counters while kernel
# workers outside this pid namespace do the work, and a pair inside one pending operation is
# quiet. Asleep in `io_getevents` must not count as busy: an idle AIO server parks there for good.
GONE_STATES = frozenset("ZX")            # a watched process in one of these has exited
RAN_MAX = 20                             # entries of `ran` in a scan answer
DIAG_MAX = 200                           # entries of `unregistered_timed_waits`
DIAG_INTERVAL_NS = 1_000_000_000         # diagnostic pass without `timed_waits`: at most once per second
RECLASSIFY_NS = 1_000_000_000            # a new target pid has its cgroup re-read for this long
REASONS = ("quiescent", "thread_state", "thread_ran", "thread_set_changed",
           "tcp_in_flight", "watch_missing", "superseded")

_STAT_BUF = 1024
_STATUS_BUF = 8192


# --------------------------------------------------------------------------
# syscall tables (diagnostic pass)
# --------------------------------------------------------------------------
# A thread asleep in one of these with a finite timeout will be woken by the
# kernel on real time. Each entry: name and where the timeout lives.
#   "always"      the call has no infinite form
#   ("ptr", i)    argument i is a pointer; NULL means no timeout
#   ("ms", i)     argument i is an int of milliseconds; negative means no timeout
#   "futex"       argument 1 is the op, argument 3 the timeout pointer (wait commands only)
_TIMED = {
    "aarch64": {
        101: ("nanosleep", "always"),
        115: ("clock_nanosleep", "always"),
        128: ("restart_syscall", "always"),
        73: ("ppoll", ("ptr", 2)),
        72: ("pselect6", ("ptr", 4)),
        22: ("epoll_pwait", ("ms", 3)),
        441: ("epoll_pwait2", ("ptr", 3)),
        98: ("futex", "futex"),
        137: ("rt_sigtimedwait", ("ptr", 2)),
        449: ("futex_waitv", ("ptr", 3)),
        182: ("mq_timedsend", ("ptr", 4)),
        183: ("mq_timedreceive", ("ptr", 4)),
        192: ("semtimedop", ("ptr", 3)),
    },
    "x86_64": {
        35: ("nanosleep", "always"),
        230: ("clock_nanosleep", "always"),
        219: ("restart_syscall", "always"),
        7: ("poll", ("ms", 2)),
        271: ("ppoll", ("ptr", 2)),
        23: ("select", ("ptr", 4)),
        270: ("pselect6", ("ptr", 4)),
        232: ("epoll_wait", ("ms", 3)),
        281: ("epoll_pwait", ("ms", 3)),
        441: ("epoll_pwait2", ("ptr", 3)),
        202: ("futex", "futex"),
        128: ("rt_sigtimedwait", ("ptr", 2)),
        449: ("futex_waitv", ("ptr", 3)),
        242: ("mq_timedsend", ("ptr", 4)),
        243: ("mq_timedreceive", ("ptr", 4)),
        220: ("semtimedop", ("ptr", 3)),
    },
}
# Names only, for the `syscall` column of /ps?threads=1.
_NAMES = {
    "aarch64": {63: "read", 64: "write", 65: "readv", 260: "wait4", 95: "waitid", 202: "accept",
                242: "accept4", 203: "connect", 206: "sendto", 207: "recvfrom", 211: "sendmsg",
                212: "recvmsg", 133: "rt_sigsuspend", 426: "io_uring_enter", 32: "flock",
                25: "fcntl", 56: "openat"},
    "x86_64": {0: "read", 1: "write", 19: "readv", 61: "wait4", 247: "waitid", 43: "accept",
               288: "accept4", 42: "connect", 44: "sendto", 45: "recvfrom", 46: "sendmsg",
               47: "recvmsg", 130: "rt_sigsuspend", 34: "pause", 426: "io_uring_enter",
               73: "flock", 72: "fcntl", 257: "openat"},
}
_FUTEX_CMD_MASK = ~(128 | 256)                       # FUTEX_PRIVATE_FLAG | FUTEX_CLOCK_REALTIME
_FUTEX_WAIT_CMDS = frozenset({0, 6, 9, 11, 13})      # WAIT, LOCK_PI, WAIT_BITSET, WAIT_REQUEUE_PI, LOCK_PI2


def machine_arch(machine: str | None = None) -> str | None:
    """The syscall-table key for this kernel (numbers are the host kernel's,
    also for emulated processes), or None when there is no table."""
    m = (machine or platform.machine()).lower()
    if m in ("aarch64", "arm64"):
        return "aarch64"
    if m in ("x86_64", "amd64"):
        return "x86_64"
    return None


def parse_syscall(text: str | bytes, arch: str | None) -> tuple[str | None, bool]:
    """``task/<tid>/syscall`` -> (name, in a kernel wait with a finite timeout).

    The file is ``running``, ``-1 <sp> <pc>`` (blocked outside a syscall) or
    ``<nr> <6 hex args> <sp> <pc>``. Unknown numbers are named by the number.
    """
    if isinstance(text, bytes):
        text = text.decode("ascii", "replace")
    parts = text.split()
    if not parts:
        return None, False
    if parts[0] == "running":
        return "running", False
    try:
        nr = int(parts[0])
        args = [int(a, 16) for a in parts[1:7]]
    except ValueError:
        return None, False
    if nr < 0:
        return None, False
    entry = _TIMED.get(arch, {}).get(nr)
    if entry is None:
        return _NAMES.get(arch, {}).get(nr, str(nr)), False
    name, how = entry
    args += [0] * (6 - len(args))
    if how == "always":
        timed = True
    elif how == "futex":
        timed = (args[1] & _FUTEX_CMD_MASK) in _FUTEX_WAIT_CMDS and args[3] != 0
    elif how[0] == "ptr":
        timed = args[how[1]] != 0
    else:                                             # ("ms", i): a C int
        timed = (args[how[1]] & 0xFFFFFFFF) < 0x80000000
    return name, timed


# --------------------------------------------------------------------------
# snapshot and comparison
# --------------------------------------------------------------------------
class Snapshot:
    """One reading of the target set. ``torn`` is set when any thread file
    failed to read: such a snapshot never forms a quiet pair."""

    __slots__ = ("t_ns", "t_end_ns", "threads", "torn")

    def __init__(self, t_ns: int, t_end_ns: int, threads: dict, torn: bool):
        self.t_ns = t_ns                 # real monotonic, before the first read
        self.t_end_ns = t_end_ns         # after the last read
        self.threads = threads           # {(pid, tid, starttime): (state, run_ns, pcount, comm bytes)}
        self.torn = torn

    def states(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for th in self.threads.values():
            out[th[0]] = out.get(th[0], 0) + 1
        return out

    def awake(self, exempt: frozenset = frozenset()) -> list[dict]:
        """Threads not in the sleeping set, as `ran` entries."""
        return [_ran(ident, th, exempt) for ident, th in self.threads.items() if th[0] not in SLEEPING]


class Comparison(NamedTuple):
    quiet: bool
    reason: str
    ran: list[dict]


def _comm(raw: bytes) -> str:
    return raw.decode("utf-8", "replace")


def _ran(ident, th, exempt) -> dict:
    return {"pid": ident[0], "tid": ident[1], "comm": _comm(th[3]), "state": th[0],
            "exempt": (ident[0], ident[1]) in exempt}


def compare(a: Snapshot, b: Snapshot, exempt: Iterable = (), slice_budget_us: int = 200) -> Comparison:
    """The pair rule. Quiet iff the identity sets are equal and every
    thread slept at both readings with unchanged counters (exempt threads:
    bounded counters)."""
    exempt = exempt if isinstance(exempt, frozenset) else frozenset(tuple(e) for e in exempt)
    ta, tb = a.threads, b.threads
    if a.torn or b.torn or ta.keys() != tb.keys():
        ran = [_ran(i, tb[i], exempt) for i in tb.keys() - ta.keys()]
        ran += [_ran(i, ta[i], exempt) for i in ta.keys() - tb.keys()]
        return Comparison(False, "thread_set_changed", ran)
    state_bad: list[dict] = []
    ran_bad: list[dict] = []
    max_wakes = None
    for ident, tb_ in tb.items():
        ta_ = ta[ident]
        sa, sb = ta_[0], tb_[0]
        if sa not in SLEEPING or sb not in SLEEPING:
            state_bad.append(_ran(ident, tb_, exempt))
            continue
        if ta_[1] == tb_[1] and ta_[2] == tb_[2]:
            continue
        if (ident[0], ident[1]) in exempt:
            if max_wakes is None:                     # ceil((tB - tA) / 1 ms) + 1
                max_wakes = -(-(b.t_end_ns - a.t_ns) // 1_000_000) + 1
            d_pcount = tb_[2] - ta_[2]
            d_run = tb_[1] - ta_[1]
            if 0 <= d_pcount <= max_wakes and 0 <= d_run <= slice_budget_us * 1000 * max(d_pcount, 1):
                continue
        ran_bad.append(_ran(ident, tb_, exempt))
    if state_bad:
        return Comparison(False, "thread_state", state_bad + ran_bad)
    if ran_bad:
        return Comparison(False, "thread_ran", ran_bad)
    return Comparison(True, "quiescent", [])


def watch_missing(snap: Snapshot, watch: Iterable) -> list[int]:
    """Watched ``(pid, starttime)`` entries whose process is gone, replaced
    (main thread has another starttime) or has exited, by pid.

    Exited = the main thread is in state Z or X and no other thread of the pid
    is in another state. A main thread that ended with ``pthread_exit`` while
    other threads run on is a zombie with a live process behind it: the parent
    cannot reap it yet, so it is not missing. The rule is not applied to
    a torn snapshot, where a failed read of the surviving threads would look
    like an exited group; the next snapshot decides.
    """
    watch = list(watch)
    if not watch:
        return []
    mains = {i[0]: (i[2], th[0]) for i, th in snap.threads.items() if i[0] == i[1]}
    alive = {i[0] for i, th in snap.threads.items() if i[0] != i[1] and th[0] not in GONE_STATES}
    out = []
    for pid, starttime in watch:
        m = mains.get(pid)
        if m is None or m[0] != starttime:
            out.append(pid)
        elif m[1] in GONE_STATES and pid not in alive and not snap.torn:
            out.append(pid)
    return sorted(set(out))


# --------------------------------------------------------------------------
# scanner
# --------------------------------------------------------------------------
class Scanner:
    """Reads one proc tree. Keeps an open fd per thread ``stat`` and counter
    file, re-read with ``pread(fd, 0)`` and closed when the thread is gone.

    ``counters`` is ``"schedstat"`` (run_ns, pcount = fields 1 and 3) or
    ``"status"`` (voluntary + nonvoluntary context switches for both).
    """

    def __init__(self, proc_root: str | os.PathLike = "/proc", *, counters: str = "schedstat",
                 own_cgroup: bytes | str | None = None, arch: str | None = None,
                 now: Callable[[], int] = time.monotonic_ns):
        if counters not in ("schedstat", "status"):
            raise ValueError(f"counters must be schedstat or status, not {counters!r}")
        self.root = os.fspath(proc_root).rstrip("/") or "/"
        self.counters = counters
        self.arch = arch if arch is not None else machine_arch()
        self.tcp_check = False
        self.attached = False
        self._own = own_cgroup.encode() if isinstance(own_cgroup, str) else own_cgroup
        self._now = now
        self._fds: dict[tuple[int, int], tuple[int, int]] = {}
        # pid -> (main starttime, in target set, first seen at or None once settled)
        self._cls: dict[int, tuple[int, bool, int | None]] = {}
        # diagnostic pass: what was read last time, valid while the counters have not moved
        self._waits: dict[tuple[int, int, int], tuple] = {}      # identity -> (run_ns, pcount, syscall, timed)
        self._timers: dict[int, tuple] = {}                      # pid -> (its threads, timerfd fds, POSIX timers)
        self._warned: set[str] = set()

    # ---- start-up ---------------------------------------------------------
    def attach(self) -> bool:
        """True once pid 1's cgroup and the detector's own are readable (the
        condition of ``/health``). The first success probes the TCP files."""
        if self.attached:
            return True
        pid1 = self._slurp(f"{self.root}/1/cgroup")
        if pid1 is None:
            return False
        if self._own is None:
            self._own = self._slurp(f"{self.root}/self/cgroup")
            if self._own is None:
                return False
        if pid1 == self._own:
            self._warn("target", "pid 1 is in the detector's own cgroup: the target set will be empty")
        self.tcp_check = self._slurp(f"{self.root}/1/net/tcp") is not None
        if not self.tcp_check:
            _log("tcp_check=off")
        self.attached = True
        return True

    def close(self) -> None:
        for fds in self._fds.values():
            _close(fds)
        self._fds.clear()
        self._cls.clear()
        self._waits.clear()
        self._timers.clear()

    # ---- snapshot ---------------------------------------------------------
    def snapshot(self) -> Snapshot:
        now = self._now
        t0 = now()
        root = self.root
        cls = self._cls
        read = self._read_thread
        threads: dict = {}
        seen: set = set()
        torn = False
        npids = 0
        try:
            names = os.listdir(root)
        except OSError:
            return Snapshot(t0, now(), {}, True)
        for name in names:
            if not name[0].isdigit() or name == "1":
                continue
            npids += 1
            pid = int(name)
            c = cls.get(pid)
            main = read(pid, pid)
            if main is None:                          # died after the listing
                if c is None or c[1]:
                    torn = True
                cls.pop(pid, None)
                continue
            seen.add((pid, pid))
            starttime = main[0]
            c = self._classify(pid, name, starttime, t0)
            if c is None:                             # cgroup unreadable
                torn = True
                continue
            if not c[1]:
                continue
            threads[(pid, pid, starttime)] = main[1]
            try:
                tids = os.listdir(f"{root}/{name}/task")
            except OSError:
                torn = True
                continue
            for t in tids:
                tid = int(t)
                if tid == pid:
                    continue
                r = read(pid, tid)
                if r is None:
                    torn = True
                    continue
                seen.add((pid, tid))
                threads[(pid, tid, r[0])] = r[1]
        if len(self._fds) > len(seen):
            for key in [k for k in self._fds if k not in seen]:
                _close(self._fds.pop(key))
        if len(cls) > npids:
            for pid in [p for p in cls if (p, p) not in seen]:
                del cls[pid]
        return Snapshot(t0, now(), threads, torn)

    def _classify(self, pid: int, name: str, starttime: int, t0: int):
        """The target-set rule for one pid: its cache entry ``(starttime, in target set, first
        seen)``, or None when the cgroup cannot be read."""
        cls = self._cls
        c = cls.get(pid)
        if c is None or c[0] != starttime:            # new pid, or the pid was reused
            cg = self._slurp(f"{self.root}/{name}/cgroup")
            if cg is None:
                return None
            target = cg != self._own
            c = cls[pid] = (starttime, target, t0 if target else None)
        elif c[2] is not None:
            # A young target pid. `docker exec` into the detector's own container shows its
            # process in this pid namespace a few ms before the runtime moves it into the
            # container's cgroup, so the first reading can name another cgroup. The cgroup
            # is read again in every snapshot until the pid has been known for RECLASSIFY_NS.
            cg = self._slurp(f"{self.root}/{name}/cgroup")
            if cg == self._own:
                c = cls[pid] = (starttime, False, None)
            elif cg is not None and t0 - c[2] >= RECLASSIFY_NS:
                c = cls[pid] = (starttime, True, None)
        return c

    def target_procs(self) -> dict[int, bytes]:
        """``/proc/<pid>/stat`` of every process of the target set, by the rule of ``snapshot``.
        For the process sampler (``sampler.py``), which runs its own
        Scanner in a worker thread: no thread files are read and no descriptors are kept."""
        t0 = self._now()
        root = self.root
        out: dict[int, bytes] = {}
        try:
            names = os.listdir(root)
        except OSError:
            return out
        present = set()
        for name in names:
            if not name[0].isdigit() or name == "1":
                continue
            pid = int(name)
            raw = self._slurp(f"{root}/{name}/stat")
            try:
                starttime = int(raw[raw.rindex(b")") + 2:].split(b" ", 20)[19])
            except (TypeError, ValueError, IndexError):
                continue                              # gone since the listing
            present.add(pid)
            c = self._classify(pid, name, starttime, t0)
            if c is not None and c[1]:
                out[pid] = raw
        if len(self._cls) > len(present):
            for pid in [p for p in self._cls if p not in present]:
                del self._cls[pid]
        return out

    def _read_thread(self, pid: int, tid: int):
        """-> (starttime, (state, run_ns, pcount, comm)) or None on any read error."""
        key = (pid, tid)
        fds = self._fds.get(key)
        try:
            if fds is None:
                base = f"{self.root}/{pid}/task/{tid}/"
                sfd = os.open(base + "stat", os.O_RDONLY)
                try:
                    cfd = os.open(base + self.counters, os.O_RDONLY)
                except OSError:
                    os.close(sfd)
                    raise
                fds = self._fds[key] = (sfd, cfd)
            buf = os.pread(fds[0], _STAT_BUF, 0)
            r = buf.rindex(b")")
            f = buf[r + 2:].split(b" ", 20)           # f[0] = field 3 (state), f[19] = field 22
            starttime = int(f[19])
            if self.counters == "schedstat":
                c = os.pread(fds[1], 96, 0).split()
                run_ns, pcount = int(c[0]), int(c[2])
            else:
                c = os.pread(fds[1], _STATUS_BUF, 0)
                c = c[c.index(b"\nvoluntary_ctxt_switches:"):].split()
                run_ns = pcount = int(c[1]) + int(c[3])
            return starttime, (chr(f[0][0]), run_ns, pcount, buf[buf.index(b"(") + 1:r])
        except (OSError, ValueError, IndexError) as e:
            if fds is not None:
                _close(self._fds.pop(key))
            if isinstance(e, OSError) and e.errno in (errno.EMFILE, errno.ENFILE):
                self._warn("emfile", f"out of file descriptors: {e}")
            return None

    # ---- TCP check --------------------------------------------------------
    def tcp_in_flight(self) -> bool:
        """Any socket of main's network namespace with a non-zero tx_queue."""
        if not self.tcp_check:
            return False
        for name in ("tcp", "tcp6"):
            data = self._slurp(f"{self.root}/1/net/{name}")
            if not data:
                continue
            for line in data.split(b"\n")[1:]:
                cols = line.split(None, 5)
                if len(cols) < 5:
                    continue
                tx = cols[4].partition(b":")[0]
                try:
                    if int(tx, 16):
                        return True
                except ValueError:
                    continue
        return False

    # ---- diagnostic pass --------------------------------------------------
    def diagnostic(self, snap: Snapshot, exempt: Iterable = ()) -> list[dict]:
        """Unregistered timed waits: sleeping non-exempt threads in a kernel
        wait with a finite timeout, then armed timerfds, then POSIX timers.

        The pass runs in every gap of a scan that asked for it, so it
        reads only what can have changed. A thread that slept at the snapshot
        and whose counters are those of the last pass has not run since, so it
        sits in the same system call with the same arguments; a process all
        of whose threads are like that has the same descriptors and the same
        POSIX timers. Only whether a timerfd is armed is read every time (a
        timer runs out without any thread running).
        """
        exempt = exempt if isinstance(exempt, frozenset) else frozenset(tuple(e) for e in exempt)
        waits = self._waits
        out: list[dict] = []
        procs: dict[int, list] = {}                   # pid -> [comm, every thread asleep, its threads]
        for ident, th in snap.threads.items():
            pid, tid = ident[0], ident[1]
            state = th[0]
            p = procs.get(pid)
            if p is None:
                p = procs[pid] = [b"", True, []]
            if pid == tid:
                p[0] = th[3]
            p[2].append(ident)
            p[2].append(th)
            if state not in SLEEPING:
                p[1] = False
                continue
            if state in GONE_STATES or (pid, tid) in exempt:
                continue
            w = waits.get(ident)
            if w is None or w[0] != th[1] or w[1] != th[2]:
                raw = self._slurp(f"{self.root}/{pid}/task/{tid}/syscall")
                name, timed = parse_syscall(raw, self.arch) if raw else (None, False)
                w = waits[ident] = (th[1], th[2], name, timed)
            if w[3]:
                out.append({"pid": pid, "tid": tid, "comm": _comm(th[3]), "syscall": w[2]})
        timers = self._timers
        posix: list[dict] = []
        for pid, (comm, asleep, sig) in procs.items():
            t = timers.get(pid)
            if t is None or t[0] != sig:
                raw = self._slurp(f"{self.root}/{pid}/timers")
                n = sum(1 for line in raw.split(b"\n") if line.startswith(b"ID:")) if raw else 0
                t = (sig, self._timerfds(pid), n)
                if asleep:
                    timers[pid] = t
                else:                                 # a running thread can change both unseen
                    timers.pop(pid, None)
            for fd in t[1]:
                if self._armed(pid, fd):
                    out.append({"pid": pid, "tid": pid, "comm": _comm(comm), "syscall": "timerfd"})
            posix.extend({"pid": pid, "tid": pid, "comm": _comm(comm), "syscall": "posix_timer"}
                         for _ in range(t[2]))
        if len(waits) > len(snap.threads):
            for ident in [k for k in waits if k not in snap.threads]:
                del waits[ident]
        if len(timers) > len(procs):
            for pid in [k for k in timers if k not in procs]:
                del timers[pid]
        return (out + posix)[:DIAG_MAX]               # POSIX timers last: the clock only logs them

    def _timerfds(self, pid: int) -> list[str]:
        """The descriptors of `pid` to look at for an armed timerfd."""
        base = f"{self.root}/{pid}"
        try:                                          # readlink is cheaper than reading every fdinfo
            return [n for n in os.listdir(base + "/fd") if _readlink(f"{base}/fd/{n}") == "anon_inode:[timerfd]"]
        except OSError:
            try:
                return os.listdir(base + "/fdinfo")
            except OSError:
                return []

    def _armed(self, pid: int, fd: str) -> bool:
        raw = self._slurp(f"{self.root}/{pid}/fdinfo/{fd}")
        if not raw:
            return False
        i = raw.find(b"it_value:")
        return i >= 0 and any(c in b"123456789" for c in raw[i + 9:].split(b"\n", 1)[0])

    # ---- /ps and /threads -------------------------------------------------
    def ps(self, threads: bool = False) -> dict:
        """The target-set process table; with ``threads`` also the per-thread
        rows and the diagnostic list (the pass runs on every such call)."""
        snap = self.snapshot()
        by_pid: dict[int, list] = {}
        for ident, th in snap.threads.items():
            by_pid.setdefault(ident[0], []).append((ident, th))
        procs = []
        for pid in sorted(by_pid):
            rows = by_pid[pid]
            main = next(((i, th) for i, th in rows if i[1] == pid), None)
            if main is None:
                continue
            ident, th = main
            raw = self._slurp(f"{self.root}/{pid}/cmdline")
            status = self._slurp(f"{self.root}/{pid}/status")
            if raw is None or status is None:         # exited since the snapshot
                continue
            pgid, sid = stat_pgid_sid(self._slurp(f"{self.root}/{pid}/stat"))
            row = {"pid": pid, "ppid": _status_int(status, b"PPid:"), "uid": _status_int(status, b"Uid:"),
                   "comm": _comm(th[3]),
                   "cmdline": [a.decode("utf-8", "replace") for a in raw.split(b"\0")[:-1]] if raw else [],
                   "state": th[0], "nthreads": len(rows), "starttime": ident[2], "pgid": pgid, "sid": sid}
            if threads:
                row["threads"] = [
                    {"tid": i[1], "comm": _comm(t[3]), "state": t[0],
                     "syscall": self._syscall_name(pid, i[1])}
                    for i, t in sorted(rows, key=lambda r: r[0][1])]
            procs.append(row)
        out: dict = {"procs": procs}
        if threads:
            out["unregistered_timed_waits"] = self.diagnostic(snap)
        return out

    def _syscall_name(self, pid: int, tid: int) -> str | None:
        raw = self._slurp(f"{self.root}/{pid}/task/{tid}/syscall")
        return parse_syscall(raw, self.arch)[0] if raw else None

    def thread_states(self, ids: Iterable) -> list[dict]:
        """Current state letter of each ``[pid, tid]``, or ``"missing"``."""
        out = []
        for pid, tid in ids:
            raw = self._slurp(f"{self.root}/{pid}/task/{tid}/stat")
            comm, state = None, "missing"
            if raw:
                try:
                    r = raw.rindex(b")")
                    comm, state = _comm(raw[raw.index(b"(") + 1:r]), chr(raw[r + 2])
                except (ValueError, IndexError):
                    pass
            out.append({"pid": pid, "tid": tid, "comm": comm, "state": state})
        return out

    # ---- helpers ----------------------------------------------------------
    @staticmethod
    def _slurp(path: str) -> bytes | None:
        try:
            fd = os.open(path, os.O_RDONLY)
        except OSError:
            return None
        try:
            chunks = []
            while True:
                b = os.read(fd, 65536)
                if not b:
                    break
                chunks.append(b)
            return b"".join(chunks)
        except OSError:
            return None
        finally:
            os.close(fd)

    def _warn(self, key: str, text: str) -> None:
        if key not in self._warned:
            self._warned.add(key)
            _log(f"warning: {text}")


def _close(fds: tuple[int, int]) -> None:
    for fd in fds:
        try:
            os.close(fd)
        except OSError:
            pass


def _readlink(path: str) -> str | None:
    try:
        return os.readlink(path)
    except OSError:
        return None


def stat_pgid_sid(raw: bytes | None) -> tuple[int | None, int | None]:
    """Fields 5 and 6 of ``/proc/<pid>/stat`` (process group, session), or Nones."""
    if not raw:
        return None, None
    try:
        f = raw[raw.rindex(b")") + 2:].split(b" ", 4)      # f[0] = field 3 (state)
        return int(f[2]), int(f[3])
    except (ValueError, IndexError):
        return None, None


def _status_int(status: bytes, key: bytes) -> int | None:
    """First integer after ``key`` in a ``status`` file (``Uid:`` -> real uid)."""
    if status.startswith(key):
        i = 0
    else:
        i = status.find(b"\n" + key) + 1
        if i == 0:
            return None
    try:
        return int(status[i + len(key):].split(None, 1)[0])
    except (ValueError, IndexError):
        return None


def _log(text: str) -> None:
    print(f"detector: {text}", file=sys.stderr, flush=True)


# --------------------------------------------------------------------------
# counter self-probe
# --------------------------------------------------------------------------
def probe_counters(proc_root: str | os.PathLike = "/proc", spin_ms: float = 2.0) -> str:
    """Spin one of our own threads and see whether its ``schedstat`` moved.
    ``"schedstat"`` if it did, else ``"status"`` (kernel prints constants or
    the file is absent)."""
    root = os.fspath(proc_root).rstrip("/") or "/"
    ready, go, done, leave = (threading.Event() for _ in range(4))
    tid = []

    def worker():
        tid.append(threading.get_native_id())
        ready.set()
        go.wait()
        end = time.perf_counter() + spin_ms / 1000
        while time.perf_counter() < end:
            pass
        done.set()
        leave.wait()                                  # blocks: the counters are settled when read

    def read():
        raw = Scanner._slurp(f"{root}/self/task/{tid[0]}/schedstat")
        return raw.split() if raw else None

    th = threading.Thread(target=worker, name="counter-probe", daemon=True)
    th.start()
    ready.wait()
    before = read()
    go.set()
    done.wait()
    time.sleep(0.002)
    after = read()
    leave.set()
    th.join()
    if before is None or after is None or before == after:
        return "status"
    return "schedstat"


# --------------------------------------------------------------------------
# rolling scan
# --------------------------------------------------------------------------
async def _sleep_or_wake(seconds: float, wake: asyncio.Event) -> None:
    try:
        await asyncio.wait_for(wake.wait(), seconds)
    except asyncio.TimeoutError:
        pass


class Detector:
    """One rolling scan at a time, with ``scan_id`` supersession."""

    def __init__(self, scanner: Scanner, *, slice_budget_us: int = 200,
                 sleep: Callable = _sleep_or_wake, now: Callable[[], int] = time.monotonic_ns):
        self.scanner = scanner
        self.slice_budget_us = slice_budget_us
        self._sleep = sleep                           # async (seconds, wake_event)
        self._now = now
        self._newest: int | None = None               # highest scan_id seen
        self._wake: asyncio.Event | None = None       # set to cut the running scan's sleep short
        self._lock = asyncio.Lock()
        self._last_diag_ns: int | None = None

    async def scan(self, scan_id: int, exempt: Iterable = (), watch: Iterable = (), *,
                   delta_ms: float = 5, max_wait_ms: float = 50, early_out: bool = False,
                   timed_waits: bool = False) -> dict:
        """One rolling scan. With ``timed_waits`` the diagnostic pass runs in
        every gap between two snapshots, so every answer given after a gap
        (every answer to a quiet pair among them) carries the list;
        without it the pass runs at most once per second."""
        t0 = self._now()
        if self._newest is not None and scan_id <= self._newest:
            return self._answer(scan_id, t0, "superseded", superseded=True)
        self._newest = scan_id
        if self._wake is not None:
            self._wake.set()                          # the running scan answers `superseded` now
        async with self._lock:
            if self._newest != scan_id:               # overtaken while queued
                return self._answer(scan_id, t0, "superseded", superseded=True)
            self._wake = asyncio.Event()
            try:
                return await self._roll(scan_id, t0, frozenset((int(p), int(t)) for p, t in exempt),
                                        [(int(p), int(s)) for p, s in watch],
                                        int(delta_ms * 1_000_000), int(max_wait_ms * 1_000_000), early_out,
                                        bool(timed_waits))
            finally:
                self._wake = None

    async def _roll(self, scan_id, t0, exempt, watch, delta_ns, max_wait_ns, early_out, timed_waits) -> dict:
        sc = self.scanner
        prev = sc.snapshot()
        n = 1
        deadline = self._now() + max_wait_ns
        diag = None
        while True:
            missing = watch_missing(prev, watch)
            if missing:
                return self._answer(scan_id, t0, "watch_missing", missing=missing, last=prev, n=n, diag=diag)
            if early_out:
                ran = prev.awake(exempt)
                if ran:
                    return self._answer(scan_id, t0, "thread_state", last=prev, n=n, ran=ran, diag=diag)
            # The pass reads `prev`'s sleeping threads inside the gap, so it costs no scan time.
            # If the pair that this gap ends is quiet, no thread ran between its two snapshots:
            # each was in the same wait when the pass read it, and the list is that pair's own.
            if timed_waits or (diag is None and (self._last_diag_ns is None
                                                 or self._now() - self._last_diag_ns >= DIAG_INTERVAL_NS)):
                diag = sc.diagnostic(prev, exempt)
                self._last_diag_ns = self._now()
            remaining = prev.t_end_ns + delta_ns - self._now()
            if remaining > 0:
                await self._sleep(remaining / 1e9, self._wake)
            else:                                     # the pass outlasted the gap: let a newer scan in
                await asyncio.sleep(0)
            if self._newest != scan_id:
                return self._answer(scan_id, t0, "superseded", superseded=True, last=prev, n=n, diag=diag)
            cur = sc.snapshot()
            n += 1
            cmp = compare(prev, cur, exempt, self.slice_budget_us)
            if cmp.quiet:
                if not sc.tcp_in_flight():
                    return self._answer(scan_id, t0, "quiescent", quiescent=True, last=cur, n=n, diag=diag)
                reason, ran = "tcp_in_flight", []
            else:
                reason, ran = cmp.reason, cmp.ran
            if early_out or self._now() >= deadline:
                return self._answer(scan_id, t0, reason, last=cur, n=n, ran=ran, diag=diag)
            prev = cur

    def _answer(self, scan_id, t0, reason, *, superseded=False, quiescent=False, missing=(),
                last: Snapshot | None = None, n=0, ran=(), diag=None) -> dict:
        return {"scan_id": scan_id, "superseded": superseded, "quiescent": quiescent, "reason": reason,
                "missing": list(missing), "n_threads": len(last.threads) if last else 0, "n_snapshots": n,
                "scan_ms": round((self._now() - t0) / 1e6, 3), "ran": list(ran)[:RAN_MAX],
                "states": last.states() if last else {}, "unregistered_timed_waits": diag}
