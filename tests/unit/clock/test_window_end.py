"""``POST /window_end``: the stated window
end moves in one step of the clock, and a clock that stood at its end runs on."""
from rgym.clock.page import iso

NS = 1_000_000_000
CREEP = (1, 1_000_000)


async def at_its_end(kit, api):
    """A clock with the end 10:00 and 5 s of slack that stands at 10:00:05, a waiter at 11:00 still blocked."""
    svc = await kit.start(rate_tools=CREEP, end_ns=kit.START_NS + 3600 * NS, end_slack_s=5.0)
    svc.release("boot")
    a = kit.shim(svc)
    a.wait(1, svc.V() + 7200 * NS)
    await svc.advance_once()
    assert svc.ended and svc.state()["holds"] == ["window_end"] and a.wakes() == []
    return svc, await api(svc), a


async def test_moving_the_end_lets_a_clock_that_stood_at_its_end_run_on(kit, api):
    svc, c, a = await at_its_end(kit, api)
    r = await c.post("/window_end", json={"end_iso": "2026-04-01T14:00:00+02:00"})
    assert r.status == 200 and await r.json() == {
        "end_iso": "2026-04-01T12:00:00.000000Z", "ended": False, "holds": [], "v_realtime_iso": "2026-04-01T10:00:05.000000Z"}
    st = svc.state()
    assert (st["ended"], st["holds"], st["rate"], st["end_iso"]) == (False, [], list(CREEP), "2026-04-01T12:00:00.000000Z")
    ts = await (await c.get("/time_state")).json()
    assert (ts["ended"], ts["end_iso"]) == (False, st["end_iso"])
    row = kit.rows(svc, "window_end")[0]
    assert (row["from_iso"], row["to_iso"]) == ("2026-04-01T10:00:00.000000Z", "2026-04-01T12:00:00.000000Z")
    assert row["released"] is True and row["holds"] == [] and svc.wake.is_set()

    await svc.advance_once()                       # the wake at 11:00 lies inside the window now
    assert len(a.wakes()) == 1 and svc.state()["v_realtime_iso"] == "2026-04-01T11:00:00.000000Z"
    a.cancel(1)
    a.wait(2, svc.V() + 7200 * NS)                 # 13:00 is beyond the new end, which holds as the first did
    await svc.advance_once()
    st = svc.state()
    assert st["ended"] and st["holds"] == ["window_end"] and st["v_realtime_iso"] == "2026-04-01T12:00:05.000000Z"
    assert a.wakes() == [] and [r["ev"] for r in kit.rows(svc)].count("end") == 2
    assert kit.rows(svc, "jump")[-1]["target"] == "window_end"


async def test_an_unreadable_end_is_400_and_an_end_not_after_now_is_409(kit, api):
    svc, c, _ = await at_its_end(kit, api)
    for body in ({}, {"end_iso": "2026-04-01T12:00:00"}, {"end_iso": 1775044800}, {"end_iso": None}):
        r = await c.post("/window_end", json=body)
        assert r.status == 400 and (await r.json())["error"] == "bad_time", body
    # now is 10:00:05: an end whose cap (the end plus the 5 s of slack) is not after that changes nothing
    for late in ("2026-04-01T09:30:00Z", "2026-04-01T10:00:00Z"):
        r = await c.post("/window_end", json={"end_iso": late})
        assert r.status == 409 and (await r.json())["error"] == "not_after_now", late
    st = svc.state()
    assert st["ended"] and st["holds"] == ["window_end"] and st["end_iso"] == "2026-04-01T10:00:00.000000Z"
    assert kit.rows(svc, "window_end") == [] and svc.errors == 0
    r = await c.post("/window_end", json={"end_iso": "2026-04-01T10:00:00.000000001Z"})      # 1 ns is after now
    assert r.status == 200 and not svc.ended and svc.state()["holds"] == []


async def test_the_end_moves_under_another_hold_and_in_real_mode(kit):
    svc = await kit.start(rate_tools=(1, 1), end_ns=kit.START_NS + 3600 * NS)
    svc.release("boot")
    svc.hold("pause")
    gen = svc.generation
    answer = svc.set_window_end(kit.START_NS + 10 * NS)        # earlier than it was, and still after now
    assert answer["holds"] == ["pause"] and not answer["ended"] and svc.page.k == (0, 1)
    assert kit.rows(svc, "window_end")[0]["released"] is False and svc.generation > gen
    svc.release("pause")
    svc.wall.advance(15 * NS)                      # reached by flow, at the new end
    st = svc.state()
    assert st["ended"] and st["holds"] == ["window_end"] and st["v_realtime_ns"] == kit.START_NS + 10 * NS

    wall = kit.FakeWall()
    real = await kit.start(mode="real", wall=wall, end_ns=wall.rt + 10 * NS)
    wall.advance(15 * NS)
    assert real.ended and real.state()["holds"] == ["boot", "window_end"]      # holds are logged and change nothing
    answer = real.set_window_end(wall.rt + 20 * NS)
    assert not real.ended and answer["holds"] == ["boot"] and real.state()["end_iso"] == iso(wall.rt + 20 * NS)
    wall.advance(25 * NS)
    assert real.ended and [r["ev"] for r in kit.rows(real)].count("end") == 2


async def test_a_clock_without_an_end_gets_its_first_one(kit):
    svc = await kit.start(rate_tools=CREEP)        # no RGYM_END: the cap is the i64 limit
    svc.release("boot")
    answer = svc.set_window_end(kit.START_NS + 60 * NS)
    assert answer["end_iso"] == "2026-04-01T09:01:00.000000Z" and kit.rows(svc, "window_end")[0]["from_iso"] is None
    a = kit.shim(svc)
    a.wait(1, svc.V() + 3600 * NS)
    await svc.advance_once()
    assert svc.ended and svc.state()["v_realtime_ns"] == kit.START_NS + 60 * NS
