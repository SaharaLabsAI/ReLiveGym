"""Spend totals at a ledger position and their carry into a fork:
``GET /meters``, the carry file, the ledger's
``fork`` row and the rebuild from it."""
import json

import pytest
import yaml

from rgym.gate import __main__ as gate_main
from rgym.gate import carry

START_NS = 1_775_034_000 * 1_000_000_000          # conftest.START_NS: 2026-04-01T09:00:00Z
DAY = 86_400 * 10**9
TODAY = START_NS // DAY
LLM = {"budget_usd": 0.001, "budget_usd_per_day": 0.0005}
CREDS = [{"host": "*.echo.example", "header": "X-Subscription-Token", "key_env": "RGYM_TEST_UPSTREAM_KEY",
          "usd_per_request": 0.4}]
ENVS = {"echo": {"credentials": CREDS, "budget_usd": 5.0}}
PARENT = {"episode": "parent-001", "checkpoint": "ck-0003", "t_ns": START_NS}


def _route(usd: float, usd_day: float, day: int | None, calls: int = 7) -> dict:
    return {"calls": calls, "input_tokens": 100 * calls, "cached_input_tokens": 0, "output_tokens": 10 * calls,
            "usd": usd, "unpriced_calls": 0, "day": day, "usd_day": usd_day}


def _write_carry(restore, meters, **over) -> None:
    """The carry as the driver writes it at a fork: the stored ``meters`` of a checkpoint, through JSON."""
    (restore / "gate").mkdir(parents=True, exist_ok=True)
    doc = {"version": 1, "parent": PARENT, "meters": meters, **over}
    (restore / "gate" / "carry.json").write_text(json.dumps(doc, indent=2) + "\n")


async def test_meters_carried_into_a_fork_come_back_as_the_same_meters(make_gate, tmp_path):
    parent = await make_gate(llm=LLM, envs=ENVS)
    for _ in range(2):
        async with await parent.llm_post() as r:
            assert r.status == 200 and await r.read()
    target = f"http://api.echo.example:{parent.up.port}"
    assert [(await parent.egress("GET", "/plain", target))[0] for _ in range(3)] == [200, 200, 200]
    await parent.settle(lambda: len(parent.rows("http")) == 5)
    taken = await parent.control("GET", "/meters")
    meters = taken["meters"]
    assert taken["seq"] == parent.gate.ledger.seq == len(parent.rows())         # the position they belong to
    assert (meters["routes"]["openai"]["calls"], meters["routes"]["openai"]["day"]) == (2, TODAY)
    assert meters["routes"]["openai"]["usd"] == meters["routes"]["openai"]["usd_day"] == pytest.approx(0.0004)
    assert meters["environments"] == {"echo": {"requests": 3, "usd": pytest.approx(1.2), "unpriced": 0}}

    restore = tmp_path / "restore"
    _write_carry(restore, meters)
    fork = await make_gate(llm=LLM, envs=ENVS, gate_kw={"restore_dir": restore})
    first, start = fork.rows()
    assert (first["seq"], first["ev"], first["parent"], first["meters"]) == (1, "fork", PARENT, meters)
    assert (start["ev"], start["budgets"]["openai"]) == ("gate_start", {
        "calls": 2, "usd": meters["routes"]["openai"]["usd"], "usd_day": meters["routes"]["openai"]["usd_day"]})
    assert (await fork.control("GET", "/meters"))["meters"] == meters           # the round trip: the same numbers

    # spend, the day's spend and budget exhaustion go on from the parent's values
    async with await fork.llm_post() as r:                      # 0.0004 + 0.0002 > 0.0005 a day: one more call
        assert r.status == 200 and await r.read()
    async with await fork.llm_post() as r:
        assert r.status == 429
    await fork.settle(lambda: len(fork.rows("http")) == 2)
    ok, refused = fork.rows("http")
    assert ok["llm"]["usd_cum"] == pytest.approx(0.0006) and refused["detail"] == "budget_usd_per_day"
    assert (await fork.egress("GET", "/plain", f"http://api.echo.example:{fork.up.port}"))[0] == 200
    await fork.settle(lambda: len(fork.rows("http")) == 3)
    before = (await fork.control("GET", "/meters"))["meters"]
    assert (before["routes"]["openai"]["calls"], before["environments"]["echo"]["requests"]) == (3, 4)
    await fork.gate.close()

    # a restart of the fork's gate: the row is the record, the later rows are folded in over it, the file is
    # not taken again
    again = await make_gate(reuse=fork, llm=LLM, envs=ENVS, gate_kw={"restore_dir": restore})
    assert [r["ev"] for r in again.rows()].count("fork") == 1
    assert (await again.control("GET", "/meters"))["meters"] == before


