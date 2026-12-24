"""Clock service: wait server, rate controller, advance loop, timers, log.

Most tests run on a fake wall clock with fake timers and step the advance loop by hand
(``advance_once``); the Python fake of the shim client speaks to the real unix socket."""
import asyncio
import os
import time

from rgym.clock import protocol as proto
from rgym.clock.page import DAY_NS, real_to_virtual
from rgym.clock.policy import RegisteredOnlyProvider
from rgym.clock.service import ClockLog

NS, MS = 1_000_000_000, 1_000_000
CREEP = (1, 1_000_000)


async def settle(n=5):
    for _ in range(n):
        await asyncio.sleep(0)


# ---- advance loop -----------------------------------------------------------------------------
async def test_jump_wakes_the_minimum_and_waits_for_the_ack(kit):
    svc = await kit.start(rate_tools=CREEP)
    svc.release("boot")
    a, b = kit.shim(svc, 100, 100), kit.shim(svc, 100, 101)
    v0 = svc.V()
    a.wait(1, v0 + 60 * NS)
    b.wait(1, v0 + 3600 * NS, kind=proto.KIND_COND)
    await svc.advance_once()
    assert svc.V() == v0 + 60 * NS == kit.reader(svc).now()[0]
    assert a.wakes() == [proto.Message(proto.OP_WAKE, 0, 1, v0 + 60 * NS, 0, 0)] and b.wakes() == []
    assert svc.provider.calls[0].exempt == [(100, 101)] and svc.provider.calls[0].first      # only slice kinds
    jump = kit.rows(svc, "jump")[0]
    assert jump["target"] == "waiter" and jump["pending"] == 1 and jump["to_vmono_ns"] == v0 + 60 * NS
    assert [w["tid"] for w in jump["woken"]] == [100]
    assert all(jump["from_vmono_ns"] < w["deadline_vmono_ns"] <= jump["to_vmono_ns"] for w in jump["woken"])

    await svc.advance_once()                       # a is waking: no check, no jump
    assert svc.jumps == 1 and len(svc.provider.calls) == 1
    a.cancel(1)                                    # the ack
    await svc.advance_once()
    assert svc.jumps == 2 and svc.V() == v0 + 3600 * NS and len(b.wakes()) == 1
    seqs = [r["seq"] for r in kit.rows(svc)]
    assert seqs == list(range(1, len(seqs) + 1))
    vs = [r["vmono_ns"] for r in kit.rows(svc)]
    assert vs == sorted(vs)


async def test_wake_by_flow_during_a_check_voids_the_check(kit):
    svc = await kit.start(rate_tools=(1, 1))
    svc.provider.gate = asyncio.Event()
    svc.release("boot")
    a, b = kit.shim(svc), kit.shim(svc, 100, 101)
    v0 = svc.V()
    a.wait(1, v0 + 500 * MS)
    b.wait(1, v0 + 3600 * NS)
    task = asyncio.create_task(svc.advance_once())
    await svc.provider.entered.wait()
    svc.wall.advance(600 * MS)                     # the flow timer serves a while the check is awaited
    assert svc.provider.calls[0].cancel.is_set()
    svc.provider.gate.set()
    await task
    assert svc.jumps == 0 and svc.last_reason == "gen_changed"
    wake = a.wakes()[0]
    assert wake.op == proto.OP_WAKE and wake.deadline_vmono_ns >= v0 + 500 * MS
    flow = kit.rows(svc, "flow")
    assert len(flow) == 1 and flow[0]["woken"][0]["id"] == 1 and flow[0]["pending"] == 1
    assert b.wakes() == []


async def test_a_jump_whose_target_was_passed_never_moves_time_backwards(kit):
    svc = await kit.start(rate_tools=(1, 1))
    svc.release("boot")
    a = kit.shim(svc)
    v0 = svc.V()
    a.wait(1, v0 + 100 * MS)
    svc.drain_all()
    reader = kit.reader(svc)
    svc.wall.mono += 300 * MS                      # the clock was descheduled: V passed the target, no timer ran
    before = reader.now()[0]
    assert before == v0 + 300 * MS
    svc.jump(v0 + 100 * MS, "waiter")              # the check outlasted its target
    assert reader.now()[0] == before == svc.V()
    assert a.wakes()[0].deadline_vmono_ns == before
    row = kit.rows(svc, "jump")[0]
    assert row["to_vmono_ns"] == before and row["from_vmono_ns"] <= row["to_vmono_ns"]


async def test_hold_stops_jumps_and_sets_rate_zero(kit):
    svc = await kit.start(rate_tools=(1, 1))
    assert svc.page.k == (0, 1) and svc.state()["holds"] == ["boot"] and svc.state()["rate_cause"] == "hold"
    assert svc.state()["v_realtime_iso"] == svc.state()["start_iso"] == "2026-04-01T09:00:00.000000Z"
    svc.release("boot")
    a, b = kit.shim(svc), kit.shim(svc, 100, 101)
    a.wait(1, svc.V() + 60 * NS)
    frozen = svc.hold("exec-1")
    assert svc.hold("exec-1") == frozen            # idempotent
    assert kit.reader(svc).snapshot().k_num == 0 and frozen["holds"] == ["exec-1"]
    await svc.advance_once()
    svc.wall.advance(5 * NS)
    await svc.advance_once()
    assert svc.jumps == 0 and svc.provider.calls == [] and svc.V() == frozen["vmono_ns"]
    b.wait(1, frozen["vmono_ns"] - 1)              # already due: still woken under a hold
    svc.drain_all()
    svc.service()
    assert len(b.wakes()) == 1
    b.cancel(1)
    svc.release("exec-1")
    assert svc.release("absent")["holds"] == [] and svc.page.k == (1, 1)
    await svc.advance_once()
    assert svc.jumps == 1
    evs = [(r["ev"], r.get("name") or r.get("cause")) for r in kit.rows(svc) if r["ev"] in ("hold", "release", "rate")]
    assert ("hold", "exec-1") in evs and ("release", "boot") in evs and ("rate", "hold") in evs
    assert [r["rate"] for r in kit.rows(svc, "hold")] == [[0, 1]]


async def test_wait_until_adds_its_hold_in_the_jump_step(kit):
    svc = await kit.start(rate_tools=CREEP)
    svc.release("boot")
    task = asyncio.create_task(svc.wait_until(kit.START_NS + 600 * NS, 5.0, "arrived"))
    await settle()
    assert svc.state()["driver_deadlines"] == [{"deadline_vmono_ns": svc.V() + 600 * NS, "hold": "arrived"}]
    await svc.advance_once()
    res = await task
    assert res["reached"] and res["holds"] == ["arrived"] and res["v_realtime_iso"] == "2026-04-01T09:10:00.000000Z"
    svc.wall.advance(3 * NS)                       # held at exactly the deadline
    assert svc.state()["v_realtime_ns"] == kit.START_NS + 600 * NS and svc.page.k == (0, 1)
    evs = [r["ev"] for r in kit.rows(svc)]
    i = evs.index("jump")
    assert kit.rows(svc)[i]["target"] == "driver" and evs[i + 1] == "hold" and kit.rows(svc)[i + 1]["cause"] == "wait_until"
    assert svc.deadlines == []

    late = await svc.wait_until(kit.START_NS + 900 * NS, 0.05, None)      # held: wall timeout
    assert late["reached"] is False and svc.deadlines == []


async def test_end_slack_lets_a_waiter_just_past_the_stated_end_wake(kit):
    """The cap is the stated end plus the slack: Debian cron forks the end minute's jobs at :01, so a
    waiter at end + 1 s is woken, and only then does time reach the cap and hold."""
    end = kit.START_NS + 3600 * NS
    svc = await kit.start(rate_tools=CREEP, end_ns=end, end_slack_s=5.0)
    svc.release("boot")
    a = kit.shim(svc)
    a.wait(1, svc.V() + 3601 * NS)                 # cron's :01 wake of the end minute
    await svc.advance_once()
    assert len(a.wakes()) == 1 and not svc.ended and svc.state()["v_realtime_ns"] == end + NS
    assert svc.state()["end_iso"] == "2026-04-01T10:00:00.000000Z"     # the stated end is reported unchanged
    a.wait(2, svc.V() + 3600 * NS)                 # the next minute's cron wake lies beyond the cap
    await svc.advance_once()
    st = svc.state()
    assert st["ended"] and st["holds"] == ["window_end"] and st["v_realtime_ns"] == end + 5 * NS
    assert a.wakes() == [] and kit.rows(svc, "jump")[-1]["target"] == "window_end"


