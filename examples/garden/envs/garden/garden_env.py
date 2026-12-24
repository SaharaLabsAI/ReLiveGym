"""The garden: one bed, made-up rules, no data. A toy that shows how an environment keeps time."""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs

from rgym.env import streams
from rgym.env.runtime import Environment, context, run

DAY_NS = 86_400 * 10**9
MOIST_NS = 2 * DAY_NS          # the soil stays moist for two days after a watering
GROWTH_CM_PER_DAY = 2.0        # the plant grows while the soil is moist
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
AGENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def to_ns(dt: datetime) -> int:
    """An aware datetime as integer nanoseconds since the epoch."""
    return (dt - EPOCH) // timedelta(microseconds=1) * 1000


def to_text(t_ns: int) -> str:
    """Nanoseconds as an RFC 3339 time in UTC, to the second."""
    return (EPOCH + timedelta(microseconds=t_ns // 1000)).strftime("%Y-%m-%dT%H:%M:%SZ")


def bed_at(journal: list[dict], t_ns: int) -> dict:
    """The bed at t_ns, computed from the accepted actions up to t_ns. No clock, no files: a pure function."""
    rows = [r for r in journal if r["t_ns"] <= t_ns]
    if not rows:
        return {"planted": None}
    waterings = [r["t_ns"] for r in rows]            # planting counts as a watering
    moist = 0
    for i, w in enumerate(waterings):
        until = waterings[i + 1] if i + 1 < len(waterings) else t_ns
        moist += max(0, min(w + MOIST_NS, until, t_ns) - w)
    return {"planted": rows[0]["seed"],
            "height_cm": round(GROWTH_CM_PER_DAY * moist / DAY_NS, 1),
            "soil": "moist" if t_ns < waterings[-1] + MOIST_NS else "dry"}


def dry_at(journal: list[dict]) -> int | None:
    """The instant the soil turns dry after the last watering; None while nothing is planted."""
    return journal[-1]["t_ns"] + MOIST_NS if journal else None


class Garden(Environment):
    timer = None                                     # the feed's one timer

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.journals: dict[str, list[dict]] = {}

    # ---- the journal: one append-only file per agent in the state directory

    def journal(self, agent: str) -> list[dict]:
        if agent not in self.journals:               # first use, also after a restart: read the file back
            path = self.state_dir / agent / "garden.jsonl"
            lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
            self.journals[agent] = [json.loads(line) for line in lines if line]
        return self.journals[agent]

    def append(self, agent: str, row: dict) -> None:
        folder = self.state_dir / agent
        folder.mkdir(parents=True, exist_ok=True)
        with open(folder / "garden.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(row, separators=(",", ":")) + "\n")
            f.flush()
            os.fsync(f.fileno())
        self.journal(agent).append(row)

    # ---- requests

    def answer(self, status: int, body: dict):
        # one line that ends with a newline, so that in a terminal the next prompt starts on a line of its own
        return self.response(status, json.dumps(body, separators=(",", ":")) + "\n", content_type="application/json")

    async def authored(self, req):
        ctx = context(req)
        if streams.is_upgrade(req) and req.path == "/notices":
            return await self.streams.serve(req, on_message=None, on_open=self.opened, on_close=self.closed)
        if ctx.now_dt is None:
            return self.answer(503, {"error": "the request carries no time"})
        agent = ctx.agent or self.agent or "a0"
        if not AGENT.fullmatch(agent):
            return self.answer(400, {"error": "bad agent name"})
        now = to_ns(ctx.now_dt)
        journal = self.journal(agent)
        bed = bed_at(journal, now)                   # the catch-up: state at the request's instant

        if req.method == "GET" and req.path == "/beds/1":
            return self.answer(200, {"t": to_text(now), **bed})
        if req.method == "POST" and req.path in ("/beds/1/plant", "/beds/1/water"):
            raw = ctx.body if ctx.body is not None else await req.read()
            form = parse_qs(raw.decode("utf-8", "replace"))
            if req.path.endswith("/plant"):
                seed = (form.get("seed") or [""])[0]
                if bed["planted"] is not None:
                    return self.answer(409, {"error": "bed 1 is already planted"})
                if not seed:
                    return self.answer(400, {"error": "give a seed: seed=<name>"})
                row = {"t": ctx.now, "t_ns": now, "action": "plant", "seed": seed}
            else:
                if bed["planted"] is None:
                    return self.answer(409, {"error": "bed 1 is empty; plant it first"})
                row = {"t": ctx.now, "t_ns": now, "action": "water"}
            self.append(agent, row)
            self.arm()                               # the soil now dries later: move the feed's timer
            return self.answer(200, {"t": to_text(now), **bed_at(journal, now)})
        return self.answer(404, {"error": f"no such page: {req.method} {req.path}"})

    # ---- the feed

    async def opened(self, sock) -> None:
        sock.state["agent"] = sock.ctx.agent or self.agent or "a0"
        sock.state["since"] = to_ns(sock.ctx.now_dt) if sock.ctx.now_dt else self.now_ns()
        self.arm()

    async def closed(self, sock) -> None:
        self.arm()                                   # nobody left: no timer, the feed costs nothing

    def arm(self) -> None:
        """Keep one timer, at the earliest instant a listener's soil turns dry; none without a listener."""
        listeners = [s for s in self.streams.open() if "agent" in s.state]
        due = None
        if listeners:
            now = self.now_ns()
            times = [dry_at(self.journal(s.state["agent"])) for s in listeners]
            later = [t for t in times if t is not None and t > now]
            due = min(later) if later else None
        self.timer = self.timers.replace(self.timer, due, self.fire)

    async def fire(self, now_ns: int) -> None:
        """Runs while the run's clock stands at now_ns: tell every socket open at the instant its soil dried."""
        try:
            for s in self.streams.open():
                agent = s.state.get("agent")
                due = dry_at(self.journal(agent)) if agent else None
                if due is not None and s.state["since"] <= due <= now_ns and s.state.get("told") != due:
                    s.state["told"] = due
                    await s.send_json({"t": to_text(due), "bed": 1, "notice": "needs water"})
        finally:
            self.arm()                               # re-armed even when a send above raised


if __name__ == "__main__":
    run(Garden)
