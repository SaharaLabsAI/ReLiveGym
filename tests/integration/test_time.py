"""Stack tests 3a, 3a-cron, 3b, 3c, 3g: waits, timers and holds on the virtual clock.

All times asserted here are read inside the container (`date -u +%s.%N`)
or come from the clock log; `wall_s` is the driver's wall time of the exec.
"""

import time
from datetime import datetime, timezone

import pytest

pytestmark = pytest.mark.docker

HOUR_SLEEPS = {
    "bash": "sleep 3600",
    "python": "python3 -c 'import time; time.sleep(3600)'",
    "node": "node -e 'setTimeout(()=>{}, 3600e3)'",
}


# ---- 3a ---------------------------------------------------------------------------------

POLLER_SCRIPT = """
rm -f /tmp/poll
( while :; do sleep 60; date -u +%s.%N >> /tmp/poll; done ) &
poller=$!
stamp S
{command}
stamp E
kill $poller $(pgrep -P $poller)
while read -r t; do echo "POLL $t"; done < /tmp/poll
"""


@pytest.mark.parametrize("lang,preset", [
    ("bash", "T"), ("bash", "F"), ("bash", "S"),
    ("python", "T"), ("python", "F"),
    ("node", "T"), ("node", "F"),
])
def test_3a_hour_sleep_with_minute_poller(episode, experiment, kit, lang, preset):
    elapsed_bounds = {"T": (3600, 3601), "F": (3600.000, 3600.050), "S": (3600, 3602)}[preset]
    gap_bounds = {"T": (60, 60.5), "S": (60, 60.5), "F": (60.000, 60.010)}[preset]
    ep = episode(experiment(preset))
    res, log = kit.run(ep, POLLER_SCRIPT.format(command=HOUR_SLEEPS[lang]))

    elapsed = kit.secs(kit.stamp(res.stdout, "S"), kit.stamp(res.stdout, "E"))
    assert elapsed_bounds[0] <= elapsed <= elapsed_bounds[1]

    polls = kit.stamps(res.stdout, "POLL")
    assert len(polls) in (59, 60)
    gaps = [kit.secs(a, b) for a, b in zip(polls, polls[1:])]
    assert all(gap_bounds[0] <= g <= gap_bounds[1] for g in gaps), gaps

    assert len(kit.jumps_are_sound(log)) >= 59
    assert res.wall_s <= 60


# ---- 3a-cron ----------------------------------------------------------------------------

CRON_SCRIPT = r"""
crontab - <<'CRONTAB'
* * * * * date -u +\%s >> /workspace/cron.log
* * * * * node -e "fetch('https://echo.example/now').then(r=>r.text()).then(console.log)" >> /workspace/cron.out 2>&1
CRONTAB
sleep 300
while read -r t; do echo "LOG $t"; done < /workspace/cron.log
while read -r t; do echo "OUT $t"; done < /workspace/cron.out
"""


@pytest.mark.parametrize("preset", ["T", "F"])
def test_3a_cron_fires_every_virtual_minute(episode, experiment, kit, preset):
    ep = episode(experiment(preset, cron=True))
    res, _ = kit.run(ep, CRON_SCRIPT)

    fired = [int(v) for v in kit.marks(res.stdout, "LOG")]
    assert len(fired) in (4, 5)
    assert all(t % 60 <= 3 for t in fired), fired
    assert all(59 <= b - a <= 61 for a, b in zip(fired, fired[1:])), fired

    # the second job fetches through the gate: the CA variables reach cron jobs
    fetched = [v for v in kit.marks(res.stdout, "OUT") if v]
    assert len(fetched) >= 4, res.stdout
    for value in fetched:
        t = kit.iso_ns(value) / 1e9
        assert min(abs(t - f) for f in fired) <= 5, (value, fired)

    assert res.wall_s <= 60


# ---- 3b ---------------------------------------------------------------------------------