async def test_window_end_caps_and_holds(kit):
    svc = await kit.start(rate_tools=CREEP, end_ns=kit.START_NS + 3600 * NS)
    svc.release("boot")
    await svc.advance_once()
    assert svc.jumps == 0 and svc.provider.calls == []          # no waiter: the end is a cap, never a target
    a = kit.shim(svc)
    a.wait(1, svc.V() + 7200 * NS)
    await svc.advance_once()
    st = svc.state()
    assert st["ended"] and st["holds"] == ["window_end"] and st["rate"] == [0, 1]
    assert st["v_realtime_iso"] == st["end_iso"] == "2026-04-01T10:00:00.000000Z"
    assert a.wakes() == []                         # a waiter beyond the end stays blocked
    evs = [r["ev"] for r in kit.rows(svc)]
    assert kit.rows(svc, "jump")[0]["target"] == "window_end" and evs.count("end") == 1
    assert kit.rows(svc, "hold")[-1]["cause"] == "window_end"
    await svc.advance_once()
    assert svc.jumps == 1

    flowing = await kit.start(rate_tools=(1, 1), end_ns=kit.START_NS + 10 * NS)       # reached by flow
    flowing.release("boot")
    flowing.wall.advance(15 * NS)
    st = flowing.state()
    assert st["ended"] and st["holds"] == ["window_end"] and st["v_realtime_ns"] == kit.START_NS + 10 * NS
    assert [r["ev"] for r in kit.rows(flowing)].count("end") == 1 and flowing.jumps == 0


async def test_exit_watch_adds_its_hold_before_any_jump_decision(kit):
    provider = kit.FakeProvider(kit.Verdict(True, "quiescent", missing=[4242]))
    svc = await kit.start(provider=provider, rate_tools=CREEP)
    svc.release("boot")
    assert svc.hold_on_exit(4242, 777, "exit-1") == {"watches": [{"pid": 4242, "starttime": 777, "name": "exit-1"}]}
    a = kit.shim(svc)
    v0 = svc.V()
    a.wait(1, v0 + 60 * NS)
    await svc.advance_once()
    assert provider.calls[0].watch == [(4242, 777)]
    assert svc.jumps == 0 and svc.V() == v0 and svc.state()["holds"] == ["exit-1"] and svc.watches == {}
    hold = kit.rows(svc, "hold")[-1]
    assert (hold["name"], hold["cause"], hold["pid"]) == ("exit-1", "exit", 4242)


async def test_a_hold_added_through_the_api_drops_the_exit_watch_for_that_name(kit):
    provider = kit.FakeProvider(kit.Verdict(True, "quiescent", missing=[4242]))
    svc = await kit.start(provider=provider, rate_tools=CREEP)
    svc.release("boot")
    svc.hold_on_exit(4242, 777, "exit-1")
    svc.hold_on_exit(4243, 778, "exit-2")
    svc.hold("exit-1")                             # the driver saw the exit before the watch fired
    assert svc.watch_list() == [{"pid": 4243, "starttime": 778, "name": "exit-2"}]     # other names stay watched
    del svc.watches[(4243, 778)]
    svc.release("exit-1")                          # the next exec releases it ...
    a = kit.shim(svc)
    v0 = svc.V()
    a.wait(1, v0 + 60 * NS)
    await svc.advance_once()                       # ... and the watched pid is reported gone only now
    assert provider.calls[0].watch == []
    assert svc.state()["holds"] == [] and svc.jumps == 1 and svc.V() == v0 + 60 * NS   # not held again
    assert [(r["name"], r["cause"]) for r in kit.rows(svc, "hold")] == [("exit-1", "api")]

    # the name already held by its watch (the usual order): the API call is an idempotent no-op
    svc.hold_on_exit(4242, 777, "exit-3")
    a.cancel(1)
    a.wait(2, svc.V() + 60 * NS)
    await svc.advance_once()
    assert svc.state()["holds"] == ["exit-3"] and svc.watches == {}
    assert svc.hold("exit-3")["holds"] == ["exit-3"]
    assert [(r["name"], r["cause"]) for r in kit.rows(svc, "hold")][1:] == [("exit-3", "exit")]


# ---- rate controller ------------------------------------------------------------------------------
async def test_controller_precedence_near_flow_timing_and_stale_model_seq(kit):
    svc = await kit.start(rate_tools=(1, 2), rate_model=CREEP)
    cause = lambda: (svc.page.k, svc.state()["rate_cause"])
    assert cause() == ((0, 1), "hold")
    svc.release("boot")
    assert cause() == ((1, 2), "tools")
    a = kit.shim(svc)
    t_wait = svc.wall.mono
    a.wait(1, svc.V() + 50 * MS)
    svc.drain_all()
    svc.service()
    assert cause() == ((1, 1), "near") and svc.state()["near_flow"]
    svc.hold("h")
    assert cause() == ((0, 1), "hold")
    svc.release("h")
    assert cause() == ((1, 1), "near")
    svc.wall.advance(50 * MS)                      # reached by flow at 1/1
    assert len(a.wakes()) == 1 and svc.wall.mono - t_wait == 50 * MS
    a.cancel(1)
    svc.drain_all()
    svc.wall.advance(249 * MS)                     # flow outlives its last near waiter by 250 ms of wall time
    assert cause() == ((1, 1), "near")
    svc.wall.advance(2 * MS)
    assert cause() == ((1, 2), "tools") and not svc.state()["near_flow"]
    assert svc.set_model_inflight(1, 5) and cause() == (CREEP, "model")
    assert not svc.set_model_inflight(0, 5) and not svc.set_model_inflight(0, 4)     # stale seq ignored
    assert svc.model_inflight == 1 and cause() == (CREEP, "model")
    svc.hold("h")
    assert cause() == ((0, 1), "hold")             # a hold outranks a model call
    svc.release("h")
    assert cause() == (CREEP, "model")
    assert svc.set_model_inflight(0, 6) and cause() == ((1, 2), "tools")
    rates = [(r["from"], r["to"], r["cause"]) for r in kit.rows(svc, "rate")]
    assert rates[0] == ([0, 1], [1, 2], "tools") and rates[-1] == ([1, 1000000], [1, 2], "tools")
    assert [c for _, _, c in rates] == ["tools", "near", "hold", "near", "tools", "model", "hold", "model", "tools"]
    assert kit.reader(svc).snapshot().epoch == len(rates)


async def test_a_model_call_outranks_near_deadline_flow_and_the_deadline_fires_after_it(kit):
    """Bun (OpenCode, Claude Code) always holds a timed wait due within
    short_wait, so near-deadline flow ran its model calls at 1/1. The model rate now wins under
    every preset; the near wait ends by flow once the call is over, after its full virtual length."""
    for rate_tools in ((1, 1), CREEP):             # instant-model-call, frozen
        svc = await kit.start(rate_tools=rate_tools, rate_model=CREEP)
        svc.release("boot")
        cause = lambda: (svc.page.k, svc.state()["rate_cause"])
        a, b = kit.shim(svc), kit.shim(svc, 100, 101)
        v0 = svc.V()
        a.wait(1, v0 + 50 * MS)                    # near from the start, as Bun's
        svc.drain_all()
        svc.service()
        assert cause() == ((1, 1), "near")
        assert svc.set_model_inflight(1, 1) and cause() == (CREEP, "model") and svc.state()["near_flow"]
        svc.wall.advance(10 * NS)
        b.wait(1, svc.V() + 20 * MS)               # a near wait registered during the call
        svc.drain_all()
        svc.service()
        svc.wall.advance(20 * NS)                  # a 30 s call in all
        await svc.advance_once()                   # no check and no jump during a model call
        assert svc.V() == v0 + 30_000 and cause() == (CREEP, "model")     # 30 s of wall at 1/10^6
        assert a.wakes() == [] and b.wakes() == [] and svc.jumps == 0 and svc.provider.calls == []
        rt_end = svc.wall.rt
        assert svc.set_model_inflight(0, 2) and cause() == ((1, 1), "near")
        svc.wall.advance(20 * MS)
        assert len(b.wakes()) == 1 and a.wakes() == []
        svc.wall.advance(30 * MS)                  # V reaches a's deadline by flow, at 1/1 after the call
        wakes = a.wakes()
        assert len(wakes) == 1 and v0 + 50 * MS <= wakes[0].deadline_vmono_ns < v0 + 51 * MS
        flow = [r for r in kit.rows(svc, "flow") if any(w["tid"] == 100 for w in r["woken"])]
        assert len(flow) == 1 and flow[0]["t_wall_ns"] - rt_end == 50 * MS - 30_000
        causes = [r["cause"] for r in kit.rows(svc, "rate")]
        assert causes[causes.index("model"):] == ["model", "near"]      # no `near` row inside the call

    real = await kit.start(mode="real")            # real mode: identity, model call or not
    c = kit.shim(real)
    c.wait(1, real.V() + 50 * MS)
    assert real.set_model_inflight(1, 1)
    real.drain_all()
    real.service()
    assert real.page.k == (1, 1) and real.state()["rate_cause"] == "real" and kit.rows(real, "rate") == []
    real.wall.advance(50 * MS)
    assert len(c.wakes()) == 1


