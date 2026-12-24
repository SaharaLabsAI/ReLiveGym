"""`rgym run` in sim: the runner's checkpoint deadline against a
fake of the clock's deadline table, on the timeline of the stack check
tests/integration/test_checkpoint_cron.py: a daily checkpoint at 00:00 and cron's waiter at 00:00:01
(Debian cron forks a minute's jobs at :01). The fake keeps the clock's rules: a jump lands on the
earliest instant anyone waits for, a driver deadline reached adds its hold in the same step, and a long
poll's wall timeout removes the call's deadline unless it was registered with `keep`.

The gap: a long poll times out, and the clock jumps while the runner is between polls (`_services`).
Before 2026-10-15 the deadline was gone by then, the jump landed on the waiter a second past the
checkpoint, and the checkpoint came late, sharing the second with the firing. Kept, the deadline stops
the jump at the checkpoint. No Docker: `docker compose ps` is a stub, and the clock jumps where the
test says.

A kept deadline must never outlive the runner: every way out (a detach, an abort, a deadline reached
while no poll was in flight) leaves no deadline and no `ckpt` hold behind. The last test runs the
runner's requests through the clock's real HTTP surface (src/rgym/clock/control.py)."""

import asyncio
import shutil
import signal
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestServer

from rgym.clock.control import make_app
from rgym.clock.policy import BaseProvider, Verdict
from rgym.clock.service import ClockConfig, ClockService
from rgym.driver.clockclient import ClockClient, ClockError
from rgym.driver.run import Runner

NS = 1_000_000_000
SEC = timedelta(seconds=1)
T0 = datetime(2026, 4, 1, 9, 0, tzinfo=timezone.utc)                # clock.start
MIDNIGHT = datetime(2026, 4, 2, 0, 0, tzinfo=timezone.utc)          # the first daily checkpoint
END = datetime(2026, 4, 3, 9, 0, tzinfo=timezone.utc)
START_NS = 1775034000 * NS                                          # 2026-04-01T09:00:00Z


def _ns(t):
    return int(t.timestamp()) * NS


def _parse(iso):
    return datetime.strptime(iso, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)


class SimClock:
    """The clock's deadline table and jumps. `advance()` is one jump, run where the real clock would
    jump: by the test between the runner's polls, and inside a poll when `jump_in_poll` is set
    (the usual case: the clock runs while the driver waits)."""

    def __init__(self, now, end, *, jump_in_poll=False):
        self.now, self.end, self.jump_in_poll = now, end, jump_in_poll
        self.holds = set()
        self.deadlines = []                     # [t, hold, keep]
        self.waiters = [MIDNIGHT + SEC]         # cron's :01 wake of the midnight slot
        self.log = []                           # ("jump", to, target) | ("hold", name) | ("woken", t) | ("checkpoint", t)
        self.calls = []                         # the runner's (path, body)

    def state(self):
        return {"v_realtime_ns": _ns(self.now), "v_realtime_iso": self.now.isoformat(), "holds": sorted(self.holds),
                "ended": self.now >= self.end + 5 * SEC, "end_slack_s": 5.0}

    def gate_stats(self):
        return {}

    def detector_health(self):
        return {}

    def hold(self, name):
        self.holds.add(name)

    def release(self, name):
        self.holds.discard(name)

    def call(self, method, path, body=None, *, timeout_s=None):
        self.calls.append((path, body))
        if path == "/release":
            self.release(body["name"])
            return {"holds": sorted(self.holds)}
        t, hold = _parse(body["realtime_iso"]), body.get("hold")
        if path == "/drop_deadline":
            kept = [d for d in self.deadlines if d[2] and d[0] == t and d[1] == hold]
            self.deadlines = [d for d in self.deadlines if d not in kept]
            return {"dropped": bool(kept), "holds": sorted(self.holds), "v_realtime_ns": _ns(self.now)}
        assert path == "/wait_until", path
        keep = body.get("keep", False)
        d = next((d for d in self.deadlines if d[2] and d[0] == t and d[1] == hold), None) if keep else None
        if d is None:
            d = [t, hold, keep]
            self.deadlines.append(d)
        if self.now < t and self.jump_in_poll:
            self.advance()
        if self.now >= t:
            if d in self.deadlines:             # reached at once (the clock's `add_deadline` serves it)
                self._reach(d)
            return {"reached": True, "holds": sorted(self.holds)}
        if not keep:                            # the wall timeout: a call's own deadline goes with the call
            self.deadlines.remove(d)
        return {"reached": False, "holds": sorted(self.holds)}

    def _reach(self, d):
        if d[1] and d[1] not in self.holds:     # `_add_hold`: a no-op, unlogged, for a name already held
            self.holds.add(d[1])
            self.log.append(("hold", d[1]))
        self.deadlines.remove(d)

    def advance(self):
        """One jump: to the earliest waiter or driver deadline (none: the window end's cap); a driver
        deadline at the landing is reached, hold and all; waiters at or before it are woken."""
        if self.holds:
            return
        targets = [d[0] for d in self.deadlines] + self.waiters
        target = min(targets) if targets else self.end + 5 * SEC
        if target <= self.now:
            return
        self.now = target
        label = "driver" if any(d[0] == target for d in self.deadlines) else "waiter" if targets else "window_end"
        self.log.append(("jump", target, label))
        for d in [d for d in self.deadlines if d[0] <= target]:
            self._reach(d)
        for w in [w for w in self.waiters if w <= target]:
            self.waiters.remove(w)
            self.log.append(("woken", w))


