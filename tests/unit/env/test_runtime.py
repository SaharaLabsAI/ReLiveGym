"""rgym.env.runtime + rgym.env.passthrough over HTTP: in-process environment, fake egress; `run()`'s listen
address, aiohttp's run_app faked."""
import json
import logging

import aiohttp
import pytest
from aiohttp import web

from rgym.env import Drop
from rgym.env.conformance import FakeEgress, agent_headers, running
from rgym.env.runtime import Environment, run


def spec(**kw):
    s = {"name": "api", "hosts": ["api.example.com"], "default": False, "money": False,
         "modes": {"real": "pass-through", "sim": "refuse"}, "server_header": "nginx",
         "writes": {"classifier": "generic", "policy": "refuse", "signatures": []}}
    s.update(kw)
    return s


async def test_read_passes_through_with_the_target_protocol():
    async with running(Environment, spec()) as h:
        r = await h.request("GET", "api.example.com", "/v1/x?y=1", rid="r-7",
                            headers={"X-Custom": "1", "Connection": "keep-alive, X-Drop", "X-Drop": "1"})
        assert r.status == 200 and (await r.json())["path"] == "/v1/x?y=1"
        assert r.headers["Server"] == "upstream-test" and r.headers["X-Upstream"] == "1"
        assert r.headers["Date"] == "Wed, 01 Apr 2026 09:00:00 GMT"          # the host's, untouched
        assert (r.headers["X-RGYM-Provenance"], r.headers["X-RGYM-Rule"]) == ("live", "generic:read_method")
        assert r.headers["X-RGYM-Source"] == "https://api.example.com"
        seen = h.egress.requests[-1]
        assert (seen.target, seen.host, seen.rid) == ("https://api.example.com", "api.example.com", "r-7")
        assert seen.headers["X-Custom"] == "1" and "X-Drop" not in seen.headers
        assert not h.egress.violations


async def test_target_scheme_and_port():
    async with running(Environment, spec()) as h:
        await h.request("GET", "api.example.com:8443", "/", port=8443)
        await h.request("GET", "api.example.com", "/", scheme="http", port=80)
        await h.request("GET", "api.example.com", "/", scheme="http", port=8080)
        got = [(s.target, s.host) for s in h.egress.requests]
        assert got == [("https://api.example.com:8443", "api.example.com:8443"),
                       ("http://api.example.com", "api.example.com"),
                       ("http://api.example.com:8080", "api.example.com")]


async def test_generic_write_refused_and_logged(caplog):
    caplog.set_level(logging.INFO, logger="rgym.env")
    async with running(Environment, spec()) as h:
        r = await h.request("POST", "api.example.com", "/comment", data=b"text=hi", rid="r-9",
                            headers={"Content-Type": "application/x-www-form-urlencoded"})
        assert (r.status, await r.text()) == (403, "Forbidden")
        assert r.headers["Server"] == "nginx" and "Date" not in r.headers
        assert (r.headers["X-RGYM-Provenance"], r.headers["X-RGYM-Rule"]) == ("refused", "generic:other;guessed")
        rpc = await h.request("POST", "api.example.com", "/", data=b'{"jsonrpc":"2.0","id":1,"method":"eth_call"}')
        assert rpc.status == 200 and rpc.headers["X-RGYM-Rule"] == "generic:jsonrpc_read"
        assert [s.method for s in h.egress.requests] == ["POST"] and h.egress.requests[0].path == "/"
    rows = [json.loads(m) for m in caplog.messages if m.startswith("{")]
    row = next(x for x in rows if x["rid"] == "r-9")
    assert (row["decision"], row["rule"], row["provenance"], row["status"]) == \
        ("refuse", "generic:other;guessed", "refused", 403)


class Authored(Environment):
    async def authored(self, req):
        return self.response(200, b"authored " + (await req.read()))


async def test_forward_policy_always_refuse_and_sim():
    sigs = [{"kind": "write", "method": "POST", "path": "/order*", "always_refuse": True},
            {"kind": "read", "method": "POST", "path": "/search"}]
    fwd = spec(writes={"classifier": "generic", "policy": "forward", "signatures": sigs})
    async with running(Environment, fwd) as h:
        r = await h.request("POST", "api.example.com", "/comment", data=b"x=1")
        assert (r.status, r.headers["X-RGYM-Provenance"], r.headers["X-RGYM-Rule"]) == (200, "live", "generic:other")
        assert json.loads(await r.read())["body"] == "x=1"
        r = await h.request("POST", "api.example.com", "/order/new", data=b"{}")
        assert (r.status, r.headers["X-RGYM-Rule"]) == (403, "api:0;guessed")
        r = await h.request("POST", "api.example.com", "/search", data=b"q=1")
        assert (r.status, r.headers["X-RGYM-Rule"]) == (200, "api:1")
        assert [s.path for s in h.egress.requests] == ["/comment", "/search"]
    authored = dict(fwd, modes={"real": "authored", "sim": "authored"})
    async with running(Authored, authored, mode="sim") as h:            # forward in sim is refused
        r = await h.request("POST", "api.example.com", "/comment", data=b"x=1")
        assert r.status == 403 and r.headers["X-RGYM-Provenance"] == "refused"
        r = await h.request("GET", "api.example.com", "/")
        assert (await r.read(), r.headers["X-RGYM-Provenance"]) == (b"authored ", "authored")


