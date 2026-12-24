"""Group files, Python: os.stat and friends show virtual file times.

    files.py DIR [p2b]

A new file's mtime is time.time_ns() (never the future); every stat route of
the interpreter and coreutils `stat` give the same number. With `p2b`:
os.utime and shutil.copy2 round-trip explicit times exactly.
"""
import os
import pathlib
import shutil
import subprocess
import sys

import time

MS = 1_000_000
failures = []


def check(cond, what):
    if not cond:
        failures.append(what)


def coreutils_mtime_ns(path):
    out = subprocess.run(["stat", "-c", "%.9Y", path], check=True, capture_output=True, text=True).stdout.strip()
    return int(out.replace(".", ""))


d = sys.argv[1]
p2b = len(sys.argv) > 2 and sys.argv[2] == "p2b"
f = os.path.join(d, "py_new")

t0 = time.time_ns()
with open(f, "w") as fh:
    fh.write("x")
    fh.flush()
    fst = os.fstat(fh.fileno())
t1 = time.time_ns()
st = os.stat(f)
check(t0 - 20 * MS <= st.st_mtime_ns <= t1 + MS, f"os.stat mtime {st.st_mtime_ns} outside [{t0} - 20 ms, {t1}]")
check(t0 - 20 * MS <= st.st_ctime_ns <= t1 + MS, f"os.stat ctime {st.st_ctime_ns} outside [{t0} - 20 ms, {t1}]")
same = {
    "os.lstat": os.lstat(f).st_mtime_ns,
    "os.fstat": fst.st_mtime_ns,
    "os.stat(dir_fd)": None,
    "pathlib": pathlib.Path(f).stat().st_mtime_ns,
    "os.scandir": next(e for e in os.scandir(d) if e.name == "py_new").stat().st_mtime_ns,
    "coreutils stat": coreutils_mtime_ns(f),
}
dfd = os.open(d, os.O_RDONLY)
same["os.stat(dir_fd)"] = os.stat("py_new", dir_fd=dfd).st_mtime_ns
os.close(dfd)
for name, value in same.items():
    check(value == st.st_mtime_ns, f"{name} says {value}, os.stat says {st.st_mtime_ns}")
check(abs(os.path.getmtime(f) - time.time()) < 1, "os.path.getmtime is not near time.time()")

if p2b:
    a, m = 1_775_000_000_123_456_789, 1_775_100_000_987_654_321      # late March 2026 and April 2 2026
    os.utime(f, ns=(a, m))
    st = os.stat(f)
    check((st.st_atime_ns, st.st_mtime_ns) == (a, m), f"os.utime(ns=) read back {st.st_atime_ns}, {st.st_mtime_ns}")
    check(coreutils_mtime_ns(f) == m, "coreutils disagrees after os.utime")
    g = os.path.join(d, "py_copy")
    shutil.copy2(f, g)
    check(os.stat(g).st_mtime_ns == m, f"shutil.copy2 mtime {os.stat(g).st_mtime_ns}, wanted {m}")
    os.utime(f, (1_800_000_000, 1_900_000_000.5))                      # 2027 and 2030: floats
    st = os.stat(f)
    check((st.st_atime_ns, st.st_mtime_ns) == (1_800_000_000 * 10**9, 1_900_000_000_500_000_000),
          f"os.utime(times=) read back {st.st_atime_ns}, {st.st_mtime_ns}")
    t0 = time.time_ns()
    os.utime(f)
    check(t0 - 20 * MS <= os.stat(f).st_mtime_ns <= time.time_ns() + MS, "os.utime(None) is not the virtual now")

for what in failures:
    print("FAIL python:", what)
sys.exit(1 if failures else 0)