async def test_the_days_spend_is_carried_into_its_own_day_only(make_gate, tmp_path):
    per_day = {"budget_usd": None, "budget_usd_per_day": 0.0005}
    # names this gate does not have are ignored
    meters = {"version": 1, "routes": {"openai": _route(0.0014, 0.0004, TODAY), "ghost": _route(9.0, 9.0, TODAY)},
              "environments": {"nowhere": {"requests": 1, "usd": 0.5, "unpriced": 0}}}
    restore = tmp_path / "restore"
    _write_carry(restore, meters)
    fork = await make_gate(llm=per_day, gate_kw={"restore_dir": restore})
    stats = (await fork.control("GET", "/stats"))["llm"]["openai"]
    assert (stats["calls"], stats["usd"], stats["usd_day"]) == (7, 0.0014, 0.0004)      # the same day: it goes on
    assert (await fork.control("GET", "/meters"))["meters"] == {
        "version": 1, "routes": {"openai": meters["routes"]["openai"]}, "environments": {}}
    await fork.gate.close()

    fork.clock.v += DAY                                         # the gate starts again on a later day
    later = await make_gate(reuse=fork, llm=per_day, gate_kw={"restore_dir": restore})
    stats = (await later.control("GET", "/stats"))["llm"]["openai"]
    assert (stats["calls"], stats["usd"], stats["usd_day"]) == (7, 0.0014, 0)           # that day starts at zero
    async with await later.llm_post() as r:
        assert r.status == 200 and await r.read()

    # a fork whose first start is already on another day than the carried one
    stale = tmp_path / "stale"
    _write_carry(stale, {"version": 1, "routes": {"openai": _route(0.0014, 0.0005, TODAY - 1)}, "environments": {}})
    other = await make_gate(llm=per_day, gate_kw={"restore_dir": stale})
    route = (await other.control("GET", "/meters"))["meters"]["routes"]["openai"]
    assert (route["usd"], route["usd_day"], route["day"]) == (0.0014, 0.0, None)
    async with await other.llm_post() as r:                     # yesterday's exhausted day budget does not hold it
        assert r.status == 200 and await r.read()


async def test_a_carry_is_ignored_once_the_ledger_has_rows_and_unnamed_counters_start_at_zero(make_gate, tmp_path):
    h = await make_gate()                                       # an ordinary episode: no restore file
    async with await h.llm_post() as r:
        assert r.status == 200 and await r.read()
    await h.settle(lambda: h.rows("http"))
    assert h.rows()[0]["ev"] == "gate_start"
    await h.gate.close()
    restore = tmp_path / "restore"
    _write_carry(restore, {"version": 1, "routes": {"openai": _route(4.0, 4.0, TODAY)}, "environments": {}})
    again = await make_gate(reuse=h, gate_kw={"restore_dir": restore})
    stats = (await again.control("GET", "/stats"))["llm"]["openai"]
    assert again.rows("fork") == [] and (stats["calls"], stats["usd"]) == (1, pytest.approx(0.0002))

    empty = tmp_path / "empty"                                  # a carry that names none of this gate's counters
    _write_carry(empty, {"version": 1, "routes": {}, "environments": {}})
    fresh = await make_gate(envs=ENVS, gate_kw={"restore_dir": empty})
    assert [r["ev"] for r in fresh.rows()] == ["fork", "gate_start"]
    stats = await fresh.control("GET", "/stats")
    assert (stats["llm"]["openai"]["calls"], stats["llm"]["openai"]["usd"]) == (0, 0)
    assert stats["metered"]["echo"] == {"requests": 0, "usd": 0, "budget_usd": 5.0}
    nothing = await make_gate(gate_kw={"restore_dir": tmp_path / "not-there"})         # no directory: as ever
    assert nothing.rows()[0]["ev"] == "gate_start" and carry.load(tmp_path / "not-there") is None