class Ep:
    def __init__(self, d, clock):
        self.name, self.dir, self.mode, self.status = "s1", Path(d), "sim", "up"
        self.dir.mkdir(parents=True, exist_ok=True)
        self._created = T0.strftime("%Y-%m-%dT%H:%M:%S.000000Z")
        self.environments, self.overrides, self._clock_port = [], {}, 41234
        self.experiment = SimpleNamespace(mode="sim", checkpoints={"every": "1d", "at": "00:00Z"},
                                          session=SimpleNamespace(first_run="next_slot", start=()),
                                          clock=SimpleNamespace(end=END, start=T0, at_end="end"))
        self.clock = clock
        self.events, self.checkpoints = [], []
        self.on_ps = lambda: None               # the test's hook: where the clock jumps between polls
        self._compose = SimpleNamespace(ps=self._ps)

    def _ps(self):
        self.on_ps()
        return [{"Service": s, "State": "running"} for s in ("main", "detector", "clock", "gate")]

    def infra(self, ev, **kw):
        self.events.append(ev)

    def checkpoint(self, sched, kind, late=False, hold_held=False):
        """checkpoint.take in miniature: holds `ckpt` unless the caller's wait_until did; releases when done."""
        if not hold_held:
            self.clock.hold("ckpt")
        self.checkpoints.append((sched, self.clock.now, "ckpt" in self.clock.holds, hold_held))
        self.clock.log.append(("checkpoint", sched))
        self.clock.release("ckpt")
        return {"id": f"ck-{sched:%Y%m%dT%H%MZ}", "t_iso": "x", "ok": True, "errors": []}

    def _write_json(self, name, obj):
        (self.dir / name).write_text("{}")

    # pausing, continuing, forking: nothing of it happens in these tests
    def restart_run(self):
        return None

    def pause_record(self):
        return None

    def reload_overrides(self):
        return False


def _runner(ep):
    return Runner(ep, poll_s=30, out=open("/dev/null", "w"), no_grade=True)


