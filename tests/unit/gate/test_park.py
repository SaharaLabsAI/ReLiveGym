"""The park: model requests wait in the gate while it
is on, and go on, in the order they came, as requests that arrive when it is turned off."""
import asyncio
import json

import aiohttp

from rgym.gate.park import Park

START_NS = 1_775_034_000 * 1_000_000_000          # conftest.START_NS: 2026-04-01T09:00:00Z
USAGE = {"input_tokens": 100, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 10,
         "output_tokens_details": {"reasoning_tokens": 0}, "total_tokens": 110}


def _completed() -> bytes:
    obj = {"type": "response.completed", "response": {"id": "resp_1", "usage": USAGE}}
    return f"event: {obj['type']}\ndata: {json.dumps(obj)}\n\n".encode()


def _finish(h) -> None:
    """The scripted model stream answers its one waiting call and ends."""
    h.up.feed.put_nowait(_completed())
    h.up.feed.put_nowait(None)


async def _park(h, on: bool) -> dict:
    async with aiohttp.ClientSession() as s:
        async with s.post(f"http://127.0.0.1:{h.gate.control_port}/park", json={"on": on}) as r:
            assert r.status == 200, await r.text()
            return await r.json()


def _head(body: bytes, n: int = 0) -> bytes:
    return (f"POST /v1/responses?n={n} HTTP/1.1\r\nHost: api.openai.com\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n\r\n").encode()


async def test_a_parked_call_waits_in_the_gate_and_goes_on_as_one_that_arrives_when_let_go(h):
    h.up.llm_mode = "feed"
    first = await h.llm_post()                                  # with the provider before the park is on
    assert await _park(h, True) == {"on": True, "parked": 0, "upstream": 1}
    second = asyncio.ensure_future(h.llm_post())                # arrives while it is on
    await h.settle(lambda: h.gate.park.parked == 1)
    stats = await h.control("GET", "/stats")
    assert stats["park"] == {"on": True, "parked": 1, "upstream": 1} and stats["model_inflight"] == 2
    assert len(h.up.seen) == 1 and len(h.rows("http_begin")) == 1       # nothing of it is anywhere yet

    _finish(h)                                                  # the call with the provider ends as usual:
    assert b"response.completed" in await first.read()          # this is what a drain waits for
    await h.settle(lambda: h.gate.park.upstream == 0)
    assert h.gate.c.model_inflight == 1                         # the parked one is a model call in flight

    h.clock.v += 90 * 10**9                                     # the page time moved on meanwhile (real mode)
    await asyncio.sleep(0.3)
    assert await _park(h, False) == {"on": False, "parked": 1, "upstream": 0}       # `parked`: let go by this call
    r = await asyncio.wait_for(second, 5)
    assert r.status == 200 and r.headers["Date"] == "Wed, 01 Apr 2026 09:01:30 GMT"
    _finish(h)
    assert b"response.completed" in await r.read()
    await h.settle(lambda: len(h.rows("http")) == 2 and h.gate.c.inflight == 0)
    plain, parked = h.rows("http")
    assert "parked_ms" not in plain and parked["parked_ms"] >= 250
    assert parked["dur_wall_ms"] < parked["parked_ms"]          # the wait is not part of the call's duration
    assert (parked["outcome"], parked["llm"]["input_tokens"]) == ("ok", 100)
    assert h.rows("http_begin")[1]["v_realtime_ns"] == START_NS + 90 * 10**9
    assert (await h.control("GET", "/stats"))["park"] == {"on": False, "parked": 0, "upstream": 0}
    async with aiohttp.ClientSession() as s:                    # a body that is not {"on": bool} changes nothing
        async with s.post(f"http://127.0.0.1:{h.gate.control_port}/park", json={"on": 1}) as bad:
            assert bad.status == 400 and h.gate.park.on is False


async def test_parked_requests_go_in_the_order_they_arrived(h):
    await _park(h, True)
    body = h.llm_body()
    reader, writer = await h.raw("api.openai.com")
    writer.write(_head(body))                                   # the first to arrive is still sending its body
    await h.settle(lambda: h.gate.c.requests == 1)
    posts = []
    for n in (1, 2):                                            # ...when the next two already wait
        posts.append(asyncio.ensure_future(h.llm_post(path=f"/v1/responses?n={n}")))
        await h.settle(lambda: h.gate.park.parked == n)
    writer.write(body)
    await h.settle(lambda: h.gate.park.parked == 3)
    async with await h.llm_post(b"[1]") as r:                   # a request the gate refuses is answered at once
        assert r.status == 400
    assert h.up.seen == [] and h.rows("http_begin") == []

    assert await _park(h, False) == {"on": False, "parked": 3, "upstream": 0}
    late = asyncio.ensure_future(h.llm_post(path="/v1/responses?n=3"))     # arrives after: it goes after them
    status, _, got, _ = await h.read_response(reader)
    assert status == 200 and b"response.completed" in got
    for p in (*posts, late):
        async with await asyncio.wait_for(p, 5) as r:
            assert r.status == 200 and await r.read()
    writer.close()
    await h.settle(lambda: len(h.rows("http")) == 5)
    assert [r["path"] for r in h.rows("http_begin")] == [f"/v1/responses?n={n}" for n in range(4)]
    assert sorted("parked_ms" in r for r in h.rows("http")) == [False, False, True, True, True]


