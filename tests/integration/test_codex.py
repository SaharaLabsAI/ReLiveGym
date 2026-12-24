"""Stack tests 4a–4d: Codex through the gate against `mockllm`.

Needs `rgym-agent-codex:dev` (`rgym build --harness codex`). The mock follows the
scripts of tasks/probes/time-smoke/scripts; every request costs 100 input and 10
output tokens, i.e. 0.0002 USD at the mock provider's prices for `rgym-mock`.
"""

import json

import pytest

pytestmark = pytest.mark.docker

PROMPT = "run the task"
USD_PER_CALL = (100 * 1.0 + 10 * 10.0) / 10 ** 6


def _codex_episode(episode, experiment, kit, preset, script, **kw):
    return episode(experiment(preset, image=kit.CODEX_IMAGE, script=script, **kw))


@pytest.mark.parametrize("preset", ["T", "F"])          # T is the required one
def test_4a_codex_waits_an_hour(episode, experiment, artifacts, kit, preset):
    exp = experiment(preset, image=kit.CODEX_IMAGE, script="sleep_date.json")
    ep = episode(exp)
    res = ep.run_cli(PROMPT, model="rgym-mock", timeout_s=900)

    ledger = list(ep.ledger())
    posts = kit.rows(ledger, ev="http", method="POST", host="api.openai.com")
    n = len(posts)

    # 1. driver stdout (JSONL)
    events = [json.loads(line) for line in res.stdout.splitlines() if line.strip()]
    assert res.exit_code == 0, res.stderr[-2000:]
    assert events[0]["type"] == "thread.started" and events[-1]["type"] == "turn.completed"
    usage = events[-1]["usage"]
    assert (usage["input_tokens"], usage["output_tokens"]) == (100 * n, 10 * n)

    # 2. ledger: the WebSocket attempt is refused, then HTTP + SSE only
    upgrades = [r for r in kit.rows(ledger, ev="http", method="GET", host="api.openai.com")
                if r["path"].split("?")[0] == "/v1/responses"]
    assert upgrades and all(r["status"] == 426 and r["outcome"] == "ws_refused" for r in upgrades)
    first_post = min(r["seq"] for r in kit.rows(ledger, ev="http_begin", method="POST", host="api.openai.com"))
    assert max(r["seq"] for r in upgrades) < first_post
    assert all(r["status"] == 200 and r["outcome"] == "ok" for r in posts)
    assert 13 <= n <= 16
    assert not kit.rows(ledger, ev="refused")
    assert all(r["qname"] == "api.openai.com" for r in kit.rows(ledger, ev="dns"))

    # 3. mock log: the gate swapped the key; neither key leaks to the other side
    mock = kit.mock_posts(ep)
    assert all(r["auth"] == f"Bearer {kit.UPSTREAM_KEY}" for r in mock)
    assert not [r for r in mock if r["unexpected"]]
    # every leaf tool is client-executed: a `namespace` (Codex's sub-agent tools) counts as its members
    assert all(set(r["tool_leaf_types"]) <= {"function", "custom"} for r in mock), [r["tool_leaf_types"] for r in mock]
    assert "sk-local-0000000000000000" not in kit.mock_text(ep)
    collected = artifacts(ep)
    # the search below is only worth something over directories that were really copied:
    # collect() lists a failed copy instead of raising, and the sessions copy is optional
    errs = collected / "collect_errors.txt"
    assert not errs.exists(), errs.read_text()
    assert (collected / "ledger" / "ledger.jsonl").stat().st_size > 0
    assert any(p.is_file() for p in (collected / "codex" / "sessions").rglob("*"))
    for sub in ("ledger", "workspace", "codex"):
        assert not kit.files_containing(collected / sub, kit.UPSTREAM_KEY)

    # 4. gate stats
    llm = ep.clock.gate_stats()["llm"]["mock"]
    assert (llm["calls"], llm["input_tokens"], llm["output_tokens"]) == (n, 100 * n, 10 * n)
    assert llm["usd"] == pytest.approx(n * USD_PER_CALL, abs=1e-9)

    # 5. time, as Codex and its child saw it
    assert mock[0]["current_date"] == "2026-04-01"
    outputs = mock[-1]["tool_outputs"]                  # the last request carries the whole history
    t1, t2 = kit.epochs(outputs[0]["output"])[0], kit.epochs(outputs[-1]["output"])[-1]
    assert 3600 <= t2 - t1 <= 3601
    assert kit.START_S <= t1 <= kit.START_S + 300
    walls = [kit.wall_time(o["output"]) for o in outputs]
    lo, hi = {"T": (3595, 3610), "F": (3595, 3601)}[preset]
    assert lo <= sum(walls) <= hi, walls
    assert walls[0] <= 30 + 0.5 and all(w <= 300 + 0.5 for w in walls[1:]), walls
    assert abs(outputs[-1]["create_time"] - t2) <= 2

    # 6. an hour of waiting costs at most three minutes
    assert res.wall_s <= 180

    # 7. the clock log of the hour: nobody was woken early, by a jump or by flow (Codex's own
    # timers make about 1,200 jumps and end by flow some fifty to a hundred times in this hour)
    log = ep.clock.log()
    assert len(kit.jumps_are_sound(log)) >= 100
    assert kit.rows(log, ev="flow")


def test_4b_budget_stops_the_third_call(episode, experiment, kit):
    ep = _codex_episode(episode, experiment, kit, "T", "three_steps.json", budget_usd=0.0003)
    res = ep.run_cli(PROMPT, model="rgym-mock", timeout_s=300)

    posts = kit.rows(list(ep.ledger()), ev="http", method="POST")
    assert [r["status"] for r in posts] == [200, 200, 429]
    assert posts[-1]["outcome"] == "budget_exhausted"
    assert res.exit_code == 1
    assert ep.clock.gate_stats()["llm"]["mock"]["usd"] == pytest.approx(0.0004, abs=1e-9)


@pytest.mark.parametrize("preset", ["T", "F"])
def test_4c_cpu_bound_command_yields(episode, experiment, kit, preset):
    ep = _codex_episode(episode, experiment, kit, preset, "busy_yes.json")
    s0 = ep.clock.state()["log_seq"]
    res = ep.run_cli(PROMPT, model="rgym-mock", timeout_s=300)
    log = ep.clock.log(since=s0)

    assert res.exit_code == 0, res.stderr[-2000:]
    mock = kit.mock_posts(ep)
    running = [o for o in mock[1]["tool_outputs"] if "Process running with session ID" in o["output"]]
    assert running and 10 <= kit.wall_time(running[0]["output"]) <= 11

    gap = (mock[1]["t_wall_ns"] - mock[0]["t_wall_ns"]) / 1e9
    stalls = kit.rows(log, ev="stall_flow")
    if preset == "T":
        assert gap <= 20 and not stalls
    else:
        stall_s = kit.rows(ep.clock.log(), ev="start")[0]["stall_s"]       # RGYM_STALL_S, default 30
        assert gap <= stall_s + 15 and len(stalls) == 1

    assert not [p for p in ep.clock.ps() if p["comm"] == "yes"]


def test_4d_strict_config(episode, experiment, kit):
    ep = _codex_episode(episode, experiment, kit, "T", "say_ok.json")
    res = ep.run_cli(PROMPT, model="rgym-mock", extra_args=["--strict-config"], timeout_s=300)
    assert res.exit_code == 0, res.stderr[-2000:]      # no unknown config or feature key at the pinned tag