def test_the_checkpoint_deadline_survives_a_poll_timeout_and_the_detach_drops_it(tmp_path):
    """The poll times out; the clock jumps while the runner is between polls; the kept deadline stops the
    jump at midnight, where `ckpt` is held and the checkpoint taken; cron's :01 waiter wakes after the
    release. A detach drops the next day's deadline: the episode runs on without the runner."""
    clock = SimClock(T0, END)
    ep = Ep(tmp_path / "s1", clock)
    r = _runner(ep)
    between, polls = [], []

    def ps():
        polls.append(len([p for p, _ in clock.calls if p == "/wait_until"]))
        if polls[-1] == 1:                      # the first poll has timed out: the runner is between polls
            between.append([tuple(d) for d in clock.deadlines])
            clock.advance()
        elif polls[-1] >= 2:                    # after the checkpoint: the waiter's turn, then detach
            clock.advance()
            r._stop.set()
    ep.on_ps = ps
    assert r.run() == 0
    assert between == [[(MIDNIGHT, "ckpt", True)]]
    assert ep.checkpoints == [(MIDNIGHT, MIDNIGHT, True, True)]
    assert clock.log == [("jump", MIDNIGHT, "driver"), ("hold", "ckpt"), ("checkpoint", MIDNIGHT),
                         ("jump", MIDNIGHT + SEC, "waiter"), ("woken", MIDNIGHT + SEC)]
    waits = [b for p, b in clock.calls if p == "/wait_until"]
    assert waits and all(b["keep"] is True and b["hold"] == "ckpt" for b in waits)
    assert clock.calls[-1] == ("/drop_deadline", {"realtime_iso": "2026-04-03T00:00:00.000000Z", "hold": "ckpt"})
    assert clock.deadlines == [] and ep.events[-1] == "detach"


def test_a_poll_that_reaches_the_checkpoint_takes_it_under_the_clocks_hold(tmp_path):
    """The usual path: the clock jumps while the runner waits, lands on the checkpoint and holds; the
    runner takes it with `hold_held` and moves to the next day."""
    clock = SimClock(T0, END, jump_in_poll=True)
    ep = Ep(tmp_path / "s1", clock)
    r = _runner(ep)

    def ps():
        if len(ep.checkpoints) == 2:
            r._stop.set()
    ep.on_ps = ps
    assert r.run() == 0
    day2 = MIDNIGHT + timedelta(days=1)
    assert ep.checkpoints == [(MIDNIGHT, MIDNIGHT, True, True), (day2, day2, True, True)]
    # after day 2 no checkpoint remains: the runner waits on the end (not kept, a target all the same)
    assert [x for x in clock.log if x[0] == "jump"] == [("jump", MIDNIGHT, "driver"), ("jump", MIDNIGHT + SEC, "waiter"),
                                                        ("jump", day2, "driver"), ("jump", END, "driver")]
    assert clock.deadlines == [] and ep.events[-1] == "detach"


@pytest.mark.parametrize("way_out, reached", [("abort", False), ("abort", True), ("detach", True)])
def test_no_way_out_leaves_the_kept_deadline_or_its_hold(tmp_path, way_out, reached):
    """A second signal inside the long poll (SystemExit from `_on_signal`) aborts, and the exit path drops
    the kept deadline. A deadline the clock reached while no poll was in flight (the poll's answer
    lost) holds `ckpt` at midnight, so the drop finds nothing: a detach takes that checkpoint on time
    under the hold, an abort releases the hold untaken. Then, with no runner, the episode runs on."""
    clock = SimClock(T0, END)
    ep = Ep(tmp_path / "s1", clock)
    r = _runner(ep)
    call = clock.call

    def poll(method, path, body=None, *, timeout_s=None):
        ans = call(method, path, body, timeout_s=timeout_s)
        if path != "/wait_until":
            return ans
        if reached:                             # timed out, kept; reached before the answer arrives
            clock.advance()
        r._on_signal(signal.SIGINT, None)
        if way_out == "abort":
            r._on_signal(signal.SIGINT, None)   # SystemExit(130) inside the call
        raise ClockError("POST /wait_until: no response from the clock")
    clock.call = poll
    if way_out == "abort":
        with pytest.raises(SystemExit) as e:
            r.run()
        assert e.value.code == 130
    else:
        assert r.run() == 0 and ep.events[-1] == "detach"
    assert clock.deadlines == [] and clock.holds == set()
    assert ep.checkpoints == ([(MIDNIGHT, MIDNIGHT, True, True)] if way_out == "detach" else [])
    clock.advance()
    assert clock.log[-2:] == [("jump", MIDNIGHT + SEC, "waiter"), ("woken", MIDNIGHT + SEC)]


