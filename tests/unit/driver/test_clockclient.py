"""ClockClient against a local stand-in for the clock's control API (rgym.clock.control)."""

import json
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from rgym.driver.clockclient import ClockClient, ClockError


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen = []                       # (method, path, body, client port)

    def _answer(self, status, obj):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _handle(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(n)) if n else None
        Handler.seen.append((self.command, self.path, body, self.client_address[1]))
        if self.path == "/state":
            self._answer(200, {"holds": ["boot"], "ended": False})
        elif self.path.startswith("/log"):
            since = int(self.path.split("since=")[1].split("&")[0])
            rows = [{"seq": i, "ev": "hold"} for i in range(since + 1, 4)]
            self._answer(200, {"rows": rows, "next": rows[-1]["seq"] if rows else since})
        elif self.path.startswith("/ps"):
            self._answer(200, {"procs": [{"pid": 1, "threads": "threads=1" in self.path}]})
        elif self.path == "/hold" and body == {"name": "Bad Name"}:
            self._answer(400, {"error": "bad_name", "detail": "no"})
        elif self.path == "/gate/stats":
            self._answer(502, {"error": "peer_unreachable", "detail": "gate"})
        else:
            self._answer(200, {"echo": body})

    do_GET = do_POST = _handle

    def log_message(self, *a):
        pass


@pytest.fixture
def clock():
    Handler.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield ClockClient(f"http://127.0.0.1:{server.server_port}")
    server.shutdown()
    server.server_close()


def test_calls_use_the_b1_endpoints(clock):
    assert clock.state()["holds"] == ["boot"]
    clock.hold("exec-1"); clock.release("boot"); clock.hold_on_exit(42, 777, "exit-1")
    t = datetime(2026, 4, 1, 11, 0, tzinfo=timezone(timedelta(hours=2)))
    clock.wait_until(t, 5, hold="tick"); clock.threads([(1, 1)]); clock.gate_flush()
    assert [(m, p, b) for m, p, b, _ in Handler.seen] == [
        ("GET", "/state", None),
        ("POST", "/hold", {"name": "exec-1"}),
        ("POST", "/release", {"name": "boot"}),
        ("POST", "/hold_on_exit", {"pid": 42, "starttime": 777, "name": "exit-1"}),
        ("POST", "/wait_until", {"realtime_iso": "2026-04-01T09:00:00.000000Z", "timeout_s": 5, "hold": "tick"}),
        ("POST", "/threads", {"ids": [[1, 1]]}),
        ("POST", "/gate/flush", {}),
    ]
    assert len({port for *_, port in Handler.seen}) == 1            # one kept-alive connection
    assert clock.ps() == [{"pid": 1, "threads": False}] and clock.ps(threads=True)[0]["threads"] is True
    assert [r["seq"] for r in clock.log(since=1)] == [2, 3] and clock.log(since=3) == []


def test_errors_carry_status_and_code(clock):
    with pytest.raises(ClockError) as e:
        clock.hold("Bad Name")
    assert (e.value.status, e.value.code) == (400, "bad_name")
    with pytest.raises(ClockError) as e:
        clock.gate_stats()
    assert (e.value.status, e.value.code) == (502, "peer_unreachable")
    assert clock.state()["ended"] is False                          # the connection survives an error answer


def test_no_response_and_reconnect(clock):
    clock.state()
    clock._local.conn.sock.close()                                  # the kept-alive connection went away
    assert clock.state()["holds"] == ["boot"]                       # retried on a new one
    dead = ClockClient("http://127.0.0.1:9", timeout_s=1)
    with pytest.raises(ClockError) as e:
        dead.state()
    assert e.value.status is None and dead.health() is False
