"""Group runtimes, Python: time.sleep (clock_nanosleep, absolute MONOTONIC),
asyncio.sleep (epoll_wait), subprocess timeout (waitpid polling with short
sleeps). Run under the shim; real time is not visible here, so only virtual
durations are checked (run.sh bounds the real time of the whole group)."""
import asyncio
import subprocess
import sys
import time

failures = []


def check(name, value, lo, hi):
    if not lo <= value <= hi:
        failures.append(f"{name}: {value!r} not in [{lo}, {hi}]")


def mono():
    return time.monotonic_ns()


def since(t0):
    """Seconds of virtual MONOTONIC since t0 (integer nanoseconds: no float rounding at the bounds)."""
    return (time.monotonic_ns() - t0) / 1e9


m, w = mono(), time.time_ns()
time.sleep(3600)
check("time.sleep(3600) on monotonic", since(m), 3600, 3600.05)
check("time.sleep(3600) on time.time", (time.time_ns() - w) / 1e9, 3600, 3600.05)

m = mono()
asyncio.run(asyncio.sleep(120))
check("asyncio.sleep(120)", since(m), 120, 120.05)


async def with_timeout():
    try:
        await asyncio.wait_for(asyncio.Event().wait(), timeout=30)
    except asyncio.TimeoutError:
        return True
    return False

m = mono()
check("asyncio.wait_for timed out", asyncio.run(with_timeout()), True, True)
check("asyncio.wait_for(timeout=30)", since(m), 30, 30.05)

m = mono()
try:
    subprocess.run(["sleep", "100"], timeout=2)
    failures.append("subprocess.run(timeout=2) did not time out")
except subprocess.TimeoutExpired:
    pass
check("subprocess.run(timeout=2)", since(m), 2, 2.3)

check("year", time.gmtime().tm_year * 100 + time.gmtime().tm_mon, 202604, 202604)

for f in failures:
    print("FAIL python:", f)
sys.exit(1 if failures else 0)
