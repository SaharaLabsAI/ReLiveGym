import asyncio
import struct
import threading
import time

from dnslib import CLASS, EDNS0, QTYPE, DNSHeader, DNSQuestion, DNSRecord

from rgym.gate import dns as dns_mod
from rgym.gate.dns import DnsServer, answer
from rgym.gate.routes import EnvRoute, Route, RouteTable

TABLE = RouteTable([Route(id="openai", hosts=("api.openai.com",), server_header="cf", target="http://x")],
                   [EnvRoute(name="echo", target="http://x", ip="10.0.0.1", claims=("echo.example", "*.echo.example")),
                    EnvRoute(name="web", target="http://x", ip="10.0.0.2", default=True)])


def ask(name, qtype="A", qclass=CLASS.IN, unclaimed="nxdomain", **hdr):
    q = DNSRecord(DNSHeader(id=77, **hdr), q=DNSQuestion(name, getattr(QTYPE, qtype), qclass))
    wire, info = answer(q.pack(), TABLE, "10.88.0.2", 60, unclaimed=unclaimed)
    return DNSRecord.parse(wire), info


def test_answer_table():
    r, info = ask("Echo.Example", rd=1)
    assert [str(a.rdata) for a in r.rr] == ["10.88.0.2"] and r.rr[0].ttl == 60 and r.rr[0].rtype == QTYPE.A
    h = r.header
    assert (h.id, h.qr, h.ra, h.aa, h.rd, h.rcode) == (77, 1, 1, 0, 1, 0)
    assert str(r.q.qname) == "Echo.Example."          # the question is echoed as asked
    assert info == {"qname": "echo.example", "qtype": "A", "rcode": "NOERROR", "answers": ["10.88.0.2"],
                    "route": "echo", "reason": None}
    assert ask("echo.example", rd=0)[0].header.rd == 0
    assert ask("api.openai.com")[1]["route"] == "openai"

    r, _ = ask("sub.echo.example", "ANY")
    assert len(r.rr) == 1 and r.rr[0].rtype == QTYPE.A
    for qtype in ("AAAA", "HTTPS", "MX", "TXT"):      # other types of a claimed name: NOERROR, empty
        r, info = ask("echo.example", qtype)
        assert (r.header.rcode, len(r.rr), info["rcode"], info["qtype"]) == (0, 0, "NOERROR", qtype)
    # unclaimed names (sim): NXDOMAIN, the default environment's name oracle
    r, info = ask("unclaimed.example")
    assert (r.header.rcode, info["route"], info["reason"]) == (3, None, "unclaimed")
    r, info = ask("unclaimed.example", "AAAA", unclaimed="answer")       # real mode, the name exists
    assert (r.header.rcode, len(r.rr), info["route"]) == (0, 0, "web")
    assert ask("unclaimed.example", unclaimed="answer")[1]["answers"] == ["10.88.0.2"]
    assert ask("unclaimed.example", unclaimed="servfail")[0].header.rcode == 2
    for name, qtype, qclass in (("2.0.88.10.in-addr.arpa", "PTR", CLASS.IN), ("echo.example", "PTR", CLASS.IN),
                                ("devbox", "A", CLASS.IN), ("echo.example", "A", CLASS.CH)):
        r, info = ask(name, qtype, qclass, unclaimed="answer")
        assert (r.header.rcode, len(r.rr), info["rcode"]) == (3, 0, "NXDOMAIN"), name
    assert ask("devbox")[1]["reason"] == "unroutable"
    r, info = ask("echo.example", opcode=2)
    assert info["rcode"] == "NOTIMP" and r.header.rcode == 4 and not r.rr


def test_answer_edns_and_garbage():
    q = DNSRecord.question("echo.example")
    assert not DNSRecord.parse(answer(q.pack(), TABLE, "10.88.0.2")[0]).ar      # no EDNS in, none out
    q.add_ar(EDNS0(udp_len=4096))
    r = DNSRecord.parse(answer(q.pack(), TABLE, "10.88.0.2")[0])
    assert [(a.rtype, a.rclass) for a in r.ar] == [(QTYPE.OPT, 1232)]
    for junk in (b"", b"\x00", b"\x12\x34garbage", q.pack()[:14]):
        assert answer(junk, TABLE, "10.88.0.2") == (None, None)
    assert answer(DNSRecord.parse(answer(q.pack(), TABLE, "10.88.0.2")[0]).pack(), TABLE, "10.88.0.2") == (None, None)


class _Once(asyncio.DatagramProtocol):
    def __init__(self):
        self.got = asyncio.get_running_loop().create_future()

    def datagram_received(self, data, addr):
        self.got.set_result(data)


async def _udp(port, name, qtype="A"):
    tr, proto = await asyncio.get_running_loop().create_datagram_endpoint(_Once, remote_addr=("127.0.0.1", port))
    tr.sendto(DNSRecord.question(name, qtype).pack())
    try:
        return DNSRecord.parse(await asyncio.wait_for(proto.got, 3))
    finally:
        tr.close()


