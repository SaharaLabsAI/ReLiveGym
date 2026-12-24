import asyncio
import ssl

import pytest
from cryptography import x509


async def _handshake(h, sni, ctx=None):
    reader, writer = await asyncio.open_connection("127.0.0.1", h.gate.https_port, ssl=ctx or h.ssl,
                                                   server_hostname=sni)
    obj = writer.get_extra_info("ssl_object")
    cert = x509.load_der_x509_certificate(obj.getpeercert(binary_form=True))
    out = (cert, obj.selected_alpn_protocol(), obj.version())
    writer.close()
    return out


async def test_every_routable_sni_gets_its_leaf_and_alpn(h):
    h.ssl.set_alpn_protocols(["h2", "http/1.1"])              # verification against the trust-volume CA is on
    for sni in ("echo.example", "Deep.Sub.Echo.Example", "unclaimed.example"):    # the last: default environment
        cert, alpn, version = await _handshake(h, sni)
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        assert san.get_values_for_type(x509.DNSName) == [sni.lower()]      # the concrete name, not the wildcard
        assert alpn == "http/1.1" and version in ("TLSv1.2", "TLSv1.3")
    assert h.rows("refused") == []
    await h.settle(lambda: h.gate.c.inflight == 0)


async def test_unroutable_and_missing_sni_are_refused_with_rows(h):
    with pytest.raises(ssl.SSLError) as e:
        await _handshake(h, "devbox")                           # a single label is never routed
    assert "UNRECOGNIZED_NAME" in str(e.value)                  # the alert itself reaches the client
    no_sni = ssl.create_default_context(cafile=str(h.tmp / "trust" / "ca.crt"))
    no_sni.check_hostname = False
    with pytest.raises(ssl.SSLError) as e:
        reader, writer = await asyncio.open_connection("127.0.0.1", h.gate.https_port, ssl=no_sni,
                                                       server_hostname="")
    assert "HANDSHAKE_FAILURE" in str(e.value)
    await h.settle(lambda: len(h.rows("refused")) == 2)
    rows = [(r["stage"], r["host"], r["reason"], r["method"], r["path"]) for r in h.rows("refused")]
    assert rows == [("tls", "devbox", "unroutable", None, None), ("tls", None, "no_sni", None, None)]
    await h.settle(lambda: h.gate.c.inflight == 0)


async def test_host_must_equal_sni(h):
    reader, writer = await h.raw("echo.example")
    writer.write(b"GET /headers HTTP/1.1\r\nHost: api.openai.com\r\n\r\n")
    status, hdrs, body, _ = await h.read_response(reader)
    writer.close()
    assert status == 421 and hdrs["server"] == "nginx" and hdrs["date"] == "Wed, 01 Apr 2026 09:00:00 GMT"
    assert body == b"Misdirected Request\n"                    # the dialled name is an environment: plain text
    assert [(r["stage"], r["host"], r["reason"]) for r in h.rows("refused")] == [
        ("http", "api.openai.com", "sni_host_mismatch")]
    assert h.rows("http") == [] and h.up.seen == []


async def test_barrier_settles_with_a_pending_handshake(h):
    before = await h.control("POST", "/barrier")
    assert before["settled"] and before["inflight"] == 0
    reader, writer = await asyncio.open_connection("127.0.0.1", h.gate.https_port)      # TCP only, no ClientHello
    await h.settle(lambda: h.gate.c.handshaking == 1)
    b = await h.control("POST", "/barrier")
    assert b["settled"] and b["inflight"] == 1 and b["activity"] > before["activity"]
    assert set(b) == {"inflight", "activity", "settled", "model_inflight", "model_seq"}
    writer.close()
    await h.settle(lambda: h.gate.c.inflight == 0)
    after = await h.control("POST", "/barrier")
    assert after["settled"] and after["activity"] > b["activity"]


async def test_handshake_timeout_aborts(make_gate):
    h = await make_gate(limits={"handshake_timeout_s": 0.2})
    reader, writer = await asyncio.open_connection("127.0.0.1", h.gate.https_port)
    assert await asyncio.wait_for(reader.read(), 3) == b""    # closed by the gate, no agent-side timer needed
    writer.close()
    await h.settle(lambda: h.gate.c.inflight == 0)
