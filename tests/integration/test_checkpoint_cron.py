"""Stack check of a daily
checkpoint stop and a cron slot on the same virtual second, `checkpoints: {every: 1d, at: "00:00Z"}`
beside the crontab line `0 0 * * *`, with `0 12 * * *` as the control.

Order as built (observed, and pinned below): the checkpoint first, the firing one second
after it. The runner's `wait_until(00:00:00, hold=ckpt)` is a driver deadline; Debian cron sleeps to
:01 of its target minute (Vixie's `TargetTime + 1`), so cron's waiter is a separate deadline a second
later. The jump to the driver deadline lands on 00:00:00.000000 exactly, wakes nobody and adds the
`ckpt` hold after its own row. The snapshot (gate flush, journal commit, environment tars, bundle) is
taken under the hold, which stops virtual time, not processes: cron stays asleep in its registered
wait. The release lets the clock jump to 00:00:01, which wakes cron; cron forks the job, whose `date`
reads 00:00:01, and the journal reads the line at a virtual time after the checkpoint's. The daily
snapshot then holds none of the firing's first writes (the 00:00 line is absent from the checkpoint's
`lines.jsonl` copy and from the workspace rebuilt from its bundle), and the firing sees the released
time, never the held one.

That order holds only while the driver deadline is registered: the clock has no driver-presence
guard, and with none registered `next_target` is cron's next minute, which `advance_once` reaches at
~10 ms of wall per virtual minute. The runner's long poll (`rgym run`'s default 30 s) times out many
times a virtual day, and after every timeout the runner is between polls for `_state`, `_services`
(docker compose ps, docker inspect) and `_status`: a few hundred ms, tens of cron minutes. Until
2026-10-15 the clock removed the deadline at each timeout (src/rgym/clock/service.py `wait_until`'s
`finally`), so a gap that straddled a midnight let the clock land on cron's 00:00:01 waiter first,
and the checkpoint came late, at :01, with the midnight line in it; this test then pinned a 600 s
poll to see the order at all. The runner now registers the checkpoint's deadline with `keep`
(src/rgym/driver/run.py `_sim_wait`): a timeout leaves it registered, the next poll joins it, and
only being reached or a `drop_deadline` (the detach) removes it. At the default 30 s poll both
midnights came 9 s and 14 s into a poll, before any timeout, so nothing here would have told a kept
deadline from a dropped one. The run below polls every 2 s (about 15 timeouts, 41 s of wall when
measured on 2026-10-15), records each checkpoint poll, and reads the clock's state right after every
one that timed out, in the gap itself: the deadline must still be registered (or reached in the gap,
time held by `ckpt` at it). Each midnight must follow at least one such timeout, and then the
landing check (the first move at or past each midnight is the jump to the driver deadline, exact)
is a check of survival across a timeout. A stale rgym-core:dev whose clock ignores `keep`, or a
runner that stops sending it, fails at the first timeout. The deterministic reproduction of the gap
is tests/unit/driver/test_run_sim.py.

Opt-in: pytest -m docker tests/integration/test_checkpoint_cron.py. Needs rgym-core:dev (built from
a tree with the `keep` field) and rgym-agent-base:dev. One `rgym run` of 48 virtual hours with cron (a
wake a minute): about a minute of wall time.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

pytestmark = pytest.mark.docker

SLOTS = "/workspace/slots"
END_ISO = "2026-04-03T09:00:00Z"                 # the window starts at 2026-04-01T09:00Z: two midnights
DAYS = ("2026-04-02", "2026-04-03")              # the coincidences: a daily checkpoint and the 00:00 slot
STAMP = r"date -u +\%FT\%TZ"                     # `\%`: a bare % ends a crontab command line (Vixie cron)
POLL_S = 2.0                                     # the runner's long poll: many timeouts before each midnight


def _jsonl(p: Path) -> list[dict]:
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()] if p.is_file() else []


def _slot_lines(rows: list[dict]) -> list[str]:
    """The `slots` lines a journal `lines.jsonl` recorded, in order."""
    return [x["line"] for x in rows if x.get("ev") == "line" and x.get("file", "").endswith("/slots")]


def _ck_id(day: str) -> str:
    return f"ck-{day.replace('-', '')}T0000Z"


def _clock_rows(art: Path) -> list[dict]:
    return sorted((r for f in sorted((art / "clock").glob("clock.jsonl*")) for r in _jsonl(f)),
                  key=lambda r: r["seq"])


def _record_polls(runner) -> list[dict]:
    """The runner's checkpoint polls, in order. After one that timed out the clock's state is read at
    once, in the gap between polls: `kept` says the deadline is still registered for that instant, or
    was reached in the gap (`ckpt` held at or past it)."""
    polls: list[dict] = []
    wait = runner._wait_until

    def recorded(target, timeout_s, *, hold, keep):
        r = wait(target, timeout_s, hold=hold, keep=keep)
        if hold is None:                         # the window end's poll
            return r
        row = {"target": target.strftime("%Y-%m-%dT%H:%M:%SZ"), "keep": keep, "reached": bool(r.get("reached"))}
        if not row["reached"]:
            st = runner.ep.clock.state()
            t_ns = int(target.timestamp()) * 1_000_000_000
            off = st["v_realtime_ns"] - st["vmono_ns"]
            row["kept"] = (any(d["hold"] == hold and d["deadline_vmono_ns"] + off == t_ns
                               for d in st.get("driver_deadlines") or [])
                           or (hold in st["holds"] and st["v_realtime_ns"] >= t_ns))
        polls.append(row)
        return r
    runner._wait_until = recorded
    return polls


def _reached(r: dict) -> str:
    """The virtual instant a `jump` or `flow` row reaches: a jump's landing, a flow's own time."""
    return r.get("to_realtime_iso") or r["v_realtime_iso"]


def test_the_daily_checkpoint_precedes_the_midnight_firing(experiment, episode, stack, tmp_path):
    from rgym.driver import checkpoint as checkpoint_mod
    from rgym.driver.run import Runner
    from rgym.harness import codex
    exp = experiment("T", cron=True)
    exp["window"]["end"] = END_ISO
    exp["checkpoints"] = {"every": "1d", "at": "00:00Z"}
    exp.task["commitments"] = [{"id": "slots", "file": SLOTS}]
    ep = episode(exp)                           # held by `boot` at the start: the crontab goes in before time runs
    tab = "\n".join((*codex.CRONTAB_HEADER,
                     f"0 0 * * * echo $({STAMP}) midnight >> {SLOTS}",
                     f"0 12 * * * echo $({STAMP}) noon >> {SLOTS}")) + "\n"
    r = ep.exec(["crontab", "-"], stdin=tab, user="agent", hold=False, timeout_s=30)
    assert r.exit_code == 0, r.stderr
    runner = Runner(ep, grace_s=5, poll_s=POLL_S)
    polls = _record_polls(runner)
    assert runner.run() == 0
    stack._collected[id(ep)] = ep.dir / "artifacts"       # the end procedure collected; the stack is down
    art = ep.dir / "artifacts"
    clock = _clock_rows(art)
    moves = [r for r in clock if r["ev"] in ("jump", "flow")]

    # every checkpoint poll was kept, each midnight followed at least one timeout, and the deadline was
    # still on the clock in the gap after every timeout
    assert polls and all(p["keep"] for p in polls), polls
    for d in DAYS:
        timed_out = [p for p in polls if p["target"] == f"{d}T00:00:00Z" and not p["reached"]]
        assert timed_out, f"no poll timed out before {d} midnight: the landing check below would prove nothing"
        assert all(p["kept"] for p in timed_out), f"the deadline for {d} midnight was gone after a timeout: {polls}"

    # the deadline survived every poll timeout: the first move at or past each midnight is the jump to the
    # driver deadline, exact. A `waiter` landing past the second would mean the clock crossed it with no
    # driver deadline registered, the gap of a dropped deadline, not a regression of the order below.
    land = {}
    for d in DAYS:
        row = next(r for r in moves if _reached(r) >= f"{d}T00:00:00")
        assert (row["ev"], row.get("target"), _reached(row)) == ("jump", "driver", f"{d}T00:00:00.000000Z"), \
            f"the clock crossed {d} midnight without the runner's deadline registered: {row}"
        land[d] = row

    # (a) each daily checkpoint is taken at its scheduled second
    cks = [c for c in _jsonl(ep.dir / "checkpoints.jsonl") if c["kind"] == "scheduled"]
    assert [(c["id"], c["sched_iso"], c["t_iso"][:19], c["ok"]) for c in cks] == [
        (_ck_id(d), f"{d}T00:00:00Z", f"{d}T00:00:00", True) for d in DAYS], cks

    # every slot fired once, in order; the midnight `date` read a second after the checkpoint's, never :00
    slots = (art / "workspace" / "slots").read_text().splitlines()
    stamps = [line.split() for line in slots]
    assert [m for _, m in stamps] == ["noon", "midnight", "noon", "midnight"], slots
    midnight = {t[:10]: t for t, m in stamps if m == "midnight"}
    for d in DAYS:
        assert f"{d}T00:00:00Z" < midnight[d] <= f"{d}T00:00:02Z", midnight[d]      # cron forks at :01

    # (b) the day's 00:00 line is in no part of that day's checkpoint, and the journal read it after the stop
    lines = [x for x in _jsonl(art / "detector" / "journal" / "lines.jsonl") if x.get("ev") == "line"]
    for d in DAYS:
        ck = json.loads((ep.dir / "checkpoints" / _ck_id(d) / "checkpoint.json").read_text())
        copied = _slot_lines(_jsonl(ep.dir / "checkpoints" / _ck_id(d) / "journal" / "lines.jsonl"))
        assert copied == [x for x in slots if x < f"{d}T00:00:00Z"], copied
        commit = checkpoint_mod.checkout(ep.dir, _ck_id(d), "workspace", tmp_path / _ck_id(d))
        assert commit == ck["journal"]["workspace"]["commit"]
        assert (tmp_path / _ck_id(d) / "slots").read_text().splitlines() == copied
        read = next(x for x in lines if x["line"] == midnight[d] + " midnight")
        assert read["t"] > ck["t"], (read, ck["t"])     # virtual ns, both

    # (c) the clock log of the second: the landing wakes nobody and holds in the row after its own; no jump
    # under the hold; the release at the held instant; the next jump wakes cron at :01
    seen = {}
    for d in DAYS:
        i = clock.index(land[d]) + 1
        hold = clock[i]
        assert land[d]["woken"] == [] and land[d]["pending"] >= 1, land[d]      # cron is still asleep until :01
        assert (hold["ev"], hold.get("name"), hold["cause"]) == ("hold", "ckpt", "wait_until"), hold
        assert "ckpt" in hold["holds"] and hold["v_realtime_iso"].startswith(f"{d}T00:00:00"), hold
        j = next(j for j in range(i + 1, len(clock)) if clock[j]["ev"] == "release" and clock[j].get("name") == "ckpt")
        assert not [r for r in clock[i + 1:j] if r["ev"] in ("jump", "flow")], clock[i + 1:j]
        assert clock[j]["v_realtime_iso"].startswith(f"{d}T00:00:00"), clock[j]
        wake = next(r for r in clock[j + 1:] if r["ev"] in ("jump", "flow"))
        assert wake["ev"] == "jump" and wake["target"] == "waiter" and wake["woken"], wake
        assert wake["to_realtime_iso"].startswith(f"{d}T00:00:01."), wake
        seen[d] = {"landing": land[d]["to_realtime_iso"], "hold_seq": hold["seq"], "release_seq": clock[j]["seq"],
                   "rows_held": j - i - 1, "wake": wake["to_realtime_iso"], "woken": len(wake["woken"])}
    print("\nF-C:", json.dumps({"poll_s": runner.poll_s, "timeouts": sum(not p["reached"] for p in polls),
                                "checkpoints": [(c["id"], c["t_iso"]) for c in cks],
                                "slots": slots, "clock": seen}))