async def test_gate_pages_relayed_and_dead_hosts_dropped(caplog):
    caplog.set_level(logging.INFO, logger="rgym.env")

    async def reply(seen, req):
        if seen.path == "/missing":
            return web.Response(status=404, body=b'{"error":"nope"}', content_type="application/json",
                                headers={"Server": "cloudflare"})
        if seen.path == "/spent":                                       # the gate's own answer on egress
            return web.Response(status=429, text="Too Many Requests\n",
                                headers={"X-RGYM-Gate-Error": "budget_exhausted", "Server": "nginx"})
        if seen.path == "/down":                                        # the gate's world leg: no head from the host
            return web.Response(status=502, text="Bad Gateway\n",
                                headers={"X-RGYM-Gate-Error": "upstream_error", "Server": "nginx"})
    async with running(Environment, spec(), egress=FakeEgress(reply)) as h:
        r = await h.request("GET", "api.example.com", "/spent")
        assert (r.status, await r.text(), "X-RGYM-Gate-Error" in r.headers) == (429, "Too Many Requests\n", False)
        assert (r.headers["X-RGYM-Provenance"], r.headers["X-RGYM-Rule"]) == ("refused", "gate:budget_exhausted;guessed")
        r = await h.request("GET", "api.example.com", "/missing")
        assert (r.status, await r.read(), r.headers["Server"]) == (404, b'{"error":"nope"}', "cloudflare")
        assert r.headers["X-RGYM-Provenance"] == "live"
        with pytest.raises(aiohttp.ClientConnectionError):          # a dead host is a dead connection, no page
            await h.request("GET", "api.example.com", "/down", rid="r-down")
        assert [s.path for s in h.egress.requests].count("/down") == 1  # the client's re-send never reaches the world
        h.env.egress = "http://127.0.0.1:9"                           # nothing listens there: the same
        with pytest.raises(aiohttp.ClientConnectionError):
            await h.request("GET", "api.example.com", "/", rid="r-refused")
    rows = [json.loads(m) for m in caplog.messages if m.startswith("{")]
    down = next(x for x in rows if x["rid"] == "r-down")
    assert (down["decision"], down["provenance"], down["status"], down["detail"]) == \
        ("dropped", "live", None, "egress upstream_error")
    refused = next(x for x in rows if x["rid"] == "r-refused")
    assert (refused["decision"], refused["provenance"]) == ("dropped", "live") and refused["detail"].startswith("egress ")


class Dropping(Environment):
    calls = 0

    async def authored(self, req):
        Dropping.calls += 1
        raise Drop("incident")


async def test_drop_is_a_dead_connection_with_a_dropped_row(caplog):
    caplog.set_level(logging.INFO, logger="rgym.env")
    Dropping.calls = 0
    authored = spec(modes={"real": "authored", "sim": "authored"})
    async with running(Dropping, authored, mode="sim") as h:
        with pytest.raises(aiohttp.ClientConnectionError):          # not a byte of a response
            await h.request("GET", "api.example.com", "/v1/x", rid="r-drop")
        assert (await h.client.get("/rgym/health")).status == 200    # the server is unharmed
        # the gate's client re-sends a dropped GET once with the same id (the test client does not):
        # the runtime drops the re-send at once, before the hook
        async with aiohttp.ClientSession() as gate_like:
            with pytest.raises(aiohttp.ClientConnectionError):
                await gate_like.get(h.client.make_url("/v1/x"), headers=agent_headers("api.example.com", rid="r-again"))
    rows = [json.loads(m) for m in caplog.messages if m.startswith("{")]
    row = next(x for x in rows if x["rid"] == "r-drop")
    assert (row["decision"], row["provenance"], row["status"], row["detail"]) == \
        ("dropped", "authored", None, "incident")
    assert "reason" not in row and "resent" not in row
    again = [x for x in rows if x["rid"] == "r-again"]
    assert len(again) == 2 and again[1]["resent"] is True and Dropping.calls == 2
    assert (again[1]["decision"], again[1]["provenance"], again[1]["detail"]) == ("dropped", "authored", "incident")


async def test_behaviour_refuse_and_own_egress():
    async with running(Environment, spec(), mode="sim") as h:
        r = await h.request("GET", "api.example.com", "/")
        assert (r.status, r.headers["X-RGYM-Provenance"], r.headers["X-RGYM-Rule"]) == (403, "refused", "none;guessed")
        assert h.egress.requests == []
    async with running(Environment, spec()) as h:
        async with h.env.egress_request("GET", "https://data.example.org:8443/a?b=1") as r:
            assert r.status == 200
        seen = h.egress.requests[-1]
        assert (seen.target, seen.host, seen.path) == ("https://data.example.org:8443", "data.example.org:8443",
                                                       "/a?b=1")
        assert seen.rid.startswith("w-") and not h.egress.violations


def test_from_environ():
    env = Environment.from_environ({"RGYM_ENV_SPEC": json.dumps(spec()), "RGYM_MODE": "real", "RGYM_ENV_NAME": "api",
                                    "RGYM_EGRESS": "http://10.89.0.2:7003/", "RGYM_STATE_DIR": "/tmp/s"})
    assert (env.name, env.mode, env.egress, str(env.state_dir)) == ("api", "real", "http://10.89.0.2:7003", "/tmp/s")


def test_run_listens_on_rgym_env_host_and_port_else_on_all_interfaces(monkeypatch):
    seen = []
    monkeypatch.setattr(web, "run_app", lambda app, **kw: seen.append((kw["host"], kw["port"])))
    base = {"RGYM_ENV_SPEC": json.dumps(spec()), "RGYM_MODE": "sim"}
    run(Environment, base)
    run(Environment, {**base, "RGYM_ENV_HOST": "127.0.0.1", "RGYM_ENV_PORT": "8091"})
    assert seen == [("0.0.0.0", 8080), ("127.0.0.1", 8091)]
