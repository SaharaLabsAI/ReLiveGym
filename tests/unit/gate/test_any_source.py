"""The `*` source: any host that no environment claims and no model route lists, honoured on the world leg
in real mode only and for reads only; in sim the usual refusal, logged with the pattern."""
import aiohttp


async def test_real_mode_reaches_an_unclaimed_host_and_nothing_anyone_claims(make_gate):
    h = await make_gate(mode="real", envs={"echo": {"sources": ["data.example", "*"]}})
    port = h.up.port
    assert (await h.egress("GET", "/plain", f"http://pages.unclaimed.example:{port}"))[0] == 200
    assert (await h.egress("GET", "/plain", f"http://data.example:{port}"))[0] == 200          # a named source
    status, hdrs, _ = await h.egress("GET", "/plain", f"https://api.openai.com:{port}")   # a model route's host
    assert (status, hdrs["X-RGYM-Gate-Error"]) == (403, "not_owned")
    # a host another environment claims stays its own
    other = await make_gate(mode="real", egress_as="web", envs={"web": {"sources": ["*"]}})
    status, hdrs, _ = await other.egress("GET", "/plain", f"http://echo.example:{other.up.port}")
    assert (status, hdrs["X-RGYM-Gate-Error"]) == (403, "not_owned")
    assert [r["reason"] for r in other.rows("refused")] == ["not_owned"]


async def test_sim_refuses_what_the_wildcard_would_match_and_logs_it(make_gate):
    h = await make_gate(envs={"echo": {"sources": ["*"]}})        # mode sim
    port = h.up.port
    status, hdrs, body = await h.egress("GET", "/plain", f"http://pages.unclaimed.example:{port}")
    assert (status, hdrs["X-RGYM-Gate-Error"], body) == (403, "not_owned", b"Forbidden\n")
    (row,) = h.rows("refused")
    assert (row["stage"], row["reason"], row["env"], row["pattern"]) == ("egress", "not_owned", "echo", "*")
    assert not [s for s in h.up.seen if s["path"] == "/plain"]
    status, _, _ = await h.egress("GET", "/plain", f"https://api.openai.com:{port}")   # never a match: no pattern
    assert status == 403 and "pattern" not in h.rows("refused")[-1]



async def test_the_wildcard_is_for_reads_of_names_nobody_owns(make_gate):
    """Only GET and HEAD, no WebSocket upgrade; never the bare name of a `*.suffix` claim, nor a model route's
    target name."""
    h = await make_gate(mode="real", envs={"echo": {"sources": ["*"]}, "web": {"claims": ["*.venue.example"]}},
                        llm={"target": "http://models-target.example:1"})
    port = h.up.port
    assert (await h.egress("HEAD", "/plain", f"http://pages.unclaimed.example:{port}"))[0] == 200
    for method, target in (("POST", "pages.unclaimed.example"), ("DELETE", "pages.unclaimed.example"),
                           ("GET", "venue.example"), ("GET", "api.venue.example"), ("GET", "models-target.example")):
        status, hdrs, _ = await h.egress(method, "/plain", f"http://{target}:{port}")
        assert (status, hdrs["X-RGYM-Gate-Error"]) == (403, "not_owned"), (method, target)
    assert [r.get("pattern") for r in h.rows("refused")] == ["*", "*", None, None, None]
    async with aiohttp.ClientSession() as s:                   # a WebSocket is a write channel: refused too
        try:
            await s.ws_connect(h.egress_url("/ws"), headers={"X-RGYM-Target": f"ws://pages.unclaimed.example:{port}"})
        except aiohttp.WSServerHandshakeError as e:
            assert e.status == 403
        else:
            raise AssertionError("the wildcard let a WebSocket upgrade through")
    assert not [s for s in h.up.seen if s["method"] != "HEAD" and s["path"] == "/plain"]
