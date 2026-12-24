"""Environment deadlines.

On the fake wall clock of conftest.py, stepping the advance loop by hand, as test_service.py does."""
import asyncio

from aiohttp.test_utils import TestClient, TestServer

from rgym.clock import protocol as proto
from rgym.clock.control import make_app

NS, MS, US = 1_000_000_000, 1_000_000, 1_000
CREEP = (1, 1_000_000)


async def settle(n=5):
    for _ in range(n):
        await asyncio.sleep(0)


async def test_a_jump_lands_exactly_on_an_env_deadline_and_holds_until_release(kit):
    # jump overshoot is on: it may not carry a landing past the environment's instant (coalescing: the next test)
    svc = await kit.start(rate_tools=CREEP, jump_overshoot_us=(500, 900), jump_overshoot_seed=7)
    svc.release("boot")
    a = kit.shim(svc)
    v0 = svc.V()
    a.wait(1, v0 + 60 * NS)
    t1 = kit.START_NS + 60 * NS + 200 * US              # 200 us after the waiter: inside the overshoot draw
    assert svc.env_deadline("news", t1, release=False)["holds"] == []
    waiting = asyncio.create_task(svc.env_wait("news", 5.0))
    await settle()
    await svc.advance_once()
    assert svc.state()["v_realtime_ns"] == t1 and svc.state()["holds"] == ["env-news"]
    ans = await waiting
    assert ans["reached"] and ans["at_ns"] == t1 and ans["now_ns"] == t1
    assert (await svc.env_wait("news", 0.01))["at_ns"] == t1       # the reached state is kept until the next call
    rows = kit.rows(svc)
    i = [r["ev"] for r in rows].index("jump")
    assert rows[i]["overshoot_ns"] == 200 * US and rows[i + 1]["ev"] == "hold"
    assert (rows[i + 1]["name"], rows[i + 1]["cause"]) == ("env-news", "env_deadline")
    svc.wall.advance(3 * NS)                              # held: the page stands still at the instant
    await svc.advance_once()
    assert svc.state()["v_realtime_ns"] == t1 and svc.jumps == 1

    a.cancel(1)                                           # the waiter's ack (woken by the same jump)
    t2 = t1 + 600 * NS
    out = svc.env_deadline("news", t2, release=True)      # deliver done: release and register the next, one step
    assert out["holds"] == [] and out["now_ns"] == t1
    assert (await svc.env_wait("news", 0.01))["reached"] is False
    await svc.advance_once()
    assert svc.state()["v_realtime_ns"] == t2 and svc.state()["holds"] == ["env-news"]
    assert kit.rows(svc, "jump")[-1]["target"] == "env" and kit.rows(svc, "jump")[-1]["overshoot_ns"] == 0
    release = [r for r in kit.rows(svc, "release") if r["name"] == "env-news"]
    assert len(release) == 1 and release[0]["cause"] == "env_deadline"


async def test_hr5_coalescing_never_passes_an_env_deadline(kit):
    svc = await kit.start(rate_tools=CREEP, coalesce_short_ms=50)
    svc.release("boot")
    a = kit.shim(svc)
    a.wait(1, svc.V() + 60 * NS, kind=proto.KIND_SLEEP | proto.KIND_SHORT)     # coalesced: lands up to 50 ms past it
    t_env = kit.START_NS + 60 * NS + 10 * MS
    svc.env_deadline("news", t_env, release=False)
    await settle()
    await svc.advance_once()
    assert svc.state()["v_realtime_ns"] == t_env and svc.state()["holds"] == ["env-news"]


async def test_two_environments_at_one_instant_hold_until_both_release(kit):
    svc = await kit.start(rate_tools=CREEP)
    svc.release("boot")
    t = kit.START_NS + 60 * NS
    svc.env_deadline("news", t, release=False)
    svc.env_deadline("cal", t, release=False)
    await svc.advance_once()
    assert svc.state()["holds"] == ["env-cal", "env-news"]
    svc.env_deadline("news", t + 60 * NS, release=True)
    await svc.advance_once()
    svc.wall.advance(3 * NS)
    assert svc.state()["v_realtime_ns"] == t and svc.state()["holds"] == ["env-cal"]
    svc.env_deadline("cal", None, release=True)
    await svc.advance_once()
    assert svc.state()["v_realtime_ns"] == t + 60 * NS and svc.state()["holds"] == ["env-news"]


async def test_flow_reaches_the_deadline_in_sim_and_holds_at_it(kit):
    svc = await kit.start(provider=kit.FakeProvider(kit.Verdict(False, "busy")), rate_tools=(1, 1))
    svc.release("boot")                                   # never quiet: no jump, time flows at 1/1
    t = kit.START_NS + 2 * NS
    svc.env_deadline("news", t, release=False)
    waiting = asyncio.create_task(svc.env_wait("news", 5.0))
    await settle()
    svc.wall.advance(1500 * MS)
    await settle()
    assert not waiting.done()
    svc.wall.advance(1000 * MS)
    assert (await waiting)["reached"]
    assert svc.state()["holds"] == ["env-news"] and svc.state()["v_realtime_ns"] == t


