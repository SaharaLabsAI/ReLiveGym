"""Group procfs, Python: process times follow the virtual clock.

What a script computes from /proc agrees with time.time(): the creation time
of a child (psutil's formula: btime + start ticks / HZ), the time since boot
(/proc/uptime, CLOCK_BOOTTIME), os.stat of /proc/<pid>; before and after a
virtual sleep of two hours, and for a child spawned right after a sleep
ended (the clock jumped a moment before the fork).
"""
import os
import signal
import struct
import subprocess
import sys
import time

HZ = os.sysconf("SC_CLK_TCK")
TICK = 1.0 / HZ
failures = []


def check(cond, what):
    if not cond:
        failures.append(what)


def rt_offset():                # virtual REALTIME - virtual MONOTONIC, seconds (page offset 32)
    with open("/run/vtime/now", "rb") as f:
        return struct.unpack_from("<q", f.read(64), 32)[0] / 1e9


def btime():
    with open("/proc/stat") as f:
        for line in f:
            if line.startswith("btime "):
                return int(line.split()[1])
    raise RuntimeError("no btime line")


def uptime():
    with open("/proc/uptime") as f:
        return float(f.read().split()[0])


def start_ticks(pid):
    with open(f"/proc/{pid}/stat") as f:
        data = f.read()
    return int(data[data.rindex(")") + 2:].split()[19])         # field 22


def spawn():
    """A child that stays; the virtual instants around its creation; its start by the page."""
    t0 = time.time()
    child = subprocess.Popen(["sleep", "infinity"])
    ticks = start_ticks(child.pid)
    t1 = time.time()
    return child, t0, t1, ticks


def stop(child):
    child.send_signal(signal.SIGKILL)
    child.wait()


boot = rt_offset()

# ---- before the sleep --------------------------------------------------------------------
# start ticks are a floor twice (the kernel's tick, then the tick on the virtual grid): up to 2 ticks early, never late
EARLY = 2 * TICK + 0.002
child, t0, t1, ticks = spawn()
start = boot + ticks * TICK
check(t0 - EARLY <= start <= t1 + 0.002, f"child start {start:.3f} outside the spawn window [{t0:.3f}, {t1:.3f}]")
created = btime() + ticks / HZ                                   # what psutil reports: off by the fraction of btime
check(t0 - 1 - EARLY <= created <= t1 + 0.002, f"btime + ticks/HZ = {created:.3f}, spawned at {t0:.3f}")
st = os.stat(f"/proc/{child.pid}")
check(t0 - 0.05 <= st.st_mtime <= time.time() + 0.001, f"os.stat(/proc/<pid>).st_mtime {st.st_mtime:.3f}, spawned at {t0:.3f}")

now, up, bt = time.time(), uptime(), btime()
check(abs((now - up) - boot) <= 0.03, f"time.time() - /proc/uptime = {now - up:.3f}, the boot instant is {boot:.3f}")
check(abs(bt - int(boot)) <= 1 and abs(bt * 1.0 - boot) < 1.002, f"btime {bt}, the boot instant is {boot:.3f}")
b = time.clock_gettime(time.CLOCK_BOOTTIME)
check(abs(b - uptime()) <= 0.05, f"CLOCK_BOOTTIME {b:.3f} against /proc/uptime {uptime():.2f}")
age = (round(up * HZ) - ticks) / HZ                              # in whole ticks: no float dust
check(0 <= age <= (time.time() - t0) + 0.02, f"child age by /proc: {age:.3f}")

# ---- two virtual hours ---------------------------------------------------------------------
f_up = open("/proc/uptime")                                       # kept open across the sleep
f_up.read()
before = time.time()
time.sleep(7200)
slept = time.time() - before
check(7200 <= slept <= 7200.5, f"time.sleep(7200) took {slept:.3f} virtual seconds")
up2 = uptime()
check(7200 - 0.011 <= up2 - up <= 7200.5 + (before - now), f"/proc/uptime grew by {up2 - up:.2f} over a sleep of 7200")
check(btime() == bt, f"btime moved: {btime()}, was {bt}")
check(start_ticks(child.pid) == ticks, f"the child's start moved: {start_ticks(child.pid)}, was {ticks}")
age = (round(uptime() * HZ) - ticks) / HZ
check(7200 <= age <= 7200.5 + (time.time() - t0 - slept), f"the child's age after the sleep: {age:.2f}")
check(os.stat(f"/proc/{child.pid}").st_mtime == st.st_mtime, "os.stat(/proc/<pid>) moved across the sleep")
f_up.seek(0)                                                      # io.BufferedReader: lseek(fd, 0, SEEK_SET)
check(abs(float(f_up.read().split()[0]) - uptime()) <= 0.05, "a rewound /proc/uptime handle shows the old value")
f_up.close()
stop(child)

# ---- children spawned right after a jump -----------------------------------------------------
late = 0
for i in range(12):
    time.sleep(600)
    child, t0, t1, ticks = spawn()
    start = boot + ticks * TICK
    if not (t0 - EARLY <= start <= t1 + 0.002):
        late += 1
        failures.append(f"round {i}: a child spawned at {t0:.3f}, right after a jump, has start {start:.3f}")
    stop(child)

for what in failures:
    print("FAIL python:", what)
sys.exit(1 if failures else 0)
