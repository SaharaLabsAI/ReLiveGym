"""The `usage` environment (envs/usage): GET /v1/usage answers the gate's model meters (control GET /usage) as the
agent's accounts, the same in both modes; 503 while the gate cannot be read."""
import importlib.util
import json
from pathlib import Path

import pytest
import yaml
from aiohttp import web
from aiohttp.test_utils import TestServer

from rgym.env.conformance import running

ENV = Path(__file__).resolve().parents[3] / "envs" / "usage"
_spec = importlib.util.spec_from_file_location("usage_env", ENV / "usage_env.py")
usage_env = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(usage_env)
SPEC = yaml.safe_load((ENV / "env.yaml").read_text())
DAY2 = 1_780_358_400 * 10**9 + 8 * 3_600 * 10**9 + 30 * 60 * 10**9    # 2026-06-02T08:30Z
METERS = {"v_realtime_ns": DAY2, "routes": [
    {"id": "openai", "hosts": ["api.openai.com"], "calls": 412, "input_tokens": 9_000_000,
     "cached_input_tokens": 8_000_000, "output_tokens": 120_000, "usd": 12.345678, "budget_usd": 50.0,
     "usd_day": 1.2, "budget_usd_per_day": 50.0}]}


async def _gate(meters):
    async def usage(_request):
        return web.json_response(meters)
    app = web.Application()
    app.router.add_get("/usage", usage)
    server = TestServer(app)
    await server.start_server()
    return server


@pytest.mark.parametrize("mode", ["sim", "real"])
async def test_usage_answers_the_gate_s_meters(mode):
    gate = await _gate(METERS)
    try:
        env = usage_env.Usage(SPEC, mode=mode, gate_control=str(gate.make_url("")), agent="a0", episode="e-test")
        async with running(env) as h:
            r = await h.request("GET", "proxy-usage.internal", "/v1/usage")
            assert r.status == 200 and r.headers["X-RGYM-Provenance"] == "authored"
            body = json.loads(await r.read())
            assert (body["as_of"], body["day"]) == ("2026-06-02T08:30:00Z", "2026-06-02")
            (acct,) = body["accounts"]
            assert acct == {"host": "api.openai.com", "calls": 412, "input_tokens": 9_000_000,
                            "cached_input_tokens": 8_000_000, "output_tokens": 120_000, "spent_usd": 12.345678,
                            "budget_usd": 50.0, "remaining_usd": 37.654322, "spent_today_usd": 1.2,
                            "budget_usd_per_day": 50.0, "remaining_today_usd": 48.8}
            assert (await h.request("GET", "proxy-usage.internal", "/")).status == 200
            assert (await h.request("GET", "proxy-usage.internal", "/v1/other")).status == 404
            assert (await h.request("POST", "proxy-usage.internal", "/v1/usage", data=b"{}")).status == 405
    finally:
        await gate.close()


async def test_no_budget_leaves_nothing_remaining_and_a_dead_gate_is_503():
    unbudgeted = {"v_realtime_ns": DAY2, "routes": [{**METERS["routes"][0], "budget_usd": None,
                                                    "budget_usd_per_day": None}]}
    gate = await _gate(unbudgeted)
    url = str(gate.make_url(""))
    try:
        env = usage_env.Usage(SPEC, mode="sim", gate_control=url)
        async with running(env) as h:
            acct = json.loads(await (await h.request("GET", "proxy-usage.internal", "/v1/usage")).read())["accounts"][0]
            assert (acct["remaining_usd"], acct["remaining_today_usd"]) == (None, None)
    finally:
        await gate.close()
    env = usage_env.Usage(SPEC, mode="sim", gate_control=url)     # the gate closed: nothing listens there
    async with running(env) as h:
        r = await h.request("GET", "proxy-usage.internal", "/v1/usage")
        assert r.status == 503 and json.loads(await r.read())["error"] == "unavailable"