async def test_a_stale_release_whose_next_instant_is_due_holds_again_in_one_step(kit):
    """Two releases of one reached instant: the second finds its next instant due and holds again
    before virtual time moves; its release row states the rate that applied, the held one."""
    svc = await kit.start(rate_tools=CREEP)
    svc.release("boot")
    t1, t2 = kit.START_NS + 60 * NS, kit.START_NS + 120 * NS
    svc.env_deadline("news", t1, release=False)
    await svc.advance_once()
    svc.env_deadline("news", t2, release=False)          # a handler's registration ends the reached state
    svc.env_deadline("news", t2, release=True)           # the first stop's release
    await svc.advance_once()
    assert svc.state()["v_realtime_ns"] == t2 and svc.state()["holds"] == ["env-news"]
    n = len(kit.rows(svc))
    svc.env_deadline("news", t2, release=True)           # the stale second release: t2 is already due
    assert svc.state()["v_realtime_ns"] == t2 and svc.state()["holds"] == ["env-news"]
    assert (await svc.env_wait("news", 0.01))["reached"]
    rel, hold = [r for r in kit.rows(svc)[n:] if r["ev"] in ("release", "hold")]
    assert (rel["ev"], hold["ev"]) == ("release", "hold") and rel["rate"] == hold["rate"] != list(CREEP)


async def test_a_hold_dropped_another_way_gives_the_next_hold_a_full_lease(kit):
    svc = await kit.start(rate_tools=CREEP, env_hold_timeout_s=5)
    svc.release("boot")
    t = kit.START_NS + 30 * NS
    svc.env_deadline("news", t, release=False)
    await svc.advance_once()
    svc.wall.advance(2 * NS)
    svc.release("env-news")                               # the driver's /release, not the environment's
    svc.env_deadline("news", t + 60 * NS, release=False)
    await svc.advance_once()
    assert svc.state()["holds"] == ["env-news"]
    svc.wall.advance(4900 * MS)                           # past the first hold's lease: the second keeps its own
    assert svc.state()["holds"] == ["env-news"] and svc.env_hold_timeouts == 0
    svc.wall.advance(200 * MS)
    assert svc.state()["holds"] == [] and svc.env_hold_timeouts == 1
    (row,) = kit.rows(svc, "env_hold_timeout")
    assert 5000 <= row["held_ms"] < 5200
    svc.env_deadline("news", svc.state()["v_realtime_ns"], release=True)   # the late stop: its next instant is due
    assert svc.state()["holds"] == ["env-news"]                     # held again at once, under a fresh lease
    svc.wall.advance(5100 * MS)
    assert svc.state()["holds"] == [] and svc.env_hold_timeouts == 2


async def test_env_wait_without_a_deadline_answers_at_once_and_timer_errors_are_logged(kit):
    svc = await kit.start(rate_tools=CREEP)
    svc.release("boot")
    assert svc.env_deadline("news", None, release=True)["holds"] == []   # a start-up call: no state is made
    assert svc.state()["env_deadlines"] == []
    ans = await asyncio.wait_for(svc.env_wait("news", 30.0), 1)          # a restarted clock: re-register at once
    assert (ans["reached"], ans["at_ns"]) == (False, None)
    svc.env_deadline("news", kit.START_NS + 60 * NS, release=False, errors=2)
    svc.env_deadline("news", kit.START_NS + 60 * NS, release=False, errors=3)
    svc.env_deadline("news", None, release=False, errors=1)              # a restarted environment counts from zero
    assert [(r["env"], r["errors"], r["new"]) for r in kit.rows(svc, "env_timer_error")] == [
        ("news", 2, 2), ("news", 3, 1), ("news", 1, 1)]
    st = svc.state()
    assert st["env_timer_errors"] == 4 and st["env_deadlines"][0]["timer_errors"] == 1


async def test_replace_clear_and_an_instant_already_due(kit):
    svc = await kit.start(rate_tools=CREEP)
    svc.release("boot")
    v0, now = svc.V(), kit.START_NS
    svc.env_deadline("cal", now + 100 * NS, release=False)
    svc.env_deadline("cal", now + 300 * NS, release=False)        # replaces, never adds
    assert svc.next_target() == (v0 + 300 * NS, "env")
    assert svc.state()["env_deadlines"] == [{"env": "cal", "deadline_vmono_ns": v0 + 300 * NS,
                                             "reached_ns": None, "held": False, "timer_errors": 0}]
    svc.env_deadline("cal", None, release=False)                  # cleared: nothing to jump to
    assert svc.next_target() == (None, None) and svc.deadlines == []
    await svc.advance_once()
    assert svc.jumps == 0
    svc.env_deadline("cal", now - 1, release=False)               # already past: reached at once, held
    assert svc.state()["holds"] == ["env-cal"]
    ans = await svc.env_wait("cal", 5.0)
    assert ans["reached"] and ans["at_ns"] == now - 1
    svc.env_deadline("cal", None, release=True)
    assert svc.state()["holds"] == [] and svc.page.k == CREEP


