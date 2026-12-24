# Writing an environment

This page builds a small, complete environment, the garden, from its declaration to its tests, and then tries it by
hand in a shell. Read [Environments](environments.md) first: it explains what an environment is and the eight rules
of [the contract](environments.md#the-contract), which this page puts into code.

The code and the tests on this page are the files of `examples/garden`, byte for byte, and rgym's own unit tests
check that they agree and that the garden answers in process. The transcript in [Run it in a world](#run-it-in-a-world)
is the garden's part of the quick start's first example, which we ran in a world on two Linux machines with a
development version just before the tag.

## The garden

The garden is a toy with made-up rules and no data. It has one bed, and it is small enough to read in one sitting.

| what the agent does | what happens |
|---|---|
| `GET /beds/1` | the bed at now: `{"t", "planted": null}` before planting, else `{"t", "planted", "height_cm", "soil"}` |
| `POST /beds/1/plant` with the form field `seed` | plants the seed at now; planting counts as a watering |
| `POST /beds/1/water` | waters the bed at now |
| plants twice, or waters an empty bed | `409` with `{"error": ...}` |
| listens on the WebSocket `wss://garden.example/notices` | at the instant the soil turns dry, every socket open at that instant receives `{"t", "bed": 1, "notice": "needs water"}` |

The rules: the soil is `moist` for exactly two days after the last watering and `dry` afterwards; the plant grows
2.0 cm for each day the soil is moist; `height_cm` is rounded to one decimal; `t` is the time of the request, in
UTC, to the second. Nothing is queued for a listener that was away.

It puts these rules of [the contract](environments.md#the-contract) into code:

- rule 1, state at the request's time: every answer is computed for the instant of the request;
- rules 3 and 4, a journal brought up to date when asked: only the agent's accepted actions are kept, with their
  times, and nothing runs between requests;
- rule 5, a due time computed from state: the instant the soil turns dry, the last watering plus two days;
- rule 6, lazy equals eager: the feed delivers the notice at that instant without changing the bed.

The runtime keeps rule 7 for you. Rules 2 and 8 do not apply: the garden has no data, and its state at the
window's end follows from its journal.

## The folder

An installed rgym holds the example too, which is how `rgym bash --world examples/garden` finds it. To read and change
its files, clone the repository at the release's tag, with rgym installed as in the
[quick start](quickstart.md#install), and work from the example's folder:

```console
$ git clone --branch v0.1.0 https://github.com/SaharaLabsAI/ReLiveGym
$ cd ReLiveGym/examples/garden
```

```text
examples/garden/
├── world.yaml             the world: the garden and the default environment web
└── envs/garden/
    ├── env.yaml           the declaration
    ├── garden_env.py      the code: one Environment subclass
    ├── tests/
    │   └── test_garden.py its tests, in process, with no Docker
    └── README.md          what it serves, its rules, its known limits
```

Your own environment has the same shape, in `envs/<name>/`, `worlds/<family>/<name>/` or a task's
`envs/<name>/`; the folder's name is its name. Add a `Dockerfile` only when the core image is not enough, and an
`artifacts/` folder only when it mounts data.

## The declaration

`examples/garden/envs/garden/env.yaml`:

```yaml
schema: rgym/env/v1
name: garden
summary: "A one-bed garden with made-up rules: plant a seed, water it, and hear when the soil turns dry."
hosts: [garden.example]
modes: {sim: authored, real: authored}
span: {start: "2026-03-01T09:00:00Z"}
labels: [authored, refused]
entry: garden_env:Garden
writes:
  classifier: generic
  policy: refuse
  signatures:
    - {kind: read, method: POST, path: /beds/1/plant}
    - {kind: read, method: POST, path: /beds/1/water}
feeds:
  - {path: /notices, summary: "A WebSocket that sends a notice at the instant the bed's soil turns dry."}
```

What each key does here (every key is in the [env.yaml reference](reference/env-yaml.md)):

| key | why the garden sets it this way |
|---|---|
| `name` | `garden`, the folder's name; a file whose `name` differs from its folder is refused |
| `summary` | one sentence, printed by `rgym envs show` |
| `hosts` | the one host name it answers for; no other environment of a world may claim it |
| `modes` | `authored` in both modes: a fictional service that answers the same in `sim` and `real`, so the runtime calls the `authored` hook |
| `span` | a start and no end. In `sim` a run whose window starts earlier is refused, and `rgym bash --world` starts its clock at the latest start among the world's environments |
| `labels` | `authored` on the garden's own answers; `refused` on the runtime's refusals |
| `entry` | `module:Class`: rgym imports `garden_env` from this folder, checks that `Garden` is an `Environment`, and serves it |
| `writes` | the generic classifier classes any `POST` with a form body as a write, and a write is refused. In rgym a write is a request that would change something outside the run; a planting changes only the garden's own journal, so the two signatures declare the two `POST` paths as reads. A path matches exactly (or as a prefix when it ends in `*`) and the query is ignored, so `/beds/1/plant/` with a trailing slash would not match. Any other `POST` is refused with `403` |
| `feeds` | the WebSocket at `/notices`, for documentation and `rgym envs show`; it has no effect at run time |

There is no `data` key, because the garden needs no data, and no `image` key: it runs on the core image with its
folder mounted.

## The code

`examples/garden/envs/garden/garden_env.py`:

```python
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
```

What happens to a request, in the order it passes through:

1. **The gate** sends it with its instant in `X-RGYM-Now`; `context(req).now_dt` is that instant as a `datetime`,
   `context(req).agent` the agent.
2. **Write handling.** The two `POST` paths match a read signature; any other `POST` is refused before your code
   runs.
3. **The mode** is `authored`, so the runtime calls `authored(req)` and labels the answer `authored`.
4. **The catch-up.** `bed_at(journal, now)`, a pure function with no clock and no files, computes the bed at the
   request's instant. Every handler calls it first. This is rule 4 by hand: the `advance` hook is not in this
   release.
5. **The action.** A `GET` answers the bed. An accepted `POST` appends one line, with the request's instant, to
   `<state dir>/<agent>/garden.jsonl`, and calls `arm()`, because a watering moves the instant the soil turns dry.
6. **Settling.** Before the answer leaves, the runtime registers the earliest timer with the clock (see rule 7).

And the feed. A WebSocket upgrade on `/notices` goes to `self.streams.serve`, which keeps the socket and reports
its frames to the gate; `opened` records the agent and the socket's opening instant. `arm()` keeps one timer
through `self.timers.replace`: at the earliest instant a listener's soil turns dry, or none when nobody listens, so
an unheard garden costs the clock nothing. In `sim` the clock stops exactly at the timer's time, and `fire` runs
while it stands there: it sends the notice to each socket open at that instant, then re-arms in a `finally` block,
so that a failed send never leaves the feed without its next timer. `opened`, `closed` and every watering call
`arm()` again.

After a restart, `self.journals` is empty, and each agent's journal is read back from its file on first use. The
runtime's `GET /rgym/snapshot` archives the state directory at each checkpoint, journals included.

Hooks and helpers that exist today:

| name | what it is |
|---|---|
| `authored(req)`, `replay(req)` | the hook the runtime calls for the mode in `modes`; it returns the answer |
| `refusal(req, sig)` | the answer to a refused request; default `403 Forbidden` |
| `startup()`, `shutdown()` | at the start and the stop of the environment; call `super()` first |
| `check_restored(info)` | a check of the state a fork started from; default: nothing to check |
| `context(req)` | the request's context: `now`, `now_dt`, `agent`, `body` (when write handling read it), `provenance` |
| `self.response(status, body, content_type=...)` | an answer with the environment's `server_header` and no wall-clock date |
| `self.timers` | `call_at(t_ns, callback)`, `replace(handle, t_ns, callback)`: callbacks at times on the run's clock |
| `self.streams` | `serve(req, on_message=..., on_open=..., on_close=...)` and `open()`: the agent's sockets |
| `self.now_ns()` | now in nanoseconds, from the clock's page |
| `self.state_dir`, `self.config`, `self.agent` | the state directory, the `config` mapping after overrides, the run's agent |

## The tests

`examples/garden/envs/garden/tests/test_garden.py`:

```python
"""Tests of the garden, in-process: no Docker, no clock, no gate. Times are passed as each request's instant."""
import json
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from rgym.env.conformance import (assert_no_wall_timers, assert_provenance_in_mode, assert_restart_equivalence,
                                  assert_stream_synced, assert_writes_contained, running)

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from garden_env import Garden, to_ns  # noqa: E402

SPEC = yaml.safe_load((HERE.parent / "env.yaml").read_text())
HOST = "garden.example"
pytestmark = pytest.mark.asyncio


def at(text: str) -> int:
    """An RFC 3339 time as nanoseconds."""
    return to_ns(datetime.fromisoformat(text.replace("Z", "+00:00")))


def garden(state_dir, mode="sim", now="2026-03-01T09:00:00Z"):
    """A Garden on its own state directory, with a stand-in for the clock's page that the test moves."""
    clock = SimpleNamespace(now=at(now))
    env = Garden(SPEC, mode=mode, state_dir=state_dir, agent="a0")
    env.now_source = lambda: clock.now
    return env, clock


async def body(r):
    return json.loads(await r.read())


async def test_plant_sleep_read(tmp_path):
    env, _ = garden(tmp_path)
    async with running(env) as h:
        r = await h.request("GET", HOST, "/beds/1", now="2026-03-01T09:00:09Z")
        assert await body(r) == {"t": "2026-03-01T09:00:09Z", "planted": None}
        r = await h.request("POST", HOST, "/beds/1/plant", data={"seed": "bean"}, now="2026-03-01T09:00:15Z")
        assert await body(r) == {"t": "2026-03-01T09:00:15Z", "planted": "bean", "height_cm": 0.0, "soil": "moist"}
        r = await h.request("GET", HOST, "/beds/1", now="2026-03-04T09:00:21Z")      # three days later
        assert await body(r) == {"t": "2026-03-04T09:00:21Z", "planted": "bean", "height_cm": 4.0, "soil": "dry"}
        r = await h.request("POST", HOST, "/beds/1/water", now="2026-03-04T09:00:30Z")
        assert await body(r) == {"t": "2026-03-04T09:00:30Z", "planted": "bean", "height_cm": 4.0, "soil": "moist"}
        r = await h.request("POST", HOST, "/beds/1/plant", data={"seed": "pea"}, now="2026-03-04T09:01:00Z")
        assert r.status == 409


async def test_eager_and_lazy_agree(tmp_path):
    """A listener makes the clock stop at the due time; without one, nothing stops. The bed is the same."""
    eager, clock = garden(tmp_path / "eager")
    lazy, _ = garden(tmp_path / "lazy")
    async with running(eager) as h:
        await h.request("POST", HOST, "/beds/1/plant", data={"seed": "bean"}, now="2026-03-01T09:00:15Z")
        clock.now = at("2026-03-01T10:00:00Z")
        ws = await h.ws(HOST, "/notices", now="2026-03-01T10:00:00Z")
        assert eager.timers.earliest() == at("2026-03-03T09:00:15Z")  # two days after the planting
        clock.now = at("2026-03-02T09:00:00Z")                       # a watering moves the due time
        await h.request("POST", HOST, "/beds/1/water", now="2026-03-02T09:00:00Z")
        due = eager.timers.earliest()
        assert due == at("2026-03-04T09:00:00Z")
        clock.now = due                                              # the clock lands on the due time
        await eager.timers.run_due(due)
        assert json.loads((await ws.receive(timeout=3)).data) == {"t": "2026-03-04T09:00:00Z", "bed": 1,
                                                                   "notice": "needs water"}
        assert eager.timers.earliest() is None                       # nothing more to wait for
        eager_bed = await body(await h.request("GET", HOST, "/beds/1", now="2026-03-05T12:00:00Z"))
    async with running(lazy) as h:
        await h.request("POST", HOST, "/beds/1/plant", data={"seed": "bean"}, now="2026-03-01T09:00:15Z")
        await h.request("POST", HOST, "/beds/1/water", now="2026-03-02T09:00:00Z")
        assert lazy.timers.earliest() is None                        # nobody listens: no timer at all
        lazy_bed = await body(await h.request("GET", HOST, "/beds/1", now="2026-03-05T12:00:00Z"))
    assert eager_bed == lazy_bed == {"t": "2026-03-05T12:00:00Z", "planted": "bean", "height_cm": 6.0,
                                     "soil": "dry"}


async def test_writes_are_contained_and_the_feed_is_synced(tmp_path):
    env, _ = garden(tmp_path)
    async with running(env) as h:
        await assert_writes_contained(h)                             # every declared write: never sent on
        r = await h.request("POST", HOST, "/beds/1/harvest", now="2026-03-01T09:00:00Z")
        assert r.status == 403 and r.headers["X-RGYM-Provenance"] == "refused"
        await assert_stream_synced(h, HOST, "/notices", now="2026-03-01T09:00:00Z")


async def test_no_wall_clock_timer_while_serving(tmp_path):
    env, _ = garden(tmp_path)
    async with running(env) as h:
        async with assert_no_wall_timers(h):
            await h.request("POST", HOST, "/beds/1/plant", data={"seed": "bean"}, now="2026-03-01T09:00:15Z")
            await h.request("GET", HOST, "/beds/1", now="2026-03-02T09:00:00Z")
            ws = await h.ws(HOST, "/notices", now="2026-03-02T09:00:00Z")
            await h.request("POST", HOST, "/beds/1/water", now="2026-03-02T09:00:05Z")
            await ws.close()


@pytest.mark.parametrize("mode", ["sim", "real"])
async def test_labels_in_both_modes(tmp_path, mode):
    env, _ = garden(tmp_path, mode=mode)
    async with running(env) as h:
        labels = await assert_provenance_in_mode(h, ("GET", HOST, "/beds/1"), ("POST", HOST, "/beds/1/dig"),
                                                 now="2026-03-01T09:00:00Z")
        assert labels == ["authored", "refused"]


async def test_restart_rebuilds_the_bed(tmp_path):
    async def setup(h):
        await h.request("POST", HOST, "/beds/1/plant", data={"seed": "bean"}, now="2026-03-01T09:00:15Z")
        await h.request("POST", HOST, "/beds/1/water", now="2026-03-02T21:00:00Z")

    await assert_restart_equivalence(lambda d: garden(d)[0], tmp_path / "state", setup=setup,
                                     requests=[("GET", HOST, "/beds/1", {"now": "2026-03-06T00:00:00Z"})])
```

The tests run the environment in process with no Docker and no clock. Each request carries its instant (`now=`),
as the gate's would. `garden()` gives the environment a function to read now from, because the clock's page is not
there in a test, and `eager.timers.run_due(due)` plays the clock's stop at the due time.

What each helper of `rgym.env.conformance` proves:

| helper | what it proves |
|---|---|
| `running(env)` | serves the environment on your machine with a stand-in for the gate; `h.request` and `h.ws` send what the gate would send |
| `assert_writes_contained(h)` | every write that `env.yaml` declares stays inside the environment unless the policy forwards it. The garden declares no write, so the test after it checks that an undeclared `POST` is refused |
| `assert_stream_synced(h, host, path)` | the socket goes through `env.streams.serve`, so in `sim` the gate counts its frames exactly |
| `assert_no_wall_timers(h)` | nothing the environment does while it serves asks for a timer on the wall clock |
| `assert_provenance_in_mode(h, ...)` | each answer's label is one the mode allows and `env.yaml` declares; run in both modes |
| `assert_restart_equivalence(make, state_dir, ...)` | a second instance started on the first one's snapshot answers the same requests the same way |

The test `test_eager_and_lazy_agree` checks rule 6 by hand: one garden with a listener, whose timer fires at the
due time, and one with no listener, give the same bed when asked later. There is no automatic check of rule 6 in
this release.

To run the tests, go to the root of the clone made in [The folder](#the-folder):

```console
$ cd ../..
$ pip install pytest pytest-asyncio
$ python -m pytest -q examples/garden/envs/garden/tests
```

Illustrative output:

```console
.......                                                                  [100%]
7 passed in <wall time>
```

## Run it in a world

`examples/garden/world.yaml` puts the garden in a world with the default environment:

```yaml
schema: rgym/world/v1
environments:
  garden: {use: ./envs/garden}       # a toy environment with made-up rules and no data
  web:    {use: web}                 # the default environment
```

Open a shell in it from the example's folder with `rgym bash --world ./world.yaml`, or by its name from anywhere
with `rgym bash --world examples/garden`.

The garden's part of [the quick start's first example](quickstart.md#example-1-a-shell-in-a-world), as we ran it
(the seconds differ from run to run):

```console
$ rgym bash --world examples/garden
rgym: core image ready · environment garden ready · clock 2026-03-01T09:00:00Z (sim, skip-idle)
agent@devbox:/workspace$ curl -s https://garden.example/beds/1
{"t":"2026-03-01T09:00:09Z","planted":null}
agent@devbox:/workspace$ curl -s -X POST https://garden.example/beds/1/plant -d seed=bean
{"t":"2026-03-01T09:00:15Z","planted":"bean","height_cm":0.0,"soil":"moist"}
agent@devbox:/workspace$ sleep 3d; date -u; curl -s https://garden.example/beds/1
Wed Mar  4 09:00:21 UTC 2026
{"t":"2026-03-04T09:00:21Z","planted":"bean","height_cm":4.0,"soil":"dry"}
agent@devbox:/workspace$ curl -s -X POST https://garden.example/beds/1/water
{"t":"2026-03-04T09:00:30Z","planted":"bean","height_cm":4.0,"soil":"moist"}
agent@devbox:/workspace$ node -e 'new WebSocket("wss://garden.example/notices").onmessage = (m) => { console.log(m.data); process.exit() }'
{"t":"2026-03-06T09:00:30Z","bed":1,"notice":"needs water"}
agent@devbox:/workspace$ exit
exit
```

The clock starts at the garden's `span.start`. `sleep 3d` returns without the wait, because the clock jumps to the
end of the sleep, and the bed has grown because its state is computed for the time of the request. The last
command listens on the feed: nothing happens for two days of the run's clock, and the notice arrives at once in
wall time, because the clock jumps to the garden's timer.

To see the declaration as rgym loaded it, from the example's folder:

```console
$ rgym envs show ./envs/garden
```

It prints the `env.yaml` with every default filled in, the hosts, the modes and the span.

To make an environment of your own from the garden, copy `envs/garden/` to a new folder and change the name in
three places: the folder, `name` in `env.yaml`, and the key in `world.yaml`. Give it host names of its own, rename
the module and the class in `entry`, and replace the rules.

## Before you share it

| check | rule |
|---|---|
| Nothing reads the wall clock while serving: now comes from `context(req)` or `self.now_ns()`. | 1 |
| A read of data keeps only records visible at or before the request's instant. | 2 |
| Every accepted action is a line in a journal under `self.state_dir`, with its time, and state is rebuilt from the journal after a restart (`assert_restart_equivalence`). | 3 |
| Every handler brings state up to the request's instant before it answers; nothing updates state between requests. | 4 |
| No `asyncio.sleep`, `call_later`, wall-clock timeout or heartbeat for anything the agent can observe; anything due later is a timer in `self.timers` (`assert_no_wall_timers`). | 5 |
| A handler never waits for time to pass: it sets a timer and returns. | 5 |
| Acting at the due time or catching up later gives the same state (a test like `test_eager_and_lazy_agree`). | 6 |
| Every WebSocket goes through `self.streams.serve` (`assert_stream_synced`), and a timer callback re-arms in a `finally` block. | 7 |
| A grader can compute the state at the window's end from the journal alone. | 8 |
| `labels` lists every label the answers carry, and the tests pass in each mode you declare (`assert_provenance_in_mode`). | |
| Every `POST` the agent should be able to make is declared as a read, and every other one is refused (`assert_writes_contained`). | |
| The `README.md` says what the environment serves, its data's source and licence, its span and its known limits. | |

The hooks that would make this shorter (`advance`, `next_due`, `on_due`, `finalize`), the journal and feed helpers,
and `rgym env test` are not in this release.

## See also

- [Environments](environments.md): the contract, kinds and labels, feeds and the wire protocol.
- [env.yaml](reference/env-yaml.md): every key of a declaration.
- [task.yaml](reference/task-yaml.md): putting an environment in a task's world.
- [Time](time.md): what moves the clock.
