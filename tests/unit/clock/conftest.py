"""Fixtures for the clock unit tests: a fake wall clock, fake timers, a Python fake of the shim
client and a scriptable quiescence provider. Test files get them through the ``kit`` fixture
(importlib import mode: test modules cannot import sibling helpers by name). ``api`` gives an HTTP
client on a clock's control app."""
import asyncio
import shutil
import socket
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from rgym.clock import protocol as proto
from rgym.clock.control import make_app
from rgym.clock.page import NS, Clocks, PageReader
from rgym.clock.policy import Barrier, BaseProvider, Verdict
from rgym.clock.service import ClockConfig, ClockService

START_NS = 1775034000 * NS          # 2026-04-01T09:00:00Z
MS = 1_000_000


class FakeWall:
    """Settable real clocks. ``advance`` also fires the fake timers that fall due, in order.
    With ``coarse_ticks`` the coarse clock really ticks (it reads the last multiple of ``tick``);
    otherwise it equals the realtime clock."""

    def __init__(self, mono=5_000 * NS, rt=1_800_000_000 * NS, tick=1_000_000, coarse_ticks=False):
        self.mono, self.rt = mono, rt
        coarse = (lambda: self.rt // tick * tick) if coarse_ticks else (lambda: self.rt)
        self.clocks = Clocks(mono=lambda: self.mono, realtime=lambda: self.rt, coarse=coarse, tick_ns=tick)
        self.timers = []                 # [at_ns, order, callback, alive]
        self._n = 0

    def call_at(self, at_ns, cb):
        self._n += 1
        entry = [at_ns, self._n, cb, True]
        self.timers.append(entry)
        return SimpleNamespace(cancel=lambda: entry.__setitem__(3, False))

    def armed(self):
        """Instants of the live timers."""
        return sorted(t[0] for t in self.timers if t[3])

    def advance(self, ns):
        end = self.mono + ns
        while True:
            self.timers = [t for t in self.timers if t[3]]
            due = sorted(t for t in self.timers if t[0] <= end)
            if not due:
                break
            entry = due[0]
            entry[3] = False
            step = max(0, entry[0] - self.mono)
            self.mono += step
            self.rt += step
            entry[2]()
        self.rt += end - self.mono
        self.mono = end


class FakeShim:
    """One client thread's connection to the wait socket."""

    def __init__(self, path, pid=100, tid=100):
        self.pid, self.tid = pid, tid
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.connect(str(path))
        self.sock.setblocking(False)
        self._buf = b""

    def raw(self, data):
        self.sock.sendall(data)

    def wait(self, id, T, kind=proto.KIND_SLEEP):
        self.raw(proto.pack_wait(kind=kind, id=id, deadline_vmono_ns=T, pid=self.pid, tid=self.tid))

    def cancel(self, id):
        self.raw(proto.pack_cancel(id))

    def wakes(self):
        """Every complete message received so far (non-blocking)."""
        out = []
        while True:
            try:
                data = self.sock.recv(4096)
            except BlockingIOError:
                break
            except OSError:
                data = b""
            if not data:
                out.append(None)         # EOF marker
                break
            self._buf += data
        while len(self._buf) >= 32:
            out.append(proto.unpack(self._buf[:32]))
            self._buf = self._buf[32:]
        return out

    def close(self):
        self.sock.close()


class FakeProvider(BaseProvider):
    """Answers ``verdict`` (or the next of ``script``); with ``gate`` set it blocks until released."""
    name = "fake"

    def __init__(self, verdict=None, *, has_gate=False, has_detector=False):
        super().__init__()
        self.has_detector = has_detector
        self.thread_state = "S"          # state letter threads() reports for every id
        self.ps_answer = {"procs": []}
        self.verdict = verdict or Verdict(True, "quiescent")
        self.script = []
        self.calls = []
        self.gate = None                 # asyncio.Event: hold the check open
        self.entered = asyncio.Event()
        self.has_gate = has_gate
        self.barrier_answer = Barrier(0, 0, True)
        self.barriers = 0

    async def check(self, *, exempt, watch, first, cancel):
        self.calls.append(SimpleNamespace(exempt=exempt, watch=watch, first=first, cancel=cancel))
        self.entered.set()
        if self.gate is not None:
            await self.gate.wait()
        return self.script.pop(0) if self.script else self.verdict

    async def threads(self, ids):
        return [{"pid": p, "tid": t, "comm": "x", "state": self.thread_state} for p, t in ids]

    async def ps(self, threads=False):
        return self.ps_answer

    async def barrier(self):
        self.barriers += 1
        if isinstance(self.barrier_answer, Exception):
            raise self.barrier_answer
        self.host.on_barrier(self.barrier_answer)
        return self.barrier_answer


@pytest.fixture
async def kit():
    made, dirs, shims = [], [], []

    def short_dir():
        try:
            d = Path(tempfile.mkdtemp(prefix="owc"))
            if len(str(d)) > 80:         # AF_UNIX paths are limited to 104 bytes on macOS
                raise OSError
        except OSError:
            d = Path(tempfile.mkdtemp(prefix="owc", dir="/tmp"))
        dirs.append(d)
        return d

    async def start(*, provider=None, fake=True, run_advance=False, mode="sim", wall=None, **cfg):
        d = short_dir()
        wall = wall or (FakeWall() if fake else None)
        cfg.setdefault("start_ns", START_NS if mode == "sim" else None)
        cfg.setdefault("quiescence", "registered-only")
        cfg.setdefault("end_slack_s", 0.0)             # the tests reason about the stated end exactly
        config = ClockConfig(mode=mode, vtime_dir=d, clock_log=d / "clock.jsonl", **cfg)
        if provider is None and fake:
            provider = FakeProvider()
        svc = ClockService(config, provider, clocks=wall.clocks if wall else None,
                           call_at=wall.call_at if wall else None)
        svc.start(run_advance=run_advance)
        svc.wall, svc.dir = wall, d
        made.append(svc)
        return svc

    def shim(svc, pid=100, tid=100):
        s = FakeShim(svc.dir / "sock", pid, tid)
        shims.append(s)
        return s

    def rows(svc, ev=None):
        return [r for r in svc.log.read(0, 10 ** 6) if ev is None or r["ev"] == ev]

    def reader(svc):
        return PageReader(svc.dir / "now", mono=svc.clocks.mono)

    yield SimpleNamespace(start=start, shim=shim, rows=rows, reader=reader, short_dir=short_dir,
                          FakeWall=FakeWall, FakeProvider=FakeProvider, FakeShim=FakeShim,
                          Verdict=Verdict, Barrier=Barrier, START_NS=START_NS, NS=NS, MS=MS)
    for s in shims:
        s.close()
    for svc in made:
        await svc.stop()
    for d in dirs:
        shutil.rmtree(d, ignore_errors=True)


@pytest.fixture
async def api():
    """``api(svc)`` -> an aiohttp test client on the clock's control app."""
    clients = []

    async def make(svc):
        client = TestClient(TestServer(make_app(svc)))
        await client.start_server()
        clients.append(client)
        return client
    yield make
    for c in clients:
        await c.close()