async def test_a_parked_request_whose_client_leaves_ends_as_a_client_abort(h):
    await _park(h, True)
    body = h.llm_body()
    reader, writer = await h.raw("api.openai.com")
    writer.write(_head(body) + body)
    await h.settle(lambda: h.gate.park.parked == 1)
    assert h.gate.c.model_inflight == 1
    writer.close()                                              # the client goes away while it waits
    await h.settle(lambda: h.gate.park.parked == 0 and h.rows("http"))
    (row,) = h.rows("http")
    assert (row["outcome"], row["status"], row["llm"]) == ("client_abort", None, None) and row["parked_ms"] >= 0
    assert h.rows("http_begin") == [] and h.gate.c.model_inflight == 0

    assert await _park(h, False) == {"on": False, "parked": 0, "upstream": 0}
    await asyncio.sleep(0.05)
    stats = await h.control("GET", "/stats")                    # no upstream call, nothing billed
    assert h.up.seen == [] and (stats["llm"]["openai"]["calls"], stats["llm"]["openai"]["usd"]) == (0, 0)
    assert stats["park"] == {"on": False, "parked": 0, "upstream": 0} and stats["inflight"] == 0


async def test_the_budget_is_checked_again_when_a_request_leaves_the_park(make_gate):
    h = await make_gate(llm={"budget_usd": 0.0001})
    h.up.llm_mode = "feed"
    first = await h.llm_post()                                  # in flight: nothing is spent yet
    await _park(h, True)
    second = asyncio.ensure_future(h.llm_post())                # passes the budget check, then waits
    await h.settle(lambda: h.gate.park.parked == 1)
    _finish(h)
    await first.read()                                          # 0.0002 spent: the budget is used up
    await h.settle(lambda: h.gate.park.upstream == 0)
    await _park(h, False)
    async with await asyncio.wait_for(second, 5) as r:
        assert r.status == 429 and (await r.json())["error"]["code"] == "insufficient_quota"
    await h.settle(lambda: len(h.rows("http")) == 2)
    row = h.rows("http")[1]
    assert (row["outcome"], row["detail"], row["llm"]) == ("budget_exhausted", "budget_usd", None)
    assert "parked_ms" in row and len(h.up.seen) == 1 and len(h.rows("http_begin")) == 1
    assert h.gate.park.state() == {"on": False, "parked": 0, "upstream": 0}


async def test_nothing_overtakes_the_requests_a_park_lets_go():
    park, order, left = Park(), [], []

    async def one(name: str, arrival: int) -> None:
        parked = await park.wait(arrival, lambda seconds: left.append(name))
        order.append((name, parked))
        park.passed()

    assert await park.wait(0, left.append) is False and left == []     # off: straight on, and no trace
    park.set(True)
    tasks = {n: asyncio.ensure_future(one(n, a)) for n, a in (("b", 2), ("c", 3), ("a", 1))}   # b got there first
    await asyncio.sleep(0)
    assert park.state() == {"on": True, "parked": 3, "upstream": 0}
    tasks["c"].cancel()                                         # its client leaves
    await asyncio.gather(tasks["c"], return_exceptions=True)
    assert park.state() == {"on": True, "parked": 2, "upstream": 0} and left == ["c"]

    assert park.set(False) == {"on": False, "parked": 2, "upstream": 0}
    assert park.state() == {"on": False, "parked": 0, "upstream": 2}    # let go: already counted as on their way
    # one that reaches the point in the very step the park was turned off still goes after those it let go
    assert await park.wait(9, left.append) is False
    assert order == [("a", True), ("b", True)] and left == ["c", "a", "b"]

    park.set(True)
    tasks["d"] = asyncio.ensure_future(one("d", 4))
    await asyncio.sleep(0)
    park.set(False)
    park.set(True)                                              # on again before d has gone on: d stays let go
    tasks["e"] = asyncio.ensure_future(one("e", 5))
    await asyncio.wait_for(tasks["d"], 1)
    await asyncio.sleep(0)
    assert order[-1] == ("d", True) and park.state() == {"on": True, "parked": 1, "upstream": 3}
    park.set(False)
    await asyncio.wait_for(tasks["e"], 1)

    # a client that leaves in the very loop step the park is turned off, just after and just before it
    park.set(True)
    for n, a in (("f", 6), ("g", 7), ("h", 8)):
        tasks[n] = asyncio.ensure_future(one(n, a))
    await asyncio.sleep(0)
    tasks["g"].cancel()                                         # g leaves, and its task has not run yet...
    assert park.set(False) == {"on": False, "parked": 2, "upstream": 4}     # ...when f and h are let go
    tasks["f"].cancel()                                         # f leaves after it was let go, before it went on
    await asyncio.gather(tasks["f"], tasks["g"], tasks["h"], return_exceptions=True)
    assert [n for n, _ in order] == ["a", "b", "d", "e", "h"] and sorted(left[-3:]) == ["f", "g", "h"]
    assert park.state() == {"on": False, "parked": 0, "upstream": 5}
    assert await park.wait(10, left.append) is False            # nothing is left behind to wait for
    for _ in range(5):
        park.done()
    assert park.state() == {"on": False, "parked": 0, "upstream": 0}


