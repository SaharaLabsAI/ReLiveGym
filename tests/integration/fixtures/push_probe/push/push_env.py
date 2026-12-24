"""The push probe's environment.

    python -m push_env              # PYTHONPATH=/opt/rgym-env; serves 0.0.0.0:8080

`wss://push.example/v1/stream` (or `ws://` on port 80) takes one kind of text frame, a JSON object:
- `{"action": "schedule", "first_s": 1, "every_s": 60, "count": 3, "burst": 1, "size": 0}`: answered
  `{"type": "scheduled", "first_ns", "now_ns"}`, then `count` instants `every_s` virtual seconds apart, the
  first `first_s` after now; at each, `burst` frames `{"type": "frame", "seq", "due_ns", "sent_ns", "pad"}`
  (`pad`: `size` bytes).
- `{"action": "stall", "at_s": 60, "hold_s": 30}`: answered as above; at the instant, the timer's callback
  blocks for `hold_s` wall seconds, an environment that does not release the clock.

Every instant delivered is a row of /state/push.jsonl: `{rid, k, due_ns, sent_ns, frames}`. `GET /now` answers
the virtual time of the request.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from aiohttp import web

from rgym.env import streams
from rgym.env.runtime import Environment, context, run

NS = 1_000_000_000


class PushProbe(Environment):
    async def authored(self, req: web.Request) -> web.StreamResponse:
        if streams.is_upgrade(req) and req.path == "/v1/stream":
            return await self.streams.serve(req, on_message=self.message, on_close=self.closed)
        if req.path == "/now":
            return self.response(200, json.dumps({"now": context(req).now}), content_type="application/json")
        return self.response(404, "Not Found")

    async def message(self, stream: streams.Stream, data) -> None:
        msg = json.loads(data)
        now = self.now_ns()
        if msg.get("action") == "stall":
            t = now + int(float(msg.get("at_s", 60)) * NS)
            hold_s = float(msg.get("hold_s", 30))
            stream.state["timer"] = self.timers.call_at(t, lambda _now: asyncio.sleep(hold_s))
            await stream.send_json({"type": "scheduled", "first_ns": t, "now_ns": now})
            return
        first = now + int(float(msg.get("first_s", 1)) * NS)
        stream.state.update(first=first, every=int(float(msg.get("every_s", 60)) * NS), count=int(msg.get("count", 1)),
                            burst=int(msg.get("burst", 1)), pad="x" * int(msg.get("size", 0)), k=0)
        await stream.send_json({"type": "scheduled", "first_ns": first, "now_ns": now})
        self.arm(stream)

    def arm(self, s: streams.Stream) -> None:
        st = s.state
        t = st["first"] + st["k"] * st["every"] if st["k"] < st["count"] else None
        st["timer"] = self.timers.replace(st.get("timer"), t, lambda now, s=s: self.fire(s, now))

    async def fire(self, s: streams.Stream, now: int) -> None:
        st = s.state
        if s.closed:
            return
        due = st["first"] + st["k"] * st["every"]
        for b in range(st["burst"]):
            await s.send_json({"type": "frame", "seq": st["k"] * st["burst"] + b, "due_ns": due, "sent_ns": now,
                               "pad": st["pad"]})
        self.record({"rid": s.rid, "k": st["k"], "due_ns": due, "sent_ns": now, "frames": st["burst"]})
        st["k"] += 1
        self.arm(s)

    def closed(self, s: streams.Stream) -> None:
        timer = s.state.get("timer")
        if timer is not None:
            timer.cancel()

    def record(self, row: dict) -> None:
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            with open(Path(self.state_dir) / "push.jsonl", "a") as f:
                f.write(json.dumps(row, separators=(",", ":")) + "\n")
        except OSError:
            pass


if __name__ == "__main__":
    run(PushProbe)