async def test_a_kept_checkpoint_deadline_is_not_passed_across_a_model_call(kit):
    """The runner's kept checkpoint deadline with a near Bun wait and cron's :01 waiter
    behind it: the model call moves V by microseconds, and the first jump after it lands on the
    checkpoint with its hold, before cron is woken."""
    svc = await kit.start(rate_tools=(1, 1), rate_model=CREEP)
    svc.release("boot")
    ck = kit.START_NS + 600 * NS
    res = await svc.wait_until(ck, 0.01, "ckpt", keep=True)       # the poll times out; the deadline stays
    assert res["reached"] is False and len(svc.deadlines) == 1
    a, cron = kit.shim(svc), kit.shim(svc, 100, 101)
    a.wait(1, svc.V() + 50 * MS)
    cron.wait(1, svc.V() + 601 * NS)
    svc.drain_all()
    svc.service()
    assert svc.set_model_inflight(1, 1)
    svc.wall.advance(30 * NS)
    await svc.advance_once()
    assert svc.jumps == 0 and svc.state()["holds"] == [] and len(svc.deadlines) == 1
    assert svc.set_model_inflight(0, 2)
    svc.wall.advance(50 * MS)
    assert len(a.wakes()) == 1
    a.cancel(1)
    await svc.advance_once()
    st = svc.state()
    assert svc.jumps == 1 and kit.rows(svc, "jump")[-1]["target"] == "driver"
    assert st["holds"] == ["ckpt"] and st["v_realtime_ns"] == ck and svc.page.k == (0, 1) and svc.deadlines == []
    assert cron.wakes() == []


async def test_stall_flow_is_moot_during_a_model_call_and_returns_after_it(kit):
    provider = kit.FakeProvider(kit.Verdict(False, "thread_state"), has_gate=True)
    svc = await kit.start(provider=provider, rate_tools=CREEP, rate_model=CREEP, stall_s=30)
    svc.release("boot")
    cause = lambda: (svc.page.k, svc.state()["rate_cause"])
    a = kit.shim(svc)
    a.wait(1, svc.V() + 600 * NS)
    await svc.advance_once()
    assert svc.stall_t0 == svc.wall.mono
    assert svc.set_model_inflight(1, 1) and svc.stall_t0 is None          # the stall clock is moot
    svc.wall.advance(60 * NS)
    await settle()
    assert not svc.stall_flow and kit.rows(svc, "stall_flow") == [] and cause() == (CREEP, "model")
    assert svc.set_model_inflight(0, 2)
    svc.retry_at = 0
    await svc.advance_once()                       # the command still runs: the stall clock starts again
    assert svc.stall_t0 == svc.wall.mono
    svc.wall.advance(31 * NS)
    await settle()
    assert svc.stall_flow and cause() == ((1, 1), "stall")
    assert svc.set_model_inflight(1, 3) and cause() == (CREEP, "model") and svc.stall_flow
    assert svc.set_model_inflight(0, 4) and cause() == ((1, 1), "stall")  # stall flow is back after the call


async def test_real_mode_is_identity_and_holds_change_nothing(kit):
    svc = await kit.start(mode="real", rate_tools=(1, 7))
    assert svc.page.k == (1, 1) and svc.state()["rate_cause"] == "real" and svc.state()["holds"] == ["boot"]
    a = kit.shim(svc)
    v0 = svc.V()
    assert v0 == svc.wall.mono and svc.state()["v_realtime_ns"] == svc.wall.rt
    a.wait(1, v0 + 2 * NS)
    await svc.advance_once()
    assert svc.provider.calls == [] and svc.jumps == 0          # never checks, never jumps
    svc.hold("x")
    svc.wall.advance(2 * NS)                       # woken by the flow timer, hold or not
    assert len(a.wakes()) == 1 and svc.page.k == (1, 1) and kit.reader(svc).snapshot().epoch == 0
    assert kit.rows(svc, "rate") == [] and kit.rows(svc, "hold")[0]["rate"] == [1, 1]


async def test_flow_timer_is_never_armed_at_or_before_v_and_saturates(kit):
    svc = await kit.start(rate_tools=(1, 1))
    svc.release("boot")
    a, b = kit.shim(svc), kit.shim(svc, 100, 101)
    v0 = svc.V()
    a.wait(1, v0 + 50 * MS)                        # near from the start
    b.wait(1, v0 + 10 * NS)                        # near from T - 100 ms
    svc.drain_all()
    calls = []
    orig = svc.service
    svc.service = lambda: calls.append(svc.wall.mono) or orig()
    svc.service()
    x, t = svc.flow_timer_target()
    assert (x, t) == (v0 + 50 * MS, svc.wall.mono + 50 * MS)
    svc.wall.advance(50 * MS - 1)
    x, t = svc.flow_timer_target()
    assert x > svc.V() and t > svc.wall.mono       # one nanosecond before the deadline: still ahead
    svc.drain_all()
    svc.service()                                  # a service() at T - 1 ns wakes nobody
    assert a.wakes() == [] and kit.rows(svc, "flow") == []
    svc.wall.advance(1)
    wakes = a.wakes()
    assert len(wakes) == 1 and wakes[0].deadline_vmono_ns >= v0 + 50 * MS      # V >= T at the wake
    assert svc.flow_timer_target() == (v0 + 10 * NS - 100 * MS, svc.wall.mono + 10 * NS - 150 * MS)
    svc.wall.advance(5 * NS)
    assert len(calls) < 12                         # no hot loop during near-deadline flow or after it
    svc.hold("h")
    assert svc.flow_timer_target() is None         # not armed at rate 0
    svc.rate_tools = CREEP
    svc.release("h")
    x, t = svc.flow_timer_target()
    assert t == svc.wall.mono + DAY_NS             # creep: the real deadline saturates at one day


async def test_a_protocol_event_just_before_a_deadline_wakes_nobody(kit):
    """Every wait in real mode ends by flow, and a WAKE is a timeout to the shim. A `service()`
    run by another client's message inside the last millisecond must not send it early."""
    for mode in ("real", "sim"):
        svc = await kit.start(mode=mode, rate_tools=(1, 1))
        svc.release("boot")
        a, b = kit.shim(svc), kit.shim(svc, 100, 101)
        v0 = svc.V()
        a.wait(1, v0 + 50 * MS)
        svc.drain_all()
        svc.service()
        svc.wall.advance(49 * MS + 500_000)        # half a millisecond before the deadline ...
        b.wait(1, v0 + 10 * NS)                    # ... another thread registers a wait
        svc.drain_all()
        assert svc.service() == v0 + 49 * MS + 500_000
        assert a.wakes() == [] and kit.rows(svc, "flow") == [], mode
        svc.wall.advance(500_000)
        wakes = a.wakes()
        assert len(wakes) == 1 and wakes[0].deadline_vmono_ns >= v0 + 50 * MS, mode
        for f in kit.rows(svc, "flow"):            # the stack helper's check, on the rows
            assert all(w["deadline_vmono_ns"] <= f["vmono_ns"] for w in f["woken"])


# ---- unvirtualised timed waits ---------------------------------------------------------------------
SIGWAIT = [{"pid": 300, "tid": 300, "comm": "python3", "syscall": "rt_sigtimedwait"}]


