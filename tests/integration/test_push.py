"""Server push under simulated time, end to end (tests 1-5).

The push probe (fixtures/push_probe/push, an environment added to the smoke task, on the harness image) pushes
numbered frames at the virtual times its client asks for, through the runtime's stream helper and timers. The
client (fixtures/push_probe/push_client.py, python3 in the agent container) prints each frame's due time and its
arrival on the container's own clock.

    pytest -m docker tests/integration/test_push.py         # a linux/arm64 Docker host, images built (`rgym build`)
    pytest -m docker -s tests/integration/test_push.py -k burst   # test 3 alone, printing its PUSH_COST line
"""

import json
from datetime import timedelta
from pathlib import Path

import pytest

pytestmark = pytest.mark.docker

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "push_probe"
PROBE_ENV = FIXTURE / "push"                   # an environment's directory is named as the environment
CLIENT = (FIXTURE / "push_client.py").read_text()
NS = 10 ** 9


def _experiment(experiment, kit, preset: str = "T", *, hours: float | None = None) -> dict:
    exp = experiment(preset)
    exp.world["environments"]["push"] = {"use": str(PROBE_ENV)}
    if hours is not None:
        exp["window"]["end"] = (kit.START + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return exp


def _client(kit, ep, args: dict, *, before: str = "", after: str = "", timeout_s: float = 600.0):
    """Run the client in `main` with `args`; -> (ExecResult, the exec's clock log)."""
    script = (f"cat > /tmp/push_client.py <<'PYEOF'\n{CLIENT}\nPYEOF\n{before}"
              f"python3 /tmp/push_client.py '{json.dumps(args)}'\n{after}")
    res, log = kit.run(ep, script, timeout_s=timeout_s)
    assert res.exit_code == 0, res.stderr
    return res, log


def _scheduled(stdout: str) -> tuple[int, int, int]:
    first, env_now, t_ack = (int(x) for x in next(ln for ln in stdout.splitlines() if ln.startswith("SCHEDULED ")).split()[1:])
    return first, env_now, t_ack


def _arrivals(stdout: str) -> list[tuple[int, int, int]]:
    """(seq, due_ns, arrival_ns) of every frame, in arrival order."""
    return [tuple(int(x) for x in ln.split()[1:]) for ln in stdout.splitlines() if ln.startswith("ARRIVE ")]


# ---- test 1: exact arrival -----------------------------------------------------------------------

def test_frames_arrive_at_their_virtual_time_and_never_before(episode, experiment, kit):
    ep = episode(_experiment(experiment, kit))
    res, log = _client(kit, ep, {"mode": "read", "schedule": {"first_s": 30, "every_s": 300, "count": 6},
                                 "expect": 6},
                       before="( while :; do sleep 600; done ) &\nsleeper=$!\n", after="kill $sleeper\n")
    first, _, _ = _scheduled(res.stdout)
    arr = _arrivals(res.stdout)
    assert [seq for seq, _, _ in arr] == list(range(6))
    assert [due for _, due, _ in arr] == [first + k * 300 * NS for k in range(6)]
    for _, due, t in arr:
        assert t >= due, "a frame arrived before its time"
        assert t - due < NS
    jumps = kit.jumps_are_sound(log)
    assert sum(1 for j in jumps if j["target"] == "env") >= 6
    assert len(kit.rows(log, ev="hold", name="env-push", cause="env_deadline")) >= 6
    assert kit.rows(log, ev="env_hold_timeout") == []


# ---- test 2: subscribe, then sleep ----------------------------------------------------------------

def test_an_event_due_right_after_a_subscribe_arrives_while_the_client_sleeps(episode, experiment, kit):
    ep = episode(_experiment(experiment, kit))
    res, _ = _client(kit, ep, {"mode": "sub-sleep", "schedule": {"first_s": 1, "count": 1}, "expect": 1,
                               "sleep_s": 600})
    first, env_now, _ = _scheduled(res.stdout)
    ((seq, due, t),) = _arrivals(res.stdout)
    assert first - env_now == NS and due == first
    assert due <= t < due + NS                     # at its time, not at the end of the 600 s sleep


# ---- test 3: burst and cost -----------------------------------------------------------------------

def test_a_burst_arrives_together_and_a_day_of_instants_costs_little_wall_time(episode, experiment, kit):
    ep = episode(_experiment(experiment, kit, hours=26))
    res, _ = _client(kit, ep, {"mode": "read", "schedule": {"first_s": 10, "count": 1, "burst": 1000},
                               "expect": 1000})
    arr = _arrivals(res.stdout)
    assert len(arr) == 1000 and {due for _, due, _ in arr} == {arr[0][1]}
    times = [t for _, _, t in arr]
    assert min(times) >= arr[0][1] and max(times) - arr[0][1] < NS

    res, log = _client(kit, ep, {"mode": "read", "schedule": {"first_s": 60, "every_s": 60, "count": 1440},
                                 "expect": 1440}, timeout_s=1800)
    arr = _arrivals(res.stdout)
    assert len(arr) == 1440 and all(t >= due for _, due, t in arr)
    assert len(kit.rows(log, ev="hold", name="env-push")) >= 1440
    # the measured figure (run with -s, or read it from the captured output)
    print(f"PUSH_COST instants=1440 wall_s={res.wall_s:.1f} ms_per_instant={res.wall_s / 1440 * 1000:.1f}")
    # expected: about 15 ms of wall time per instant (1,440 instants: ~22 s); a generous bound
    assert res.wall_s < 240, f"24 h of 1-minute pushes took {res.wall_s:.0f} s of wall time"


# ---- test 4: stuck parties ------------------------------------------------------------------------

def test_a_client_that_never_reads_and_an_environment_that_never_releases_do_not_stop_time(episode, experiment, kit):
    ep = episode(_experiment(experiment, kit))
    # a client that never reads: 64 MB at one instant fill every buffer; the gate drops the agent once a write
    # has blocked for its limit (2 s), the environment drops it as a slow consumer, or the gate cannot confirm;
    # whichever comes first, the clock is released and the client's sleep ends by a jump
    res, log = _client(kit, ep, {"mode": "noread", "schedule": {"first_s": 10, "count": 1, "burst": 4000,
                                                                "size": 16384}, "sleep_s": 300})
    assert "SLEPT" in res.stdout and res.wall_s < 60
    ledger = list(ep.ledger())
    slow = kit.rows(ledger, ev="stream_slow_consumer", env="push")
    unconfirmed = kit.rows(ledger, ev="stream_unconfirmed", env="push")
    dropped = [r for r in kit.rows(ledger, ev="ws_close", env="push") if r.get("code") == 1006]
    assert slow or unconfirmed or dropped, "neither the gate's limit nor a slow-consumer drop was logged"

    # an environment that never releases: its callback blocks 30 wall seconds; the clock drops the hold at 5 s.
    # Counted from here: the first half may have cost a lease of its own, which is not what this half tests
    before = ep.clock.state()["env_hold_timeouts"]
    res, log = _client(kit, ep, {"mode": "stall", "stall": {"at_s": 60, "hold_s": 30}, "sleep_s": 120})
    assert "SLEPT" in res.stdout and res.wall_s < 25
    (row,) = kit.rows(log, ev="env_hold_timeout", env="push")
    assert 5000 <= row["held_ms"] < 10000
    assert ep.clock.state()["env_hold_timeouts"] - before == 1


# ---- test 5: real mode ----------------------------------------------------------------------------

def test_real_mode_pushes_on_the_wall_clock(episode, experiment, kit):
    ep = episode(_experiment(experiment, kit, "R"))
    res, _ = _client(kit, ep, {"mode": "read", "schedule": {"first_s": 1, "every_s": 1, "count": 3}, "expect": 3},
                     timeout_s=60)
    arr = _arrivals(res.stdout)
    assert len(arr) == 3
    for _, due, t in arr:
        assert due <= t < due + NS
    assert 2 <= res.wall_s < 20