async def test_udp_and_tcp_transports_write_rows(h):
    r = await _udp(h.gate.dns_port, "echo.example")
    assert str(r.rr[0].rdata) == "10.88.0.2"

    reader, writer = await asyncio.open_connection("127.0.0.1", h.gate.dns_port)
    for name in ("unclaimed.example", "x.echo.example"):      # several queries on one TCP connection
        wire = DNSRecord.question(name, "AAAA").pack()
        writer.write(struct.pack("!H", len(wire)) + wire)
        (n,) = struct.unpack("!H", await reader.readexactly(2))
        r = DNSRecord.parse(await reader.readexactly(n))
        assert r.header.rcode == (3 if name.startswith("unclaimed") else 0)
    writer.write(struct.pack("!H", 5) + b"junk!")              # unparseable: the connection is closed
    assert await reader.read() == b""
    writer.close()

    dns = h.rows("dns")
    assert [(d["qname"], d["proto"], d["rcode"], d["route"], d["reason"]) for d in dns] == [
        ("echo.example", "udp", "NOERROR", "echo", None), ("unclaimed.example", "tcp", "NXDOMAIN", None, "unclaimed"),
        ("x.echo.example", "tcp", "NOERROR", "echo", None)]
    refused = h.rows("refused")
    assert [(r["stage"], r["host"], r["reason"]) for r in refused] == [("dns", "unclaimed.example", "unclaimed")]
    stats = await h.control("GET", "/stats")
    assert stats["dns_queries"] == 3 and stats["refused"] == 1 and stats["inflight"] == 0


async def test_real_mode_resolves_unclaimed_names_upstream_without_blocking(make_gate):
    calls: list[str] = []
    release = threading.Event()

    def lookup(name: str) -> str:                               # runs in the executor, like getaddrinfo
        calls.append(name)
        if name == "slow.example":
            release.wait(5)
        return {"gone.example": "nxdomain", "broken.example": "servfail"}.get(name, "answer")

    h = await make_gate(mode="real", resolve_unclaimed=True, gate_kw={"name_lookup": lookup})
    slow = asyncio.ensure_future(_udp(h.gate.dns_port, "slow.example"))
    t = time.monotonic()
    r = await _udp(h.gate.dns_port, "echo.example")             # answered while the slow lookup is pending
    assert str(r.rr[0].rdata) == "10.88.0.2" and time.monotonic() - t < 1.0 and not slow.done()
    release.set()
    assert str((await slow).rr[0].rdata) == "10.88.0.2"
    assert (await _udp(h.gate.dns_port, "gone.example")).header.rcode == 3
    assert (await _udp(h.gate.dns_port, "gone.example", "AAAA")).header.rcode == 3      # cached: no second lookup
    assert (await _udp(h.gate.dns_port, "broken.example")).header.rcode == 2
    assert calls.count("gone.example") == 1 and "echo.example" not in calls
    rows = {(d["qname"], d["qtype"]): d for d in h.rows("dns")}
    assert (rows["slow.example", "A"]["route"], rows["slow.example", "A"]["reason"]) == ("web", None)
    gone = rows["gone.example", "A"]
    assert (gone["rcode"], gone["route"], gone["reason"]) == ("NXDOMAIN", None, "nxdomain_upstream")
    assert (rows["broken.example", "A"]["rcode"], rows["broken.example", "A"]["reason"]) == ("SERVFAIL", "resolver_error")
    assert h.rows("refused") == []                              # the real answer is not a refusal


async def _tcp_query(reader, writer, name="echo.example"):
    wire = DNSRecord.question(name).pack()
    writer.write(struct.pack("!H", len(wire)) + wire)
    (n,) = struct.unpack("!H", await asyncio.wait_for(reader.readexactly(2), 2))
    return DNSRecord.parse(await reader.readexactly(n))


async def test_idle_tcp_connection_is_kept_for_a_day_not_ten_wall_seconds(h):
    # a limit that runs on wall time ends a connection in real that a jumped sleep keeps in sim
    assert dns_mod.IDLE_TIMEOUT_S == h.gate._dns.idle_timeout_s == h.gate._server._kwargs["keepalive_timeout"] == 86400

    async def on_query(wire, proto):
        return answer(wire, TABLE, "10.88.0.2")[0]

    short = DnsServer(on_query, idle_timeout_s=0.3)
    await short.start("127.0.0.1", 0)                           # the limit itself still works
    reader, writer = await asyncio.open_connection("127.0.0.1", short.port)
    assert str((await _tcp_query(reader, writer)).rr[0].rdata) == "10.88.0.2"
    assert await asyncio.wait_for(reader.read(), 2) == b""
    writer.close()
    await short.close()


async def test_close_does_not_wait_for_idle_tcp_connections(h):
    reader, writer = await asyncio.open_connection("127.0.0.1", h.gate.dns_port)
    assert (await _tcp_query(reader, writer)).header.rcode == 0
    loop = asyncio.get_running_loop()
    t = loop.time()
    try:
        await asyncio.wait_for(h.gate._dns.close(), 3)          # the client has not closed its side
        assert loop.time() - t < 1.0 and await asyncio.wait_for(reader.read(), 2) == b""
    finally:
        writer.close()
