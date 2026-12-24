#!/usr/bin/env python3
"""miniclock: a stand-in for `python -m rgym.clock` for the shim tests.

Standard library only; nothing is imported from `rgym`. It implements the wire
contract (shim/src/vtime_proto.h, src/rgym/clock/page.py) completely:

  * the page (`now`), created with write + rename and then updated in place
    under the seqlock, and the segment table (`segments`, record 0 plus one
    record per jump or rate change, thinned as src/rgym/clock/page.py thins
    them). As the real clock does: record 0 in sim has a whole-second
    real-to-virtual offset; every page write stores the page record (the
    segment record of the new state, bytes 64..79 of the page); an append
    seals that record into the table; a change to or from rate 0 is always
    appended at once, any other record at the latest when the next page
    write replaces it;
  * the wait socket (`sock`) with the real clock's server states: idle, waiting,
    waking; WAIT replaces a registration, CANCEL cancels or acknowledges;
  * wake by flow at the page rate (a real timer), near-deadline flow;
  * jumps with `registered-only` quiescence: at least one connection waiting,
    none waking, no protocol event for 10 ms of wall time;
  * one hold, set by SIGUSR1 and released by SIGUSR2 (shim/tests/clockctl).
    In `sim` the clock starts held, as the real clock does with `boot`;
  * a log with `start`, `hold`, `release`, `rate`, `jump` and `flow` rows in
    the shape of the real clock's log; every row is one unbuffered write, and a `jump`
    or `flow` row is written before the WAKEs it lists.

  miniclock.py --dir /run/vtime --start 2026-04-01T09:00:00Z --rate 1/1000000
               [--mode real|sim] [--short-wait-ms 100] [--flow-hold-ms 250]
               [--log /tmp/clock.jsonl] [--pidfile /tmp/miniclock.pid]
               [--stale-wake] [--drop-first-wait] [--late-flow-wake-ms N]

Three protocol test aids: `--stale-wake` answers every WAIT at once with a WAKE
carrying a foreign id, which a correct client discards; `--drop-first-wait`
closes the connection of the first WAIT it receives (once), which a correct
client answers by reconnecting and sending the same WAIT again;
`--late-flow-wake-ms N` sends the WAKE of a wait that ends by flow N ms of
wall time after the page reached its deadline (a busy clock: the rate change
of near-deadline flow is on the page in time, the WAKE is not), which a
client covers with its own real timeout.

In `real` mode the page carries identity parameters, the rate stays 1/1,
holds change nothing and there are no jumps.
"""
import argparse
import json
import math
import mmap
import os
import selectors
import signal
import socket
import struct
import sys
import time
from datetime import datetime, timezone

MAGIC, VERSION, MODE_VIRTUAL = 0x4D49544F, 1, 1
PAGE_SIZE, SEG_SIZE, SEG_CAP, MSG_SIZE = 128, 32, 1048576, 32
OP_WAIT, OP_CANCEL, OP_WAKE = 1, 2, 3
KIND_SHORT, KIND_CLASS_MASK = 0x80000000, 0xFF
KIND_NAMES = ["unknown", "sleep", "clock_nanosleep", "poll", "select", "epoll", "cond", "sem", "futex", "timer"]
PAGE = struct.Struct("<IIIIqqqIIIIqqq")       # 80 bytes, then 48 zero bytes
SEG = struct.Struct("<qqIIQ")
MSG = struct.Struct("<IIQqII")
OFF_SEQ, OFF_V_BASE, OFF_ANCHOR, OFF_K_NUM, OFF_K_DEN, OFF_EPOCH, OFF_NSEG = 8, 16, 24, 40, 44, 48, 52
OFF_A_REAL, OFF_A_VIRT = 64, 72               # the page record: anchor_realtime_coarse_ns, anchor_virt_realtime_ns
U32, I64 = struct.Struct("<I"), struct.Struct("<q")

