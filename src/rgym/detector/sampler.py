"""The process sampler and the connection notices.

Every ``RGYM_SAMPLE_S`` the sampler reads the target set, by the detector's own rule (every pid
but 1 and those of the detector's cgroup, ``Scanner.target_procs``), and writes what changed:

- ``process/procs-<YYYYMMDDHH>.jsonl``, by the page-time hour: ``start``, ``exit``, ``sock``
  rows, an ``exec`` row when a known process changes its comm, and a ``snap`` row (the whole
  table) at start and at the first sample of each hour;
- ``process/firings.jsonl``: ``firing_start`` and ``firing_end``. A firing's root is a process
  named ``RGYM_FIRING_ROOT`` (comm, or the basename of argv[0]) with no such ancestor. A firing
  ends at its root's last sample alive (``t``, its ``last_seen``); ``noticed`` is the sample
  that found it gone, which in sim time can follow a clock jump.

The gate's connection notices (``POST /conn``) are resolved to the process that holds the
socket and written to ``process/conns-<YYYYMMDDHH>.jsonl``. A notice usually comes before the
next sample: a process, or an ancestor, that no sample has seen is read from /proc then, and a
firing root found that way starts its firing there (the next sample does not start it again).

``Sampler.sample`` and ``Sampler.resolve`` are synchronous and run in worker threads, with a
Scanner of their own (the quiescence scanner's descriptors stay on the event loop). A lock
lets one of them at a time change the table and the firings; a notice reads /proc before it
takes the lock, so it does not wait for a sample. Every time is the page's ``v_realtime_ns``.
Nothing here knows a CLI or a task.
"""

from __future__ import annotations

import asyncio
import collections
import ipaddress
import os
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from .journal import JsonlFile, read_jsonl
from .scan import Scanner, _readlink, _status_int

NS = 1_000_000_000
NOTICES_MAX = 10_000              # the queue's bound; the rest is dropped and counted
NOTICE_BATCH = 500
PORTS_MAX = 65_536                # sampled (local port, remote port) pairs kept for closed sockets
NOTICE_SLACK_NS = NS              # a sample answers for a closed socket only if taken after the accept, less this
_ANCESTRY_MAX = 256
_TCP_STATES = {1: "ESTABLISHED", 2: "SYN_SENT", 3: "SYN_RECV", 4: "FIN_WAIT1", 5: "FIN_WAIT2",
               6: "TIME_WAIT", 7: "CLOSE", 8: "CLOSE_WAIT", 9: "LAST_ACK", 10: "LISTEN", 11: "CLOSING",
               12: "NEW_SYN_RECV"}


def _log(text: str) -> None:
    print(f"detector: sampler: {text}", file=sys.stderr, flush=True)