def test_an_unusable_carry_stops_the_gate_with_status_2(tmp_path, monkeypatch, capsys):
    class Page:
        def now(self):
            return 1_000_000_000, START_NS

        def close(self):
            pass

    async def open_page(_path):
        return Page()

    cfg = {
        "version": 2, "episode": "unit-carry", "agent": "a0", "mode": "sim",
        "listen": {"agent_ip": "127.0.0.1", "control_ip": "127.0.0.1", "control_port": 0, "dns_port": 0,
                   "agent_ports": [1], "plain_ports": [1], "world_ip": "127.0.0.1", "egress_port": 0},
        "dns": {"answer_ipv4": "127.0.0.1", "ttl": 60}, "page": str(tmp_path / "now"),
        "clock_url": "http://127.0.0.1:9", "trust_dir": str(tmp_path / "trust"), "ca_dir": str(tmp_path / "ca"),
        "leaf_dir": str(tmp_path / "leaf"), "ledger_dir": str(tmp_path / "ledger"),
        "default_server_header": "nginx", "limits": {},
        "routes": [{"id": "openai", "hosts": ["api.openai.com"], "server_header": "cloudflare", "kind": "llm",
                    "target": "http://127.0.0.1:9", "key_env": "RGYM_TEST_MAIN_KEY"}],
        "environments": [{"name": "web", "target": "http://127.0.0.1:9", "ip": "127.0.0.1", "default": True}],
    }
    (tmp_path / "gate.yaml").write_text(yaml.safe_dump(cfg))
    restore = tmp_path / "restore"
    monkeypatch.setattr(gate_main, "_open_page", open_page)
    monkeypatch.setattr(gate_main.logging, "basicConfig", lambda **kw: None)    # no handler on the captured stderr
    monkeypatch.setenv("RGYM_GATE_CONFIG", str(tmp_path / "gate.yaml"))
    monkeypatch.setenv("RGYM_TEST_MAIN_KEY", "sk-main-test")
    monkeypatch.setenv("RGYM_RESTORE_DIR", str(restore))
    monkeypatch.setenv("RGYM_GATE_KEYS_SOCKET", str(tmp_path / "keys.sock"))
    good = {"version": 1, "routes": {"openai": _route(0.5, 0.1, TODAY)}, "environments": {}}
    bad_route = {**good, "routes": {"openai": {**_route(0.5, 0.1, TODAY), "usd": float("nan")}}}
    for write in (lambda: (restore / "gate" / "carry.json").write_text("{not json"),
                  lambda: _write_carry(restore, good, version=2),               # a version this gate does not know
                  lambda: _write_carry(restore, {**good, "version": 9}),
                  lambda: _write_carry(restore, bad_route),                     # NaN would never exhaust a budget
                  lambda: _write_carry(restore, good, parent={"episode": "parent-001"})):
        (restore / "gate").mkdir(parents=True, exist_ok=True)
        write()
        assert gate_main.main() == 2
        err = capsys.readouterr().err
        assert "carry.json" in err and err.count("\n") == 1      # one line, and it names the file
        assert (tmp_path / "ledger" / "ledger.jsonl").read_text() == ""         # nothing was started on it
    with pytest.raises(carry.CarryError):                       # the same check guards a fork row read back
        carry.check_meters({"version": 1, "routes": {"openai": {"calls": -1}}, "environments": {}})