NS = 1_000_000_000
DAY_NS = 86_400 * NS
SETTLE_NS = 10_000_000              # registered-only settle time
ACK_TIMEOUT_NS = 10 * NS            # a waking connection is released after this long
SEG_THIN_NS = NS
SEG_FULL = SEG_CAP * 95 // 100
COARSE = 5 if sys.platform.startswith("linux") else time.CLOCK_REALTIME   # CLOCK_REALTIME_COARSE

IDLE, WAITING, WAKING = "idle", "waiting", "waking"


def mono():
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC)


def iso(v_realtime_ns):
    sec, ns = divmod(v_realtime_ns, NS)
    return datetime.fromtimestamp(sec, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + f".{ns // 1000:06d}Z"


def parse_iso(text):
    t = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if t.tzinfo is None:
        raise ValueError("--start needs an offset")
    return int(t.timestamp()) * NS + t.microsecond * 1000


def record0(coarse, start):
    """Record 0 in sim: rate 0 from the last instant at or before the coarse sample that
    lies a whole number of seconds from the start, so that D = real_start_0 - virt_start_0 is
    a whole number of seconds (floor modulo)."""
    return (coarse - (coarse - start) % NS, start, 0, 1)


def make_record(prev, coarse, realtime, tick, v_rt, k, jump=False):
    """The segment record of a page state: rate k with virtual realtime v_rt at
    the instant the two real clocks were read; prev is the record of the state before it. A point
    of the state's line through (coarse + lag, v_rt): that very point for a rate change (virtual
    time is continuous, the old and the new line meet there), the coarse instant for a jump
    (every stamp of its tick was taken after it). Same values as rgym.clock.page.segment_record
    (the `append` vectors)."""
    lag = min(max(realtime - coarse, 0), tick)
    fine = coarse + lag
    span = lambda d, r: (d // r[1]) * r[0] + ((d % r[1]) * r[0]) // r[1]
    line = lambda x: v_rt - -(-(fine - x) * k[0] // k[1]) if x <= fine else v_rt + span(x - fine, k)   # rounded down
    if prev is None:
        return (coarse, line(coarse), k[0], k[1])
    start = fine
    if jump and line(coarse) >= prev[1] + span(max(coarse - prev[0], 0), prev[2:4]):
        start = coarse
    real = max(start, prev[0])
    return (real, max(line(real), prev[1]), k[0], k[1])


class Conn:
    def __init__(self, sock):
        self.sock, self.buf, self.state = sock, b"", IDLE
        self.id = self.T = self.kind = self.pid = self.tid = self.since = 0

    def waiter(self):
        return {"pid": self.pid, "tid": self.tid, "kind": KIND_NAMES[self.kind & KIND_CLASS_MASK] if (self.kind & KIND_CLASS_MASK) < len(KIND_NAMES) else "unknown",
                "short": bool(self.kind & KIND_SHORT), "id": self.id, "deadline_vmono_ns": self.T}


class MiniClock:
    def __init__(self, a):
        self.mode, self.rate_cfg = a.mode, a.rate
        self.short_wait = a.short_wait_ms * 1_000_000
        self.flow_hold = a.flow_hold_ms * 1_000_000
        self.held = self.mode == "sim"                    # the real clock starts with hold `boot`
        self.stale_wake = a.stale_wake
        self.drop_next_wait = a.drop_first_wait
        self.late_flow = a.late_flow_wake_ms * 1_000_000   # test aid: wall ns a flow WAKE is held back
        self.near_until = 0
        self.jump_after = 0
        self.conns = {}
        self.last_event = mono()
        self.last_jump_wall = mono()
        self.log_seq = 0
        self.stop = False
        self.pending_signals = []

        os.makedirs(a.dir, mode=0o755, exist_ok=True)
        # initial values (as src/rgym/clock/page.py initial_values), sampled back to back
        c, r0, t0 = time.clock_gettime_ns(COARSE), time.clock_gettime_ns(time.CLOCK_REALTIME), mono()
        self.tick = max(1, round(time.clock_getres(COARSE) * NS))
        if self.mode == "sim":
            self.rt_offset, self.k, seg0 = a.start - t0, (0, 1), record0(c, a.start)
        else:
            self.rt_offset, self.k, seg0 = r0 - t0, (1, 1), (c, c, 1, 1)
        self.v_base = self.anchor = t0
        self.seq = self.epoch = 0

        # segments first: the page that points at record 0 must not be visible before it
        seg_path = os.path.join(a.dir, "segments")
        self.seg_fd = os.open(seg_path, os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC, 0o644)
        os.fchmod(self.seg_fd, 0o644)
        os.ftruncate(self.seg_fd, SEG_CAP * SEG_SIZE)
        os.pwrite(self.seg_fd, SEG.pack(*seg0, 0), 0)
        self.nseg = 1
        self.rec, self.rec_sealed = seg0, True            # the page record, and whether the table holds it
        self.last_append_mono, self.last_append_offset, self.segment_pending = t0, t0 + self.rt_offset - r0, False

        page_path = os.path.join(a.dir, "now")
        fd = os.open(page_path + ".tmp", os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC, 0o644)
        os.fchmod(fd, 0o644)
        os.write(fd, PAGE.pack(MAGIC, VERSION, 0, MODE_VIRTUAL, self.v_base, self.anchor, self.rt_offset,
                               self.k[0], self.k[1], 0, 1, self.short_wait, seg0[0], seg0[1]).ljust(PAGE_SIZE, b"\0"))
        os.rename(page_path + ".tmp", page_path)
        self.mm = mmap.mmap(fd, PAGE_SIZE)
        os.close(fd)

        self.log_fd = os.open(a.log, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_APPEND | os.O_CLOEXEC, 0o644)

        sock_path = os.path.join(a.dir, "sock")
        try:
            os.unlink(sock_path)
        except FileNotFoundError:
            pass
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
        self.listener.bind(sock_path)
        os.chmod(sock_path, 0o666)
        self.listener.listen(512)
        self.listener.setblocking(False)

        self.sel = selectors.DefaultSelector()
        self.sel.register(self.listener, selectors.EVENT_READ, None)
        self.wake_r, self.wake_w = socket.socketpair()
        self.wake_r.setblocking(False)
        self.wake_w.setblocking(False)
        self.sel.register(self.wake_r, selectors.EVENT_READ, "wake")
        signal.set_wakeup_fd(self.wake_w.fileno(), warn_on_full_buffer=False)
        for sig in (signal.SIGUSR1, signal.SIGUSR2, signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda s, _f: self.pending_signals.append(s))

        self.log("start", mode=self.mode, start_iso=iso(t0 + self.rt_offset), end_iso=None,
                 rate_tools=list(self.rate_cfg), rate_model=list(self.rate_cfg),
                 short_wait_ms=a.short_wait_ms, flow_hold_ms=a.flow_hold_ms, stall_s=None,
                 provider="registered-only", scan_delta_ms=None, tick_ns=self.tick,
                 holds=["boot"] if self.held else [])
        with open(a.pidfile + ".tmp", "w") as f:
            json.dump({"pid": os.getpid(), "mode": self.mode, "dir": a.dir}, f)
        os.rename(a.pidfile + ".tmp", a.pidfile)          # the pidfile appearing means "ready"

    # ---- time -----------------------------------------------------------------
    def V(self, real_mono):
        d = max(0, real_mono - self.anchor)
        return self.v_base + (d // self.k[1]) * self.k[0] + ((d % self.k[1]) * self.k[0]) // self.k[1]

    def t_of(self, X, now):
        """Real CLOCK_MONOTONIC at which the page rate reaches X (page rate > 0), capped at one day."""
        if X <= self.v_base:
            return self.anchor
        return min(self.anchor + -((self.v_base - X) * self.k[1] // self.k[0]), now + DAY_NS)

    # ---- log ------------------------------------------------------------------
    def log(self, ev, **fields):
        self.log_seq += 1
        v = self.V(mono())
        row = {"seq": self.log_seq, "ev": ev, "t_wall_ns": time.time_ns(), "vmono_ns": v,
               "v_realtime_iso": iso(v + self.rt_offset), "rate": list(self.k), **fields}
        os.write(self.log_fd, (json.dumps(row) + "\n").encode())

    # ---- page and segments ------------------------------------------------------
    def seq_step(self):
        self.seq = (self.seq + 1) & 0xFFFFFFFF
        U32.pack_into(self.mm, OFF_SEQ, self.seq)

    def seal(self, m=None, f=None, v_rt=None):
        """Make the page record the last record of the table (written in full, then nsegments is
        raised in its own seqlock section)."""
        if self.nseg >= SEG_FULL or self.rec_sealed:
            return
        os.pwrite(self.seg_fd, SEG.pack(*self.rec, 0), self.nseg * SEG_SIZE)
        self.seq_step()
        try:
            self.nseg += 1
            U32.pack_into(self.mm, OFF_NSEG, self.nseg)
        finally:
            self.seq_step()
        self.rec_sealed = True
        if m is None:
            f, m = time.clock_gettime_ns(time.CLOCK_REALTIME), mono()
            v_rt = self.V(m) + self.rt_offset
        self.last_append_mono, self.last_append_offset = m, v_rt - f

    def segment_due(self, target, k):
        if (k[0] == 0) != (self.k[0] == 0):
            return True                                    # every change to or from rate 0 has its record
        m = mono()
        if m - self.last_append_mono >= SEG_THIN_NS:
            return True
        v = max(target or 0, self.V(m))
        return abs(v + self.rt_offset - time.clock_gettime_ns(time.CLOCK_REALTIME) - self.last_append_offset) >= SEG_THIN_NS

    def rewrite(self, k, target):
        """One seqlock section for a jump and/or rate change; never moves time backwards. The page
        record of the new state is stored in the same section, from clocks sampled inside it."""
        g = math.gcd(k[0], k[1])
        k = (k[0] // g, k[1] // g) if k[0] else (0, 1)
        due = self.segment_due(target, k)
        self.seal()                                        # thinning defers a record, it never drops one
        self.seq_step()                                    # odd
        try:
            r = mono()                                     # sampled inside the section
            c, f = time.clock_gettime_ns(COARSE), time.clock_gettime_ns(time.CLOCK_REALTIME)
            v_old = self.V(r)
            base = max(target or 0, v_old)
            rec = make_record(self.rec, c, f, self.tick, base + self.rt_offset, k, base > v_old)
            I64.pack_into(self.mm, OFF_V_BASE, base)
            I64.pack_into(self.mm, OFF_ANCHOR, r)
            U32.pack_into(self.mm, OFF_K_NUM, k[0])
            U32.pack_into(self.mm, OFF_K_DEN, k[1])
            self.epoch = (self.epoch + 1) & 0xFFFFFFFF
            U32.pack_into(self.mm, OFF_EPOCH, self.epoch)
            I64.pack_into(self.mm, OFF_A_REAL, rec[0])
            I64.pack_into(self.mm, OFF_A_VIRT, rec[1])
            self.v_base, self.anchor, self.k = base, r, k
            self.rec, self.rec_sealed = rec, False
        finally:
            self.seq_step()                                # even
        if due:
            self.seal(r, f, base + self.rt_offset)
            self.segment_pending = False
        else:
            self.segment_pending = True
        return r, base

    def deferred_append(self):
        self.segment_pending = False
        self.seal()

    # ---- rate controller --------------------------------------------------------
    def controller(self, near):
        if self.mode == "real":
            return (1, 1), "real"
        if self.held:
            return (0, 1), "hold"
        if near:
            return (1, 1), "near"
        return self.rate_cfg, "tools"

    def apply_rate(self, near):
        k, cause = self.controller(near)
        g = math.gcd(k[0], k[1])
        k = (k[0] // g, k[1] // g) if k[0] else (0, 1)
        if k != self.k:
            old = self.k
            self.rewrite(k, None)
            self.log("rate", **{"from": list(old), "to": list(k), "cause": cause})

    # ---- protocol ----------------------------------------------------------------
    def waiting(self):
        return [c for c in self.conns.values() if c.state == WAITING]

    def drop(self, c):
        try:
            self.sel.unregister(c.sock)
        except (KeyError, ValueError):
            pass
        c.sock.close()
        self.conns.pop(c.sock, None)
        self.last_event = mono()

    def send_wake(self, c, v):
        try:
            if c.sock.send(MSG.pack(OP_WAKE, 0, c.id, v, 0, 0)) != MSG_SIZE:
                raise OSError("short write")
            c.state, c.since = WAKING, mono()
        except OSError:
            self.drop(c)

    def on_accept(self):
        while True:
            try:
                s, _ = self.listener.accept()
            except (BlockingIOError, InterruptedError):
                return
            s.setblocking(False)
            c = Conn(s)
            self.conns[s] = c
            self.sel.register(s, selectors.EVENT_READ, c)
            self.last_event = mono()

    def on_readable(self, c):
        while c.sock in self.conns:
            try:
                data = c.sock.recv(4096)
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                data = b""
            if not data:
                self.drop(c)
                return
            c.buf += data
            while len(c.buf) >= MSG_SIZE:
                op, kind, mid, T, pid, tid = MSG.unpack_from(c.buf)
                c.buf = c.buf[MSG_SIZE:]
                self.last_event = mono()
                if mid == 0 or op not in (OP_WAIT, OP_CANCEL):
                    self.drop(c)
                    return
                if op == OP_WAIT and self.drop_next_wait:
                    self.drop_next_wait = False
                    self.drop(c)
                    return
                if op == OP_WAIT:
                    c.state, c.id, c.T, c.kind, c.pid, c.tid = WAITING, mid, T, kind, pid, tid
                    if self.stale_wake:
                        c.sock.send(MSG.pack(OP_WAKE, 0, mid ^ (1 << 63), 0, 0, 0))
                elif c.state in (WAITING, WAKING) and c.id == mid:
                    c.state = IDLE

    # ---- service -------------------------------------------------------------------
    def service(self):
        now = mono()
        v = self.V(now)
        due = [c for c in self.waiting() if c.T <= v]
        if self.late_flow:                                 # only those whose deadline the page reached that long ago
            due = [c for c in due if self.k[0] == 0 or self.t_of(c.T, now) + self.late_flow <= now]
        if due:
            self.log("flow", woken=[c.waiter() for c in due], pending=len(self.waiting()) - len(due))
            for c in due:
                self.send_wake(c, v)
        for c in [c for c in self.conns.values() if c.state == WAKING and now - c.since >= ACK_TIMEOUT_NS]:
            c.state = IDLE
        near_now = any(c.T - v <= self.short_wait for c in self.waiting())
        if near_now:
            self.near_until = now + self.flow_hold
        self.apply_rate(near_now or now < self.near_until)
        if self.segment_pending and mono() - self.last_append_mono >= SEG_THIN_NS:
            self.deferred_append()
        if self.can_jump() and mono() - self.last_event >= SETTLE_NS:
            target = min(c.T for c in self.waiting())
            if self.rec[0] > time.clock_gettime_ns(COARSE):
                # a rate change earlier in this coarse tick put its record mid-tick: the record
                # of a jump must start at the tick's coarse instant, so let the tick pass
                self.jump_after = mono() + self.tick
            elif target > self.V(mono()):
                self.jump(target)

    def can_jump(self):
        if self.mode != "sim" or self.held:
            return False
        states = [c.state for c in self.conns.values()]
        return WAITING in states and WAKING not in states

    def jump(self, target):
        now = mono()
        frm = self.V(now)
        rest = [c for c in self.waiting() if c.T > target]
        if any(c.T - target <= self.short_wait for c in rest):
            self.near_until = now + self.flow_hold
        k, _cause = self.controller(now < self.near_until)
        old = self.k
        _r, base = self.rewrite(k, target)
        woken = [c for c in self.waiting() if c.T <= base]
        self.log("jump", from_vmono_ns=frm, to_vmono_ns=base, to_realtime_iso=iso(base + self.rt_offset),
                 target="waiter", woken=[c.waiter() for c in woken], pending=len(self.waiting()) - len(woken),
                 check_ms=SETTLE_NS / 1e6, checks_since_last_jump=1,
                 wall_ms_since_last_jump=(now - self.last_jump_wall) / 1e6, overshoot_ns=0)
        if self.k != old:
            self.log("rate", **{"from": list(old), "to": list(self.k), "cause": _cause})
        self.last_jump_wall = now
        for c in woken:
            self.send_wake(c, base)

    def next_timeout(self):
        now = mono()
        v = self.V(now)
        cands = []
        waiting = self.waiting()
        if self.k[0] > 0:
            for c in waiting:
                if c.T > v:
                    cands.append(self.t_of(c.T, now) + self.late_flow)     # wake by flow
                    if c.T - self.short_wait > v:
                        cands.append(self.t_of(c.T - self.short_wait, now))  # start of near-deadline flow
                elif self.late_flow:
                    cands.append(self.t_of(c.T, now) + self.late_flow)     # reached, its WAKE held back
        if now < self.near_until:
            cands.append(self.near_until)
        if self.can_jump():
            cands.append(max(self.last_event + SETTLE_NS, self.jump_after))
        if self.segment_pending:
            cands.append(self.last_append_mono + SEG_THIN_NS)
        for c in self.conns.values():
            if c.state == WAKING:
                cands.append(c.since + ACK_TIMEOUT_NS)
        if not cands:
            return None
        return max(0, min(cands) - now) / 1e9

    def on_signals(self):
        try:
            while self.wake_r.recv(64):
                pass
        except (BlockingIOError, InterruptedError):
            pass
        sigs, self.pending_signals = self.pending_signals, []
        for sig in sigs:
            if sig == signal.SIGUSR1 and not self.held:
                self.held = True
                self.apply_rate(False)
                self.log("hold", name="hold", cause="api", pid=None, holds=["hold"])
            elif sig == signal.SIGUSR2 and self.held:
                self.held = False
                self.log("release", name="hold", holds=[])
            elif sig in (signal.SIGTERM, signal.SIGINT):
                self.stop = True

    def run(self):
        while not self.stop:
            for key, _ in self.sel.select(self.next_timeout()):
                if key.data is None:
                    self.on_accept()
                elif key.data == "wake":
                    pass
                else:
                    self.on_readable(key.data)
            self.on_signals()
            self.service()


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--dir", default="/run/vtime")
    p.add_argument("--start", type=parse_iso, default=None)
    p.add_argument("--rate", default="1/1000000")
    p.add_argument("--mode", choices=("real", "sim"), default="sim")
    p.add_argument("--short-wait-ms", type=int, default=100)
    p.add_argument("--flow-hold-ms", type=int, default=250)
    p.add_argument("--log", default="/tmp/clock.jsonl")
    p.add_argument("--pidfile", default="/tmp/miniclock.pid")
    p.add_argument("--stale-wake", action="store_true")
    p.add_argument("--drop-first-wait", action="store_true")
    p.add_argument("--late-flow-wake-ms", type=int, default=0)
    a = p.parse_args()
    num, _, den = a.rate.partition("/")
    a.rate = (int(num), int(den or 1))
    if a.rate[0] < 1 or a.rate[1] < 1:
        p.error("--rate needs N >= 1 and D >= 1")
    if a.mode == "sim" and a.start is None:
        p.error("--start is required in sim mode")
    MiniClock(a).run()


if __name__ == "__main__":
    main()