async def test_an_unregistered_timed_wait_stops_jumps_and_runs_the_page_at_wall_rate(kit):
    """A regression: a 2 s `sigtimedwait` beside a registered `sleep 600` advanced the clock by 600 s."""
    provider = kit.FakeProvider(kit.Verdict(True, "quiescent", unregistered=SIGWAIT))
    svc = await kit.start(provider=provider, rate_tools=CREEP, flow_hold_ms=250, stall_s=1)
    assert svc.state()["unvirtualized"] == "hold" and kit.rows(svc, "start")[0]["unvirtualized"] == "hold"
    svc.release("boot")
    a = kit.shim(svc)
    v0 = svc.V()
    a.wait(1, v0 + 600 * NS)
    await svc.advance_once()
    q = svc.state()["quiescence"]
    assert svc.jumps == 0 and (q["last_quiescent"], q["last_reason"]) == (False, "unvirtualized_wait")
    st = svc.state()
    assert st["rate"] == [1, 1] and st["rate_cause"] == "unvirtualized" and st["unvirtualized_flow"]
    assert svc.retry_at > svc.wall.mono            # retried with the usual backoff
    for _ in range(40):                            # the kernel wait lasts 2 s; every check sees it again
        svc.wall.advance(50 * MS)
        await svc.advance_once()
    assert svc.jumps == 0 and svc.page.k == (1, 1) and svc.V() - v0 == 2 * NS          # in step with the wall clock
    assert svc.stall_t0 is None and not svc.stall_flow and kit.rows(svc, "stall_flow") == []    # not a stall
    provider.verdict = kit.Verdict(True, "quiescent", unregistered=[])                  # the wait has ended
    svc.wall.advance(50 * MS)
    await svc.advance_once()
    assert svc.jumps == 1 and svc.V() == v0 + 600 * NS and len(a.wakes()) == 1          # the sleeper's jump follows
    assert svc.page.k == (1, 1) and svc.state()["unvirtualized_flow"]
    svc.wall.advance(199 * MS)                     # flow outlives the last sighting (50 ms ago) by RGYM_FLOW_HOLD_MS
    assert svc.page.k == (1, 1)
    svc.wall.advance(2 * MS)
    assert svc.page.k == CREEP and not svc.state()["unvirtualized_flow"] and svc.state()["rate_cause"] == "tools"
    assert [r["cause"] for r in kit.rows(svc, "rate")] == ["tools", "unvirtualized", "tools"]
    assert [(r["comm"], r["syscall"]) for r in kit.rows(svc, "unvirtualized")] == [("python3", "rt_sigtimedwait")]


async def test_unvirtualized_wait_rule_ignores_registered_waiters_and_can_be_switched_off(kit):
    # the detector lists every thread in a timed kernel wait; a registered waiter is not unvirtualised
    registered = [{"pid": 100, "tid": 100, "comm": "sleep", "syscall": "ppoll"}]
    svc = await kit.start(provider=kit.FakeProvider(kit.Verdict(True, "quiescent", unregistered=registered)), rate_tools=CREEP)
    svc.release("boot")
    a = kit.shim(svc, 100, 100)
    a.wait(1, svc.V() + 600 * NS)
    await svc.advance_once()
    assert svc.jumps == 1 and svc.last_reason == "quiescent" and not svc.state()["unvirtualized_flow"]

    # a POSIX timer in the list is a kernel object, armed or not (the shim keeps a disarmed one behind each
    # virtual timer, before its helper has a connection): logged as before, but it holds nothing
    created = [{"pid": 400, "tid": 400, "comm": "timeout", "syscall": "posix_timer"}]
    svc = await kit.start(provider=kit.FakeProvider(kit.Verdict(True, "quiescent", unregistered=created)), rate_tools=CREEP)
    svc.release("boot")
    a = kit.shim(svc)
    a.wait(1, svc.V() + 600 * NS)
    await svc.advance_once()
    assert svc.jumps == 1 and not svc.state()["unvirtualized_flow"]
    assert [(r["comm"], r["syscall"]) for r in kit.rows(svc, "unvirtualized")] == [("timeout", "posix_timer")]
    # ... an armed timerfd is a wait in progress
    armed = [{"pid": 400, "tid": 400, "comm": "node", "syscall": "timerfd"}]
    svc = await kit.start(provider=kit.FakeProvider(kit.Verdict(True, "quiescent", unregistered=armed)), rate_tools=CREEP)
    svc.release("boot")
    a = kit.shim(svc)
    a.wait(1, svc.V() + 600 * NS)
    await svc.advance_once()
    assert svc.jumps == 0 and svc.last_reason == "unvirtualized_wait" and svc.page.k == (1, 1)

    # an answer without the list (a detector that does not send one every time) is an empty list
    svc = await kit.start(provider=kit.FakeProvider(kit.Verdict(True, "quiescent", unregistered=None)), rate_tools=CREEP)
    svc.release("boot")
    a = kit.shim(svc)
    a.wait(1, svc.V() + 600 * NS)
    await svc.advance_once()
    assert svc.jumps == 1

    # RGYM_UNVIRTUALIZED=ignore: the row is written, nothing else changes (the behaviour before `hold` existed)
    svc = await kit.start(provider=kit.FakeProvider(kit.Verdict(True, "quiescent", unregistered=SIGWAIT)),
                          rate_tools=CREEP, unvirtualized="ignore")
    svc.release("boot")
    a = kit.shim(svc)
    v0 = svc.V()
    a.wait(1, v0 + 600 * NS)
    await svc.advance_once()
    assert svc.jumps == 1 and svc.V() == v0 + 600 * NS and svc.page.k == CREEP and not svc.state()["unvirtualized_flow"]
    assert len(kit.rows(svc, "unvirtualized")) == 1 and svc.state()["unvirtualized"] == "ignore"

    # seen beside a busy thread: the check keeps the detector's reason, the page still runs at 1/1,
    # and the stall clock does not start (time flows at wall rate already)
    busy = kit.FakeProvider(kit.Verdict(False, "thread_state", unregistered=SIGWAIT), has_gate=True)
    svc = await kit.start(provider=busy, rate_tools=CREEP, stall_s=1)
    svc.release("boot")
    a = kit.shim(svc)
    a.wait(1, svc.V() + 600 * NS)
    await svc.advance_once()
    assert svc.last_reason == "thread_state" and svc.page.k == (1, 1) and svc.state()["rate_cause"] == "unvirtualized"
    assert svc.stall_t0 is None
    svc.hold("exec-2")                             # a hold outranks it
    assert svc.page.k == (0, 1)

    # watch-only checks (no jump target) see it too: time flows at 1/1 under a creeping preset
    svc = await kit.start(provider=kit.FakeProvider(kit.Verdict(True, "quiescent", unregistered=SIGWAIT)), rate_tools=CREEP)
    svc.release("boot")
    svc.hold_on_exit(4242, 777, "exit-1")
    svc.wall.advance(50 * MS)
    await svc.advance_once()
    assert svc.next_target() == (None, None) and svc.last_reason == "unvirtualized_wait" and svc.page.k == (1, 1)

    real = await kit.start(mode="real", provider=kit.FakeProvider(kit.Verdict(True, "quiescent", unregistered=SIGWAIT)))
    assert not real.unvirt_hold                    # no checks and no jumps in real mode


# ---- jump overshoot ---------------------------------------------------------------------------------
async def test_jump_overshoot_knob_lands_past_the_target_by_a_seeded_draw(kit):
    async def run(seed, n=12):
        svc = await kit.start(rate_tools=CREEP, short_wait_ms=0, jump_overshoot_us=(50, 150), jump_overshoot_seed=seed)
        svc.release("boot")
        a = kit.shim(svc)
        for i in range(1, n + 1):
            T = svc.V() + 60 * NS
            a.wait(i, T)
            await svc.advance_once()
            wake = a.wakes()[0]
            row = kit.rows(svc, "jump")[-1]
            assert wake.id == i and wake.deadline_vmono_ns == row["to_vmono_ns"] == svc.V() == T + row["overshoot_ns"]
            assert 50_000 <= row["overshoot_ns"] <= 150_000 and row["from_vmono_ns"] < T <= row["to_vmono_ns"]
            a.cancel(i)
        return svc, [r["overshoot_ns"] for r in kit.rows(svc, "jump")]

    svc, first = await run(7)
    start = kit.rows(svc, "start")[0]
    assert (start["jump_overshoot_us"], start["jump_overshoot_seed"]) == ([50, 150], 7) and svc.state()["jump_overshoot_us"] == [50, 150]
    assert len(set(first)) > 6                     # drawn, not constant
    assert (await run(7))[1] == first and (await run(8))[1] != first     # the seed fixes the sequence

    # a driver deadline is exact (the driver asked for that instant), and so is the window end
    task = asyncio.create_task(svc.wait_until(kit.START_NS + 7200 * NS, 5.0, "arrived"))
    await settle()
    await svc.advance_once()
    res = await task
    row = kit.rows(svc, "jump")[-1]
    assert res["reached"] and svc.state()["v_realtime_ns"] == kit.START_NS + 7200 * NS
    assert (row["target"], row["overshoot_ns"]) == ("driver", 0)

    # a landing never passes the next driver deadline: the deadline and its hold are reached in the same step
    svc = await kit.start(rate_tools=CREEP, short_wait_ms=0, jump_overshoot_us=(50, 150), jump_overshoot_seed=1)
    svc.release("boot")
    a = kit.shim(svc)
    v0 = svc.V()
    a.wait(1, v0 + 60 * NS)
    task = asyncio.create_task(svc.wait_until(kit.START_NS + 60 * NS + 10_000, 5.0, "arrived"))   # 10 us after the waiter
    await settle()
    await svc.advance_once()
    row = kit.rows(svc, "jump")[-1]
    assert (await task)["reached"] and svc.V() == v0 + 60 * NS + 10_000 and svc.state()["holds"] == ["arrived"]
    assert (row["target"], row["overshoot_ns"]) == ("waiter", 10_000) and len(a.wakes()) == 1

    # ... nor the window end
    svc = await kit.start(rate_tools=CREEP, short_wait_ms=0, jump_overshoot_us=(50, 150), jump_overshoot_seed=1,
                          end_ns=kit.START_NS + 60 * NS + 20_000)
    svc.release("boot")
    a = kit.shim(svc)
    a.wait(1, svc.V() + 60 * NS)
    await svc.advance_once()
    assert svc.ended and svc.state()["v_realtime_ns"] == kit.START_NS + 60 * NS + 20_000
    assert kit.rows(svc, "jump")[-1]["overshoot_ns"] == 20_000 and len(a.wakes()) == 1

    # the default is 0,0: no generator, exact landings, no seed in the start row
    svc = await kit.start(rate_tools=CREEP)
    svc.release("boot")
    a = kit.shim(svc)
    v0 = svc.V()
    a.wait(1, v0 + 60 * NS)
    await svc.advance_once()
    assert svc.V() == v0 + 60 * NS and kit.rows(svc, "jump")[0]["overshoot_ns"] == 0 and svc._overshoot_rng is None
    assert (kit.rows(svc, "start")[0]["jump_overshoot_us"], kit.rows(svc, "start")[0]["jump_overshoot_seed"]) == ([0, 0], None)
    unseeded = await kit.start(rate_tools=CREEP, jump_overshoot_us=(0, 80))
    assert isinstance(kit.rows(unseeded, "start")[0]["jump_overshoot_seed"], int)       # drawn at start, and on record


