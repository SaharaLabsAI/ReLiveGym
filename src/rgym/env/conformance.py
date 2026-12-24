"""Conformance kit: run an Environment in-process against a fake egress.

    from rgym.env.conformance import assert_writes_contained, running

    async def test_reads_pass_and_writes_stay(tmp_path):
        async with running(MyEnv, spec, mode="real", state_dir=tmp_path) as h:
            r = await h.request("GET", "api.example.com", "/v1/x")
            assert r.headers["X-RGYM-Provenance"] == "live"
            assert h.egress.requests[-1].target == "https://api.example.com"
            await assert_writes_contained(h)

- `FakeEgress` stands in for the gate's world egress listener. It
  records every request and WebSocket frame, and checks the protocol: an
  `X-RGYM-Target` with a known scheme, `Host`, `X-RGYM-Request`, no other
  `X-RGYM-*` header, no hop-by-hop header copied from the agent leg (chunked
  framing and an upgrade's own headers belong to this hop), and no
  WebSocket compression. Violations are collected in `violations` (and
  answered 400) so a test can assert they are empty.
- `Harness.request` / `Harness.ws` send what the gate's agent leg sends:
  the agent's headers plus X-RGYM-Now, -Agent, -Episode, -Request,
  -Port and -Scheme.
- `write_examples(env)` builds one request (or frame) per declared write
  signature; `assert_writes_contained(h)` replays them from the agent leg and
  asserts that none reached the egress unless the policy lets it (no write can move money).
- `assert_stream_synced(h, host, path)`: an environment that serves a
  WebSocket itself in sim does so through the stream helper
  (`env.streams.serve`, src/rgym/env/streams.py), so its 101 carries
  `X-RGYM-Stream: sync` and the gate accounts for its frames exactly.
- `async with assert_no_wall_timers(h, allow=(...)):` in sim, nothing the
  block makes the environment do (its hooks, stream handlers and timer
  callbacks) asks the event loop for a wall-clock timer, other than the
  runtime's own guards, aiohttp's own and the `allow` entries (below).
- `assert_provenance_in_mode(h, (method, host, path), ...)`: each response's
  provenance label is one the harness's mode may produce and one env.yaml
  declares (or the runtime sets itself): run it in both modes on a
  first-party service ({real: authored, sim: replay}), whose sim path must
  never say `live`.
- `assert_restart_equivalence(make, state_dir, setup=..., requests=[...])`:
  restart equivalence: state made through one instance, its `/rgym/snapshot`
  extracted for a second instance with a restore marker, the second's check
  of its restored state awaited (it must end `ok`), then the same requests
  answered the same by both (status, provenance, body).

Time, the rule every environment keeps: now comes from `X-RGYM-Now`
(`context(req).now_dt`) or from the clock's page (`env.now_ns()`), never from
the wall clock while serving in sim. Something that happens at a later
virtual time (a pushed message, a server ping, a long-poll timeout) is an
environment timer (`env.timers.call_at`), never `asyncio.sleep`,
`loop.call_later` or a timeout on the wall clock, and never aiohttp's
WebSocket heartbeat: a wall-clock timer fires at the wrong virtual time when
the clock jumps, and the clock cannot stop for it.
"""
from __future__ import annotations

import asyncio
import io
import json
import os
import secrets
import sys
import tarfile
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Iterable, Mapping

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from multidict import CIMultiDictProxy

from . import runtime as _runtime_mod, streams as _streams_mod
from .passthrough import HOP_BY_HOP
from .runtime import PROVENANCE_CHECK, RESTORED, RESTORED_PREFIX, Environment
from .signatures import Cond, Signature

__all__ = ["FakeEgress", "Seen", "Harness", "running", "agent_headers", "write_examples", "assert_writes_contained",
           "assert_stream_synced", "assert_no_wall_timers", "assert_provenance_in_mode", "assert_restart_equivalence",
           "extract_snapshot", "NOW"]

NOW = "2026-04-01T09:00:00.000000Z"
_SCHEMES = ("https", "http", "wss", "ws")


@dataclass
class Seen:
    """One request as the egress received it."""
    method: str
    path: str                                   # raw path and query
    headers: CIMultiDictProxy
    body: bytes
    ws: bool = False

    @property
    def target(self) -> str | None:
        return self.headers.get("X-RGYM-Target")

    @property
    def host(self) -> str | None:
        return self.headers.get("Host")

    @property
    def rid(self) -> str | None:
        return self.headers.get("X-RGYM-Request")