async def test_a_wall_limit_on_a_client_does_not_run_while_the_park_is_on():
    """`Park.limit` and `Park.respite`: a limit's time stops while the park is on (the agent's container may be
    frozen) and starts again, in full, when the park is turned off."""
    park, loop = Park(), asyncio.get_running_loop()

    async def bounded(seconds: float) -> float:
        t0 = loop.time()
        try:
            async with park.limit(seconds):
                await asyncio.sleep(60)
        except TimeoutError:
            return loop.time() - t0
        raise AssertionError("not limited")

    assert await bounded(0.1) >= 0.1 and Park().respite(1.0) is None    # the park is off: an ordinary limit
    park.set(True)
    early = asyncio.ensure_future(bounded(0.1))                 # begins while it is on
    await asyncio.sleep(0.4)
    assert not early.done() and park.respite(5.0) == 5.0
    park.set(False)                                             # ...and has its 0.1 s from here
    assert await asyncio.wait_for(early, 5) >= 0.5
    late = asyncio.ensure_future(bounded(0.3))                  # under way when the park is turned on
    await asyncio.sleep(0.1)
    park.set(True)
    await asyncio.sleep(0.4)
    assert not late.done()
    park.set(False)
    assert 0 < park.respite(5.0) <= 5.0                         # a timer that fires now waits what is left
    assert await asyncio.wait_for(late, 5) >= 0.8               # 0.1 + 0.4 + its 0.3 in full
    assert park.respite(0.2) is None and park._limits == set()  # 0.3 s after the turn-off: run out, as usual


async def test_a_request_half_sent_when_the_agent_froze_is_finished_after_the_pause(make_gate):
    """A pause freezes the agent's container while the park is on. A request the freeze caught in the middle of
    its head or its body is not cut by the gate's limits; once the park is off the limits run as before."""
    h = await make_gate(limits={"header_timeout_s": 0.2, "body_timeout_s": 0.2})
    body = h.llm_body()
    await _park(h, True)
    r1, w1 = await h.raw("api.openai.com")
    w1.write(_head(body)[:40])                                  # frozen in the middle of the head
    r2, w2 = await h.raw("api.openai.com")
    w2.write(_head(body, 1) + body[:10])                        # frozen in the middle of the body
    await h.settle(lambda: h.gate.c.requests == 1)
    await asyncio.sleep(0.7)                                    # three times both limits
    assert h.gate.c.client_timeouts == 0 and h.rows("http") == []
    w1.write(_head(body)[40:] + body)                           # unfrozen: the agent sends the rest...
    w2.write(body[10:])
    await h.settle(lambda: h.gate.park.parked == 2)
    await _park(h, False)                                       # ...and the park lets both go
    for reader in (r1, r2):
        status, _, got, _ = await h.read_response(reader)
        assert status == 200 and b"response.completed" in got
    r3, w3 = await h.raw("api.openai.com")
    w3.write(_head(body, 2) + body[:10])                        # no pause: a client that stops in mid-body is cut
    await h.settle(lambda: any(r["outcome"] == "client_timeout" for r in h.rows("http")))
    for w in (w1, w2, w3):
        w.close()


async def test_an_idle_connection_of_a_paused_agent_is_not_closed(make_gate, monkeypatch):
    """The gate closes a kept connection that idles for KEEPALIVE_S (a day). During a pause it does not: the
    agent's client must find its connections as it left them."""
    monkeypatch.setattr("rgym.gate.proxy.KEEPALIVE_S", 0.3)
    h = await make_gate()
    body = h.llm_body()
    reader, writer = await h.raw("api.openai.com")
    writer.write(_head(body) + body)
    assert (await h.read_response(reader))[0] == 200
    await _park(h, True)
    await asyncio.sleep(1.0)                                    # three times the idle limit
    assert not reader.at_eof()
    await _park(h, False)
    writer.write(_head(body, 1) + body)                         # the connection still serves
    assert (await h.read_response(reader))[0] == 200
    assert await asyncio.wait_for(reader.read(), 5) == b""      # and, idle with the park off, is closed as usual
    writer.close()