# ---- segments, realtime steps ---------------------------------------------------------------------
# ---- coalesced short waits --------------------------------------------------------------------------
SHORT = proto.KIND_SLEEP | proto.KIND_SHORT


async def test_coalescing_wakes_short_waits_q_late_in_one_jump_and_never_passes_an_exact_wait(kit):
    svc = await kit.start(rate_tools=CREEP, coalesce_short_ms=5000)
    svc.release("boot")
    assert kit.rows(svc, "start")[0]["coalesce_short_ms"] == 5000 and svc.state()["coalesce_short_ms"] == 5000
    a, b, c = kit.shim(svc), kit.shim(svc, pid=101, tid=101), kit.shim(svc, pid=102, tid=102)
    v0 = svc.V()
    a.wait(1, v0 + 36 * MS, kind=SHORT)            # a runtime's idle timers
    b.wait(2, v0 + 90 * MS, kind=SHORT)
    c.wait(3, v0 + 600 * NS)                       # an agent's sleep 600: not short
    await svc.advance_once()
    row = kit.rows(svc, "jump")[-1]
    assert svc.V() == v0 + 36 * MS + 5 * NS and (row["target"], row["overshoot_ns"]) == ("waiter", 5 * NS)
    assert [w.id for w in a.wakes()] == [1] and [w.id for w in b.wakes()] == [2] and c.wakes() == []
    assert {w["id"] for w in row["woken"]} == {1, 2}

    # the timers re-arm (a WAIT or CANCEL acknowledges a wake); the landing now stops at the exact wait, which
    # wakes on its deadline with them
    a.wait(4, svc.V() + 50 * MS, kind=SHORT)
    b.cancel(2)
    c.cancel(3)
    c.wait(5, svc.V() + 2 * NS)                    # not short: due 2 s after the short one's deadline region
    await svc.advance_once()
    assert svc.V() == v0 + 36 * MS + 5 * NS + 2 * NS and kit.rows(svc, "jump")[-1]["overshoot_ns"] == 2 * NS - 50 * MS
    assert [w.id for w in a.wakes()] == [4] and [w.id for w in c.wakes()] == [5]

    # an earliest wait that is not short is a plain exact jump
    c.wait(6, svc.V() + 10 * MS)
    a.wait(7, svc.V() + 20 * MS, kind=SHORT)
    v1 = svc.V()
    await svc.advance_once()
    assert svc.V() == v1 + 10 * MS and kit.rows(svc, "jump")[-1]["overshoot_ns"] == 0 and a.wakes() == []


async def test_coalescing_never_passes_a_driver_deadline_or_the_window_end_and_is_off_by_default(kit):
    svc = await kit.start(rate_tools=CREEP, coalesce_short_ms=5000)
    svc.release("boot")
    a = kit.shim(svc)
    v0 = svc.V()
    a.wait(1, v0 + 40 * MS, kind=SHORT)
    task = asyncio.create_task(svc.wait_until(kit.START_NS + 1 * NS, 5.0, "ckpt"))   # a checkpoint 1 s in
    await settle()
    await svc.advance_once()
    assert (await task)["reached"] and svc.state()["v_realtime_ns"] == kit.START_NS + 1 * NS
    assert svc.state()["holds"] == ["ckpt"] and [w.id for w in a.wakes()] == [1]

    svc = await kit.start(rate_tools=CREEP, coalesce_short_ms=5000, end_ns=kit.START_NS + 2 * NS)
    svc.release("boot")
    a = kit.shim(svc)
    a.wait(1, svc.V() + 40 * MS, kind=SHORT)
    await svc.advance_once()
    assert svc.ended and svc.state()["v_realtime_ns"] == kit.START_NS + 2 * NS and [w.id for w in a.wakes()] == [1]

    svc = await kit.start(rate_tools=CREEP)        # the default: exact, also for short waits
    svc.release("boot")
    a = kit.shim(svc)
    v0 = svc.V()
    a.wait(1, v0 + 40 * MS, kind=SHORT)
    await svc.advance_once()
    assert svc.V() == v0 + 40 * MS and kit.rows(svc, "start")[0]["coalesce_short_ms"] == 0


async def test_segment_thinning_defers_the_append_to_a_timer(kit):
    svc = await kit.start(rate_tools=(1, 1))
    svc.wall.advance(2 * NS)
    svc.release("boot")                            # >= 1 s since record 0: appended with the rate change
    assert svc.page.nsegments == 2 and not svc.segment_pending
    svc.wall.advance(200 * MS)
    svc.set_model_inflight(1, 1)                   # 1/1 -> creep, < 1 s and the offset did not move: deferred
    v_change = svc.state()["v_realtime_ns"]
    assert svc.page.nsegments == 2 and svc.segment_pending
    # the page carries the record of the new state at once; only the table waits for the timer
    assert kit.reader(svc).snapshot().record() == svc.page.page_record != svc.page.segments()[-1]
    svc.wall.advance(799 * MS)
    assert svc.page.nsegments == 2
    svc.wall.advance(2 * MS)                       # last append + 1 s
    assert svc.page.nsegments == 3 == kit.reader(svc).snapshot().nsegments and not svc.segment_pending
    last = svc.page.segments()[-1]
    assert (last.k_num, last.k_den) == CREEP and last.virt_realtime_start_ns == v_change
    assert last == svc.page.page_record            # the timer seals the page record, it does not sample a new one


async def test_holds_and_releases_always_have_their_segment_record(kit):
    """Thinning never applies to a change to or from rate 0, and a stamp taken
    under a hold reads the hold instant."""
    svc = await kit.start(rate_tools=(1, 1))
    svc.wall.advance(2 * NS)
    svc.release("boot")
    assert svc.page.nsegments == 2
    svc.wall.advance(200 * MS)
    held = svc.hold("exec-1")                      # < 1 s since the last append, offset unmoved: appended all the same
    assert svc.page.nsegments == 3 and not svc.segment_pending
    last = svc.page.segments()[-1]
    assert (last.k_num, last.k_den) == (0, 1) and last.virt_realtime_start_ns == held["v_realtime_ns"]
    svc.wall.advance(177 * MS)                     # the command's first statements run under the launch hold
    stamp = svc.wall.rt                            # ... and create a file
    assert svc.page.file_time(stamp) == held["v_realtime_ns"] == svc.state()["v_realtime_ns"]
    svc.release("exec-1")                          # 177 ms after the hold's record: appended all the same
    assert svc.page.nsegments == 4 and not svc.segment_pending
    assert svc.page.file_time(stamp) == held["v_realtime_ns"]                # the hold instant, not 1 ns before it
    svc.wall.advance(3 * MS)
    assert svc.page.file_time(svc.wall.rt) == svc.state()["v_realtime_ns"]   # after the release: on the clock again
    # a jump that lands in a hold (a driver deadline with its hold) is a change to rate 0 as well
    task = asyncio.create_task(svc.wait_until(svc.state()["v_realtime_ns"] + 300 * MS, 5.0, "arrived"))
    await settle()
    await svc.advance_once()
    assert (await task)["reached"] and svc.jumps == 1 and svc.page.k == (0, 1)
    assert svc.page.nsegments == 5 and not svc.segment_pending and svc.page.page_record_sealed