@pytest.mark.parametrize("reached", [False, True])
def test_a_stop_request_drops_the_kept_deadline_and_ends_the_episode_now(tmp_path, reached):
    """`rgym stop` writes stop.request; the next pass of the loop ends the episode at the current time, with the
    request in the end's record. The kept deadline goes first, and a `ckpt` the clock already holds at it is
    released untaken, so the grace runs on a moving clock and ck-final is the only checkpoint taken."""
    clock = SimClock(T0, END)
    ep = Ep(tmp_path / "s1", clock)
    ends = []

    def end(*, grace_s, wait, stop):
        ends.append((clock.now, stop, [tuple(d) for d in clock.deadlines], set(clock.holds)))
        return {"checkpoint": "ck-final", "checkpoint_ok": True, "stop_request": stop}
    ep.end = end
    r = _runner(ep)
    call = clock.call

    def poll(method, path, body=None, *, timeout_s=None):
        ans = call(method, path, body, timeout_s=timeout_s)
        if path == "/wait_until" and not (ep.dir / "stop.request").exists():
            (ep.dir / "stop.request").write_text('{"by": "ana@example.com", "requested_wall_iso": "x"}')
            if reached:                         # timed out, kept; reached before the next poll
                clock.advance()
        return ans
    clock.call = poll
    assert r.run() == 0
    stopped_at = MIDNIGHT if reached else T0
    assert ends == [(stopped_at, {"by": "ana@example.com", "requested_wall_iso": "x"}, [], set())]
    assert ep.checkpoints == [] and r.phase == "ended" and "detach" not in ep.events


class _Quiet(BaseProvider):
    async def check(self, *, exempt, watch, first, cancel):
        return Verdict(True, "quiescent")


async def test_the_clock_keeps_a_kept_deadline_until_reached_or_dropped():
    """The clock side of the contract (src/rgym/clock/service.py `wait_until(keep=True)`, `drop_deadline`), on a
    ClockService with no stack: a timeout leaves a kept deadline registered, the next call joins it (one
    entry), a jump lands on it with its hold, a drop removes an unreached one, and a call without
    `keep` is gone at its timeout as before."""
    d = Path(tempfile.mkdtemp(prefix="owc", dir="/tmp"))               # AF_UNIX paths: 104 bytes on macOS
    cfg = ClockConfig(mode="sim", vtime_dir=d, clock_log=d / "clock.jsonl", start_ns=START_NS,
                      quiescence="registered-only", rate_tools=(1, 1_000_000))
    svc = ClockService(cfg, _Quiet())
    svc.start(run_advance=False)
    try:
        svc.release("boot")
        T = START_NS + 60 * NS
        first = await svc.wait_until(T, 0.01, "ckpt", keep=True)             # the poll times out
        assert first["reached"] is False
        assert [(x.T + svc.page.rt_offset_ns, x.hold, x.keep) for x in svc.deadlines] == [(T, "ckpt", True)]
        task = asyncio.create_task(svc.wait_until(T, 5.0, "ckpt", keep=True))   # the next poll joins it
        for _ in range(5):
            await asyncio.sleep(0)
        assert len(svc.deadlines) == 1
        await svc.advance_once()                                               # the jump lands on it
        joined = await task
        assert joined["reached"] is True and joined["holds"] == ["ckpt"] and svc.deadlines == []
        assert svc.state()["v_realtime_ns"] == T
        svc.release("ckpt")
        T2 = T + 60 * NS
        assert (await svc.wait_until(T2, 0.01, "ckpt", keep=True))["reached"] is False
        assert svc.drop_deadline(T2, "ckpt")["dropped"] is True and svc.deadlines == []
        assert svc.drop_deadline(T2, "ckpt")["dropped"] is False
        assert (await svc.wait_until(T2, 0.01, None))["reached"] is False and svc.deadlines == []
    finally:
        await svc.stop()
        shutil.rmtree(d, ignore_errors=True)


