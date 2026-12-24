"""The environment runtime.

Every environment is an `Environment` served on 0.0.0.0:8080 (RGYM_ENV_HOST and
RGYM_ENV_PORT move it: a service outside compose listens on loopback).
A shared
environment is only an `env.yaml` on the plain class (its `entry` is
rgym.env.passthrough); a task environment subclasses it and overrides hooks,
and its env.yaml names the class (`entry: venue_env:Venue`). The container
runs `python -m rgym.env <entry>` (__main__.py):

    from rgym.env.runtime import Environment, context, run

    class Venue(Environment):
        async def refusal(self, req, sig):            # its own refusal bytes
            context(req).guessed = True               # flag bytes not traced to a capture
            return self.response(200, b'{"status":"err"}', content_type="application/json")

    if __name__ == "__main__":                        # optional: also runs as `python -m venue_env`
        run(Venue)

Environment variables (rendered by the driver): RGYM_ENV_SPEC (the
merged env.yaml as JSON), RGYM_MODE (real | sim), RGYM_ENV_NAME, RGYM_EGRESS (the
gate's world egress listener), RGYM_GATE_CONTROL (the gate's control API: GET
/usage, and the streams' POST /stream/sync), RGYM_CLOCK (the clock's control
API: POST /env_deadline and /env_wait, for timers), RGYM_STATE_DIR (default
/state), RGYM_AGENT, RGYM_EPISODE; and, never from the driver, RGYM_ENV_HOST and
RGYM_ENV_PORT (the listen address, default HOST:PORT).

Data. Each data entry of env.yaml is a read-only folder at its mount, named in RGYM_DATA_<NAME> (`data_dir`). An
entry whose env.yaml has a `fetch` block is given to a run by day: RGYM_DATA_<NAME>_DAYS then holds the first and
last day of each part the run has (`data_days`). The folder at the mount is the artifact's folder on the host, and
it may hold more days than these: days another run fetched, later days too. So an environment serves no day outside
the days `data_days` gives, and never works its days out from what the folder holds: only then is a run the same
on every machine, whatever else was fetched there. Without the variable the run has the whole artifact.
`data_has_day(name, part, day)` is the check to make before a day's file is opened, and before a day is listed.

Server push (streams.py):
`env.timers` schedules callbacks on virtual realtime nanoseconds, `env.streams`
serves the agent's WebSockets with exact accounting at the gate in sim, and
`env.now_ns()` reads the clock's page. Both are made on first use, except that
in sim with RGYM_CLOCK the timers are made at start-up, whose one clock call
clears a deadline a previous process of this environment left (a restart).
In sim every agent request ends settled (`streams.settle`): a timer its hook
set is registered with the clock, and a frame it wrote to a stream confirmed
by the gate, before the response leaves (a hook that prepares its own
streamed response has sent its head by then: streams.py). Never a wall-clock timer while
serving in sim; real-mode work that recurs (live ingestion) runs on the same
timers, which fire on the wall clock there.

A first-party service (the environment is itself the product, such as a
news API; modes {sim: replay, real: authored}) answers from its own
ingestion in real mode: its `authored` hook sets `context(req).provenance` to
`live` on data it ingested live, and keeps `authored` on its own pages.

A request from the gate carries X-RGYM-Now, X-RGYM-Agent, X-RGYM-Episode,
X-RGYM-Request, X-RGYM-Port and X-RGYM-Scheme; they become the request's
`RequestContext` (`context(req)`). Each request then goes through:
1. write handling: the environment's signatures, then the generic classifier
   (`classifier: generic`), else a read. A write is refused unless the policy
   is `forward`, the signature is not `always_refuse` and the mode is real;
   with `writes.require_browser` (browser.py), a mutating request that is
   not a browser form submission is refused 403 too, and every mutating request
   leaves a row in <state_dir>/browser_writes.jsonl;
2. the behaviour of the mode: pass-through | refuse | authored | replay.

Every response to such a request carries X-RGYM-Provenance, X-RGYM-Source and
X-RGYM-Rule (the gate captures and strips them). `<rule>;guessed` marks bytes
that no capture backs, such as the default refusal. The label is
checked (`provenance_issue`): it must be one this mode may produce
(`live` in real mode only; `recorded`, `history`, `archive`, `filtered` in
sim only) and one env.yaml's `labels` lists or the runtime sets itself
in this mode (`refused`; `live` for pass-through; `authored` for that
behaviour). A response that breaks this is served unchanged: its row gets
`provenance_check: unknown | mode | undeclared`, the first of each kind a
`provenance_mismatch` warning, `env.provenance_mismatches` counts them, and
the response carries X-RGYM-Provenance-Check, which the gate writes into its
ledger row and counts in `/stats` (status.json's `provenance_mismatches`).
A spec without a `labels` list (tests) is checked by mode only. aiohttp's own
`Server` header and its wall-clock `Date` are removed, so `Server` is the
host's (pass-through), the environment's `server_header` (responses the
runtime builds), or absent (the gate then adds `server_header`).

A hook that raises `Drop` ends the request without a response: the
connection is aborted and the row says `decision: dropped`. The gate's client re-sends a
dropped request once with the same X-RGYM-Request; the runtime remembers the
ids it dropped and drops a re-sent one at once, before any hook runs, so a
hook that delays and then drops costs its delay once (the row of the re-send
repeats the first drop's fields and adds `resent: true`). A pass-through
whose world gives no response head drops the same way (passthrough.py).

`/rgym/health` and `/rgym/snapshot` are served only to callers without
X-RGYM-Request; agent traffic to `/rgym/*` is handled like any other path.
One JSON line per request goes to stderr (logger `rgym.env`).

A start on a restored state (a fork): the
restore helper extracts an `/rgym/snapshot` into the state directory and writes `<state_dir>/.rgym-restored.json` (`info`:
`parent`, `checkpoint`, `t_ns`). When the environment has started (its `startup` done), the runtime runs the hook
`check_restored(info) -> {"ok", "detail"}` once, in the background: the server answers meanwhile, so a check that takes
long never holds the stack's start. When the hook returns or raises (a failed check, the exception's text as
`detail`), the marker is replaced by `.rgym-restored.done.json` holding the outcome, so a later restart does not check
again and still reports it; a stop during the check leaves the marker, and the next start checks again. `/rgym/health`
then carries `"restored": {"state": "checking" | "ok" | "failed", "detail", "parent", "checkpoint", "t_ns"}` (absent
without either file); its `ok` stays true in every state, the outcome is `restored.state`. `/rgym/snapshot` leaves the
`.rgym-restored*` files out. What a restart forgets (`restart_loses` in env.yaml) is `env.restart_loses`. An
environment whose state directory holds neither file behaves exactly as without this.
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import secrets
import sys
import tarfile
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Mapping

import aiohttp
import yarl
from aiohttp import web
from aiohttp.http import SERVER_SOFTWARE
from multidict import CIMultiDict

from . import browser, passthrough, streams
from .signatures import Signature, classify_generic, match_http, match_ws, needs_body, parse_all

__all__ = ["Drop", "Environment", "RequestContext", "WsConn", "context", "run", "data_dir", "data_days",
           "data_has_day", "HOST", "PORT", "IDLE_TIMEOUT_S"]

HOST = "0.0.0.0"
PORT = 8080
IDLE_TIMEOUT_S = 300.0                  # between chunks, both legs; no total timeout
MODES = ("real", "sim")
BEHAVIOURS = ("pass-through", "replay", "authored", "refuse", None)
GUESSED = ";guessed"
# The modes each provenance label may appear in. `live` (pass-through, or a first-party service's own live
# ingestion) is real mode only; the replayed kinds are sim only; the rest appear in both, `simulated` (an answer
# that a simulator of a counterpart generated) among them.
PROVENANCE_MODES: dict[str, tuple[str, ...]] = {
    "live": ("real",), "recorded": ("sim",), "history": ("sim",), "archive": ("sim",), "filtered": ("sim",),
    "overlay": MODES, "authored": MODES, "refused": MODES, "simulated": MODES}
PROVENANCE_CHECK = "X-RGYM-Provenance-Check"      # on a response whose label breaks the rules: why (the gate strips it)
_MAX_HEADER = 65536
_DROP_MEMORY = 1024                     # dropped request ids remembered for their re-send
# a start on a restored state: the restore helper's marker, the check's record
RESTORED = ".rgym-restored.json"
RESTORED_DONE = ".rgym-restored.done.json"
RESTORED_PREFIX = ".rgym-restored"        # both, and the record's temporary file: never in a snapshot

log = logging.getLogger("rgym.env")


def _data_var(name: str) -> str:
    return "RGYM_DATA_" + name.upper().replace("-", "_")


def data_dir(name: str, environ: Mapping[str, str] | None = None) -> Path:
    """The folder of the data entry `name` in this container: its mount, from RGYM_DATA_<NAME>. KeyError when the
    run gives the environment no such entry (an optional entry the run left out)."""
    return Path((os.environ if environ is None else environ)[_data_var(name)])


def data_days(name: str, environ: Mapping[str, str] | None = None) -> dict[str, tuple[date, date]] | None:
    """The days this run gives the data entry `name`: {part: (first day, last day)}, both included, from
    RGYM_DATA_<NAME>_DAYS; a part the run does not have is absent. None when the run gives the entry whole (the
    variable is not set). The folder at the entry's mount may hold other days (the module docstring): an
    environment answers from these days only."""
    text = (os.environ if environ is None else environ).get(_data_var(name) + "_DAYS")
    if not text:
        return None
    return {part: (date.fromisoformat(days["first"]), date.fromisoformat(days["last"]))
            for part, days in json.loads(text).items()}


def data_has_day(name: str, part: str, day: date, environ: Mapping[str, str] | None = None) -> bool:
    """Whether this run was given the day `day` of the part `part` of the data entry `name` (data_days): what an
    environment asks before it opens, or lists, a day's file. True for every day when the run has the entry whole
    (no days variable); False for a part the run does not have and for a day outside the part's first and last
    day, whatever the folder at the mount holds."""
    days = data_days(name, environ)
    if days is None:
        return True
    return part in days and days[part][0] <= day <= days[part][1]


class Drop(Exception):
    """Raised by a hook: the request gets no response, the connection dies under the agent.

    A world that gives no answer (a timeout, a refused connect) is a dead connection to a client, not a
    page; an environment can only answer, delay or drop. The gate relays the drop as a dead agent
    connection. The row keeps the hook's provenance and says `decision: dropped`, with `detail` when
    given (the request context's own `detail` wins when set).

    Idempotency: the gate's client re-sends a dropped request once, with the same X-RGYM-Request (aiohttp
    itself for GET and the other idempotent methods, on any connection; the gate for the rest, on a
    kept-alive one). The runtime drops a re-sent id again by itself, at once and before any hook
    (`_DROP_MEMORY` ids are remembered), so a hook that holds a request and then drops it holds it once
    and needs no memory of its own."""

    def __init__(self, detail: str | None = None) -> None:
        super().__init__(detail or "dropped")
        self.detail = detail


# ------------------------------------------------------------------ request context

@dataclass
class RequestContext:
    """What the gate told us about a request, and what the runtime decided about it."""
    rid: str | None                     # X-RGYM-Request; None: not agent traffic
    now: str | None                     # X-RGYM-Now (ISO-8601 UTC, page time at request start)
    agent: str | None
    episode: str | None
    scheme: str                         # agent-side scheme: https | http
    port: int                           # agent-side port
    host: str                           # Host as sent, lower-case, without its port
    method: str
    path: str                           # raw path and query
    body: bytes | None = None           # set when write handling had to read it
    decision: str = ""                  # read | forward | refuse
    reason: str = ""                    # why refused: write | browser | behaviour | transport | gate
    rule: str = "none"                  # <env>:<index> | generic:<rule> | none
    sig: Signature | None = None
    provenance: str = ""                # live | refused | authored | recorded | ...
    source: str = ""
    guessed: bool = False
    detail: str | None = None
    resent: bool = False                # the re-send of a dropped request, dropped again by the runtime
    status: int | None = None           # set once a streamed response or a socket has started
    frames: dict[str, int] = field(default_factory=lambda: {"c2s": 0, "s2c": 0, "refused": 0})
    _egress_rid: str | None = None

    @classmethod
    def from_request(cls, req: web.BaseRequest) -> "RequestContext":
        h = req.headers
        scheme = (h.get("X-RGYM-Scheme") or "https").lower()
        default = 443 if scheme == "https" else 80
        try:
            port = int(h.get("X-RGYM-Port") or default)
        except ValueError:
            port = default
        return cls(rid=h.get("X-RGYM-Request"), now=h.get("X-RGYM-Now"), agent=h.get("X-RGYM-Agent"),
                   episode=h.get("X-RGYM-Episode"), scheme=scheme, port=port, host=_bare_host(h.get("Host", "")),
                   method=req.method, path=req.raw_path)

    @property
    def is_agent(self) -> bool:
        return self.rid is not None

    @property
    def egress_rid(self) -> str:
        """X-RGYM-Request for the world leg: the agent leg's id, else a fresh `w-<hex>`."""
        if self.rid:
            return self.rid
        if self._egress_rid is None:
            self._egress_rid = new_world_rid()
        return self._egress_rid

    def target(self, ws: bool = False) -> str:
        """X-RGYM-Target: `https://host[:port]` (or `wss://`), the port omitted when it is the default."""
        scheme = self.scheme if not ws else ("wss" if self.scheme == "https" else "ws")
        default = 443 if self.scheme == "https" else 80
        return f"{scheme}://{self.host}" + ("" if self.port == default else f":{self.port}")

    @property
    def rule_header(self) -> str:
        return self.rule + (GUESSED if self.guessed else "")

    @property
    def now_dt(self) -> datetime | None:
        return datetime.fromisoformat(self.now.replace("Z", "+00:00")) if self.now else None