async def test_a_jump_lets_the_tick_of_a_rate_change_pass(kit):
    """A rate change puts its segment record at the instant of its write, mid-tick. A jump in the
    same coarse tick could not start its record at the tick's coarse instant, and a file stamped in
    the rest of that tick would read the time before the jump."""
    wall = kit.FakeWall(coarse_ticks=True)
    svc = await kit.start(wall=wall, rate_tools=(1, 1))
    wall.advance(2 * NS + 300_000)                 # 0.3 ms into a tick
    svc.release("boot")
    assert svc.page.tick_taken()
    a = kit.shim(svc)
    v0 = svc.state()["v_realtime_ns"]
    a.wait(1, svc.V() + 3600 * NS)
    wall.advance(200_000)                          # still the same tick: a quiescent check ends here
    await svc.advance_once()
    assert svc.jumps == 0 and svc.last_reason == "same_tick" and svc.retry_at > wall.mono
    assert not svc.state()["quiescence"]["last_quiescent"] and svc.stall_t0 is None
    wall.advance(5 * MS)                           # the retry, some ticks later
    await svc.advance_once()
    assert svc.jumps == 1 and svc.last_reason == "quiescent" and len(a.wakes()) == 1
    wall.advance(250_000)                          # the woken program writes a file in the tick of the jump
    stamp, now = wall.clocks.coarse(), svc.state()["v_realtime_ns"]
    assert now - MS < svc.page.file_time(stamp) <= now and now > v0 + 3600 * NS


async def test_a_file_written_after_a_sub_second_jump_is_stamped_now(kit):
    """`sleep 0.3; write; stat`. The jump moves the offset by less than 1 s, so thinning keeps
    it out of the table; the page record maps the stamp."""
    svc = await kit.start(rate_tools=(1, 1))
    svc.wall.advance(2 * NS)
    svc.release("boot")
    a = kit.shim(svc)
    files = []
    for i in range(1, 4):
        svc.wall.advance(20 * MS)
        a.wait(i, svc.V() + 300 * MS)
        await svc.advance_once()
        assert svc.jumps == i and svc.segment_pending and not svc.page.page_record_sealed       # thinned
        a.cancel(i)
        svc.wall.advance(1 * MS)                   # the woken program writes a file
        now = svc.state()["v_realtime_ns"]
        assert svc.page.file_time(svc.wall.rt) == now                                   # (was 0.3 s x i earlier)
        assert now - real_to_virtual(svc.page.segments(), svc.wall.rt) == 300 * MS      # the table alone: one jump behind
        files.append((svc.wall.rt, now))
        assert [svc.page.file_time(t) for t, _ in files] == [v for _, v in files]       # and it keeps that mtime
    svc.wall.advance(NS)                           # the segment timer seals the last jump's record
    assert not svc.segment_pending and svc.page.page_record_sealed and svc.page.nsegments == 5
    assert [real_to_virtual(svc.page.segments(), t) for t, _ in files] == [v for _, v in files]


async def test_forward_realtime_step_appends_a_segment_and_writes_rt_step(kit):
    svc = await kit.start(mode="real")
    svc.wall.advance(1500 * MS)
    assert kit.rows(svc, "rt_step") == [] and svc.page.nsegments == 1
    svc.wall.rt += 5 * NS                          # the host's wall clock stepped forward (the host slept)
    svc.wall.advance(NS)
    assert [r["delta_ns"] for r in kit.rows(svc, "rt_step")] == [5 * NS] and svc.page.nsegments == 2
    # a file stamped now still maps onto the virtual timeline
    assert real_to_virtual(svc.page.segments(), svc.wall.rt) == svc.state()["v_realtime_ns"]
    assert svc.page.file_time(svc.wall.rt) == svc.state()["v_realtime_ns"]    # ... through the page record too
    assert kit.reader(svc).snapshot().record() == svc.page.segments()[-1]
    svc.wall.rt -= 2 * NS                          # backward: logged, not corrected
    svc.wall.advance(NS)
    assert [r["delta_ns"] for r in kit.rows(svc, "rt_step")] == [5 * NS, -2 * NS] and svc.page.nsegments == 2
    svc.wall.advance(3 * NS)
    assert len(kit.rows(svc, "rt_step")) == 2      # the new offset is the reference


# ---- stall flow, no-progress, acks -----------------------------------------------------------------
async def test_stall_flow_waits_for_the_gate_and_a_hold_clears_it(kit):
    provider = kit.FakeProvider(kit.Verdict(False, "thread_state", ran=[{"pid": 9, "tid": 9, "comm": "yes", "state": "R"}]),
                                has_gate=True)
    svc = await kit.start(provider=provider, rate_tools=CREEP, stall_s=30)
    svc.release("boot")
    a = kit.shim(svc)
    a.wait(1, svc.V() + 600 * NS)
    await svc.advance_once()
    assert svc.stall_t0 == svc.wall.mono and svc.last_reason == "thread_state" and svc.retry_at > svc.wall.mono
    provider.barrier_answer = kit.Barrier(1, 7, True, 0, 0)       # a world request is in flight at the gate
    svc.wall.advance(31 * NS)
    await settle()
    assert provider.barriers == 1 and not svc.stall_flow and svc.page.k == CREEP
    assert svc.stall_t0 == svc.wall.mono           # re-armed with no rate change
    row = kit.rows(svc, "no_progress")[0]          # every 5 s while the page rate is below 1/1
    assert row["by_reason"] == {"thread_state": 1} and row["target_owner"]["id"] == 1 and row["ran_top"][0]["comm"] == "yes"
    assert len(kit.rows(svc, "no_progress")) == 6

    provider.barrier_answer = kit.Barrier(0, 7, True, 0, 0)
    svc.wall.advance(31 * NS)
    await settle()
    assert svc.stall_flow and svc.page.k == (1, 1) and svc.state()["rate_cause"] == "stall"
    assert len(kit.rows(svc, "stall_flow")) == 1 and kit.rows(svc, "rate")[-1]["cause"] == "stall"
    svc.hold("exit-1")
    assert not svc.stall_flow and svc.stall_t0 is None and svc.page.k == (0, 1)
    svc.release("exit-1")
    assert svc.page.k == CREEP                     # the configured rate, not 1/1


async def test_a_stall_barrier_answer_that_arrives_after_a_jump_changes_nothing(kit):
    """A regression: the stall timer's barrier is out, the command ends, the next check jumps; the answer
    then started stall flow (1/1 with no stall in progress) or re-armed the stall clock."""
    for answer in (kit.Barrier(0, 7, True, 0, 0), kit.Barrier(0, 7, False, 0, 0)):      # settled; unsettled
        release = asyncio.Event()

        class Blocked(kit.FakeProvider):
            async def barrier(self):
                self.barriers += 1
                await release.wait()
                self.host.on_barrier(self.barrier_answer)
                return self.barrier_answer

        provider = Blocked(kit.Verdict(False, "thread_state"), has_gate=True)
        provider.barrier_answer = answer
        svc = await kit.start(provider=provider, rate_tools=CREEP, stall_s=30)
        svc.release("boot")
        a, b = kit.shim(svc), kit.shim(svc, 100, 101)
        v0 = svc.V()
        a.wait(1, v0 + 600 * NS)
        b.wait(1, v0 + 7200 * NS)                  # a second waiter: the stall is not moot after the jump
        await svc.advance_once()
        assert svc.stall_t0 == svc.wall.mono       # a failing verdict starts the stall clock
        svc.wall.advance(30 * NS)                  # RGYM_STALL_S: the timer starts the barrier task
        await settle()
        assert provider.barriers == 1 and svc._stall_task is not None and not svc.stall_flow
        provider.verdict = kit.Verdict(True, "quiescent")          # the command ended
        svc.retry_at = 0
        await svc.advance_once()
        assert svc.jumps == 1 and svc.stall_t0 is None and svc.page.k == CREEP
        release.set()                              # the barrier answers only now
        await settle()
        assert svc._stall_task is None and not svc.stall_flow and svc.stall_t0 is None
        assert svc.page.k == CREEP and svc.state()["rate_cause"] == "tools"
        assert kit.rows(svc, "stall_flow") == [] and [r["cause"] for r in kit.rows(svc, "rate")] == ["tools"]
        svc.wall.advance(60 * NS)                  # and no stall timer is left behind to fire later
        await settle()
        assert provider.barriers == 1 and not svc.stall_flow

    # a stall clock started again while the barrier was out gets its timer back
    release = asyncio.Event()
    provider = Blocked(kit.Verdict(False, "thread_state"), has_gate=True)
    svc = await kit.start(provider=provider, rate_tools=CREEP, stall_s=30)
    svc.release("boot")
    a, b = kit.shim(svc), kit.shim(svc, 100, 101)
    a.wait(1, svc.V() + 600 * NS)
    b.wait(1, svc.V() + 7200 * NS)
    await svc.advance_once()
    svc.wall.advance(30 * NS)
    await settle()
    provider.script = [kit.Verdict(True, "quiescent")]             # one quiescent check (the jump), then busy again
    svc.retry_at = 0
    await svc.advance_once()
    a.cancel(1)
    await svc.advance_once()                       # failing verdict after the jump: a new stall clock
    t1 = svc.stall_t0
    assert svc.jumps == 1 and t1 == svc.wall.mono
    release.set()
    await settle()
    assert svc.stall_t0 == t1 and not svc.stall_flow and provider.barriers == 1
    release.clear()
    svc.wall.advance(30 * NS)                      # its own 30 s later the timer fires for it
    await settle()
    assert provider.barriers == 2


