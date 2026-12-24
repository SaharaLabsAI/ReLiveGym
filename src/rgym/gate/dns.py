"""DNS responder.

- Model-route and claimed names: the gate's agent address.
- Unclaimed names (the default environment's): in real mode the system resolver
  decides (in an executor, with a 60 s positive and negative cache); in sim, NXDOMAIN.

``classify`` and ``build`` are pure; the listeners dispatch every query to a task,
so a slow upstream lookup never blocks the loop. dnslib is used as a wire codec only.
"""
from __future__ import annotations

import asyncio
import socket
import struct
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from dnslib import CLASS, EDNS0, QTYPE, RCODE, RR, A, DNSHeader, DNSRecord

from .routes import AnyRoute, RouteTable, norm

# Wall time an idle DNS-over-TCP connection is kept: one day, like the HTTP listeners' keep-alive.
# A shorter limit would run on wall time only, so in sim a connection would outlive a virtual
# sleep that ends it in real.
IDLE_TIMEOUT_S = 86400.0
CACHE_S = 60.0
OnQuery = Callable[[bytes, str], Awaitable[bytes | None]]     # (wire, proto) -> reply wire or None
ANSWER, NXDOMAIN, SERVFAIL = "answer", "nxdomain", "servfail"


def _qtype_name(n: int) -> str:
    name = QTYPE.get(n)
    return name if isinstance(name, str) else f"TYPE{n}"


@dataclass
class Query:
    q: DNSRecord
    qname: str
    qtype: int
    route: AnyRoute | None
    verdict: str | None                     # None: the upstream oracle decides (an unclaimed name)
    reason: str | None = None


def classify(wire: bytes, table: RouteTable) -> Query | None:
    """Parse one query and decide what can be decided without the network; None when unparseable."""
    try:
        q = DNSRecord.parse(wire)
        if q.header.qr or len(q.questions) != 1:
            return None
        question = q.questions[0]
        qname = norm(str(question.qname))
        qtype = question.qtype
    except Exception:
        return None
    if q.header.opcode != 0:
        return Query(q, qname, qtype, None, "notimp")
    route, claimed = table.lookup(qname)
    if route is None:
        return Query(q, qname, qtype, None, NXDOMAIN, "unroutable")
    if question.qclass != CLASS.IN or qtype == QTYPE.PTR:
        return Query(q, qname, qtype, route, NXDOMAIN)
    if claimed:
        return Query(q, qname, qtype, route, ANSWER)
    return Query(q, qname, qtype, route, None)


def build(query: Query, answer_ipv4: str, ttl: int = 60) -> tuple[bytes | None, dict | None]:
    """The reply wire and the ``dns`` row fields (except ``proto``): ``qname, qtype, rcode, answers, route,
    reason``."""
    q = query.q
    question = q.questions[0]
    r = DNSRecord(DNSHeader(id=q.header.id, qr=1, opcode=q.header.opcode, aa=0, rd=q.header.rd, ra=1), q=question)
    answers: list[str] = []
    route = query.route
    if query.verdict == "notimp":
        r.header.rcode = RCODE.NOTIMP
    elif query.verdict == NXDOMAIN:
        r.header.rcode = RCODE.NXDOMAIN
    elif query.verdict == SERVFAIL:
        r.header.rcode = RCODE.SERVFAIL
        route = None
    elif query.qtype in (QTYPE.A, QTYPE.ANY):
        r.add_answer(RR(question.qname, QTYPE.A, rdata=A(answer_ipv4), ttl=ttl))
        answers.append(answer_ipv4)
    # any other type of a routed name: NOERROR with an empty answer section
    if query.verdict == NXDOMAIN and query.reason is not None:
        route = None
    if any(rr.rtype == QTYPE.OPT for rr in q.ar):
        r.add_ar(EDNS0(udp_len=1232))
    try:
        out = r.pack()
    except Exception:
        return None, None
    return out, {"qname": query.qname, "qtype": _qtype_name(query.qtype), "rcode": RCODE.get(r.header.rcode),
                 "answers": answers, "route": route.id if route is not None else None, "reason": query.reason}


def answer(wire: bytes, table: RouteTable, answer_ipv4: str, ttl: int = 60,
           unclaimed: str = NXDOMAIN) -> tuple[bytes | None, dict | None]:
    """Synchronous convenience: unclaimed names get ``unclaimed`` (``answer``, ``nxdomain`` or ``servfail``)."""
    query = classify(wire, table)
    if query is None:
        return None, None
    if query.verdict is None:
        query.verdict = unclaimed
        query.reason = {NXDOMAIN: "unclaimed", SERVFAIL: "resolver_error"}.get(unclaimed)
    return build(query, answer_ipv4, ttl)


