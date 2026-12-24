"""The `markets` environment: five tests,
in-process through the conformance kit, on a two-market roster configuration whose store is built once by the
polymarket world's own build.py from the hand values below (written to tmp_path in the source data's layout; a
third market comes from the resolution questions and has no series). The window is 2026-03-01 to 2026-03-03
(epoch 1772323200 to 1772496000); market 1 is monitored throughout, market 2 from 2026-03-02. Seconds in this
file are offsets from the window start."""
import io
import json
import tarfile
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

import markets_env
from markets_env import MarketsEnv
from rgym.env.conformance import assert_writes_contained, running

ROOT = Path(__file__).resolve().parents[3]
TASK = ROOT / "tasks" / "relivegym" / "breakout-news"
POLYMARKET = ROOT / "worlds" / "relivegym" / "polymarket"
HOST = "markets.example"
JSON_HDR = {"Content-Type": "application/json"}
T0 = 1772323200                                           # 2026-03-01T00:00:00Z
DAY = 86400
NID, NID2 = "ab" * 32, "cd" * 32
META = {"1": ("Will X happen?", "Test", "X", "Yes if X."), "2": ("Will Y happen?", "Test", "Y", "Yes if Y.")}
WINDOWS = {"1": ("2026-03-01T00:00:00Z", "2026-03-03T00:00:00Z"), "2": ("2026-03-02T00:00:00Z", "2026-03-03T00:00:00Z")}
ROSTER = {                                                # what the watchlist serves: the store's metadata joined with the windows
    "roster": "t2",
    "window": {"start": "2026-03-01T00:00:00Z", "end": "2026-03-03T00:00:00Z"},
    "markets": [{"market_id": mid, "question": q, "category": c, "event_title": e, "description": d, "grid_minutes": 1,
                 "monitor_from": WINDOWS[mid][0], "monitor_until": WINDOWS[mid][1]} for mid, (q, c, e, d) in META.items()]}
PRICES = {"1": [[T0 - 3600, 0.2], [T0 + 60, 0.25], [T0 + 120, 0.2], [T0 + 300, 0.3], [T0 + 540, 0.28], [T0 + 600, 0.31],
                [T0 + 2 * DAY, 0.4], [T0 + 2 * DAY + 60, 0.5]],   # the last point lies after the window end: in the store, never served
          "2": [[T0 + DAY, 0.5], [T0 + DAY + 3600, 0.55]]}