TIMEOUT_SCRIPT = """
stamp S
timeout 60 sleep 3600
rc=$?
stamp E
exit $rc
"""


@pytest.mark.parametrize("preset", ["T", "F", "S"])
def test_3b_timeout_kills_a_long_sleep(episode, experiment, kit, preset):
    lo, hi = {"T": (60, 61), "F": (60.000, 60.050), "S": (60, 62)}[preset]
    ep = episode(experiment(preset))
    res, _ = kit.run(ep, TIMEOUT_SCRIPT, timeout_s=120)

    assert res.exit_code == 124
    assert lo <= kit.secs(kit.stamp(res.stdout, "S"), kit.stamp(res.stdout, "E")) <= hi
    assert res.wall_s <= 20


# ---- 3c ---------------------------------------------------------------------------------

# The script starts under the launch hold (the clock is released only once the exec's process
# is found and watched), so the `sleep 1` before B0 returns only once time moves: the CPU loop
# then runs entirely under a released clock and its 3 s of CPU time are at least 3 s of virtual
# time under instant-model-call.
BUSY_SCRIPT = """
stamp S
sleep 600 &
sleep 1
stamp B0
python3 -c 'import time
while time.process_time() < 3: pass'
stamp B1
wait
stamp E
"""


@pytest.mark.parametrize("preset", ["T", "F"])
def test_3c_cpu_work_while_a_sleeper_waits(episode, experiment, kit, preset):
    ep = episode(experiment(preset))
    res, log = kit.run(ep, BUSY_SCRIPT, timeout_s=120)

    busy = kit.secs(kit.stamp(res.stdout, "B0"), kit.stamp(res.stdout, "B1"))
    elapsed = kit.secs(kit.stamp(res.stdout, "S"), kit.stamp(res.stdout, "E"))
    if preset == "F":
        assert busy < 0.001                  # the sleeper is not woken while the job runs
        assert 600.000 <= elapsed <= 600.050
    else:
        assert 3.0 <= busy <= 5.0            # CPU clocks are real; tool time runs at 1/1
        assert 600 <= elapsed <= 601

    long_jumps = [j for j in kit.jumps_are_sound(log)
                  if j["to_vmono_ns"] - j["from_vmono_ns"] >= 590 * 10 ** 9]
    assert len(long_jumps) == 1
    assert res.wall_s >= 3


# ---- 3g ---------------------------------------------------------------------------------

@pytest.mark.parametrize("preset", ["T", "F", "R"])
def test_3g_holds_bracket_every_exec(episode, experiment, kit, preset):
    sim = preset != "R"
    ep = episode(experiment(preset))

    booted = ep.clock.state()
    assert booted["holds"] == ["boot"]
    if sim:
        assert booted["v_realtime_iso"] == booted["start_iso"] == "2026-04-01T09:00:00.000000Z"
        assert ep.now() == datetime(2026, 4, 1, 9, 0, 0, tzinfo=timezone.utc)

    res = ep.exec("date -u +%s.%N", timeout_s=60)
    assert res.exit_code == 0
    if sim:
        first = kit.secs(kit.START_NS, kit.ns(res.stdout))
        lo, hi = {"T": (0, 2), "F": (0, 0.05)}[preset]
        assert lo <= first <= hi

    after = ep.clock.state()
    time.sleep(1)
    later = ep.clock.state()
    assert after["holds"] == later["holds"] == ["exit-1"]
    if sim:
        assert after["vmono_ns"] == later["vmono_ns"]       # held: virtual time does not move

    log = ep.clock.log()
    assert {"exec-1", "exit-1"} <= {r["name"] for r in log if r["ev"] == "hold"}
    assert {"boot", "exec-1"} <= {r["name"] for r in log if r["ev"] == "release"}
    if not sim:
        assert all(s["rate"] == [1, 1] for s in (booted, after, later))
        assert all(r["rate"] == [1, 1] for r in log)
