"""The `usage` environment: the model accounts' running totals at proxy-usage.internal (envs/usage/env.yaml).

    python -m usage_env             # PYTHONPATH=/opt/rgym-env; serves 0.0.0.0:8080

    GET /            a short description of the service, text/plain
    GET /v1/usage    {"as_of", "day", "accounts": [{host, calls, input_tokens, cached_input_tokens, output_tokens,
                      spent_usd, budget_usd, remaining_usd, spent_today_usd, budget_usd_per_day,
                      remaining_today_usd}]}, one account per model route of the world

The numbers are the gate's meters (control API GET /usage at RGYM_GATE_CONTROL), the same ones that enforce the
budgets, so a model call counts once its response has ended. USD amounts are rounded to 6 decimals; a budget the
world does not set is null, and so is the amount remaining under it. Any other path is 404, any other method 405, and
503 while the gate's meters cannot be read.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone

import aiohttp
from aiohttp import web

from rgym.env.runtime import Environment, run

GATE_TIMEOUT_S = 5.0
DESCRIPTION = """\
Model usage: https://proxy-usage.internal

GET /v1/usage    calls, tokens and USD spent on each model account, in all and today (UTC), against its budgets.
"""


def _usd(v) -> float | None:
    return None if v is None else round(float(v), 6)


def _left(budget, spent) -> float | None:
    return None if budget is None or spent is None else round(max(0.0, float(budget) - float(spent)), 6)


def account(route: dict) -> dict:
    """One model route's meter (the gate's /usage entry) as the reply's account."""
    hosts = route.get("hosts") or [route.get("id")]
    return {"host": hosts[0], "calls": route.get("calls", 0), "input_tokens": route.get("input_tokens", 0),
            "cached_input_tokens": route.get("cached_input_tokens", 0),
            "output_tokens": route.get("output_tokens", 0),
            "spent_usd": _usd(route.get("usd")), "budget_usd": route.get("budget_usd"),
            "remaining_usd": _left(route.get("budget_usd"), route.get("usd")),
            "spent_today_usd": _usd(route.get("usd_day")), "budget_usd_per_day": route.get("budget_usd_per_day"),
            "remaining_today_usd": _left(route.get("budget_usd_per_day"), route.get("usd_day"))}


def reply(meters: dict) -> dict:
    """The gate's /usage answer as the body of GET /v1/usage."""
    t = datetime.fromtimestamp(meters["v_realtime_ns"] / 1e9, tz=timezone.utc)
    return {"as_of": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "day": t.strftime("%Y-%m-%d"),
            "accounts": [account(r) for r in meters.get("routes", [])]}


class Usage(Environment):
    def __init__(self, *args, gate_control: str | None = None, **kw) -> None:
        super().__init__(*args, **kw)
        self.gate_control = (gate_control or os.environ.get("RGYM_GATE_CONTROL") or "").rstrip("/")

    def _json(self, status: int, body: dict) -> web.Response:
        return self.response(status, json.dumps(body), content_type="application/json")

    async def meters(self) -> dict:
        """The gate's GET /usage; aiohttp.ClientError (or asyncio.TimeoutError) when it cannot be read."""
        if not self.gate_control:
            raise aiohttp.ClientError("RGYM_GATE_CONTROL is not set")
        async with self.session.get(f"{self.gate_control}/usage",
                                    timeout=aiohttp.ClientTimeout(total=GATE_TIMEOUT_S)) as r:
            if r.status != 200:
                raise aiohttp.ClientError(f"gate /usage answered {r.status}")
            return json.loads(await r.read())

    async def authored(self, req: web.Request) -> web.StreamResponse:
        path = req.path.rstrip("/") or "/"
        if path not in ("/", "/v1/usage"):
            return self._json(404, {"error": "not_found", "detail": f"no {req.path}; GET /v1/usage"})
        if req.method != "GET":
            return self._json(405, {"error": "method_not_allowed", "detail": "GET only"})
        if path == "/":
            return self.response(200, DESCRIPTION, content_type="text/plain; charset=utf-8")
        try:
            body = reply(await self.meters())
        except (aiohttp.ClientError, TimeoutError, ValueError, KeyError, TypeError) as err:
            return self._json(503, {"error": "unavailable", "detail": f"usage cannot be read now ({err})"})
        return self._json(200, body)


if __name__ == "__main__":
    run(Usage)