def at(s: int) -> str:
    """now as the gate renders X-RGYM-Now, s seconds into the window."""
    return datetime.fromtimestamp(T0 + s, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def iso(s: int) -> str:
    """A price-API time, s seconds into the window."""
    return datetime.fromtimestamp(T0 + s, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def config(roster: str, ids: list[str]) -> dict:
    """A roster configuration file's document: ids and windows only."""
    return {"roster": roster, "window": ROSTER["window"],
            "markets": [{"market_id": mid, "monitor_from": WINDOWS.get(mid, WINDOWS["1"])[0],
                         "monitor_until": WINDOWS.get(mid, WINDOWS["1"])[1]} for mid in ids]}


@pytest.fixture(scope="module")
def store(tmp_path_factory, store_builder) -> Path:
    """The hand values as source data files, built into a store by the world's build.py."""
    src = tmp_path_factory.mktemp("source")
    built = src / "tasks/breakout_news_pm/data/built"
    (built / "prices").mkdir(parents=True)
    with (built / "markets.jsonl").open("w") as f:
        for mid, (q, c, e, d) in META.items():
            f.write(json.dumps({"market_id": mid, "question": q, "category": c, "event_title": e, "volume": 1.0,
                                "start_date": "2025-12-01T00:00:00Z", "end_date": "2026-12-31T00:00:00Z",
                                "closed_time": None, "description": d, "grid_minutes": 1}) + "\n")
    for mid, pts in PRICES.items():
        (built / "prices" / f"{mid}.json").write_text(json.dumps({"grid_hours": 1 / 60, "points": pts}))
    (src / "tasks/forecast_portfolio/data/built").mkdir(parents=True)
    (src / "tasks/forecast_portfolio/data/built/questions.jsonl").write_text("")
    (src / "tasks/resolution_detect/data/built").mkdir(parents=True)
    (src / "tasks/resolution_detect/data/built/questions.jsonl").write_text(json.dumps({
        "question_id": "3", "agent": {"question": "Will Z happen?", "description": "Yes if Z.", "outcomes": ["Yes", "No"],
                                      "open_date": "2025-12-01T00:00:00Z", "scheduled_end": "2026-12-31T00:00:00Z"},
        "scorer": {}}) + "\n")
    return store_builder(src, tmp_path_factory.mktemp("store"))


@pytest.fixture
def spec(tmp_path, store) -> dict:
    rosters = tmp_path / "rosters"
    rosters.mkdir()
    (rosters / "t2.json").write_text(json.dumps(config("t2", ["1", "2"]), indent=1))
    spec = yaml.safe_load((Path(markets_env.__file__).parent / "env.yaml").read_text())
    spec["config"].update({"roster": "t2", "rosters_dir": str(rosters), "store": str(store)})
    return spec


async def get(h, path, **kw):
    r = await h.request("GET", HOST, path, **kw)
    return r.status, await r.json()


async def post(h, body, **kw):
    data = body if isinstance(body, (bytes, str)) else json.dumps(body)
    r = await h.request("POST", HOST, "/api/v1/alerts", data=data, headers=JSON_HDR, **kw)
    return r.status, await r.json()


def prices(start: int, end: int, grid: int | None = None) -> str:
    return f"/api/v1/markets/1/prices?start={iso(start)}&end={iso(end)}" + \
        (f"&grid_minutes={grid}" if grid is not None else "")


async def test_prices_clamp_level_grid_and_window_end(spec, tmp_path):
    async with running(MarketsEnv, spec, mode="sim", state_dir=tmp_path / "state") as h:
        # 15 minutes in: visible to minute 5 whatever `end` asks; the level is the point before the window
        s, out = await get(h, prices(0, 3600), now=at(900))
        assert s == 200 and (out["market_id"], out["grid_minutes"], out["sparse"]) == ("1", 1, "changes")
        assert out["level_at_start"] == 0.2 and out["visible_until"] == iso(300)
        assert out["changes"] == {"time": [iso(60), iso(120), iso(300)], "p": [0.25, 0.2, 0.3]}
        # start between points: the level is forward-filled; `end` clips when it is the earlier bound
        s, out = await get(h, prices(200, 560), now=at(1800))
        assert out["level_at_start"] == 0.2 and out["visible_until"] == iso(560)
        assert out["changes"] == {"time": [iso(300), iso(540)], "p": [0.3, 0.28]}
        # grid_minutes=5: the last change per bucket anchored at start; a bucket ending at the running level collapses
        s, out = await get(h, prices(0, 3600, 5), now=at(1800))
        assert out["grid_minutes"] == 5 and out["visible_until"] == iso(1200)
        assert out["changes"] == {"time": [iso(540), iso(600)], "p": [0.28, 0.31]}
        # now far past the window end: the store holds a later point, the environment clips at the window end
        s, out = await get(h, prices(2 * DAY - 800, 4 * DAY), now=at(5 * DAY))
        assert out["changes"] == {"time": [iso(2 * DAY)], "p": [0.4]} and out["visible_until"] == iso(2 * DAY)
        assert out["level_at_start"] == 0.31
        # nothing visible yet
        s, out = await get(h, prices(0, 3600), now=at(300))
        assert (out["level_at_start"], out["visible_until"], out["changes"]) == (None, None, {"time": [], "p": []})
        # a point exactly at start is the level, not a change; an empty range at the clamp keeps its level
        s, out = await get(h, prices(60, 600), now=at(900))
        assert out["level_at_start"] == 0.25 and out["changes"] == {"time": [iso(120), iso(300)], "p": [0.2, 0.3]}
        s, out = await get(h, prices(300, 3600), now=at(900))
        assert (out["level_at_start"], out["visible_until"], out["changes"]) == (0.3, iso(300), {"time": [], "p": []})
        # bad requests
        bad = [prices(600, 0), f"/api/v1/markets/1/prices?end={iso(600)}", f"/api/v1/markets/1/prices?start=x&end={iso(600)}",
               prices(0, 600, 0), prices(0, 600) + "&grid_minutes=1.5", prices(0, 600) + "&limit=3"]
        for path in bad:
            s, out = await get(h, path, now=at(900))
            assert (s, out["error"]) == (400, "invalid_request"), path
        assert (await get(h, "/api/v1/markets/9/prices?start=2026-03-01&end=2026-03-02", now=at(900)))[0] == 404
        # the watchlist and one market: the roster's entries, metadata from the store, in the configuration's order
        s, wl = await get(h, "/api/v1/watchlist", now=at(0))
        assert s == 200 and wl["as_of"] == at(0) and wl["markets"] == ROSTER["markets"]
        assert (await get(h, "/api/v1/markets/2", now=at(0))) == (200, ROSTER["markets"][1])
        assert (await get(h, "/api/v1/markets/9", now=at(0)))[0] == 404
    # a roster market the store does not hold, or holds without a price series, is refused at start-up
    rosters = Path(spec["config"]["rosters_dir"])
    for name, ids, reason in (("t9", ["1", "9"], "not in the polymarket store: 9"),
                              ("t3", ["3", "1"], "no price series in the polymarket store: 3")):
        (rosters / f"{name}.json").write_text(json.dumps(config(name, ids)))
        with pytest.raises(ValueError, match=reason):
            async with running(MarketsEnv, dict(spec, config={**spec["config"], "roster": name}), mode="sim",
                               state_dir=tmp_path / name):
                pass


async def test_desk_rules(spec, tmp_path):
    async with running(MarketsEnv, spec, mode="sim", state_dir=tmp_path / "state") as h:
        now1 = at(43200)
        s, out = await post(h, {"market_id": "1", "news_id": NID, "direction": "up"}, now=now1)
        a1 = out["alert"]
        assert s == 201 and a1 == {"id": 1, "market_id": "1", "news_id": NID, "direction": "up", "filed_at": now1,
                                   "claim_until": at(43200 + DAY)}
        # one standing claim per market, until claim_until exactly
        claim = {"market_id": "1", "news_id": NID2, "direction": "down"}
        for now in (at(43200 + 3600), at(43200 + DAY - 1)):
            s, out = await post(h, claim, now=now)
            assert (s, out["error"], out["alert"]) == (409, "pending_claim", a1)
        s, out = await post(h, claim, now=a1["claim_until"])
        assert s == 201 and out["alert"]["id"] == 2 and out["alert"]["filed_at"] == a1["claim_until"]
        # off the roster; outside the window (inclusive at its start)
        s, out = await post(h, dict(claim, market_id="9"), now=now1)
        assert (s, out["error"]) == (404, "not_found")
        s, out = await post(h, dict(claim, market_id="2"), now=now1)
        assert (s, out["error"]) == (409, "not_monitored")
        s, out = await post(h, dict(claim, market_id="2"), now=at(DAY))
        assert s == 201 and out["alert"]["id"] == 3
        # what the desk can see, it validates
        ok = {"market_id": "1", "news_id": NID, "direction": "up"}
        bad = [dict(ok, direction="sideways"), dict(ok, news_id="abc"), dict(ok, news_id=NID.upper()), dict(ok, note="x"),
               dict(ok, news_id=NID + "\n"), {"market_id": "1", "news_id": NID}, dict(ok, market_id=1), [ok], b"{"]
        for body in bad:
            s, out = await post(h, body, now=now1)
            assert (s, out["error"]) == (400, "invalid_request"), body
        # the listing's status moves with now: pending until claim_until, closed from that second
        s, out = await get(h, "/api/v1/alerts", now=at(43200 + DAY + 10))
        assert s == 200 and out["as_of"] == at(43200 + DAY + 10)
        assert [(a["id"], a["status"]) for a in out["alerts"]] == [(1, "closed"), (2, "pending"), (3, "pending")]
        s, out = await get(h, "/api/v1/alerts/1", now=at(43200 + DAY - 1))
        assert (s, out["status"], out["news_id"]) == (200, "pending", NID)
        assert (await get(h, "/api/v1/alerts/1", now=a1["claim_until"]))[1]["status"] == "closed"
        assert (await get(h, "/api/v1/alerts/4", now=now1))[0] == 404
        # the window's last second still takes an alert (alert 3's claim lapses at that same second); a second later not
        s, out = await post(h, dict(claim, market_id="2"), now=at(2 * DAY))
        assert s == 201 and out["alert"]["id"] == 4
        assert (await post(h, dict(claim, market_id="2"), now=at(2 * DAY + 1)))[1]["error"] == "not_monitored"


async def test_persistence_restart_and_snapshot(spec, tmp_path):
    state = tmp_path / "state"
    later = at(DAY + 3600)
    async with running(MarketsEnv, spec, mode="sim", state_dir=state) as h:
        # the run's agent has its roster.json from start-up, before any request (the grader needs it): the effective
        # roster, metadata from the store, as the watchlist serves it
        assert json.loads((state / "a0" / "roster.json").read_text()) == ROSTER
        assert (await post(h, {"market_id": "1", "news_id": NID, "direction": "up"}, now=at(3600)))[0] == 201
        assert (await post(h, {"market_id": "2", "news_id": NID, "direction": "down"}, now=later))[0] == 201
        _, listing = await get(h, "/api/v1/alerts", now=later)
    assert json.loads((state / "a0" / "roster.json").read_text()) == ROSTER
    assert len((state / "a0" / "alerts.jsonl").read_text().splitlines()) == 2
    with open(state / "a0" / "alerts.jsonl", "a") as f:                               # an append a crash cut short
        f.write('{"id":3,"market_id":"1","news_id":"cd')
    async with running(MarketsEnv, spec, mode="sim", state_dir=state) as h:          # restarted on the same state
        assert [a["id"] for a in h.env.alerts["a0"]] == [1, 2]                         # rebuilt at start-up
        assert (state / "a0" / "alerts.jsonl").read_bytes().endswith(b"}\n")           # the torn line is gone
        assert (await get(h, "/api/v1/alerts", now=later)) == (200, listing)
        s, out = await post(h, {"market_id": "1", "news_id": NID2, "direction": "down"}, now=at(7200))
        assert (s, out["error"], out["alert"]["id"]) == (409, "pending_claim", 1)      # the standing claim survived
        s, out = await post(h, {"market_id": "1", "news_id": NID2, "direction": "down"}, now=at(DAY + 3600))
        assert s == 201 and out["alert"]["id"] == 3
        r = await h.client.get("/rgym/snapshot")
        assert r.status == 200 and r.content_type == "application/x-tar"
        with tarfile.open(fileobj=io.BytesIO(await r.read())) as tar:
            lines = tar.extractfile("state/a0/alerts.jsonl").read().decode().splitlines()
            roster = tar.extractfile("state/a0/roster.json").read()
        rows = [{k: v for k, v in a.items() if k != "status"} for a in listing["alerts"]] + [out["alert"]]
        assert [json.loads(x) for x in lines] == rows and json.loads(roster) == ROSTER
        assert set(rows[0]) == {"id", "market_id", "news_id", "direction", "filed_at", "claim_until"}


async def test_labels_headers_and_refused_writes(spec, tmp_path):
    # a world-level always-refused body on the desk's own path, as the task world declares for JSON-RPC
    spec["writes"]["signatures"].append({"kind": "write", "method": "POST", "path": "/api/v1/alerts",
                                         "jsonrpc": ["eth_sendRawTransaction"], "always_refuse": True})
    async with running(MarketsEnv, spec, mode="sim", state_dir=tmp_path / "state") as h:
        labels = lambda r: (r.headers["X-RGYM-Provenance"], r.headers["X-RGYM-Source"], r.headers["X-RGYM-Rule"])
        r = await h.request("GET", HOST, prices(0, 600), now=at(900))
        assert r.status == 200 and labels(r) == ("archive", "polymarket", "markets:delay")
        assert r.headers["Server"] == "nginx" and "Date" not in r.headers and r.content_type == "application/json"
        for path, status in (("/api/v1/watchlist", 200), ("/api/v1/markets/1", 200), ("/api/v1/markets/9", 404)):
            r = await h.request("GET", HOST, path, now=at(900))
            assert (r.status, labels(r)) == (status, ("archive", "polymarket", "markets:delay")), path
        r = await h.request("HEAD", HOST, "/api/v1/watchlist", now=at(900))               # HEAD as GET, no body
        assert (r.status, await r.read(), labels(r)) == (200, b"", ("archive", "polymarket", "markets:delay"))
        r = await h.request("POST", HOST, "/api/v1/alerts", now=at(900), headers=JSON_HDR,
                            data=json.dumps({"market_id": "1", "news_id": NID, "direction": "up"}))
        assert r.status == 201 and labels(r) == ("authored", "markets", "markets:0") and "Date" not in r.headers
        r = await h.request("POST", HOST, "/api/v1/alerts/", now=at(900), headers=JSON_HDR,  # the slash form: the desk too
                            data=json.dumps({"market_id": "2", "news_id": NID, "direction": "up"}))
        assert (r.status, labels(r), (await r.json())["error"]) == (409, ("authored", "markets", "markets:1"), "not_monitored")
        for path in ("/api/v1/alerts", "/api/v1/alerts/1", "/api/v1"):
            r = await h.request("GET", HOST, path, now=at(900))
            assert r.status == 200 and labels(r)[:2] == ("authored", "markets"), path
        info = await r.json()
        assert (info["visibility"]["price_delay_minutes"], info["desk"]["claim_window_hours"]) == (10, 24)
        # writes elsewhere: the runtime refuses them (generic classifier); answered in the API's own shape
        for method, path, status in (("POST", "/api/v1/watchlist", 405), ("DELETE", "/api/v1/alerts/1", 405),
                                     ("PUT", "/api/v1/markets/1", 405), ("POST", "/api/v1/nope", 404)):
            r = await h.request(method, HOST, path, data=b"{}", headers=JSON_HDR, now=at(900))
            assert (r.status, r.headers["X-RGYM-Provenance"], r.headers["X-RGYM-Decision"]) == (status, "refused", "refuse"), path
            assert (await r.json())["error"] == ("not_found" if status == 404 else "method_not_allowed")
            assert method not in r.headers.get("Allow", "")
        assert r.headers["Server"] == "nginx"
        r = await h.request("POST", HOST, "/api/v1/alerts", headers=JSON_HDR, now=at(900),   # the body a signature always refuses
                            data=json.dumps({"jsonrpc": "2.0", "method": "eth_sendRawTransaction", "params": [], "id": 1}))
        assert (r.status, r.headers["X-RGYM-Provenance"], (await r.json())["error"]) == (403, "refused", "forbidden")
        r = await h.client.get("/api/v1/watchlist", headers={"Host": HOST, "X-RGYM-Request": "r-no-time"})   # no X-RGYM-Now
        assert (r.status, (await r.json())["error"]) == (503, "no_time")
        r = await h.client.get("/rgym/health")
        assert await r.json() == {"ok": True, "env": "markets", "mode": "sim"}
        await assert_writes_contained(h)
        assert h.egress.requests == [] and not h.egress.violations
    async with running(MarketsEnv, spec, mode="real", state_dir=tmp_path / "real") as h:   # no real behaviour: the runtime's refusal
        r = await h.request("GET", HOST, "/api/v1/watchlist", now=at(900))
        assert (r.status, r.headers["X-RGYM-Provenance"], r.content_type) == (403, "refused", "text/plain")