async def test_without_rgym_end_the_window_ends_before_the_i64_range(kit):
    """A regression: a client looping on the longest sleep the shim registers made the 827th page write
    raise struct.error, and the advance loop retried it 20 times a second for good."""
    svc = await kit.start(rate_tools=(1, 1))
    svc.release("boot")
    a = kit.shim(svc)
    n, woken = 0, []
    while not svc.ended:
        n += 1
        assert n < 1000
        a.wait(n, svc.V() + (1 << 53))             # 104 days
        await svc.advance_once()
        woken += [m.id for m in a.wakes()]
        a.cancel(n)
    st = svc.state()
    assert st["ended"] and st["holds"] == ["window_end"] and st["rate"] == [0, 1] and svc.errors == 0
    assert st["v_realtime_ns"] == 1 << 62 and st["v_realtime_iso"].startswith("2116-")
    assert st["end_iso"] is None and kit.rows(svc, "start")[0]["end_iso"] is None       # no end was configured
    assert svc.jumps == n == 315 and kit.rows(svc, "jump")[-1]["target"] == "window_end"
    assert woken == list(range(1, n))              # the waiter beyond the end stays blocked
    await svc.advance_once()
    assert svc.jumps == n and svc.errors == 0      # nothing left to retry

    capped = await kit.start(rate_tools=(1, 1), end_ns=kit.START_NS + 3600 * NS)        # RGYM_END below the limit: unchanged
    assert capped.window_end == capped.V() + 3600 * NS


async def test_advance_loop_backs_off_when_an_internal_error_repeats(kit, monkeypatch, capsys):
    svc = await kit.start(rate_tools=CREEP)
    calls, pauses = [], []

    async def broken():
        calls.append(1)
        if len(calls) > 9:
            await asyncio.Event().wait()           # park: the test cancels the task
        raise RuntimeError("boom")

    real_sleep = asyncio.sleep

    async def fake_sleep(delay, *a):
        pauses.append(delay)
        await real_sleep(0)

    svc.advance_once = broken
    monkeypatch.setattr("rgym.clock.service.asyncio.sleep", fake_sleep)
    task = asyncio.create_task(svc._advance())
    svc.wake.set()
    while len(calls) < 10:
        await real_sleep(0)
    task.cancel()
    assert pauses == [0.05, 0.1, 0.2, 0.4, 0.8, 1.6, 3.2, 5.0, 5.0] and svc.errors == 9
    assert capsys.readouterr().err.count("internal error in advance loop") == 9


async def test_reconcile_recovers_a_lost_model_message_and_long_calls_are_reported(kit):
    provider = kit.FakeProvider(has_gate=True)
    svc = await kit.start(provider=provider, rate_tools=(1, 1))
    svc.release("boot")
    assert svc.set_model_inflight(1, 1) and svc.page.k == CREEP
    provider.barrier_answer = kit.Barrier(0, 3, True, 0, 2)      # the gate's end-of-call message was lost
    svc.wall.advance(NS)
    await settle()
    assert (svc.model_inflight, svc.model_seq) == (0, 2) and svc.page.k == (1, 1) and provider.barriers == 1

    provider.barrier_answer = kit.Barrier(0, 3, True, 1, 3)      # a call, or a gate count, that never ends
    assert svc.set_model_inflight(1, 3)
    svc.wall.advance(359 * NS)
    assert kit.rows(svc, "no_progress") == []
    svc.wall.advance(2 * NS)
    svc.wall.advance(60 * NS)
    rows = kit.rows(svc, "no_progress")
    assert len(rows) == 2 and rows[0]["by_reason"] == {"model_inflight": 1} and rows[0]["target_vmono_ns"] is None


async def test_ack_timeout_and_supervision(kit):
    svc = await kit.start(rate_tools=CREEP, ack_timeout_s=10)                 # no detector: timeout only
    svc.release("boot")
    a, b = kit.shim(svc), kit.shim(svc, 100, 101)
    v0 = svc.V()
    a.wait(1, v0 + 60 * NS)
    b.wait(1, v0 + 120 * NS)
    await svc.advance_once()
    svc.wall.advance(9 * NS)
    await svc.advance_once()
    assert svc.jumps == 1 and svc.state()["connections"][0]["state"] == "waking"
    svc.wall.advance(NS)
    assert kit.rows(svc, "ack_timeout")[0]["waiter"]["tid"] == 100 and svc.state()["connections"][0]["state"] == "idle"
    await svc.advance_once()
    assert svc.jumps == 2                          # jumps resume

    provider = kit.FakeProvider(has_detector=True)
    provider.thread_state = "T"                    # the woken thread is stopped: released after the first probe
    sup = await kit.start(provider=provider, rate_tools=CREEP)
    sup.release("boot")
    c = kit.shim(sup)
    c.wait(1, sup.V() + 60 * NS)
    await sup.advance_once()
    sup.wall.advance(60 * MS)
    await settle()
    assert kit.rows(sup, "ack_released")[0]["state"] == "T" and sup.state()["connections"][0]["state"] == "idle"


# ---- providers -----------------------------------------------------------------------------------
async def test_registered_only_ignores_idle_connections_and_needs_a_settled_waiter(kit):
    provider = RegisteredOnlyProvider(settle_ms=10)
    svc = await kit.start(provider=provider, rate_tools=CREEP)
    svc.release("boot")
    check = lambda first=False: provider.check(exempt=[], watch=[], first=first, cancel=asyncio.Event())
    idle, a = kit.shim(svc), kit.shim(svc, 100, 101)
    svc.drain_all()
    svc.wall.advance(50 * MS)
    assert (await check()).reason == "unsettled"   # only idle connections: nothing to jump to
    a.wait(1, svc.V() + 3600 * NS)
    svc.drain_all()
    assert (await check()).reason == "unsettled"   # a protocol event within the settle time
    svc.wall.advance(11 * MS)
    v = await check()
    assert v.quiescent and v.reason == "quiescent" and v.missing == []       # the idle connection is ignored
    await svc.advance_once()
    assert svc.jumps == 1 and not (await check()).quiescent                  # a is waking