class _Client(ClockClient):
    """The real client; the gate and the detector are absent here."""

    def gate_stats(self):
        return {}

    def detector_health(self):
        return {}


class HttpEp(Ep):
    def checkpoint(self, sched, kind, late=False, hold_held=False):
        st = self.clock.state()
        self.checkpoints.append((sched, st["v_realtime_ns"], st["holds"], hold_held))
        self.clock.release("ckpt")
        return {"id": f"ck-{sched:%Y%m%dT%H%MZ}", "t_iso": "x", "ok": True, "errors": []}


async def test_the_runners_requests_through_the_clocks_http_surface(tmp_path):
    """The runner against a ClockService behind its real control app: the poll's `keep` survives a
    timeout, a detach's `/drop_deadline` removes it, a deadline reached between polls is taken on
    detach under the clock's own hold, and malformed bodies answer 400."""
    d = Path(tempfile.mkdtemp(prefix="owc", dir="/tmp"))
    cfg = ClockConfig(mode="sim", vtime_dir=d, clock_log=d / "clock.jsonl", start_ns=START_NS,
                      quiescence="registered-only", rate_tools=(1, 1_000_000))
    svc = ClockService(cfg, _Quiet())
    svc.start(run_advance=False)
    server = TestServer(make_app(svc))
    await server.start_server()
    try:
        svc.release("boot")
        client = _Client(str(server.make_url("")).rstrip("/"))
        ep = HttpEp(tmp_path / "s1", client)
        r = Runner(ep, poll_s=0.2, out=open("/dev/null", "w"), no_grade=True)
        r.next_ck = r._next_after(T0)
        kept = lambda: [(x.T + svc.page.rt_offset_ns, x.hold, x.keep) for x in svc.deadlines]   # noqa: E731

        await asyncio.to_thread(r._sim_wait)                    # times out: the deadline stays
        assert kept() == [(_ns(MIDNIGHT), "ckpt", True)] and ep.checkpoints == []
        assert await asyncio.to_thread(r._detach) == 0
        assert kept() == [] and r.next_ck == MIDNIGHT

        await asyncio.to_thread(r._sim_wait)                    # kept again; the jump lands on it between polls
        await svc.advance_once()
        assert svc.state()["holds"] == ["ckpt"] and kept() == []
        assert await asyncio.to_thread(r._detach) == 0
        assert ep.checkpoints == [(MIDNIGHT, _ns(MIDNIGHT), ["ckpt"], True)]
        assert svc.state()["holds"] == [] and r.next_ck == MIDNIGHT + timedelta(days=1)

        iso = "2026-04-02T00:00:00.000000Z"
        for path, body, code in (("/wait_until", {"realtime_iso": iso, "timeout_s": 1, "hold": "ckpt", "keep": "yes"},
                                  "bad_request"),
                                 ("/drop_deadline", {"realtime_iso": "midnight", "hold": "ckpt"}, "bad_time"),
                                 ("/drop_deadline", {"realtime_iso": iso, "hold": "Ckpt!"}, "bad_name")):
            with pytest.raises(ClockError) as e:
                await asyncio.to_thread(client.call, "POST", path, body)
            assert (e.value.status, e.value.code) == (400, code)
    finally:
        await server.close()
        await svc.stop()
        shutil.rmtree(d, ignore_errors=True)