CTX = web.RequestKey("rgym_context", RequestContext)
KEEP_DATE = web.ResponseKey("rgym_keep_date", bool)


def context(req: web.BaseRequest) -> RequestContext:
    """The `RequestContext` of a request the runtime is handling."""
    return req[CTX]


def new_world_rid() -> str:
    return "w-" + secrets.token_hex(8)


def _bare_host(host: str) -> str:
    host = host.strip().lower()
    if host.startswith("["):                    # [v6]:port
        return host.split("]", 1)[0] + "]"
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


@dataclass
class WsConn:
    """One relayed WebSocket: the agent's socket (`agent`, terminated here) and the world leg."""
    req: web.Request
    ctx: RequestContext
    agent: web.WebSocketResponse
    upstream: aiohttp.ClientWebSocketResponse


# ------------------------------------------------------------------ the environment

class Environment:
    """Base class of every environment. Subclass and override the hooks."""

    def __init__(self, spec: Mapping[str, Any], *, mode: str, name: str | None = None, egress: str | None = None,
                 state_dir: str | os.PathLike = "/state", agent: str | None = None,
                 episode: str | None = None, clock_url: str | None = None,
                 gate_control_url: str | None = None) -> None:
        if mode not in MODES:
            raise ValueError(f"RGYM_MODE must be real or sim, not {mode!r}")
        self.spec: dict[str, Any] = dict(spec)
        self.name: str = name or self.spec["name"]
        self.mode = mode
        self.agent, self.episode = agent, episode
        self.state_dir = Path(state_dir)
        self.egress = egress.rstrip("/") if egress else None
        writes = self.spec.get("writes") or {}
        self.policy: str = writes.get("policy", "refuse")
        self.classifier: str = writes.get("classifier", "generic")
        if self.policy not in ("refuse", "forward") or self.classifier not in ("generic", "none"):
            raise ValueError(f"{self.name}: writes.policy must be refuse|forward and classifier generic|none")
        self.signatures: tuple[Signature, ...] = parse_all(writes.get("signatures") or (),
                                                            f"{self.name}.writes.signatures")
        self.require_browser: bool = bool(writes.get("require_browser", False))     # src/rgym/env/browser.py
        self.behaviour: str | None = (self.spec.get("modes") or {}).get(mode)       # env.yaml's `modes`
        if self.behaviour not in BEHAVIOURS:
            raise ValueError(f"{self.name}: unknown behaviour {self.behaviour!r}")
        if self.behaviour == "pass-through" and not self.egress:
            raise ValueError(f"{self.name}: pass-through needs RGYM_EGRESS")
        self.server_header: str = self.spec.get("server_header") or "nginx"
        # the provenance check: the labels env.yaml says its hooks produce (`labels`), plus those the runtime sets
        # itself in this mode (its refusals; pass-through's `live`; `authored`, the default of that behaviour)
        self.declared_provenance: frozenset[str] | None = (
            frozenset(self.spec["labels"]) if isinstance(self.spec.get("labels"), (list, tuple)) else None)
        self._own_provenance = frozenset({"refused"} | ({"live"} if self.behaviour == "pass-through" else set())
                                         | ({"authored"} if self.behaviour == "authored" else set()))
        self.provenance_mismatches = 0                       # responses whose label broke the rules (logged)
        self._mismatch_seen: set[tuple[str, str]] = set()
        self.config: dict[str, Any] = dict(self.spec.get("config") or {})
        self.session: aiohttp.ClientSession | None = None
        self._dropped: OrderedDict[str, tuple] = OrderedDict()      # rid -> the first drop's row fields
        # server push (streams.py): from_environ passes them, so a subclass's constructor may already set a
        # timer; tests set them, or `now_source`, directly
        self.clock_url: str | None = clock_url.rstrip("/") if clock_url else None              # RGYM_CLOCK
        self.gate_control_url: str | None = gate_control_url.rstrip("/") if gate_control_url else None   # RGYM_GATE_CONTROL
        self.page_path: str = "/run/vtime/now"         # the clock's page (streams.PAGE_PATH)
        self.now_source: Callable[[], int] | None = None    # virtual realtime ns, in place of the page
        self._timers: streams.Timers | None = None
        self._streams: streams.StreamHub | None = None
        # what a restart forgets (env.yaml `restart_loses`); else the class's own RESTART_LOSES, for an
        # environment whose env.yaml a published world's lock pins; () when neither says
        self.restart_loses: tuple[str, ...] = tuple(self.spec.get("restart_loses")
                                                    or getattr(type(self), "RESTART_LOSES", ()))
        # the check of a restored state (module docstring): /rgym/health's `restored`, None without a marker
        self.restored: dict[str, Any] | None = None
        self._restored_task: asyncio.Task | None = None

    @classmethod
    def from_environ(cls, environ: Mapping[str, str] | None = None) -> "Environment":
        e = os.environ if environ is None else environ
        return cls(json.loads(e["RGYM_ENV_SPEC"]), mode=e["RGYM_MODE"], name=e.get("RGYM_ENV_NAME") or None,
                   egress=e.get("RGYM_EGRESS") or None, state_dir=e.get("RGYM_STATE_DIR") or "/state",
                   agent=e.get("RGYM_AGENT") or None, episode=e.get("RGYM_EPISODE") or None,
                   clock_url=e.get("RGYM_CLOCK") or None, gate_control_url=e.get("RGYM_GATE_CONTROL") or None)

    # ---- server push (streams.py): made on first use

    @property
    def timers(self) -> "streams.Timers":
        """Callbacks on virtual realtime nanoseconds (streams.Timers)."""
        if self._timers is None:
            self._timers = streams.Timers(name=self.name, mode=self.mode, clock_url=self.clock_url,
                                          now_ns=self.now_source, page_path=self.page_path,
                                          after_stop=self._after_stop)
        return self._timers

    @property
    def streams(self) -> "streams.StreamHub":
        """The agent's WebSockets served by this environment (streams.StreamHub)."""
        if self._streams is None:
            self._streams = streams.StreamHub(name=self.name, mode=self.mode, gate_url=self.gate_control_url,
                                              timers=lambda: self._timers)
        return self._streams

    def now_ns(self) -> int:
        """Virtual realtime now in nanoseconds (the clock's page). A request's own now is `context(req).now`."""
        return self.timers.now_ns()

    async def _after_stop(self) -> None:
        if self._streams is not None:
            await self._streams.sync()

    # ---- lifecycle (override with super() calls)

    async def startup(self) -> None:
        if self.mode == "sim" and self.clock_url is not None:
            self.timers                            # made now: start() clears a previous process's deadline and hold
        if self._timers is not None:
            await self._timers.start()             # a timer set before the server ran is registered or armed
        self.session = aiohttp.ClientSession(
            auto_decompress=False, cookie_jar=aiohttp.DummyCookieJar(), trust_env=False,
            connector=aiohttp.TCPConnector(limit=0, use_dns_cache=False),
            timeout=aiohttp.ClientTimeout(total=None, sock_connect=30, sock_read=IDLE_TIMEOUT_S),
            skip_auto_headers=("User-Agent", "Accept", "Accept-Encoding", "Content-Type"),
            max_line_size=_MAX_HEADER, max_field_size=_MAX_HEADER)

    async def shutdown(self) -> None:
        if self._timers is not None:
            await self._timers.close()             # releases a hold it still has at the clock
        if self._streams is not None:
            await self._streams.close()
        if self.session is not None:
            await self.session.close()

    def app(self) -> web.Application:
        """The aiohttp application: one catch-all route, headers stamped just before they are sent."""
        app = web.Application(client_max_size=0,
                              handler_args={"max_line_size": _MAX_HEADER, "max_field_size": _MAX_HEADER})
        app.router.add_route("*", "/{tail:.*}", self._entry)
        app.on_response_prepare.append(self._stamp)

        async def _start(_app: web.Application) -> None:
            await self.startup()
            self._begin_restored()                 # after the subclass's startup: its world is there to check against

        async def _stop(_app: web.Application) -> None:
            task, self._restored_task = self._restored_task, None
            if task is not None and not task.done():
                task.cancel()                      # the marker stays: the next start checks again
                await asyncio.gather(task, return_exceptions=True)
            await self.shutdown()
        app.on_startup.append(_start)
        app.on_cleanup.append(_stop)
        return app

    # ---- dispatch

    async def handle(self, req: web.Request) -> web.StreamResponse:
        """Write handling, then the behaviour of the mode."""
        ctx = context(req)
        cls, ctx.rule, ctx.sig = await self.classify(req)
        ctx.decision = self.decide(cls, ctx.sig)
        if ctx.decision == "refuse":
            return await self._refuse(req, ctx.sig, "write")
        if self.require_browser and req.method in browser.MUTATING:
            fp = browser.fingerprint(req.headers)
            ok = browser.is_form_submission(fp)
            browser.record(self.state_dir, {"at": ctx.now, "host": ctx.host, "method": req.method,
                                            "path": ctx.path, "accepted": ok, "headers": fp})
            if not ok:
                ctx.decision, ctx.reason, ctx.provenance, ctx.source = "refuse", "browser", "refused", self.name
                ctx.detail = "not a browser form submission"
                return self.response(403, browser.REFUSAL, content_type="text/plain; charset=utf-8")
        if self.behaviour == "pass-through":
            ctx.provenance, ctx.source = "live", ctx.target()
            if _is_upgrade(req):
                return await passthrough.ws_relay(self, req)
            return await passthrough.forward(self, req)
        if self.behaviour == "authored":
            ctx.provenance, ctx.source = "authored", self.name
            return await self.authored(req)
        if self.behaviour == "replay":
            ctx.provenance, ctx.source = "recorded", self.name
            return await self.replay(req)
        ctx.rule, ctx.sig = "none", None        # behaviour refuse (or not built): every request
        return await self._refuse(req, None, "behaviour")

    async def classify(self, req: web.Request) -> tuple[str, str, Signature | None]:
        """(read | write, rule, signature). Reads the body only when a rule may need it."""
        ctx = context(req)
        paths = [req.path] + ([ctx.path.split("?", 1)[0]] if ctx.path.split("?", 1)[0] != req.path else [])
        need = any(needs_body(self.signatures, ctx.host, req.method, p, generic=self.classifier == "generic")
                   for p in paths)
        if need and req.body_exists:
            ctx.body = await req.read()
        elif need:
            ctx.body = b""
        for p in paths:                         # the decoded path first: the host decodes it too
            hit = match_http(self.signatures, ctx.host, req.method, p, ctx.body)
            if hit is not None:
                i, sig = hit
                return sig.kind, f"{self.name}:{i}", sig
        if self.classifier == "generic":
            cls, rule = classify_generic(req.method, req.path, ctx.body)
            return cls, rule, None
        return "read", "none", None

    def classify_frame(self, host: str, text: str, path: str | None = None) -> tuple[str, str, Signature | None]:
        """A text frame from the agent toward upstream: (read | write, rule, signature). `path` is the
        upgrade request's."""
        hit = match_ws(self.signatures, host, text, path)
        if hit is not None:
            i, sig = hit
            return sig.kind, f"{self.name}:{i}", sig
        return "read", "generic:ws_frame" if self.classifier == "generic" else "none", None

    def decide(self, cls: str, sig: Signature | None) -> str:
        """read | forward | refuse. `forward` in sim is refused: a declared difference between the modes."""
        if cls == "read":
            return "read"
        if self.policy == "forward" and self.mode == "real" and not (sig is not None and sig.always_refuse):
            return "forward"
        return "refuse"

    def provenance_issue(self, label: str | None) -> str | None:
        """Why a response's provenance label breaks the rules, or None: ``unknown`` (not a label
        of the table), ``mode`` (not one this mode may produce: `live` in sim, a replayed kind in real mode), or
        ``undeclared`` (neither in env.yaml's `labels` nor set by the runtime itself in this mode). A
        mismatch is logged, flagged and counted, never refused."""
        label = label or "none"
        modes = PROVENANCE_MODES.get(label)
        if modes is None:
            return "unknown"
        if self.mode not in modes:
            return "mode"
        if self.declared_provenance is not None and label not in self.declared_provenance \
                and label not in self._own_provenance:
            return "undeclared"
        return None

    def _note_mismatch(self, ctx: RequestContext, issue: str) -> None:
        """Count one response whose label broke the rules; the first of each (label, issue) is also a warning
        row of its own (every request row carries `provenance_check`)."""
        self.provenance_mismatches += 1
        key = (ctx.provenance or "none", issue)
        if key not in self._mismatch_seen:
            self._mismatch_seen.add(key)
            log.warning("%s", json.dumps({"env": self.name, "event": "provenance_mismatch", "rid": ctx.rid,
                                          "provenance": key[0], "issue": issue, "mode": self.mode,
                                          "declared": sorted(self.declared_provenance or ())},
                                         separators=(",", ":")))

    async def _refuse(self, req: web.Request, sig: Signature | None, reason: str) -> web.StreamResponse:
        ctx = context(req)
        ctx.decision, ctx.reason, ctx.provenance, ctx.source = "refuse", reason, "refused", self.name
        return await self.refusal(req, sig)

    # ---- hooks (all optional)

    async def refusal(self, req: web.Request, sig: Signature | None) -> web.StreamResponse:
        """A refused request. Default: 403 text/plain `Forbidden`, flagged guessed."""
        context(req).guessed = True
        return self.response(403, b"Forbidden", content_type="text/plain")

    async def ws_refusal(self, conn: WsConn, frame: str, sig: Signature | None) -> None:
        """A refused agent→upstream text frame, which is never relayed. Default: close the agent's socket 1008."""
        await conn.agent.close(code=aiohttp.WSCloseCode.POLICY_VIOLATION)

    async def replay(self, req: web.Request) -> web.StreamResponse:
        """Sim behaviour `replay`. Set `context(req).provenance` to what was served."""
        raise NotImplementedError

    async def authored(self, req: web.Request) -> web.StreamResponse:
        """Behaviour `authored`: the task's fictional service, the same in both modes; or, in real mode, a
        first-party service's own, which sets `context(req).provenance = "live"` on data it ingested
        live (the runtime has set `authored`)."""
        raise NotImplementedError

    # ---- helpers for subclasses

    def response(self, status: int, body: bytes | str = b"", *, content_type: str | None = "text/plain",
                 headers: Mapping[str, str] | None = None) -> web.Response:
        """A response the environment builds itself: its `server_header`, no wall-clock Date."""
        resp = web.Response(status=status, body=body.encode() if isinstance(body, str) else body)
        if content_type is not None:
            resp.headers["Content-Type"] = content_type
        resp.headers["Server"] = self.server_header
        for k, v in (headers or {}).items():
            resp.headers[k] = v
        return resp

    def egress_request(self, method: str, url: str, *, headers: Mapping[str, str] | None = None,
                       rid: str | None = None, **kw: Any):
        """The environment's own outbound request through the gate, e.g. a `sources` fetch.

        Use as `async with env.egress_request("GET", "https://host/path") as r:`."""
        if not self.egress or self.session is None:
            raise RuntimeError(f"{self.name}: no egress")
        u = yarl.URL(url)
        if u.scheme not in ("https", "http") or not u.host:
            raise ValueError(f"egress url must be http(s)://host/…: {url!r}")
        h = CIMultiDict(headers or {})
        h["Host"] = u.raw_authority
        h["X-RGYM-Target"] = f"{u.scheme}://{u.raw_authority}"
        h["X-RGYM-Request"] = rid or new_world_rid()
        return self.session.request(method, yarl.URL(self.egress + (u.raw_path_qs or "/"), encoded=True),
                                    headers=h, allow_redirects=False, **kw)

    async def snapshot(self) -> bytes:
        """A tar of the state directory (`/rgym/snapshot`), without the restore markers. Override to quiesce first
        (and pass `snapshot_filter` to every `tar.add`)."""
        def _tar() -> bytes:
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w") as tar:
                if self.state_dir.is_dir():
                    tar.add(self.state_dir, arcname="state", filter=self.snapshot_filter)
            return buf.getvalue()
        return await asyncio.get_running_loop().run_in_executor(None, _tar)

    @staticmethod
    def snapshot_filter(member: tarfile.TarInfo) -> tarfile.TarInfo | None:
        """`tarfile`'s filter for a snapshot whose members sit under `state/`: the `.rgym-restored*` files at the top of
        the state directory stay out, so a fork of a fork starts from its own marker only."""
        top, _, rest = member.name.partition("/")
        if top == "state" and rest and "/" not in rest and rest.startswith(RESTORED_PREFIX):
            return None
        return member

    # ---- a start on a restored state (module docstring)

    async def check_restored(self, info: dict) -> dict:
        """Check the state a restore put in the state directory, once, in the background after the start: return
        `{"ok": bool, "detail": ...}` (more keys are allowed and ignored). `info` is the marker's content (`parent`,
        `checkpoint`, `t_ns`). Override in an environment that keeps a view to compare with; run heavy work
        off the event loop, since the server answers meanwhile. Raising is a failed check. Default: nothing to check."""
        return {"ok": True, "detail": "no check"}

    def _begin_restored(self) -> None:
        """At the start: a marker starts the check in the background; a record of an earlier check is reported again."""
        marker, done = self.state_dir / RESTORED, self.state_dir / RESTORED_DONE
        try:
            if marker.is_file():
                try:
                    info = json.loads(marker.read_text(encoding="utf-8"))
                    if not isinstance(info, dict):
                        raise ValueError("not a JSON object")
                except (OSError, ValueError) as e:
                    self._end_restored({}, "failed", f"the marker {RESTORED} is unreadable: {e}")
                    return
                self.restored = _restored_doc(info, "checking", None)
                self._restored_task = asyncio.ensure_future(self._run_restored_check(info))
            elif done.is_file():
                try:
                    doc = json.loads(done.read_text(encoding="utf-8"))
                    if not isinstance(doc, dict) or doc.get("state") not in ("ok", "failed"):
                        raise ValueError("not a check's record")
                except (OSError, ValueError) as e:
                    doc = _restored_doc({}, "failed", f"the record {RESTORED_DONE} is unreadable: {e}")
                self.restored = doc
        except OSError:                             # an unreadable state directory: no restore to report
            log.exception("%s: reading the restore marker failed", self.name)

    async def _run_restored_check(self, info: dict) -> None:
        """The hook, then its outcome recorded. Only a cancellation (a stop) leaves the marker in place."""
        await asyncio.sleep(0)                      # once the start is over: the server binds first
        try:
            res = await self.check_restored(info)
            if not isinstance(res, Mapping):
                raise TypeError(f"check_restored returned {type(res).__name__}, not a mapping")
            state, detail = ("ok" if res.get("ok") is True else "failed"), res.get("detail")
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("%s: the check of the restored state raised", self.name)
            state, detail = "failed", f"{type(e).__name__}: {e}"
        self._end_restored(info, state, detail)

    def _end_restored(self, info: dict, state: str, detail: Any) -> None:
        """Record the outcome: `restored` in memory, `.rgym-restored.done.json` written (atomically) in place of the
        marker. A state directory that refuses the write keeps the outcome in memory only, logged."""
        self.restored = _restored_doc(info, state, detail)
        log.info("%s", json.dumps({"env": self.name, "event": "restored-check", **self.restored},
                                  separators=(",", ":"), default=str))
        try:
            tmp = self.state_dir / (RESTORED_DONE + ".tmp")
            tmp.write_text(json.dumps(self.restored, indent=1, default=str) + "\n", encoding="utf-8")
            os.replace(tmp, self.state_dir / RESTORED_DONE)
            (self.state_dir / RESTORED).unlink(missing_ok=True)
        except OSError:
            log.exception("%s: recording the check of the restored state failed", self.name)

    # ---- internals

    async def _entry(self, req: web.Request) -> web.StreamResponse:
        if req.path.startswith("/rgym/") and "X-RGYM-Request" not in req.headers:
            resp = await self._state(req)
            _log({"env": self.name, "rid": None, "method": req.method, "path": req.raw_path, "decision": "state",
                  "status": resp.status})
            return resp
        ctx = req[CTX] = RequestContext.from_request(req)
        resp: web.StreamResponse | None = None
        dropped = False
        mark = self._timers.seq if self._timers is not None else 0     # timers set after it are this request's
        try:
            if ctx.rid is not None and ctx.rid in self._dropped:
                self._drop_again(ctx)
            resp = await self.handle(req)
        except Drop as e:                       # nothing is written; the row is not an error row
            ctx.decision, dropped = "dropped", True
            ctx.detail = ctx.detail or e.detail
            self._remember_drop(ctx)            # before the abort: the re-send follows the peer's disconnect
            if req.transport is not None:
                req.transport.abort()
        except NotImplementedError:
            ctx.provenance, ctx.source, ctx.rule, ctx.guessed = "refused", self.name, "none", True
            ctx.detail = f"behaviour {self.behaviour} not built"
            resp = self.response(501, b"Not Implemented")
        except asyncio.CancelledError:          # the gate went away (aiohttp handler cancellation)
            ctx.detail = ctx.detail or "cancelled"
            raise
        except Exception as e:                  # a bug: answered, logged, never silent
            ctx.provenance, ctx.source, ctx.rule, ctx.guessed = "refused", self.name, "none", True
            ctx.detail = f"error {type(e).__name__}: {e}"
            if ctx.reason == "":
                ctx.reason = "error"
            log.exception("%s: handler error", self.name)
            resp = self.response(500, b"Internal Server Error")
        finally:
            row = {"t": ctx.now, "env": self.name, "rid": ctx.rid or ctx._egress_rid, "method": ctx.method,
                   "host": ctx.host, "path": ctx.path, "decision": ctx.decision, "rule": ctx.rule_header,
                   "provenance": ctx.provenance, "status": resp.status if resp is not None else ctx.status}
            if ctx.reason:
                row["reason"] = ctx.reason
            if ctx.detail:
                row["detail"] = ctx.detail
            if ctx.resent:
                row["resent"] = True
            if ctx.status == 101:
                row["frames"] = dict(ctx.frames)
            if resp is not None or ctx.status is not None:      # a response went out (a drop has none)
                issue = self.provenance_issue(ctx.provenance)
                if issue is not None:
                    row["provenance_check"] = issue
                    self._note_mismatch(ctx, issue)
            _log(row)
        if self.mode == "sim" and (self._timers is not None or self._streams is not None):
            # an upgrade ends with its socket, and its opening, frames and close settled their own timers: one set
            # during the socket's life is not this step's (a stop's re-arm, another request's hook), so none runs here
            since = None if ctx.status == 101 else mark
            try:                                # before the response leaves: what the hook set is registered
                await streams.settle(self._timers, self._streams, since=since)
            except Exception:
                log.exception("%s: settling timers and streams after a request failed", self.name)
        if dropped:                             # the handler ends as on a client disconnect (the gate's pattern)
            raise asyncio.CancelledError()
        return resp

    def _remember_drop(self, ctx: RequestContext) -> None:
        if ctx.rid is None or ctx.resent:
            return
        self._dropped[ctx.rid] = (ctx.provenance, ctx.source, ctx.rule, ctx.guessed, ctx.detail)
        while len(self._dropped) > _DROP_MEMORY:
            self._dropped.popitem(last=False)

    def _drop_again(self, ctx: RequestContext) -> None:
        """The re-send of a dropped request: the first drop's row fields, `resent`, and `Drop` before any hook."""
        ctx.provenance, ctx.source, ctx.rule, ctx.guessed, ctx.detail = self._dropped[ctx.rid]
        ctx.resent = True
        raise Drop(ctx.detail)

    async def _state(self, req: web.Request) -> web.StreamResponse:
        if req.method == "GET" and req.path == "/rgym/health":
            body: dict[str, Any] = {"ok": True, "env": self.name, "mode": self.mode}
            if self.restored is not None:          # ok stays true: the driver reads restored.state
                body["restored"] = dict(self.restored)
            return web.json_response(body, dumps=lambda o: json.dumps(o, default=str))
        if req.method == "GET" and req.path == "/rgym/snapshot":
            return web.Response(body=await self.snapshot(), content_type="application/x-tar")
        return web.Response(status=404, text="Not Found")

    async def _stamp(self, req: web.Request, resp: web.StreamResponse) -> None:
        """on_response_prepare: provenance headers in, aiohttp's Server and wall-clock Date out."""
        ctx = req.get(CTX)
        if ctx is None:
            return
        h = resp.headers
        if h.get("Server") == SERVER_SOFTWARE:
            del h["Server"]
        if not resp.get(KEEP_DATE, False):
            h.popall("Date", None)
        h.setdefault("X-RGYM-Provenance", ctx.provenance or "none")
        h.setdefault("X-RGYM-Source", ctx.source or self.name)
        h.setdefault("X-RGYM-Rule", ctx.rule_header)
        issue = self.provenance_issue(h["X-RGYM-Provenance"])
        if issue is not None:                   # the gate writes it into the row and counts it (/stats)
            h.setdefault(PROVENANCE_CHECK, issue)
        if ctx.decision:                        # read | forward | refuse: a forwarded write is findable
            h.setdefault("X-RGYM-Decision", ctx.decision)


def _restored_doc(info: Mapping[str, Any], state: str, detail: Any) -> dict[str, Any]:
    """`/rgym/health`'s `restored` (and the check's record): the state, the detail, and the marker's lineage."""
    return {"state": state, "detail": detail, "parent": info.get("parent"), "checkpoint": info.get("checkpoint"),
            "t_ns": info.get("t_ns")}


def _is_upgrade(req: web.BaseRequest) -> bool:
    return req.headers.get("Upgrade", "").strip().lower() == "websocket"


def _log(row: dict) -> None:
    log.info("%s", json.dumps(row, separators=(",", ":")))


def run(cls: type[Environment] = Environment, environ: Mapping[str, str] | None = None) -> None:
    """Serve `cls` on RGYM_ENV_HOST:RGYM_ENV_PORT (default 0.0.0.0:8080) from the RGYM_* environment:
    `if __name__ == "__main__": run(MyEnv)`."""
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(message)s")
    e = os.environ if environ is None else environ
    env = cls.from_environ(e)
    web.run_app(env.app(), host=e.get("RGYM_ENV_HOST") or HOST, port=int(e.get("RGYM_ENV_PORT") or PORT), print=None,
                access_log=None, shutdown_timeout=2.0)
