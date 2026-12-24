"""`rgym run` and a paused episode: the loop against a fake episode on a simulated timeline, as
tests/unit/driver/test_run.py (sleeping advances the fake page clock; no Docker)."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from rgym.driver import run as run_mod
from rgym.driver.run import Runner

T0 = datetime(2026, 10, 6, 14, 20, tzinfo=timezone.utc)
NS = 1_000_000_000
SLACK = timedelta(seconds=5)


def _ns(t):
    return int(t.timestamp()) * NS


class Clock:
    def __init__(self, now, end):
        self.now, self.end, self.holds = now, end, []
        self.waits = []                          # (time, hold, keep) of every /wait_until
        self.frozen = False                      # held by a pause: a deadline is registered, never reached
        self.order = []                          # ("arm", time, hold) and ("release",): what came first

    def state(self):
        return {"v_realtime_ns": _ns(self.now), "t_wall_ns": _ns(self.now), "ended": self.now >= self.end + SLACK,
                "end_slack_s": 5.0, "v_realtime_iso": self.now.isoformat(), "holds": list(self.holds)}

    def gate_stats(self):
        return {}

    def detector_health(self):
        return {}

    def call(self, method, path, body=None, *, timeout_s=None):
        if path == "/drop_deadline":
            return {"dropped": True, "holds": list(self.holds), "v_realtime_ns": _ns(self.now)}
        assert path == "/wait_until", path
        t = datetime.strptime(body["realtime_iso"], "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
        if self.frozen or self.holds:            # time is held (a pause, a stop just reached): registered only
            self.order.append(("arm", t, body["hold"]))
            return {"reached": False, "holds": list(self.holds)}
        self.waits.append((t, body["hold"], body["keep"]))
        self.now = t                             # the clock jumps to the deadline and lands on it with its hold
        if body["hold"]:
            self.holds.append(body["hold"])
        return {"reached": True, "holds": list(self.holds)}


class Ep:
    """An episode whose pause is a file, as the real one's is."""

    def __init__(self, d, *, mode="real", at_end="end", end=T0 + timedelta(hours=2), every=None):
        self.name, self.dir, self.mode, self.status = "ep1", Path(d), mode, "up"
        self.dir.mkdir(parents=True, exist_ok=True)
        self._created = T0.strftime("%Y-%m-%dT%H:%M:%S.000000Z")
        self.environments, self.overrides, self._clock_port = [], {}, 41234
        self.clock = Clock(T0 + timedelta(seconds=5), end)
        self._at_end, self._every = at_end, every
        self.experiment = self._exp(end)
        self._compose = SimpleNamespace(ps=lambda: [{"Service": s, "State": "paused" if s == "main" and
                                                     self.pause_record() else "running"}
                                                    for s in ("main", "detector", "clock", "gate")])
        self.events, self.checkpoints, self.ended, self.pauses, self.restarts = [], [], [], [], 0
        self.on_pause = None
        self.moved_end = None                    # set by the test: what another process's `rgym continue --end` wrote

    def _exp(self, end):
        return SimpleNamespace(mode=self.mode, checkpoints={"every": self._every} if self._every else None,
                               session=SimpleNamespace(first_run="next_slot", start=()),
                               clock=SimpleNamespace(end=end, start=T0, at_end=self._at_end))

    def infra(self, ev, **kw):
        self.events.append(ev)

    def checkpoint(self, sched, kind, late=False, hold_held=False):
        self.checkpoints.append(sched)
        return {"id": "ck", "t_iso": "x", "ok": True, "errors": []}

    def end(self, grace_s, wait, **kw):
        self.ended.append((self.clock.now, kw.get("stop")))
        return {"checkpoint": "ck-final", "artifacts": "a"}

    def pause(self, *, by=None, checkpoint=True, at_end=False, hold_held=False):
        self.pauses.append({"by": by, "at_end": at_end, "hold_held": hold_held, "t": self.clock.now})
        rec = {"t_iso": self.clock.now.isoformat(), "by": by, "at_end": at_end, "checkpoint": "ck-pause-x"}
        (self.dir / "pause.json").write_text(json.dumps(rec))
        if self.on_pause:
            self.on_pause()
        return rec

    def pause_record(self):
        p = self.dir / "pause.json"
        return json.loads(p.read_text()) if p.is_file() else None

    def reload_overrides(self):
        if self.moved_end is None:
            return False
        self.experiment, self.clock.end, self.moved_end = self._exp(self.moved_end), self.moved_end, None
        return True

    def restart_run(self):
        self.restarts += 1
        return {"state": "started", "wake": "setup", "pid": 9, "reason": "resume"} if self.restarts == 1 else None

    def _write_json(self, name, obj):
        (self.dir / name).write_text(json.dumps(obj))


def _runner(ep):
    r = Runner(ep, poll_s=30, out=open("/dev/null", "w"), no_grade=True)

    class Timeline:                     # the loop's waits advance the fake page clock instead of sleeping
        def __init__(self, ev):
            self.ev = ev

        def wait(self, s):
            if ep.pause_record() is None:        # a paused episode's time stands still
                ep.clock.now += timedelta(seconds=s)
            ep.waits = getattr(ep, "waits", 0) + 1
            if getattr(ep, "on_wait", None):
                ep.on_wait()
            return self.ev.is_set()

        def __getattr__(self, k):
            return getattr(self.ev, k)
    r._stop = Timeline(r._stop)
    return r