async def test_a_hold_not_released_is_dropped_after_the_lease(kit):
    svc = await kit.start(rate_tools=CREEP, env_hold_timeout_s=5)
    svc.release("boot")
    svc.env_deadline("news", kit.START_NS + 30 * NS, release=False)
    await svc.advance_once()
    assert svc.state()["holds"] == ["env-news"]
    svc.wall.advance(4900 * MS)
    assert svc.state()["holds"] == ["env-news"]
    svc.wall.advance(200 * MS)                            # 5 wall seconds after the hold: the clock drops it
    st = svc.state()
    assert st["holds"] == [] and st["env_hold_timeouts"] == 1 and svc.page.k == CREEP
    (row,) = kit.rows(svc, "env_hold_timeout")
    assert row["env"] == "news" and 5000 <= row["held_ms"] < 5100
    svc.env_deadline("news", None, release=True)          # the late release is harmless
    assert svc.state()["holds"] == [] and svc.env_hold_timeouts == 1


async def test_real_mode_reaches_the_deadline_on_the_wall_clock(kit):
    svc = await kit.start(mode="real")
    t = svc.state()["v_realtime_ns"] + 2 * NS
    svc.env_deadline("news", t, release=False)
    waiting = asyncio.create_task(svc.env_wait("news", 5.0))
    await settle()
    svc.wall.advance(1 * NS)
    await settle()
    assert not waiting.done()
    svc.wall.advance(1 * NS)                              # the flow timer reaches it on the wall clock
    ans = await waiting
    assert ans["reached"] and ans["at_ns"] == t and ans["now_ns"] >= t
    assert svc.page.k == (1, 1) and svc.jumps == 0        # the hold is logged and changes nothing
    assert kit.rows(svc, "hold")[-1]["name"] == "env-news"
    svc.env_deadline("news", None, release=True)
    assert "env-news" not in svc.state()["holds"]


async def test_control_routes_validate_and_answer(kit):
    svc = await kit.start(rate_tools=CREEP)
    svc.release("boot")
    client = TestClient(TestServer(make_app(svc)))
    await client.start_server()
    try:
        for body in ({"env": "Bad Name", "at_ns": 1}, {"env": "news", "at_ns": True},
                     {"env": "news", "at_ns": 1, "release": "yes"}, {"env": "news", "at_ns": 1, "errors": -1}):
            assert (await client.post("/env_deadline", json=body)).status == 400
        assert (await client.post("/env_wait", json={"env": "news", "timeout_s": 61})).status == 400
        r = await client.post("/env_deadline", json={"env": "news", "at_ns": kit.START_NS + 5 * NS})
        assert r.status == 200 and (await r.json())["now_ns"] == kit.START_NS
        r = await client.post("/env_wait", json={"env": "news", "timeout_s": 0.05})
        assert (await r.json()) == {"reached": False, "at_ns": kit.START_NS + 5 * NS, "now_ns": kit.START_NS,
                                    "holds": []}
    finally:
        await client.close()


async def test_the_runtime_timers_against_the_real_clock(kit):
    """src/rgym/env/streams.Timers over HTTP against the clock on a real event loop: each instant is landed on, held
    while its callback runs, and released with the next one registered."""
    from rgym.env.streams import Timers
    svc = await kit.start(fake=False, run_advance=True, rate_tools=CREEP, rate_model=CREEP, settle_ms=5)
    client = TestClient(TestServer(make_app(svc)))
    await client.start_server()
    reader = kit.reader(svc)
    timers = Timers(name="news", mode="sim", clock_url=str(client.make_url("")).rstrip("/"),
                    now_ns=lambda: reader.now()[1])
    fired = []
    try:
        a = kit.shim(svc)
        a.wait(1, reader.now()[0] + 36_000 * NS)          # the agent side: one long sleep, so the clock may jump
        t1, t2 = kit.START_NS + 60 * NS, kit.START_NS + 3600 * NS
        for t in (t2, t1):
            timers.call_at(t, lambda now: fired.append((now, reader.now()[1], svc.state()["holds"])))
        await timers.flush()
        svc.release("boot")
        async with asyncio.timeout(5):
            while len(fired) < 2 or svc.state()["holds"]:
                await asyncio.sleep(0.005)
        assert fired == [(t1, t1, ["env-news"]), (t2, t2, ["env-news"])]
        assert [r["target"] for r in kit.rows(svc, "jump")][:2] == ["env", "env"]
        assert kit.rows(svc, "env_hold_timeout") == [] and timers.stops == 2 and svc.errors == 0
    finally:
        await timers.close()
        await client.close()