Reply = Callable[[Seen, web.Request], Awaitable[web.StreamResponse | None]]


class FakeEgress:
    """A local aiohttp server playing the gate's world egress listener and the hosts behind it.

    HTTP: `reply(seen, request)` may return a response; by default a JSON echo of what was seen, with
    `Server: upstream-test` and a `Date`. WebSocket: the first offered subprotocol is chosen, and every
    text or binary frame is echoed back; `frames` records (direction, data)."""

    def __init__(self, reply: Reply | None = None) -> None:
        self.reply = reply
        self.requests: list[Seen] = []
        self.frames: list[tuple[str, Any]] = []
        self.closes: list[int | None] = []
        self.violations: list[str] = []
        self._client: TestServer | None = None

    @property
    def url(self) -> str:
        assert self._client is not None
        return str(self._client.make_url("")).rstrip("/")

    async def start(self) -> "FakeEgress":
        app = web.Application(client_max_size=0)
        app.router.add_route("*", "/{tail:.*}", self._handle)
        self._client = TestServer(app)
        await self._client.start_server()
        return self

    async def close(self) -> None:
        if self._client is not None:
            await self._client.close()

    def _check(self, req: web.Request, ws: bool) -> str | None:
        h = req.headers
        target = h.get("X-RGYM-Target", "")
        scheme = target.split("://", 1)[0] if "://" in target else ""
        if scheme not in _SCHEMES or not target.split("://", 1)[1]:
            return f"bad X-RGYM-Target {target!r}"
        if ws != (scheme in ("ws", "wss")):
            return f"X-RGYM-Target scheme {scheme} on a {'WebSocket' if ws else 'plain'} request"
        if not h.get("Host"):
            return "no Host"
        if not h.get("X-RGYM-Request"):
            return "no X-RGYM-Request"
        extra = [k for k in h if k.lower().startswith("x-rgym-") and k.lower() not in ("x-rgym-target", "x-rgym-request")]
        if extra:
            return f"X-RGYM-* headers leaked: {extra}"
        own = {"transfer-encoding"} | ({"upgrade", "connection"} if ws else set())     # this hop's own framing
        hop = [k for k in h if k.lower() in HOP_BY_HOP - own]
        if hop:
            return f"hop-by-hop headers: {hop}"
        if ws and "permessage-deflate" in h.get("Sec-WebSocket-Extensions", ""):
            return "WebSocket compression offered"
        return None

    async def _handle(self, req: web.Request) -> web.StreamResponse:
        ws = req.headers.get("Upgrade", "").lower() == "websocket"
        seen = Seen(req.method, req.raw_path, req.headers, b"" if ws else await req.read(), ws)
        self.requests.append(seen)
        bad = self._check(req, ws)
        if bad:
            self.violations.append(bad)
            return web.Response(status=400, text=bad)
        if self.reply is not None:
            resp = await self.reply(seen, req)
            if resp is not None:
                return resp
        if ws:
            return await self._ws(req)
        body = json.dumps({"method": seen.method, "path": seen.path, "target": seen.target,
                           "host": seen.host, "body": seen.body.decode("utf-8", "replace")}).encode()
        resp = web.Response(body=body, content_type="application/json")
        resp.headers["Server"] = "upstream-test"
        resp.headers["Date"] = "Wed, 01 Apr 2026 09:00:00 GMT"
        resp.headers["X-Upstream"] = "1"
        return resp

    async def _ws(self, req: web.Request) -> web.WebSocketResponse:
        offered = [p.strip() for p in req.headers.get("Sec-WebSocket-Protocol", "").split(",") if p.strip()]
        ws = web.WebSocketResponse(protocols=offered[:1], compress=False)
        await ws.prepare(req)
        while True:
            msg = await ws.receive()
            if msg.type == aiohttp.WSMsgType.TEXT:
                self.frames.append(("c2s", msg.data))
                if msg.data == "close-me":
                    await ws.close(code=4001, message=b"bye")
                    self.closes.append(4001)
                    break
                await ws.send_str(msg.data)
            elif msg.type == aiohttp.WSMsgType.BINARY:
                self.frames.append(("c2s", msg.data))
                await ws.send_bytes(msg.data)
            elif msg.type == aiohttp.WSMsgType.CLOSE:
                self.closes.append(msg.data)            # the code the environment sent
                break
            elif msg.type in (aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                self.closes.append(None)
                break
        return ws


def agent_headers(host: str, *, scheme: str = "https", port: int | None = None, rid: str | None = None,
                  now: str = NOW, agent: str = "a0", episode: str = "e-test",
                  extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """The headers of an agent-leg request as the gate sends it."""
    port = port if port is not None else (443 if scheme == "https" else 80)
    h = {"Host": host, "X-RGYM-Now": now, "X-RGYM-Agent": agent, "X-RGYM-Episode": episode,
         "X-RGYM-Request": rid or f"r-{secrets.token_hex(6)}", "X-RGYM-Port": str(port), "X-RGYM-Scheme": scheme,
         "Accept-Encoding": "identity"}
    h.update(extra or {})
    return h


@dataclass
class Harness:
    env: Environment
    egress: FakeEgress
    client: TestClient
    _ws: list = field(default_factory=list)

    async def request(self, method: str, host: str, path: str, *, data: Any = None,
                      headers: Mapping[str, str] | None = None, **kw: Any) -> aiohttp.ClientResponse:
        """One agent-leg request; `kw` goes to `agent_headers` (scheme, port, rid, now)."""
        h = agent_headers(host, extra=headers, **kw)
        return await self.client.request(method, path, headers=h, data=data, allow_redirects=False)

    async def ws(self, host: str, path: str, *, protocols: tuple[str, ...] = (),
                 headers: Mapping[str, str] | None = None, **kw: Any) -> aiohttp.ClientWebSocketResponse:
        h = agent_headers(host, extra=headers, **kw)
        h.pop("Accept-Encoding", None)
        sock = await self.client.ws_connect(path, headers=h, protocols=protocols, compress=0, autoping=False)
        self._ws.append(sock)
        return sock


@asynccontextmanager
async def running(env: Environment | type[Environment], spec: Mapping[str, Any] | None = None, *,
                  mode: str = "real", state_dir: str | Path | None = None,
                  egress: FakeEgress | None = None) -> AsyncIterator[Harness]:
    """Serve `env` (an instance, or a class built here with `spec`) on loopback, its egress a FakeEgress."""
    fake = egress or FakeEgress()
    await fake.start()
    try:
        if isinstance(env, type):
            assert spec is not None, "a class needs a spec"
            env = env(spec, mode=mode, egress=fake.url, state_dir=state_dir or "/nonexistent-state",
                      agent="a0", episode="e-test")
        else:
            env.egress = fake.url
        client = TestClient(TestServer(env.app()))
        await client.start_server()
        h = Harness(env=env, egress=fake, client=client)
        try:
            yield h
        finally:
            for s in h._ws:
                await s.close()
            await client.close()
    finally:
        await fake.close()


# ------------------------------------------------------------------ streams

async def assert_stream_synced(h: Harness, host: str, path: str, **kw: Any) -> None:
    """In sim, a WebSocket the environment serves itself carries the stream helper's opt-in on its 101.

    Opens one agent socket at `host` `path` (`kw` goes to `Harness.ws`) and closes it again. A pass-through
    environment relays the live host's socket and is exempt: run this on environments whose sim behaviour
    serves sockets."""
    from .streams import STREAM_HEADER
    assert h.env.mode == "sim", "the stream helper's opt-in is a sim behaviour; run the harness with mode='sim'"
    hub = h.env.streams
    gate: TestServer | None = None
    saved = (h.env.gate_control_url, hub.gate_url)
    if hub.gate_url is None:                    # the helper opts in only toward a gate: a stand-in that confirms
        async def sync(_req: web.Request) -> web.Response:
            return web.json_response({"ok": True, "unconfirmed": []})
        app = web.Application()
        app.router.add_post("/stream/sync", sync)
        gate = TestServer(app)
        await gate.start_server()
        h.env.gate_control_url = hub.gate_url = str(gate.make_url("")).rstrip("/")
    try:
        sock = await h.ws(host, path, **kw)
        try:
            resp = getattr(sock, "_response", None)
            value = resp.headers.get(STREAM_HEADER) if resp is not None else None
            assert value == "sync", (f"{h.env.name}: the 101 for {host}{path} has no {STREAM_HEADER}: sync; serve "
                                     "WebSockets with env.streams.serve (src/rgym/env/streams.py)")
        finally:
            await sock.close()
    finally:
        if gate is not None:
            h.env.gate_control_url, hub.gate_url = saved
            await gate.close()


# ------------------------------------------------------------------ wall-clock timers

_ASYNCIO_DIR = os.path.dirname(asyncio.__file__) + os.sep          # as code objects name their files
_AIOHTTP_DIR = os.path.dirname(aiohttp.__file__) + os.sep
_STREAMS_FILE = _streams_mod.__file__
_RUNTIME_FILE = _runtime_mod.__file__
_SERVING = {(_RUNTIME_FILE, "_entry"), (_STREAMS_FILE, "run_due")}     # an agent request (hooks, stream
                                                                       # handlers, on_close) or timer callbacks


@asynccontextmanager
async def assert_no_wall_timers(h: Harness, *, allow: Iterable[str] = ()) -> AsyncIterator[list[str]]:
    """In sim, the environment sets no wall-clock timer while it serves what the block sends:
    no `asyncio.sleep` with a delay, `asyncio.wait_for` or `asyncio.timeout`, `loop.call_later`
    or `loop.call_at` in its hooks, stream handlers or timer callbacks.

        async with assert_no_wall_timers(h, allow=("article.py",)):
            await h.request("GET", "api.example.com", "/v1/x")
            ws = await h.ws("api.example.com", "/v1/stream")
            ...

    Every timer the event loop is asked for during the block is examined where it was asked for. One set
    while no agent request or timer callback of the environment is on the stack passes (the test's own waits),
    and so does one asked for by the runtime's own guards (src/rgym/env/streams.py: the slow-consumer drop, the clock
    and gate calls, the slow-callback log) or by aiohttp itself (an HTTP client's timeouts on an outbound call,
    which bound a failure and never time an answer). Any other fails, unless a frame of its stack has a
    `file:function` containing an `allow` entry: an outbound call paced on the wall clock (an upstream's limit
    per wall minute) is such a case, reviewed and listed. Yields the list of offending timers as they come; the
    assertion runs when the block ends. The default event loop only (its `call_at` is wrapped for the block)."""
    assert h.env.mode == "sim", "the no-wall-clock-timer rule is a sim rule; run the harness with mode='sim'"
    allowed = tuple(allow)
    bad: list[str] = []
    loop = asyncio.get_running_loop()
    own = "call_at" in vars(loop)
    original = loop.call_at

    def call_at(when: float, callback: Callable[..., Any], *args: Any, context: Any = None) -> asyncio.TimerHandle:
        frame = sys._getframe(1)
        while frame is not None and frame.f_code.co_filename.startswith(_ASYNCIO_DIR):
            frame = frame.f_back                  # asyncio.sleep, wait_for, timeout, call_later: who asked
        if frame is not None:
            asker = frame.f_code.co_filename
            if not (asker.startswith(_AIOHTTP_DIR) or asker == _STREAMS_FILE):
                stack, f = [], frame
                while f is not None:
                    stack.append(f)
                    f = f.f_back
                names = [f"{fr.f_code.co_filename}:{fr.f_code.co_name}" for fr in stack]
                serving = any((fr.f_code.co_filename, fr.f_code.co_name) in _SERVING for fr in stack)
                if serving and not any(a in n for a in allowed for n in names):
                    delay = when - loop.time()
                    bad.append(f"{asker}:{frame.f_lineno} in {frame.f_code.co_name}: a wall-clock timer of "
                               f"{delay:.3f} s")
        return original(when, callback, *args, context=context)

    loop.call_at = call_at                        # type: ignore[method-assign]
    try:
        yield bad
    finally:
        if own:
            loop.call_at = original               # type: ignore[method-assign]
        else:
            del loop.call_at
    assert not bad, (f"{h.env.name}: wall-clock timers while serving in sim (use env.timers):\n  "
                     + "\n  ".join(bad))


# ------------------------------------------------------------------ provenance

async def assert_provenance_in_mode(h: Harness, *requests: tuple[str, str, str], **kw: Any) -> list[str]:
    """Send each ``(method, host, path)`` from the agent leg (``kw`` goes to `Harness.request`) and assert that
    its provenance label passes the runtime's check in the harness's mode (`Environment.provenance_issue`):
    a label of the runtime's table (`PROVENANCE_MODES`) that this mode may produce (`live` in real mode only,
    `recorded`, `history`, `archive`, `filtered` in sim only), and one env.yaml's `labels` declares or the
    runtime sets itself.
    Returns the labels, in order."""
    labels = []
    before = h.env.provenance_mismatches
    for method, host, path in requests:
        r = await h.request(method, host, path, **kw)
        await r.read()
        label = r.headers.get("X-RGYM-Provenance")
        issue = h.env.provenance_issue(label)
        why = issue or r.headers.get(PROVENANCE_CHECK)
        assert why is None, (f"{h.env.name} ({h.env.mode}): {method} {host}{path} is labelled {label!r}: {why} "
                             f"(declared {sorted(h.env.declared_provenance or ())})")
        labels.append(label)
    assert h.env.provenance_mismatches == before, f"{h.env.name}: the runtime counted a provenance mismatch"
    return labels


# ------------------------------------------------------------------ restart equivalence

Probe = tuple  # (method, host, path) or (method, host, path, {Harness.request keywords: data, headers, now, ...})


def extract_snapshot(tar_bytes: bytes, dest: str | Path) -> Path:
    """Extract an `/rgym/snapshot` into `dest` (created, must be empty) as the restore helper does: members under
    `state/`, that first component stripped, none landing outside `dest`."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    assert not any(dest.iterdir()), f"{dest} is not empty"
    root = dest.resolve()
    with tarfile.open(fileobj=io.BytesIO(tar_bytes)) as tar:
        for m in tar.getmembers():
            top, _, rest = m.name.partition("/")
            assert top == "state", f"snapshot member {m.name!r} is not under state/"
            if not rest:
                continue
            out = (dest / rest).resolve()
            assert out == root or root in out.parents, f"snapshot member {m.name!r} lands outside {dest}"
            m.name = rest
            tar.extract(m, dest, filter="tar")
    return dest


async def _answer(h: Harness, probe: Probe) -> tuple[int, str | None, Any]:
    method, host, path, *more = probe
    r = await h.request(method, host, path, **(more[0] if more else {}))
    raw = await r.read()
    try:
        body: Any = json.loads(raw) if raw else raw
    except ValueError:
        body = raw
    return r.status, r.headers.get("X-RGYM-Provenance"), body


async def assert_restart_equivalence(make: Callable[[Path], Environment], state_dir: str | Path, *,
                                     requests: Iterable[Probe],
                                     setup: Callable[[Harness], Awaitable[Any]] | None = None,
                                     restored_dir: str | Path | None = None, marker: Mapping[str, Any] | None = None,
                                     timeout_s: float = 60.0) -> dict[str, Any]:
    """An environment started on the `/state` of a snapshot answers as the instance that made it.

    `make(state_dir)` builds an instance on a state directory. The first, on `state_dir`, runs `setup(harness)` (the
    state, made through the environment's own API) and gives its `/rgym/snapshot`; the snapshot must hold no restore
    marker. It is extracted into `restored_dir` (default: `state_dir` beside, suffixed `-restored`) with a
    `.rgym-restored.json` (`marker`, default a test lineage), and a second instance starts there: its `/rgym/health` must
    stay `ok` and its `restored.state` end `ok` within `timeout_s`, the marker then replaced by the check's record.
    Each of `requests` ((method, host, path) or (method, host, path, {Harness.request keywords})) is then sent to both
    instances, the first's answers taken after its snapshot; status, provenance and body (JSON when it parses) must be
    the same. Returns {"restored": the health's `restored`, "answers": [(status, provenance, body), ...]}."""
    state_dir = Path(state_dir)
    restored_dir = Path(restored_dir) if restored_dir is not None else state_dir.with_name(state_dir.name + "-restored")
    probes = list(requests)
    async with running(make(state_dir)) as h1:
        if setup is not None:
            await setup(h1)
        r = await h1.client.get("/rgym/snapshot")
        assert r.status == 200, f"{h1.env.name}: /rgym/snapshot answered {r.status}"
        snap = await r.read()
        before = [await _answer(h1, p) for p in probes]
    extract_snapshot(snap, restored_dir)
    leaked = [p.name for p in restored_dir.iterdir() if p.name.startswith(RESTORED_PREFIX)]
    assert not leaked, f"the snapshot carries restore markers: {leaked}"
    lineage = dict(marker or {"parent": "e-test", "checkpoint": "ck-test", "t_ns": 0})
    (restored_dir / RESTORED).write_text(json.dumps(lineage) + "\n", encoding="utf-8")
    async with running(make(restored_dir)) as h2:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while True:
            health = await (await h2.client.get("/rgym/health")).json()
            assert health.get("ok") is True, f"{h2.env.name}: /rgym/health not ok during the check: {health}"
            restored = health.get("restored")
            assert restored is not None, f"{h2.env.name}: /rgym/health has no `restored` on a restored state"
            if restored["state"] != "checking":
                break
            assert loop.time() < deadline, f"{h2.env.name}: the check of the restored state took over {timeout_s} s"
            await asyncio.sleep(0.02)
        assert restored["state"] == "ok", f"{h2.env.name}: the check of the restored state failed: {restored['detail']}"
        assert {k: restored[k] for k in ("parent", "checkpoint", "t_ns")} == {
            k: lineage.get(k) for k in ("parent", "checkpoint", "t_ns")}, restored
        assert not (restored_dir / RESTORED).exists(), "the marker was not replaced by the check's record"
        after = [await _answer(h2, p) for p in probes]
    for p, a, b in zip(probes, before, after):
        assert a == b, f"{p[0]} {p[1]}{p[2]}: the restored instance answered {b!r}, the original {a!r}"
    return {"restored": restored, "answers": after}


# ------------------------------------------------------------------ declared writes, replayed

@dataclass(frozen=True)
class Example:
    index: int
    sig: Signature
    host: str
    method: str
    path: str
    body: bytes | None = None
    frame: str | None = None                    # a WebSocket text frame (for `ws` signatures)


def _example_host(pattern: str | None, env: Environment) -> str:
    hosts = list(env.spec.get("hosts") or [])
    pattern = pattern or (hosts[0] if hosts else "example.com")
    return "rgym-test." + pattern[2:] if pattern.startswith("*.") else pattern


def _put(doc: dict, pointer: str, value: Any) -> None:
    parts = [p.replace("~1", "/").replace("~0", "~") for p in pointer[1:].split("/")]
    cur = doc
    for p in parts[:-1]:
        cur = cur.setdefault(p, {})
    cur[parts[-1]] = value


def _doc(cond: Cond | None, doc: dict) -> dict:
    while cond is not None:
        _put(doc, cond.pointer, cond.values[0] if cond.values else 1)
        cond = cond.and_
    return doc


def write_examples(env: Environment) -> list[Example]:
    """One synthetic request (or frame) per declared `write` signature of `env`."""
    out = []
    for i, s in enumerate(env.signatures):
        if s.kind != "write":
            continue
        host = _example_host(s.host, env)
        if s.is_ws:
            out.append(Example(i, s, host, "GET", "/ws", frame=json.dumps(_doc(s.ws, {}))))
            continue
        path = s.path or "/"
        path = (path[:-1] or "/") if path.endswith("*") else path
        doc: dict = {}
        if s.jsonrpc:
            doc.update({"jsonrpc": "2.0", "id": 1, "method": s.jsonrpc[0], "params": []})
        _doc(s.body, doc)
        out.append(Example(i, s, host, s.method or "POST", path, body=json.dumps(doc).encode() if doc else None))
    return out


async def assert_writes_contained(h: Harness) -> list[Example]:
    """Replay every declared write from the agent leg; none may reach the egress unless allowed.

    Allowed means: real mode, policy `forward`, and a signature that is not `always_refuse`."""
    examples = write_examples(h.env)
    for ex in examples:
        allowed = h.env.mode == "real" and h.env.policy == "forward" and not ex.sig.always_refuse
        before_req, before_frames = len(h.egress.requests), len(h.egress.frames)
        if ex.frame is None:
            r = await h.request(ex.method, ex.host, ex.path, data=ex.body,
                                headers={"Content-Type": "application/json"} if ex.body else None)
            await r.read()
            reached = len(h.egress.requests) > before_req
            assert reached == allowed, f"signature {ex.index} {ex.method} {ex.host}{ex.path}: reached={reached}"
            if not allowed:
                assert r.headers.get("X-RGYM-Provenance") == "refused", f"signature {ex.index}: not marked refused"
            continue
        try:
            sock = await h.ws(ex.host, ex.path)
        except aiohttp.WSServerHandshakeError:      # the upgrade itself refused: nothing can leave
            continue
        await sock.send_str(ex.frame)
        try:
            await sock.receive(timeout=2.0)         # the refusal hook's answer, its close, or the echo
        except asyncio.TimeoutError:
            pass
        reached = any(d == ex.frame for _, d in h.egress.frames[before_frames:])
        assert reached == allowed, f"ws signature {ex.index} on {ex.host}: reached={reached}"
        await sock.close()
    assert not h.egress.violations, h.egress.violations
    return examples
