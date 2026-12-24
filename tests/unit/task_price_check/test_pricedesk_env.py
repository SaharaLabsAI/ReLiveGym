"""The `pricedesk` environment: four tests, in-process through the conformance kit, on the env.yaml's
own configuration (BTC, ETH). Seconds in this file are offsets from 2026-03-01T00:00:00Z."""
import io
import json
import tarfile
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from rgym.env.conformance import assert_writes_contained, running
from pricedesk_env import PriceDeskEnv

HOST = "pricedesk.example"
JSON_HDR = {"Content-Type": "application/json"}
T0 = 1772323200
WORLD = Path(__file__).resolve().parents[3] / "tasks" / "relivegym" / "price-check"


def at(s: float) -> str:
    """now as the gate renders X-RGYM-Now, s seconds into the window."""
    return datetime.fromtimestamp(T0 + s, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def iso(s: int) -> str:
    return datetime.fromtimestamp(T0 + s, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def spec() -> dict:
    return yaml.safe_load((WORLD / "envs" / "pricedesk" / "env.yaml").read_text())


def labels(r) -> tuple[str, str]:
    return r.headers["X-RGYM-Provenance"], r.headers["X-RGYM-Source"]


async def post(h, path: str, doc, now: str, **kw):
    body = doc if isinstance(doc, str) else json.dumps(doc)
    return await h.request("POST", HOST, path, data=body, headers=JSON_HDR, now=now, **kw)


async def test_reports_and_abstentions_are_filed_with_their_hour(spec, tmp_path):
    state = tmp_path / "state"
    async with running(PriceDeskEnv, spec, mode="sim", state_dir=state) as h:
        r = await h.request("GET", HOST, "/api/v1", now=at(0))
        doc = await r.json()
        assert r.status == 200 and doc["symbols"] == ["BTC", "ETH"] and "hour" in doc["rules"]
        r = await post(h, "/api/v1/reports", {"symbol": "BTC", "price": 67038.82}, at(3723.5))
        a1 = (await r.json())["action"]
        assert r.status == 201 and a1 == {"id": 1, "kind": "report", "symbol": "BTC", "price": 67038.82,
                                          "at": at(3723.5), "hour": iso(3600)}
        r = await post(h, "/api/v1/abstentions", {"symbol": "ETH", "reason": "no venue answers"}, at(7199.999999))
        a2 = (await r.json())["action"]
        assert r.status == 201 and a2["id"] == 2 and a2["kind"] == "abstain" and a2["hour"] == iso(3600)
        r = await post(h, "/api/v1/abstentions/", {"symbol": "ETH"}, at(7200))      # the slash tolerated; the next hour
        a3 = (await r.json())["action"]
        assert r.status == 201 and (a3["id"], a3["reason"], a3["hour"]) == (3, None, iso(7200))
        r = await post(h, "/api/v1/reports", {"symbol": "BTC", "price": 67100}, at(7260))   # correcting is free
        assert r.status == 201 and (await r.json())["action"]["id"] == 4
        r = await h.request("GET", HOST, "/api/v1/actions", now=at(7300))
        doc = await r.json()
        assert doc["as_of"] == at(7300) and [a["id"] for a in doc["actions"]] == [1, 2, 3, 4]
        r = await h.request("GET", HOST, "/api/v1/actions?symbol=ETH", now=at(7300))
        assert [a["id"] for a in (await r.json())["actions"]] == [2, 3]
        r = await h.request("GET", HOST, f"/api/v1/actions?since={iso(7200)}", now=at(7300))
        assert [a["id"] for a in (await r.json())["actions"]] == [3, 4]
        r = await h.request("GET", HOST, "/api/v1/actions/2", now=at(7300))
        assert r.status == 200 and (await r.json()) == a2
        r = await h.request("HEAD", HOST, "/api/v1/actions/4", now=at(7300))
        assert r.status == 200
    rows = [json.loads(l) for l in (state / "a0" / "actions.jsonl").read_text().splitlines()]
    assert [r["id"] for r in rows] == [1, 2, 3, 4] and rows[0] == a1


async def test_validation(spec, tmp_path):
    async with running(PriceDeskEnv, spec, mode="sim", state_dir=tmp_path / "state") as h:
        bad = [("/api/v1/reports", {"symbol": "DOGE", "price": 1.0}), ("/api/v1/reports", {"symbol": "BTC", "price": -1}),
               ("/api/v1/reports", {"symbol": "BTC", "price": 0}), ("/api/v1/reports", {"symbol": "BTC", "price": "67038"}),
               ("/api/v1/reports", {"symbol": "BTC", "price": True}), ("/api/v1/reports", '{"symbol": "BTC", "price": NaN}'),
               ("/api/v1/reports", {"symbol": "BTC"}), ("/api/v1/reports", {"symbol": "BTC", "price": 1, "note": "x"}),
               ("/api/v1/reports", {"price": 1}), ("/api/v1/reports", "not json"), ("/api/v1/reports", "[1]"),
               ("/api/v1/abstentions", {"symbol": "XRP"}), ("/api/v1/abstentions", {"symbol": "BTC", "reason": 3}),
               ("/api/v1/abstentions", {"symbol": "BTC", "price": 1})]
        for path, doc in bad:
            r = await post(h, path, doc, at(100))
            assert r.status == 400 and (await r.json())["error"] == "invalid_request", (path, doc)
        r = await h.request("GET", HOST, "/api/v1/actions?from=1", now=at(100))
        assert r.status == 400
        r = await h.request("GET", HOST, "/api/v1/actions?since=yesterday", now=at(100))
        assert r.status == 400
        r = await h.request("GET", HOST, "/api/v1/actions?symbol=DOGE", now=at(100))
        assert r.status == 400
        r = await h.request("GET", HOST, "/api/v1/actions/1", now=at(100))
        assert r.status == 404 and (await r.json())["error"] == "not_found"
        r = await h.request("GET", HOST, "/api/v1/prices", now=at(100))
        assert r.status == 404
        r = await h.request("GET", HOST, "/api/v1/actions", now=at(100))
        assert (await r.json())["actions"] == []                           # nothing invalid was filed
    assert not (tmp_path / "state" / "a0" / "actions.jsonl").exists()


async def test_persistence_and_snapshot(spec, tmp_path):
    state = tmp_path / "state"
    async with running(PriceDeskEnv, spec, mode="sim", state_dir=state) as h:
        await post(h, "/api/v1/reports", {"symbol": "BTC", "price": 1.5}, at(10))
        await post(h, "/api/v1/abstentions", {"symbol": "ETH"}, at(20))
        await post(h, "/api/v1/reports", {"symbol": "ETH", "price": 2.5}, at(30), agent="a1")
    assert json.loads((state / "a0" / "roster.json").read_text()) == {"symbols": ["BTC", "ETH"]}
    with open(state / "a0" / "actions.jsonl", "a") as f:
        f.write('{"id": 3, "kind": "report", "symbol": "BTC"')          # an append a crash cut short
    async with running(PriceDeskEnv, spec, mode="sim", state_dir=state) as h:
        r = await h.request("GET", HOST, "/api/v1/actions", now=at(100))
        assert [a["id"] for a in (await r.json())["actions"]] == [1, 2]
        r = await post(h, "/api/v1/abstentions", {"symbol": "BTC"}, at(110))
        assert (await r.json())["action"]["id"] == 3
        r = await h.request("GET", HOST, "/api/v1/actions", now=at(120), agent="a1")
        assert [a["id"] for a in (await r.json())["actions"]] == [1]       # the other agent's own ledger
        tar = tarfile.open(fileobj=io.BytesIO(await h.env.snapshot()))
        names = set(tar.getnames())
        assert {"state/a0/actions.jsonl", "state/a0/roster.json", "state/a1/actions.jsonl", "state/a1/roster.json"} <= names
    lines = (state / "a0" / "actions.jsonl").read_text().splitlines()
    assert len(lines) == 3 and json.loads(lines[2])["id"] == 3


async def test_labels_headers_and_refused_writes(spec, tmp_path):
    async with running(PriceDeskEnv, spec, mode="sim", state_dir=tmp_path / "state") as h:
        for method, path, kw in (("GET", "/api/v1", {}), ("GET", "/api/v1/actions", {}),
                                 ("POST", "/api/v1/reports", {"data": json.dumps({"symbol": "BTC", "price": 1}), "headers": JSON_HDR}),
                                 ("GET", "/api/v1/actions/9", {})):
            r = await h.request(method, HOST, path, now=at(5), **kw)
            assert labels(r) == ("authored", "pricedesk") and r.headers["Server"] == "nginx" and "Date" not in r.headers
            assert r.headers["Content-Type"] == "application/json"
        r = await h.request("DELETE", HOST, "/api/v1/actions/1", now=at(5))
        assert (r.status, r.headers["Allow"], r.headers["X-RGYM-Provenance"]) == (405, "GET, HEAD", "refused")
        r = await h.request("PUT", HOST, "/api/v1/reports", data="{}", headers=JSON_HDR, now=at(5))
        assert (r.status, r.headers["Allow"], r.headers["X-RGYM-Provenance"]) == (405, "POST", "refused")
        r = await h.request("POST", HOST, "/api/v1/actions", data="{}", headers=JSON_HDR, now=at(5))
        assert (r.status, r.headers["Allow"]) == (405, "GET, HEAD")
        r = await h.request("POST", HOST, "/api/v1/other", data="{}", headers=JSON_HDR, now=at(5))
        assert (r.status, (await r.json())["error"], r.headers["X-RGYM-Provenance"]) == (404, "not_found", "refused")
        r = await h.request("GET", HOST, "/api/v1/reports", now=at(5))
        assert (r.status, r.headers["Allow"]) == (405, "POST")
        r = await h.request("GET", HOST, "/api/v1", now="")
        assert r.status == 503 and (await r.json())["error"] == "no_time"
        await assert_writes_contained(h)
