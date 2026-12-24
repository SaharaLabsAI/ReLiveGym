"""Stack tests of four timing and image properties.

- process times in /proc follow the virtual clock (`ps`, `uptime`)
- file times: image files keep whole seconds; a file written after a sub-second sleep is stamped now
- a timed kernel wait the shim does not virtualise holds the clock
- the agent images carry no package-manager logs and no build provenance

All times asserted here are read inside the container or come from the clock log.
"""

import re
import subprocess
from datetime import datetime, timezone

import pytest

pytestmark = pytest.mark.docker


def _lstart_s(text: str) -> int:
    """`ps -o lstart=` ("Wed Apr  1 09:00:00 2026"; the image's time zone is UTC) -> epoch seconds."""
    dt = datetime.strptime(" ".join(text.split()), "%a %b %d %H:%M:%S %Y").replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def _date_s(text: str) -> int:
    """`uptime -s` ("2026-04-01 06:41:58", UTC in the image) -> epoch seconds."""
    return int(datetime.strptime(text.strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp())


# ---- unvirtualised timed waits ----------------------------------------------------------

# The script starts under the launch hold, so the first `sleep 1` returns only once time moves.
# sigtimedwait is a kernel wait with a timeout that the shim does not register with the clock.
# Without the rule the clock jumps to the background sleeper's deadline while Python waits:
# E - S is then about 600 s and the background sleep has finished.
SIGWAIT_SCRIPT = """
sleep 600 &
bg=$!
sleep 1
stamp S
python3 -c 'import signal
signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGUSR1])
print("SIG", signal.sigtimedwait([signal.SIGUSR1], 2))'
stamp E
if kill -0 $bg 2>/dev/null; then echo "BG alive"; else echo "BG gone"; fi
kill $bg 2>/dev/null
"""


@pytest.mark.parametrize("preset", ["T", "F"])
def test_hr3_unvirtualised_timed_wait_holds_the_clock(episode, experiment, kit, preset):
    ep = episode(experiment(preset))
    res, log = kit.run(ep, SIGWAIT_SCRIPT, timeout_s=120)

    assert kit.mark(res.stdout, "SIG") == "None"            # the wait ran to its timeout
    elapsed = kit.secs(kit.stamp(res.stdout, "S"), kit.stamp(res.stdout, "E"))
    assert 1.8 <= elapsed <= 3.0, elapsed                   # about 2 s, not 600
    assert kit.mark(res.stdout, "BG") == "alive"

    jumps = kit.jumps_are_sound(log)
    assert not [j for j in jumps if j["to_vmono_ns"] - j["from_vmono_ns"] >= 100 * 10 ** 9], jumps
    assert kit.rows(log, ev="unvirtualized", syscall="rt_sigtimedwait"), [r for r in log if r["ev"] == "unvirtualized"]
    if preset == "F":                                       # under instant-model-call the rate is 1/1 already
        assert [r for r in kit.rows(log, ev="rate", cause="unvirtualized") if r["to"] == [1, 1]]
    assert res.wall_s >= 1.9                                # the kernel wait takes its two real seconds


# ---- process times in /proc -------------------------------------------------------------

PS_SCRIPT = """
sleep 100000 &
bg=$!
sleep 1
stamp NOW
echo "SELF $(ps -o lstart= -p $$)"
echo "BG0 $(ps -o lstart= -p $bg)"
echo "ETIMES0 $(ps -o etimes= -p $bg)"
echo "UP0 $(cut -d' ' -f1 /proc/uptime)"
echo "BOOT0 $(uptime -s)"
sleep 7200
stamp LATER
echo "BG1 $(ps -o lstart= -p $bg)"
echo "ETIMES1 $(ps -o etimes= -p $bg)"
echo "UP1 $(cut -d' ' -f1 /proc/uptime)"
echo "BOOT1 $(uptime -s)"
kill $bg
"""


@pytest.mark.parametrize("preset", ["T", "F"])
def test_hr1_process_times_follow_the_virtual_clock(episode, experiment, kit, preset):
    ep = episode(experiment(preset))
    res, _ = kit.run(ep, PS_SCRIPT, timeout_s=120)
    out = res.stdout
    now_s = kit.stamp(out, "NOW") // 10 ** 9
    assert kit.START_S <= now_s <= kit.START_S + 5

    # `ps` start times are on the virtual date, at the start of the episode: not on the host's date
    # (both processes were started under the launch hold; ps rounds to the second)
    for name in ("SELF", "BG0"):
        started = _lstart_s(kit.mark(out, name))
        assert kit.START_S - 2 <= started <= now_s + 1, (name, kit.mark(out, name))
    assert kit.mark(out, "BG1") == kit.mark(out, "BG0")     # a start time does not move

    # elapsed time and uptime grow by the two virtual hours
    assert 7199 <= int(kit.mark(out, "ETIMES1")) - int(kit.mark(out, "ETIMES0")) <= 7201
    assert 7199.5 <= float(kit.mark(out, "UP1")) - float(kit.mark(out, "UP0")) <= 7201
    # The boot instant does not move. `uptime -s` prints it rounded to the second: procps takes
    # round(now - uptime) from the two decimals of /proc/uptime, so two calls differ by a second
    # when the instant lies within 10 ms below a half second, on any Linux (seen once in 10 runs:
    # boot instant ...27.4979, `uptime -s` :27 before the sleep and :28 after it).
    boot0, boot1 = (_date_s(kit.mark(out, name)) for name in ("BOOT0", "BOOT1"))
    assert abs(boot1 - boot0) <= 1, (kit.mark(out, "BOOT0"), kit.mark(out, "BOOT1"))
    # ... and read off the clock and /proc/uptime it is the same instant before and after the sleep
    # (the two readings of each pair are taken a few `ps` runs apart, at wall rate under instant-model-call)
    inst0 = kit.stamp(out, "NOW") / 1e9 - float(kit.mark(out, "UP0"))
    inst1 = kit.stamp(out, "LATER") / 1e9 - float(kit.mark(out, "UP1"))
    assert abs(inst1 - inst0) <= 0.25, (inst0, inst1)
    assert abs(inst0 - boot0) <= 1.25, (inst0, boot0)
    assert 7199.5 <= kit.secs(kit.stamp(out, "NOW"), kit.stamp(out, "LATER")) <= 7201
    assert res.wall_s <= 60


# ---- file times -------------------------------------------------------------------------

FILE_SCRIPT = """
echo "LS $(stat -c %y /bin/ls)"
echo "PASSWD $(stat -c %y /etc/passwd)"
python3 -c 'import os, time
for i in range(12):
    time.sleep(0.3)
    t0 = time.time_ns()
    path = "/tmp/hr2-%d" % i
    with open(path, "w") as f:
        f.write("x")
    print("DELTA", os.stat(path).st_mtime_ns - t0)'
"""


@pytest.mark.parametrize("preset", ["T", "F"])
def test_hr2_file_times(episode, experiment, kit, preset):
    ep = episode(experiment(preset))
    res, _ = kit.run(ep, FILE_SCRIPT, timeout_s=120)

    # an image file is older than the episode: its date moves with the start, its nanoseconds stay
    for name in ("LS", "PASSWD"):
        m = re.fullmatch(r"(\d{4}-\d\d-\d\d) \d\d:\d\d:\d\d\.(\d{9}) \+0000", kit.mark(res.stdout, name))
        assert m and m[2] == "000000000", kit.mark(res.stdout, name)

    # a file written right after a sub-second sleep is stamped with the clock reading of that moment
    deltas = [int(v) for v in kit.marks(res.stdout, "DELTA")]
    assert len(deltas) == 12
    assert all(abs(d) <= 5_000_000 for d in deltas), [round(d / 1e6, 3) for d in deltas]


# ---- image cleanup ----------------------------------------------------------------------

DATED_PATHS = ("/var/log/dpkg.log", "/var/log/alternatives.log", "/var/log/apt/history.log",
               "/var/log/apt/term.log", "/var/log/apt/eipp.log.xz", "/opt/codex-out")


@pytest.mark.parametrize("image", ["base", "codex"])
def test_v41_agent_image_has_no_package_logs_or_build_provenance(require_image, kit, image):
    tag = {"base": kit.BASE_IMAGE, "codex": kit.CODEX_IMAGE}[image]
    require_image(tag)
    script = "for p in %s; do [ -e $p ] && echo THERE $p; done; ls /var/lib/dpkg/status >/dev/null && echo CHECKED" \
        % " ".join(DATED_PATHS)
    r = subprocess.run(["docker", "run", "--rm", "--network", "none", "--entrypoint", "sh", tag, "-c", script],
                       capture_output=True, text=True, timeout=120)
    assert r.stdout.split() == ["CHECKED"], r.stdout + r.stderr