def test_at_end_pause_waits_there_and_a_moved_end_lets_it_run_on(tmp_path):
    """`clock.at_end: pause`: at the window end the runner pauses instead of ending; while paused it ends
    nothing; `rgym continue --end` (another process: the pause file goes, the overrides change) lets it run to the
    new end, where it pauses again; a stop request then ends it."""
    end = T0 + timedelta(hours=2)
    ep = Ep(tmp_path / "ep1", at_end="pause", end=end)
    r = _runner(ep)
    later = end + timedelta(hours=3)
    seen = []

    def on_wait():
        st = json.loads((ep.dir / "status.json").read_text())
        if ep.pause_record() is not None and len(ep.pauses) == 1:
            seen.append((st["phase"], st["paused"]["at_end"], st.get("problems")))
            if len(seen) == 3:                   # three passes paused: nothing ended; now the continue
                (ep.dir / "pause.json").unlink()
                ep.moved_end = later
        elif ep.pause_record() is not None and len(ep.pauses) == 2:
            (ep.dir / run_mod.STOP_REQUEST).write_text(json.dumps({"by": "test"}))
    ep.on_wait = on_wait
    assert r.run() == 0
    assert [p["at_end"] for p in ep.pauses] == [True, True]
    assert ep.pauses[0]["t"] == end + SLACK and ep.pauses[1]["t"] == later + SLACK
    assert seen == [("paused", True, [])] * 3                    # a frozen `main` is not a problem
    assert r.end == later and ep.restarts == 1                    # the restart run is asked for once, at attach
    assert ep.ended == [(later + SLACK, {"by": "test"})]          # only the stop request ended it


def test_a_pause_made_elsewhere_stops_checkpoints_until_the_continue(tmp_path):
    ep = Ep(tmp_path / "ep1", every="30m", end=T0 + timedelta(hours=2))
    r = _runner(ep)
    (ep.dir / "pause.json").write_text(json.dumps({"t_iso": "x", "by": "cli"}))      # `rgym pause` in another process

    def on_wait():
        if ep.waits == 4:
            (ep.dir / "pause.json").unlink()
    ep.on_wait = on_wait
    assert r.run() == 0
    # paused for four passes: no checkpoint, no end, time did not move; then the schedule goes on from there
    assert ep.checkpoints == [T0 + timedelta(minutes=m) for m in (30, 60, 90)]
    assert len(ep.ended) == 1 and ep.pauses == []


def test_a_requested_pause_is_a_kept_deadline_with_its_own_hold(tmp_path):
    """`rgym pause --at T` in sim: the runner waits on T with the hold `pause`, kept, as it does on a checkpoint
    with `ckpt`; the clock lands on it and the pause is made under that hold; the request is used up."""
    ep = Ep(tmp_path / "ep1", mode="sim", end=T0 + timedelta(hours=2))
    at = T0 + timedelta(minutes=40)
    (ep.dir / run_mod.PAUSE_REQUEST).write_text(json.dumps({"at_iso": "2026-10-06T15:00:00Z", "by": "xj",
                                                            "checkpoint": True}))
    r = _runner(ep)
    ep.on_pause = lambda: r._stop.ev.set()       # detach once paused
    assert r.run() == 0
    assert ep.clock.waits == [(at, "pause", True)]
    assert ep.pauses == [{"by": "xj", "at_end": False, "hold_held": True, "t": at}]
    assert not (ep.dir / run_mod.PAUSE_REQUEST).exists() and r._kept is None


def test_the_runner_carries_out_a_continue_and_gives_the_clock_its_next_stop_first(tmp_path):
    """`rgym continue` with a runner attached leaves `continue.request`. The runner moves the end, works its
    schedule out again and registers the next checkpoint as a kept deadline before the hold is released: a sim
    clock let go by another process would run for hours before the runner looked again."""
    end = T0 + timedelta(hours=1)
    ep = Ep(tmp_path / "ep1", mode="sim", end=end, every="30m")
    ep.clock.now, ep.clock.frozen = end + SLACK, True                # paused at its window end
    (ep.dir / "pause.json").write_text(json.dumps({"t_iso": "x", "at_end": True}))
    later = end + timedelta(hours=2)
    calls = []

    def cont(*, end=None, at_end=None, by=None, before_release=None):
        calls.append((end, at_end, by))
        ep.experiment, ep.clock.end = ep._exp(end), end              # the end is moved first
        before_release()
        ep.clock.order.append(("release",))
        ep.clock.frozen = False
        (ep.dir / "pause.json").unlink()
        return {"continued": True, "moved_end": {"to_iso": "x"}, "paused_wall_s": 1.0}
    ep.cont = cont
    req = {"end_iso": "2026-10-06T17:20:00Z", "at_end": None, "by": "xj", "requested_wall_iso": "w"}
    (ep.dir / run_mod.CONTINUE_REQUEST).write_text(json.dumps(req))
    r = _runner(ep)
    taken = []
    ep.checkpoint = lambda sched, kind, late=False, hold_held=False: (
        taken.append((sched, ep.clock.now, hold_held)), r._stop.ev.set(), {"id": "ck", "t_iso": "x", "ok": True,
                                                                           "errors": []})[2]
    assert r.run() == 0
    first = end + timedelta(minutes=30)                              # the run's checkpoint period, after the old end
    assert calls == [(later, None, "xj")] and r.end == later
    assert ep.clock.order[:2] == [("arm", first, "ckpt"), ("release",)]
    assert taken == [(first, first, True)]                           # and the clock stopped there exactly
    res = json.loads((ep.dir / run_mod.CONTINUE_RESULT).read_text())
    assert res["ok"] and res["continued"] and res["request"] == req
    assert not (ep.dir / run_mod.CONTINUE_REQUEST).exists()