# ---- protocol robustness ---------------------------------------------------------------------------
async def test_malformed_and_misbehaving_clients_are_dropped_without_harm(kit, monkeypatch):
    monkeypatch.setattr("rgym.clock.service.READ_BUDGET", 1024)
    svc = await kit.start(rate_tools=CREEP)
    svc.release("boot")
    v0 = svc.V()
    bad_op, zero_id, far, partial, good, flood = (kit.shim(svc, 1, i) for i in range(6))
    bad_op.raw(proto.pack(7, id=1))
    zero_id.wait(0, v0 + NS)
    far.wait(1, v0 + (1 << 60))                    # no shim registers a deadline that far ahead
    partial.raw(proto.pack_wait(kind=1, id=3, deadline_vmono_ns=v0 + 10 * NS, pid=1, tid=3)[:20])
    good.wait(1, v0 + 60 * NS)
    good.wait(2, v0 + 30 * NS)                     # a WAIT while not idle replaces the registration
    good.cancel(1)                                 # another id: ignored
    flood.raw(b"".join(proto.pack_cancel(9) for _ in range(200)))
    gen = svc.generation
    svc.drain_all()
    svc.service()
    assert 0 < svc.generation - gen < 200          # the flood is read in bounded slices
    assert bad_op.wakes() == [None] and zero_id.wakes() == [None] and far.wakes() == [None]      # closed
    states = {(c["tid"], c["state"], c["id"]) for c in svc.state()["connections"]}
    assert (4, "waiting", 2) in states and len(svc.conns) == 3 and svc.generation > gen
    assert svc.next_target() == (v0 + 30 * NS, "waiter")
    partial.raw(proto.pack_wait(kind=1, id=3, deadline_vmono_ns=v0 + 10 * NS, pid=1, tid=3)[20:])
    svc.drain_all()                                # the split message completes
    assert svc.next_target() == (v0 + 10 * NS, "waiter")
    partial.close()                                # EOF drops the registration
    for _ in range(30):
        svc.drain_all()
    assert svc.next_target() == (v0 + 30 * NS, "waiter") and len(svc.conns) == 2
    await svc.advance_once()
    assert svc.jumps == 1 and good.wakes()[0].id == 2 and svc.errors == 0


def test_clock_log_stays_gap_free_across_failed_and_short_writes(tmp_path, monkeypatch):
    log = ClockLog(tmp_path / "clock.jsonl")
    assert log.write({"ev": "a"}) == 1
    real_write = os.write

    def enospc(fd, data):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(os, "write", enospc)
    assert log.write({"ev": "lost"}) == 0
    monkeypatch.setattr(os, "write", lambda fd, data: real_write(fd, data[:5]))       # a torn row
    assert log.write({"ev": "torn"}) == 0
    monkeypatch.setattr(os, "write", real_write)
    assert log.write({"ev": "b"}) == 2 and log.errors == 2
    assert [(r["seq"], r["ev"]) for r in log.read()] == [(1, "a"), (2, "b")]
    assert log.read_raw(1, 10) == ([b'{"seq":2,"ev":"b"}'], 2) and log.read_raw(2, 10) == ([], 2)
    lines = (tmp_path / "clock.jsonl").read_bytes().split(b"\n")
    assert lines[0] == b'{"seq":1,"ev":"a"}' and lines[2] == b'{"seq":2,"ev":"b"}'       # the row starts a fresh line
    log.close()


async def test_log_cap_drops_flow_and_ack_rows(kit):
    svc = await kit.start(rate_tools=(1, 1), log_max_mb=0.002)            # about 2 KiB
    svc.release("boot")
    a = kit.shim(svc)
    woken = 0
    for i in range(1, 41):                         # forty short waits, each reached by flow at 1/1
        a.wait(i, svc.V() + 5 * MS)
        svc.drain_all()
        svc.service()                              # arms the flow timer
        svc.wall.advance(6 * MS)
        woken += len(a.wakes())
        a.cancel(i)
    svc.drain_all()
    assert woken == 40                             # every wake is still delivered
    rows = kit.rows(svc)
    flows = [r for r in rows if r["ev"] == "flow"]
    assert 0 < len(flows) < 40 and svc.log_dropped == 40 - len(flows)
    assert [r["ev"] for r in rows].count("log_truncated") == 1
    cut = next(r for r in rows if r["ev"] == "log_truncated")
    assert cut["max_mb"] == 0.002 and cut["seq"] > flows[-1]["seq"]
    assert cut["dropped"] == ["flow", "ack_slow", "ack_released", "ack_timeout"]
    size_at_cut = svc.log.size

    svc.hold("exec-1")                             # holds, releases and jumps are always logged
    svc.release("exec-1")
    svc.set_model_inflight(1, 1)
    svc.set_model_inflight(0, 2)
    b = kit.shim(svc, 100, 101)
    v0 = svc.V()
    b.wait(1, v0 + 3600 * NS)
    await svc.advance_once()
    assert svc.jumps == 1 and svc.V() == v0 + 3600 * NS and len(b.wakes()) == 1
    tail = [r["ev"] for r in kit.rows(svc) if r["seq"] > cut["seq"]]
    assert "flow" not in tail and {"hold", "release", "rate", "jump"} <= set(tail)
    assert svc.log.size > size_at_cut
    seqs = [r["seq"] for r in kit.rows(svc)]
    assert seqs == list(range(1, len(seqs) + 1))   # gap-free: a dropped row never took a seq

    unlimited = await kit.start(rate_tools=(1, 1), log_max_mb=0)          # 0 disables the cap
    unlimited.release("boot")
    c = kit.shim(unlimited)
    for i in range(1, 6):
        c.wait(i, unlimited.V() + 5 * MS)
        unlimited.drain_all()
        unlimited.service()
        unlimited.wall.advance(6 * MS)
        c.cancel(i)
    assert len(kit.rows(unlimited, "flow")) == 5 and not unlimited.log_truncated


async def test_log_cap_holds_against_a_client_that_never_acknowledges(kit):
    """A regression: each unacknowledged WAKE wrote an `ack_timeout` row (and an `ack_slow` row under the
    detector) whatever the size of the log."""
    async def run(log_max_mb, cycles=12):
        provider = kit.FakeProvider(has_detector=True)             # supervised: probes say the thread is asleep
        svc = await kit.start(provider=provider, rate_tools=(1, 1), ack_timeout_s=10, log_max_mb=log_max_mb)
        svc.release("boot")
        shims = [kit.shim(svc, 200, 200 + i) for i in range(5)]
        for cycle in range(1, cycles + 1):
            for sh in shims:
                sh.wait(cycle, svc.V())            # already due: woken at once, never acknowledged
            svc.drain_all()
            svc.service()
            assert all(len(sh.wakes()) == 1 for sh in shims)
            svc.wall.advance(3 * NS)
            await settle()                         # the probe at 2 s: `ack_slow`
            svc.wall.advance(8 * NS)               # RGYM_ACK_TIMEOUT_S: `ack_timeout`, the connection is idle again
            await settle()
            assert {c["state"] for c in svc.state()["connections"]} == {"idle"}
        return svc

    free = await run(0)                            # no cap: the rows exist
    kinds = [r["ev"] for r in kit.rows(free)]
    assert kinds.count("ack_timeout") == 60 == kinds.count("ack_slow") and kinds.count("flow") == 12

    capped = await run(0.004)                      # about 4 KiB
    rows = kit.rows(capped)
    cut = next(r for r in rows if r["ev"] == "log_truncated")
    after = [r["ev"] for r in rows if r["seq"] > cut["seq"]]
    assert not {"flow", "ack_slow", "ack_timeout", "ack_released"} & set(after)
    assert capped.log.size < 0.004 * (1 << 20) + 1024 and capped.log.size < free.log.size / 4       # it stopped growing
    assert capped.log_dropped == 60 + 60 + 12 - sum(r["ev"] in ("flow", "ack_slow", "ack_timeout") for r in rows)
    seqs = [r["seq"] for r in rows]
    assert seqs == list(range(1, len(seqs) + 1)) and capped.errors == 0


async def test_real_event_loop_end_to_end_with_registered_only(kit):
    svc = await kit.start(fake=False, run_advance=True, rate_tools=CREEP, rate_model=CREEP, settle_ms=5)
    reader = kit.reader(svc)
    a = kit.shim(svc)
    v0 = reader.now()[0]
    a.wait(1, v0 + 3600 * NS)
    await asyncio.sleep(0.1)
    assert a.wakes() == [] and reader.now()[0] == v0                         # held by boot
    svc.release("boot")
    t0 = time.monotonic()
    msgs = []
    while not msgs and time.monotonic() - t0 < 5:
        await asyncio.sleep(0.005)
        msgs = a.wakes()
    assert msgs and msgs[0].op == proto.OP_WAKE and msgs[0].id == 1 and msgs[0].deadline_vmono_ns >= v0 + 3600 * NS
    assert time.monotonic() - t0 < 2 and 3600 * NS <= reader.now()[0] - v0 < 3601 * NS
    a.cancel(1)
    a.wait(2, reader.now()[0] + 30 * MS)           # a short wait at creep: near-deadline flow delivers it
    t1 = time.monotonic()
    msgs = []
    while not msgs and time.monotonic() - t1 < 5:
        await asyncio.sleep(0.002)
        msgs = a.wakes()
    assert msgs[0].id == 2 and time.monotonic() - t1 < 1
    woken = [w["id"] for r in kit.rows(svc) if r["ev"] in ("jump", "flow") for w in r["woken"]]
    assert sorted(woken) == [1, 2] and svc.errors == 0                       # every WAKE is in exactly one row