def hour_key(t: int) -> str:
    return time.strftime("%Y%m%d%H", time.gmtime(t // NS))


def firing_id(t: int, pid: int) -> str:
    """``f-<YYYYMMDDTHHMMSSZ>-<pid>`` of the root's first-seen page time."""
    return f"f-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime(t // NS))}-{pid}"


def parse_stat(raw: bytes | None) -> tuple[str, int, int, int, int] | None:
    """``/proc/<pid>/stat`` -> (comm, ppid, pgid, sid, starttime): fields 2, 4, 5, 6 and 22."""
    try:
        r = raw.rindex(b")")
        f = raw[r + 2:].split(b" ", 20)
        return (raw[raw.index(b"(") + 1:r].decode("utf-8", "replace"),
                int(f[1]), int(f[2]), int(f[3]), int(f[19]))
    except (AttributeError, TypeError, ValueError, IndexError):
        return None


def _argv(raw: bytes) -> list[str]:
    return [a.decode("utf-8", "replace") for a in raw.split(b"\0")[:-1]] if raw else []


def _addr(text: bytes) -> tuple[str, int]:
    """``0100007F:1F90`` (IPv4, or IPv6 as four host-order words) -> ("127.0.0.1:8080", 8080)."""
    h, _, p = text.partition(b":")
    port = int(p, 16)
    raw = bytes.fromhex(h.decode("ascii"))
    if len(raw) == 4:
        return f"{ipaddress.IPv4Address(raw[::-1])}:{port}", port
    raw = b"".join(raw[i:i + 4][::-1] for i in range(0, len(raw), 4))
    return f"[{ipaddress.IPv6Address(raw)}]:{port}", port


def parse_net(data: bytes | None, proto: str) -> dict[int, dict]:
    """inode -> {proto, local, remote, state, lport, rport} of a ``/proc/<pid>/net/<proto>``
    table. Rows without an inode (TIME_WAIT) are left out."""
    out: dict[int, dict] = {}
    if not data:
        return out
    for line in data.split(b"\n")[1:]:
        c = line.split()
        if len(c) < 10:
            continue
        try:
            inode = int(c[9])
            if not inode:
                continue
            local, lport = _addr(c[1])
            remote, rport = _addr(c[2])
            st = int(c[3], 16)
        except ValueError:
            continue
        out[inode] = {"proto": proto, "local": local, "remote": remote, "state": _TCP_STATES.get(st, str(st)),
                      "lport": lport, "rport": rport}
    return out


class Proc:
    """One process of the table, as last sampled."""

    __slots__ = ("pid", "starttime", "ppid", "uid", "comm", "cmdline", "pgid", "sid", "last_seen", "inodes",
                 "socks")

    def __init__(self, pid, starttime, ppid, uid, comm, cmdline, pgid, sid):
        self.pid, self.starttime, self.ppid, self.uid = pid, starttime, ppid, uid
        self.comm, self.cmdline, self.pgid, self.sid = comm, cmdline, pgid, sid
        self.last_seen = None
        self.inodes: set[int] = set()            # socket inodes it holds now
        self.socks: set[int] = set()             # ... of which a `sock` row was written

    def row(self) -> dict:
        return {"pid": self.pid, "starttime": self.starttime, "ppid": self.ppid, "uid": self.uid,
                "comm": self.comm, "cmdline": self.cmdline, "pgid": self.pgid, "sid": self.sid}


class HourlyJsonl:
    """``<dir>/<prefix>-<YYYYMMDDHH>.jsonl``, by each row's page-time hour."""

    def __init__(self, dir: Path, prefix: str):
        self.dir, self.prefix = Path(dir), prefix
        self._key: str | None = None
        self._f: JsonlFile | None = None

    def write(self, rows: list[dict]) -> None:
        i = 0
        while i < len(rows):
            key = hour_key(rows[i]["t"])
            j = i + 1
            while j < len(rows) and hour_key(rows[j]["t"]) == key:
                j += 1
            if key != self._key:
                self.close()
                self._f = JsonlFile(self.dir / f"{self.prefix}-{key}.jsonl")
                self._key = key
            self._f.write(rows[i:j])
            i = j

    def close(self) -> None:
        if self._f is not None:
            self._f.close()
            self._f = None
            self._key = None


class Sampler:
    """The process table, its changes and the firings; notice resolution."""

    def __init__(self, scanner: Scanner, base_dir: Path | str, now: Callable[[], int],
                 firing_root: str | None = None):
        self.scanner = scanner
        self.dir = Path(base_dir) / "process"
        self.dir.mkdir(parents=True, exist_ok=True)
        self._now = now
        self.firing_root = firing_root or None
        self.procs_out = HourlyJsonl(self.dir, "procs")
        self.conns_out = HourlyJsonl(self.dir, "conns")
        self.firings_out = JsonlFile(self.dir / "firings.jsonl")
        self.procs: dict[int, Proc] = {}
        self.last_t: int | None = None
        self._owner: dict[int, int] = {}                          # socket inode -> pid, last sample
        self._ports: dict[tuple[int, int], tuple] = {}            # (lport, rport) -> pid, starttime, comm, firing, t
        self._active: dict[tuple[int, int], tuple[str, int]] = {}  # (pid, starttime) -> firing id, first seen
        self._open = self._open_firings()
        self._lock = threading.Lock()
        self._error: str | None = None

    def _open_firings(self) -> dict[str, tuple[int, int, int]]:
        """Firings an earlier start of the detector began and did not end."""
        open_: dict[str, tuple[int, int, int]] = {}
        for row in read_jsonl(self.dir / "firings.jsonl"):
            if row.get("ev") == "firing_start":
                open_[row["firing"]] = (row["pid"], row["starttime"], row["t"])
            elif row.get("ev") == "firing_end":
                open_.pop(row.get("firing"), None)
        return open_

    # ---- one sample --------------------------------------------------------
    def sample(self) -> list[str]:
        """Read the table once and write what changed. Returns the ids of the firings that
        ended: each wants a journal commit."""
        with self._lock:
            sc = self.scanner
            t = self._now()
            first = self.last_t is None
            cur: dict[int, Proc] = {}
            rows: list[dict] = []
            for pid, raw in sorted(sc.target_procs().items()):
                f = parse_stat(raw)
                if f is None:
                    continue
                comm, ppid, pgid, sid, starttime = f
                p = self.procs.get(pid)
                if p is not None and p.starttime != starttime:
                    p = None                                      # the pid was reused
                if p is None:
                    status = sc._slurp(f"{sc.root}/{pid}/status")
                    cmdline = sc._slurp(f"{sc.root}/{pid}/cmdline")
                    if status is None or cmdline is None:         # gone since the listing
                        continue
                    p = Proc(pid, starttime, ppid, _status_int(status, b"Uid:"), comm, _argv(cmdline), pgid, sid)
                    rows.append({"t": t, "ev": "start", **p.row()})
                else:
                    p.ppid, p.pgid, p.sid = ppid, pgid, sid
                    if comm != p.comm:                            # it exec'd: bash -c becoming its command
                        p.comm = comm
                        cmdline = sc._slurp(f"{sc.root}/{pid}/cmdline")
                        if cmdline is not None:
                            p.cmdline = _argv(cmdline)
                        rows.append({"t": t, "ev": "exec", "pid": pid, "starttime": starttime, "comm": comm,
                                     "cmdline": p.cmdline})
                p.last_seen = t
                p.inodes = self._socket_inodes(pid)
                cur[pid] = p
            rows[:0] = [{"t": t, "ev": "exit", "pid": p.pid, "starttime": p.starttime, "last_seen": p.last_seen}
                        for pid, p in self.procs.items() if cur.get(pid) is not p]
            table: dict[int, dict] = {}
            owner = {inode: pid for pid, p in cur.items() for inode in p.inodes}
            for p in cur.values():
                p.socks &= p.inodes                               # an inode number can come back
            if owner:
                for proto in ("tcp", "tcp6", "udp", "udp6"):
                    table.update(parse_net(sc._slurp(f"{sc.root}/1/net/{proto}"), proto))
                for pid, p in cur.items():
                    for inode in sorted(p.inodes - p.socks):
                        e = table.get(inode)
                        if e is None:                             # not TCP/UDP, or not bound yet
                            continue
                        p.socks.add(inode)
                        rows.append({"t": t, "ev": "sock", "pid": pid, "starttime": p.starttime, "inode": inode,
                                     "proto": e["proto"], "local": e["local"], "remote": e["remote"],
                                     "state": e["state"]})
            prev, self.procs, self._owner = self.procs, cur, owner
            frows: list[dict] = []
            ended = self._firings(t, cur, prev, frows, first)
            for inode, pid in owner.items():
                e = table.get(inode)
                if e is not None and e["proto"] in ("tcp", "tcp6"):
                    self._remember(e, cur[pid], t)
            if first or hour_key(t) != hour_key(self.last_t):
                rows.append({"t": t, "ev": "snap", "procs": [cur[pid].row() for pid in sorted(cur)]})
            self.procs_out.write(rows)
            self.firings_out.write(frows)
            self.last_t = t
            return ended

    def _socket_inodes(self, pid: int) -> set[int]:
        base = f"{self.scanner.root}/{pid}/fd"
        try:
            names = os.listdir(base)
        except OSError:
            return set()
        out = set()
        for n in names:
            link = _readlink(f"{base}/{n}")
            if link is not None and link.startswith("socket:["):
                try:
                    out.add(int(link[8:-1]))
                except ValueError:
                    pass
        return out

    def _remember(self, e: dict, p: Proc, t: int) -> None:
        key = (e["lport"], e["rport"])
        self._ports.pop(key, None)                                # most recent last
        self._ports[key] = (p.pid, p.starttime, p.comm, self._firing_of(p, self.procs), t)
        if len(self._ports) > PORTS_MAX:
            del self._ports[next(iter(self._ports))]

    # ---- firings -----------------------------------------------------------
    def _is_root(self, p: Proc) -> bool:
        r = self.firing_root
        return p.comm == r or bool(p.cmdline) and os.path.basename(p.cmdline[0]) == r

    @staticmethod
    def _ancestors(p: Proc, procs: dict[int, Proc]) -> list[Proc]:
        """Parent, grandparent, ... while they are in the table (pid 1 never is)."""
        out, seen = [], {p.pid}
        q = procs.get(p.ppid)
        while q is not None and q.pid not in seen and len(out) < _ANCESTRY_MAX:
            out.append(q)
            seen.add(q.pid)
            q = procs.get(q.ppid)
        return out

    @staticmethod
    def _trigger(p: Proc, chain: list[Proc]) -> str:
        if any(a.comm == "cron" for a in chain):
            return "cron"
        top = chain[-1] if chain else p                           # the topmost ancestor below pid 1
        return "exec" if top.ppid == 0 else "agent"

    def _firing_of(self, p: Proc, procs: dict[int, Proc]) -> str | None:
        """The firing ``p`` belongs to: its own, or its nearest ancestor's."""
        f = self._active.get((p.pid, p.starttime))
        if f is not None:
            return f[0]
        for a in self._ancestors(p, procs):
            f = self._active.get((a.pid, a.starttime))
            if f is not None:
                return f[0]
        return None

    def _live(self, pid: int) -> Proc | None:
        """``pid`` as it is now in /proc: the last sample's entry when it is the same process under the same
        name. A process that has replaced its program since that sample is read again: `docker exec` shows the
        command's process as runc's init first, and a shell that ends in ``exec`` shows as the shell, so a sample
        can hold a firing's root from before it was the harness."""
        sc = self.scanner
        f = parse_stat(sc._slurp(f"{sc.root}/{pid}/stat"))
        if f is None:
            return None
        comm, ppid, pgid, sid, starttime = f
        q = self.procs.get(pid)
        if q is not None and q.starttime == starttime and q.comm == comm:
            return q
        return Proc(pid, starttime, ppid, None, comm, _argv(sc._slurp(f"{sc.root}/{pid}/cmdline") or b""), pgid, sid)

    def _firing_now(self, p: Proc) -> str | None:
        """``_firing_of`` for a notice: the process and its ancestors as they are now. A root that
        no sample has seen yet starts its firing here, at this time."""
        f = self._firing_of(p, self.procs)
        if f is not None:
            return f
        line, seen = [self._live(p.pid) or p], {p.pid}
        while line[-1].ppid > 1 and line[-1].ppid not in seen and len(line) <= _ANCESTRY_MAX:
            q = self._live(line[-1].ppid)                       # pid 1 is never in the target set
            if q is None:
                break
            line.append(q)
            seen.add(q.pid)
        for a in line:
            f = self._active.get((a.pid, a.starttime))
            if f is not None:
                return f[0]
        roots = [i for i, a in enumerate(line) if self.firing_root and self._is_root(a)]
        if not roots:
            return None
        r, above = line[roots[-1]], line[roots[-1] + 1:]          # the topmost root: nested ones are its
        for fid, (pid, starttime, t0) in list(self._open.items()):
            if (pid, starttime) == (r.pid, r.starttime):      # begun before a restart: the same firing
                del self._open[fid]
                self._active[(pid, starttime)] = (fid, t0)
                return fid
        t = self._now()
        fid = firing_id(t, r.pid)
        self._active[(r.pid, r.starttime)] = (fid, t)
        self.firings_out.write([{"t": t, "ev": "firing_start", "firing": fid, "pid": r.pid, "starttime": r.starttime,
                                 "trigger": self._trigger(r, above), "cmdline": r.cmdline}])
        return fid

    def _firings(self, t: int, cur: dict[int, Proc], prev: dict[int, Proc], rows: list[dict],
                 first: bool) -> list[str]:
        if not self.firing_root:
            return []
        if first and self._open:
            # A restart: a root still running keeps its firing; one gone ended while the
            # detector was down (`restart`: the time is that of this sample). The `start`
            # commit covers it, so it asks for no commit of its own.
            for fid, (pid, starttime, t0) in sorted(self._open.items()):
                p = cur.get(pid)
                if p is not None and p.starttime == starttime:
                    self._active[(pid, starttime)] = (fid, t0)
                else:
                    rows.append({"t": t, "ev": "firing_end", "firing": fid, "pid": pid, "starttime": starttime,
                                 "dur_s": round((t - t0) / NS, 3), "restart": True})
            self._open = {}
        ended = []
        for (pid, starttime), (fid, t0) in list(self._active.items()):
            p = cur.get(pid)
            if p is None or p.starttime != starttime:
                del self._active[(pid, starttime)]
                old = prev.get(pid)                               # the root's last sample alive is its end
                end = old.last_seen if old is not None and old.starttime == starttime and old.last_seen else t
                rows.append({"t": end, "ev": "firing_end", "firing": fid, "pid": pid, "starttime": starttime,
                             "dur_s": round((end - t0) / NS, 3), "noticed": t})
                ended.append(fid)
        for pid in sorted(cur):
            p = cur[pid]
            if (pid, p.starttime) in self._active or not self._is_root(p):
                continue
            chain = self._ancestors(p, cur)
            if any(self._is_root(a) for a in chain):
                continue                                          # a nested root belongs to its firing
            fid = firing_id(t, pid)
            self._active[(pid, p.starttime)] = (fid, t)
            rows.append({"t": t, "ev": "firing_start", "firing": fid, "pid": pid, "starttime": p.starttime,
                         "trigger": self._trigger(p, chain), "cmdline": p.cmdline})
        return ended

    # ---- connection notices ------------------------------------------------
    def resolve(self, notices: list[dict]) -> list[dict]:
        """Rows ``{t, conn, port, pid, starttime, comm, firing, how}`` for notices
        ``{conn, port, gate_port, t}``, written to ``conns-<hour>.jsonl``.

        ``live``: the socket is in main's TCP table (local port = ``port``, remote port =
        ``gate_port``) and a process holds its inode (a scan of the descriptors now, else the
        last sample's map). ``sample``: the socket is gone; a sample taken after the accept
        held that port pair. ``none``: neither.

        A short request's socket is open for a few milliseconds, so what /proc shows is read
        at once and as little of it as answers the notices:

        - before the lock. A sample holds the lock while it reads the tables, and the socket
          would be gone when it lets go. The reads here keep nothing, so they need no lock.
        - the IPv6 table only when a notice's ports are not in the IPv4 one. A read of either
          walks the kernel's whole table of connections, whose size follows the host's
          memory: about 2 ms on a 64 GiB host."""
        sc = self.scanner
        pairs = [(n["port"], n["gate_port"]) for n in notices]
        by_ports: dict[tuple[int, int], int] = {}
        for proto in ("tcp", "tcp6"):
            if all(pair in by_ports for pair in pairs):
                break
            for inode, e in parse_net(sc._slurp(f"{sc.root}/1/net/{proto}"), proto).items():
                by_ports.setdefault((e["lport"], e["rport"]), inode)
        want = [by_ports.get(pair) for pair in pairs]
        fresh: dict[int, Proc] = {}
        held = self._scan_fds({i for i in want if i is not None}, fresh)
        with self._lock:
            rows = []
            for n, inode in zip(notices, want):
                row = {"t": n["t"], "conn": n["conn"], "port": n["port"], "pid": None, "starttime": None,
                       "comm": None, "firing": None, "how": "none"}
                pid = None if inode is None else held.get(inode, self._owner.get(inode))
                p = None if pid is None else fresh.get(pid) or self.procs.get(pid)
                if p is not None:
                    row.update(pid=p.pid, starttime=p.starttime, comm=p.comm, firing=self._firing_now(p),
                               how="live")
                else:
                    h = self._ports.get((n["port"], n["gate_port"]))
                    if h is not None and h[4] >= n["t"] - NOTICE_SLACK_NS:
                        row.update(pid=h[0], starttime=h[1], comm=h[2], firing=h[3], how="sample")
                rows.append(row)
            self.conns_out.write(rows)
            return rows

    def _scan_fds(self, inodes: set[int], fresh: dict[int, Proc]) -> dict[int, int]:
        """inode -> pid for the socket inodes in ``inodes``, from the descriptors of the target set's
        processes as /proc lists them now; ``fresh`` gets each holder as it is now. It reads /proc and
        keeps nothing (the scanner's own table of processes is the sample's, under the lock)."""
        sc = self.scanner
        left = set(inodes)
        found: dict[int, int] = {}
        if not left:
            return found
        try:
            names = os.listdir(sc.root)
        except OSError:
            return found
        for name in names:
            if not name.isdigit() or name == "1":
                continue
            pid = int(name)
            hit = self._socket_inodes(pid) & left
            if not hit:
                continue
            f = parse_stat(sc._slurp(f"{sc.root}/{name}/stat"))
            if f is None or sc._slurp(f"{sc.root}/{name}/cgroup") in (None, sc._own):
                continue                                          # gone, or one of the detector's own
            fresh[pid] = Proc(pid, f[4], f[1], None, f[0], [], f[2], f[3])
            for inode in hit:
                found[inode] = pid
            left -= hit
            if not left:
                break
        return found

    # ---- the loop ----------------------------------------------------------
    def health(self) -> dict:
        return {"ok": self._error is None, "detail": self._error, "last_t": self.last_t, "procs": len(self.procs)}

    async def run(self, period_s: float, on_firing_end: Callable[[str], None] | None = None) -> None:
        """Sample every ``period_s`` (wall) until cancelled. An error is logged and shown in
        ``health()``; the next sample tries again."""
        while True:
            t0 = time.monotonic()
            try:
                if not self.scanner.attach():
                    self._set_error("waiting for the target (pid 1's cgroup)")
                else:
                    ended = await asyncio.to_thread(self.sample)
                    self._set_error(None)
                    if on_firing_end is not None:
                        for fid in ended:
                            on_firing_end(fid)
            except asyncio.CancelledError:
                raise
            except Exception as e:                                # noqa: BLE001 — shown in /health
                self._set_error(f"{type(e).__name__}: {e}")
            await asyncio.sleep(max(0.0, period_s - (time.monotonic() - t0)))

    def _set_error(self, text: str | None) -> None:
        if text is not None and text != self._error:
            _log(text)
        self._error = text

    def close(self) -> None:
        self.procs_out.close()
        self.conns_out.close()
        self.firings_out.close()


class ConnNotices:
    """The bounded queue of the gate's notices and its consumer."""

    def __init__(self, maxlen: int = NOTICES_MAX):
        self.maxlen = maxlen
        self.sampler: Sampler | None = None                       # None: notices are dropped
        self.resolved = self.unresolved = self.dropped = 0
        self._q: collections.deque = collections.deque()
        self._ev = asyncio.Event()

    def offer(self, conns: list[dict]) -> int:
        """Queue what fits; returns how many were queued."""
        if self.sampler is None:
            self.dropped += len(conns)
            return 0
        take = conns[:max(0, self.maxlen - len(self._q))]
        self.dropped += len(conns) - len(take)
        self._q.extend(take)
        if take:
            self._ev.set()
        return len(take)

    def health(self) -> dict:
        return {"resolved": self.resolved, "unresolved": self.unresolved, "dropped": self.dropped}

    async def drain(self) -> None:
        """Resolve everything queued now (in a worker thread, by batches)."""
        while self._q and self.sampler is not None:
            batch = [self._q.popleft() for _ in range(min(NOTICE_BATCH, len(self._q)))]
            try:
                rows = await asyncio.to_thread(self.sampler.resolve, batch)
            except Exception as e:                                # noqa: BLE001 — counted, logged
                _log(f"notices: {type(e).__name__}: {e}")
                self.unresolved += len(batch)
                continue
            n = sum(1 for r in rows if r["how"] != "none")
            self.resolved += n
            self.unresolved += len(rows) - n

    async def run(self) -> None:
        while True:
            await self._ev.wait()
            self._ev.clear()
            await self.drain()
