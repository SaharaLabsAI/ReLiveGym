"""`rgym run`: the loop against a fake episode on a simulated timeline
(sleeping advances the fake page clock; no Docker)."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from rgym.driver import run as run_mod
from rgym.driver.run import Runner, RunError

T0 = datetime(2026, 10, 6, 14, 20, tzinfo=timezone.utc)
NS = 1_000_000_000


def _ns(t):
    return int(t.timestamp()) * NS


END_SLACK_S = 5.0               # the clock's default: `ended` is reported at the stated end plus this


class Clock:
    def __init__(self, now, end=None):
        self.now, self.end = now, end

    def state(self):
        ended = self.end is not None and self.now >= self.end + timedelta(seconds=END_SLACK_S)
        return {"v_realtime_ns": _ns(self.now), "t_wall_ns": _ns(self.now), "ended": ended,
                "end_slack_s": END_SLACK_S, "v_realtime_iso": self.now.isoformat()}

    def gate_stats(self):
        return {"llm": {"openai": {"usd": 0.1, "usd_day": 0.1}}, "metered": {"search": {"usd": 0.0, "requests": 0}},
                "streams": {"synced": 0, "unhandled": 0, "unconfirmed": 1, "slow_consumers": 0}}

    def detector_health(self):
        return {"journal": {"ok": True}, "sampler": {"ok": True}}


class Ep:
    def __init__(self, d, *, end=T0 + timedelta(hours=2), every="1h", first_run="immediate"):
        self.name, self.dir, self.mode, self.status = "ep1", Path(d), "real", "up"
        self.dir.mkdir(parents=True, exist_ok=True)
        self._created = T0.strftime("%Y-%m-%dT%H:%M:%S.000000Z")
        self.environments, self.overrides, self._clock_port = [], {}, 41234
        self.experiment = SimpleNamespace(
            mode="real", checkpoints={"every": every}, session=SimpleNamespace(first_run=first_run, start=()),
            clock=SimpleNamespace(end=end, start=None, at_end="end"))
        self.clock = Clock(T0 + timedelta(seconds=5), end)
        self._compose = SimpleNamespace(ps=lambda: [{"Service": s, "State": "running"}
                                                    for s in ("main", "detector", "clock", "gate")])
        self.events, self.checkpoints, self.ended, self.first_runs = [], [], [], 0
        self.during_checkpoint = None

    def infra(self, ev, **kw):
        self.events.append(ev)

    def checkpoint(self, sched, kind, late=False, hold_held=False):
        self.checkpoints.append((sched, kind, late))
        if self.during_checkpoint:
            self.during_checkpoint()
        return {"id": f"ck-{sched:%H%M}", "t_iso": "x", "ok": True, "errors": []}

    def end(self, grace_s, wait):
        self.ended.append((self.clock.now, grace_s))
        self.clock.gate_stats = self.clock.detector_health = None       # the stack is down: nothing answers
        return {"checkpoint": "ck-final", "artifacts": "a", "detector": {"journal": {"ok": True}},
                "stats": {"llm": {"openai": {"usd": 0.2, "usd_day": 0.2}},
                          "streams": {"synced": 0, "unhandled": 2, "unconfirmed": 1, "slow_consumers": 0},
                          "provenance_mismatches": 3},
                "clock": {"env_hold_timeouts": 1, "env_timer_errors": 0}}

    def first_run(self):
        self.first_runs += 1
        (self.dir / "first_run.json").write_text('{"state": "started", "pid": 7}')
        return {"state": "started", "pid": 7}

    def up(self, timeout_s):
        pass

    def _write_json(self, name, obj):
        (self.dir / name).write_text(json.dumps(obj))

    # pausing, continuing, forking: nothing of it happens in these tests
    def restart_run(self):
        return None

    def pause_record(self):
        return None

    def reload_overrides(self):
        return False


def _runner(ep, **kw):
    r = Runner(ep, poll_s=30, out=open("/dev/null", "w"), **kw)

    class Timeline:                     # the loop's waits advance the fake page clock instead of sleeping
        def __init__(self, ev):
            self.ev = ev

        def wait(self, s):
            ep.clock.now += timedelta(seconds=s)
            return self.ev.is_set()

        def __getattr__(self, k):
            return getattr(self.ev, k)
    r._stop = Timeline(r._stop)
    return r


def test_checkpoints_on_schedule_then_the_end_when_the_clock_says_so(tmp_path):
    """The runner ends when the clock reports `ended`, which is the stated end plus the clock's slack,
    never early: a cron slot at the end minute is the episode's (an earlier version that ended 2 s early cost
    two runs their close-out)."""
    ep = Ep(tmp_path / "ep1")
    r = _runner(ep, grace_s=60)
    assert r.run() == 0
    assert ep.checkpoints == [(T0 + timedelta(hours=1), "scheduled", False)]
    assert ep.ended == [(T0 + timedelta(hours=2, seconds=END_SLACK_S), 60)]
    assert ep.events == ["attach"]
    st = json.loads((ep.dir / "status.json").read_text())
    # the last status is written after down, from end.json's readings (taken before it)
    assert st["phase"] == "ended" and st["ended"] and st["spend"] == {"openai": {"usd": 0.2, "usd_day": 0.2}}
    assert st["services"] == {} and st["detector"]["journal"] == {"ok": True} and st["drift_ms"] is None
    # the push failures the clock and the gate counted, from end.json's readings after down
    assert st["push"] == {"env_hold_timeouts": 1, "env_timer_errors": 0, "stream_unhandled": 2,
                          "stream_unconfirmed": 1, "stream_slow_consumers": 0}
    assert st["provenance_mismatches"] == 3     # provenance labels the runtime's check flagged, counted by the gate
    assert (ep.dir / "host.json").is_file()


def test_a_signal_detaches_after_the_checkpoint_in_progress(tmp_path):
    ep = Ep(tmp_path / "ep1")
    r = _runner(ep)
    ep.during_checkpoint = lambda: r._on_signal(15, None)
    assert r.run() == 0
    assert len(ep.checkpoints) == 1 and ep.ended == [] and ep.events == ["attach", "detach"]
    assert json.loads((ep.dir / "status.json").read_text())["phase"] == "detached"
    with pytest.raises(SystemExit):     # a second signal aborts at once
        r._on_signal(15, None)


def test_missed_checkpoints_one_late_on_reattach(tmp_path):
    ep = Ep(tmp_path / "ep1", end=T0 + timedelta(hours=10))
    ep.clock.now = T0 + timedelta(hours=3, minutes=30)            # 15:20, 16:20, 17:20 passed while detached
    r = _runner(ep)
    r._stop.ev.set()                                                # detach right after attaching
    r.run()
    assert ep.checkpoints == [(T0 + timedelta(hours=3), "scheduled", True)]
    assert ep.events.count("checkpoint_missed") == 2
    assert r.next_ck == T0 + timedelta(hours=4)


def test_first_run_once_and_skipped_on_reattach(tmp_path, monkeypatch):
    config = tmp_path / "run.yaml"                  # Episode.create is a stand-in: its content is not read
    config.write_text("schema: rgym/run/v1\n")
    ep = Ep(tmp_path / "runs" / "hl-1")
    monkeypatch.setattr(run_mod.Episode, "create", classmethod(lambda cls, t, runs_dir, overrides: ep))
    r = Runner.start(str(config), runs_dir=tmp_path / "runs2", episode="hl-1", out=open("/dev/null", "w"))
    assert ep.first_runs == 1 and ep.events == ["create", "up"]
    with pytest.raises(RunError, match="attached by pid"):         # one runner per episode
        Runner(ep)._lock()
    r._stop.set()
    r.run()

    other = Ep(tmp_path / "runs" / "hl-2")
    monkeypatch.setattr(run_mod.Episode, "open", classmethod(lambda cls, t, runs_dir: other))
    Runner.start("hl-2", runs_dir=tmp_path / "runs", out=open("/dev/null", "w"))
    assert other.first_runs == 0
    assert json.loads((other.dir / "first_run.json").read_text())["state"] == "skipped"


def test_sim_first_run_starts_under_the_boot_hold(tmp_path, monkeypatch):
    """The first run is started (and found) while `boot` still holds the clock, then `boot` is released:
    its codex exists before the first jump, so it sees clock.start and not the cron minutes the clock
    would skip while nothing else waited. The firing itself
    runs under no hold of its own. `boot` is released by the attach, and only after the runner's first
    stop (the next checkpoint) is with the clock as a kept deadline: time is never let go without it."""
    config = tmp_path / "run.yaml"                  # Episode.create is a stand-in: its content is not read
    config.write_text("schema: rgym/run/v1\n")
    ep = Ep(tmp_path / "runs" / "s-1")
    ep.experiment.mode = "sim"
    holds = ["boot"]
    ep.clock.state = lambda: {"holds": list(holds), "v_realtime_ns": _ns(T0)}
    ep.clock.release = lambda name: (holds.remove(name), ep.events.append(f"release:{name}"))
    ep.clock.call = lambda method, path, body=None, timeout_s=None: (
        ep.events.append(f"{path}:{body['hold']}:{body['keep']}"), {"reached": False})[1]
    ep.first_run = lambda: (ep.events.append(f"first_run:{holds}"), {"state": "started"})[1]
    monkeypatch.setattr(run_mod.Episode, "create", classmethod(lambda cls, t, runs_dir, overrides: ep))
    r = Runner.start(str(config), runs_dir=tmp_path / "runs2", episode="s-1", out=open("/dev/null", "w"))
    assert ep.events == ["create", "up", "first_run:['boot']"] and holds == ["boot"]
    r._attach()
    assert ep.events[3:] == ["attach", "/wait_until:ckpt:True", "release:boot", "start"]


class Followed(Ep):
    """A run whose loaded file says what the runner's lines state (the harness, the preset, a provider's budget),
    and which can be ended by a stop and have its volumes removed."""

    def __init__(self, d, **kw):
        super().__init__(d, **kw)
        route = SimpleNamespace(id="openai", llm=SimpleNamespace(budget_usd=3))
        self.experiment.agent = SimpleNamespace(profile="codex")
        self.experiment.clock.preset = "skip-idle"
        self.experiment.world = SimpleNamespace(routes=(route,), grader=None)
        self.restarts, self.downs = 0, []

    def end(self, grace_s, wait, stop=None):
        return {**super().end(grace_s, wait), **({"stop_request": stop} if stop is not None else {})}

    def restart_run(self):
        self.restarts += 1

    def down(self, **kw):
        self.downs.append(kw)


def test_the_runner_says_the_run_its_progress_and_its_end_and_removes_the_volumes(tmp_path):
    import io
    import re
    ep = Followed(tmp_path / "ep1")
    r = _runner(ep, grace_s=60)
    r.out = io.StringIO()
    assert r.run() == 0
    lines = r.out.getvalue().splitlines()
    assert lines[0] == ("rgym: harness codex ready · run ep1 · window 2026-10-06T14:20Z → 2026-10-06T16:20Z "
                        "(real, skip-idle) · budget openai $3.00")
    assert all(line.startswith("rgym: ") for line in lines)
    # a progress line: the wall time, the run's time, the spend against the budget, the checkpoints taken
    assert any(re.fullmatch(r"rgym:   \d\d:\d\d  2026-10-06T14:20Z · openai \$0\.10 of \$3\.00 · checkpoints 0", line)
               for line in lines)
    # the closing lines: how it ended, the grade, the spend, the wall time; then the command that opens the viewer
    assert re.fullmatch(r"rgym: window end · not graded · openai \$0\.20 · .+", lines[-2])
    assert lines[-1] == "rgym: rgym watch ep1"
    assert ep.downs == [{"volumes": True}]          # after the end and the grade: the volumes go, the pins stay
    # a run started with --keep-volumes keeps them, whichever runner ends it; a detach says how to come back
    kept = Followed(tmp_path / "ep2")
    kept.overrides["keep_volumes"] = True
    assert _runner(kept).run() == 0 and kept.downs == []
    left = Followed(tmp_path / "ep3")
    r = _runner(left)
    r.out = io.StringIO()
    r._stop.ev.set()
    assert r.run() == 0 and left.downs == [] and left.ended == []
    assert r.out.getvalue().splitlines()[-2:] == [
        "rgym: detached: the run goes on. Come back to it with `rgym resume ep1`",
        "rgym: end it now with `rgym stop ep1`"]


def test_a_runner_that_attaches_to_a_run_with_a_stop_request_starts_nothing_before_it_ends_it(tmp_path):
    """`rgym stop` with no runner attached brings one: the stack may just have been started again, with a restart
    run owed and scheduled checkpoints missed. None of it is started: no restart run (a paid run of the harness),
    no late checkpoint, and in sim the clock keeps `boot`, so cron fires nothing before the end stops it."""
    ep = Followed(tmp_path / "ep1", end=T0 + timedelta(hours=10))
    ep.experiment.mode = "sim"
    ep.clock.now = T0 + timedelta(hours=3, minutes=30)          # three scheduled checkpoints passed meanwhile
    state, released = ep.clock.state, []
    ep.clock.state = lambda: {**state(), "holds": ["boot"]}
    ep.clock.release = released.append
    (ep.dir / run_mod.STOP_REQUEST).write_text(json.dumps({"by": "ana@example.com"}))
    assert _runner(ep).run() == 0
    assert (ep.restarts, ep.checkpoints, released) == (0, [], [])
    assert [t for t, _ in ep.ended] == [ep.clock.now] and ep.downs == [{"volumes": True}]
    assert json.loads((ep.dir / "status.json").read_text())["phase"] == "ended"
    # without a request the same attach owes all three
    other = Followed(tmp_path / "ep2", end=T0 + timedelta(hours=10))
    other.clock.now = T0 + timedelta(hours=3, minutes=30)
    r = _runner(other)
    r._stop.ev.set()
    r.run()
    assert other.restarts == 1 and len(other.checkpoints) == 1