def system_lookup(name: str) -> str:
    """Blocking: does ``name`` exist for the system resolver? (run in an executor)."""
    try:
        socket.getaddrinfo(name, None, type=socket.SOCK_STREAM)
        return ANSWER
    except socket.gaierror as e:
        gone = {getattr(socket, n) for n in ("EAI_NONAME", "EAI_NODATA", "EAI_ADDRFAMILY") if hasattr(socket, n)}
        return NXDOMAIN if e.errno in gone else SERVFAIL
    except (UnicodeError, ValueError):
        return NXDOMAIN
    except OSError:
        return SERVFAIL


class UpstreamNames:
    """Existence of unclaimed names (real mode): ``lookup`` in an executor, one lookup per name at a time,
    answers and NXDOMAIN cached for ``cache_s`` wall seconds; failures are not cached."""

    def __init__(self, lookup: Callable[[str], str] = system_lookup, cache_s: float = CACHE_S) -> None:
        self._lookup = lookup
        self._cache_s = cache_s
        self._cache: dict[str, tuple[str, float]] = {}
        self._pending: dict[str, asyncio.Future] = {}

    async def verdict(self, name: str) -> str:
        now = time.monotonic()
        hit = self._cache.get(name)
        if hit is not None and hit[1] > now:
            return hit[0]
        fut = self._pending.get(name)
        if fut is None:
            loop = asyncio.get_running_loop()
            fut = loop.run_in_executor(None, self._lookup, name)
            self._pending[name] = fut
            fut.add_done_callback(lambda f, name=name: self._done(name, f))
        try:
            return await asyncio.shield(fut)
        except Exception:
            return SERVFAIL

    def _done(self, name: str, fut: asyncio.Future) -> None:
        self._pending.pop(name, None)
        if fut.cancelled() or fut.exception() is not None:
            return
        v = fut.result()
        if v in (ANSWER, NXDOMAIN):
            if len(self._cache) > 65536:
                self._cache.clear()
            self._cache[name] = (v, time.monotonic() + self._cache_s)


class _Udp(asyncio.DatagramProtocol):
    def __init__(self, server: "DnsServer") -> None:
        self._server = server
        self.transport: asyncio.DatagramTransport | None = None

    def connection_made(self, transport) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        self._server._spawn(self._server._udp_query(data, addr))

    def error_received(self, exc) -> None:      # ICMP errors for answers nobody waits for
        pass


class DnsServer:
    """UDP and TCP listeners on one address. ``on_query(wire, proto)`` (a coroutine) does the accounting
    and answers; every UDP query runs in its own task."""

    def __init__(self, on_query: OnQuery, idle_timeout_s: float = IDLE_TIMEOUT_S) -> None:
        self._on_query = on_query
        self.idle_timeout_s = idle_timeout_s
        self._udp: _Udp | None = None
        self._tcp: asyncio.AbstractServer | None = None
        self._writers: set[asyncio.StreamWriter] = set()    # open TCP connections, ended by close()
        self._tasks: set[asyncio.Task] = set()
        self.port = 0

    async def start(self, host: str, port: int) -> None:
        loop = asyncio.get_running_loop()
        if port:
            self._tcp = await asyncio.start_server(self._serve_tcp, host, port)
        else:                                   # tests: let the kernel pick one port, then reuse it for UDP
            self._tcp = await asyncio.start_server(self._serve_tcp, host, 0)
            port = self._tcp.sockets[0].getsockname()[1]
        _, self._udp = await loop.create_datagram_endpoint(lambda: _Udp(self), local_addr=(host, port))
        self.port = port

    def _spawn(self, coro) -> None:
        t = asyncio.get_running_loop().create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    async def _udp_query(self, data: bytes, addr: Any) -> None:
        reply = await self._on_query(data, "udp")
        tr = self._udp.transport if self._udp is not None else None
        if reply is not None and tr is not None and not tr.is_closing():
            tr.sendto(reply, addr)

    async def _serve_tcp(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.add(writer)
        try:
            while True:
                async with asyncio.timeout(self.idle_timeout_s):
                    (n,) = struct.unpack("!H", await reader.readexactly(2))
                    wire = await reader.readexactly(n)
                reply = await self._on_query(wire, "tcp")
                if reply is None:
                    break                       # unparseable: close the connection
                writer.write(struct.pack("!H", len(reply)) + reply)
                await writer.drain()
        except (asyncio.IncompleteReadError, TimeoutError, ConnectionError, OSError):
            pass
        finally:
            self._writers.discard(writer)
            writer.close()

    async def close(self) -> None:
        if self._udp is not None and self._udp.transport is not None:
            self._udp.transport.close()
        for t in list(self._tasks):
            t.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        if self._tcp is not None:
            self._tcp.close()
            for w in list(self._writers):       # idle connections would hold wait_closed() for the idle limit
                w.transport.abort()
            await self._tcp.wait_closed()
