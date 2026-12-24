"""Group thread_waits, CPython with threads. Lock.acquire(timeout),
Event.wait, Condition.wait, queue.get(timeout) and Thread.join(timeout) are
sem_clockwait(CLOCK_MONOTONIC); the GIL hand-off is a 5 ms
pthread_cond_timedwait on a CLOCK_MONOTONIC condition variable. Run under the
shim at rate 1/1000000: long waits end by a jump, the 5 ms GIL waits by
near-deadline flow. Real time is not visible here; run.sh bounds it."""
import queue
import sys
import threading
import time

failures = []


def check(name, value, lo, hi):
    if not lo <= value <= hi:
        failures.append(f"{name}: {value!r} not in [{lo}, {hi}]")


def since(t0):
    return (time.monotonic_ns() - t0) / 1e9


# ---- timeouts of the lock-based primitives ---------------------------------
m = time.monotonic_ns()
check("Event.wait(3600) result", threading.Event().wait(3600), False, False)
check("Event.wait(3600)", since(m), 3600, 3600.05)

lock = threading.Lock()
lock.acquire()
m = time.monotonic_ns()
check("Lock.acquire(timeout=120) result", lock.acquire(timeout=120), False, False)
check("Lock.acquire(timeout=120)", since(m), 120, 120.05)

cond = threading.Condition()
m = time.monotonic_ns()
with cond:
    check("Condition.wait(30) result", cond.wait(30), False, False)
check("Condition.wait(30)", since(m), 30, 30.05)

m = time.monotonic_ns()
try:
    queue.Queue().get(timeout=45)
    failures.append("Queue.get(timeout=45) returned")
except queue.Empty:
    pass
check("Queue.get(timeout=45)", since(m), 45, 45.05)

# ---- a timed wait that another thread ends early ---------------------------
ev = threading.Event()


def setter():
    time.sleep(5)
    ev.set()


t = threading.Thread(target=setter)
m = time.monotonic_ns()
t.start()
check("Event.wait(3600) set after 5 s: result", ev.wait(3600), True, True)
check("Event.wait(3600) set after 5 s", since(m), 5, 5.5)
t.join()

never = threading.Event()
t = threading.Thread(target=never.wait, daemon=True)
t.start()
m = time.monotonic_ns()
t.join(timeout=10)
check("Thread.join(timeout=10): thread still alive", t.is_alive(), True, True)
check("Thread.join(timeout=10)", since(m), 10, 10.05)
never.set()
t.join()

# ---- a CPU-bound thread plus a waiting thread -------------------------------
# The spinner never blocks. When the main thread's Event.wait(0.2) has timed
# out it needs the GIL back: a 5 ms pthread_cond_timedwait that only
# near-deadline flow can end, since the spinner holds the GIL until then.
stop = False


def spinner():
    n = 0
    while not stop:
        n += 1


t = threading.Thread(target=spinner)
t.start()
idle = threading.Event()
for i in range(10):
    m = time.monotonic_ns()
    idle.wait(0.2)
    check(f"Event.wait(0.2) beside a CPU-bound thread, round {i}", since(m), 0.2, 0.35)
stop = True
t.join()

# ---- two CPU-bound threads, one waiting on a flag set by the other ----------
flag = False


def busy_waiter():
    while not flag:
        pass


def worker():
    global flag
    x = 0
    for i in range(2_000_000):
        x += i
    flag = True


m = time.monotonic_ns()
a = threading.Thread(target=busy_waiter)
b = threading.Thread(target=worker)
a.start()
b.start()
a.join()
b.join()
check("two CPU-bound threads finished", flag, True, True)
check("two CPU-bound threads: virtual seconds", since(m), 0, 60)

for f in failures:
    print("FAIL python:", f)
sys.exit(1 if failures else 0)
