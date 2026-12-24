"""rgym.ctl against a local http.server (no Docker, loopback only)."""

import json
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from rgym import ctl


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):          # keep pytest output clean
        pass

    def _send(self, status, payload: bytes, extra=()):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self.path == "/health":
            self._send(200, b'{"ok": true}')
        elif self.path == "/notready":
            self._send(503, b'{"error": "not_ready", "detail": "starting"}')
        elif self.path == "/moved":
            self._send(302, b"", extra=[("Location", "/health")])
        elif self.path == "/slow":
            time.sleep(1.0)
            self._send(200, b"{}")
        else:
            self._send(404, b'{"error": "not_found", "detail": ""}')

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n)
        self.server.seen.append((self.path, self.headers.get("Content-Type"), body))
        self._send(200, json.dumps({"got": body.decode()}).encode())


@pytest.fixture
def base():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.daemon_threads = True
    srv.seen = []
    t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    t.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()


def _url(srv, path):
    return f"http://127.0.0.1:{srv.server_address[1]}{path}"


def test_get_2xx_prints_body_and_exits_0(base, capfd, monkeypatch):
    # proxy variables must not divert a healthcheck
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.delenv("no_proxy", raising=False)
    assert ctl.main(["GET", _url(base, "/health")]) == 0
    out, err = capfd.readouterr()
    assert json.loads(out) == {"ok": True}
    assert err == ""


@pytest.mark.parametrize("path", ["/notready", "/missing", "/moved"])
def test_non_2xx_exits_22_with_body_on_stderr(base, capfd, path):
    assert ctl.main(["GET", _url(base, path)]) == 22
    out, err = capfd.readouterr()
    assert out == ""
    if path == "/notready":
        assert json.loads(err)["error"] == "not_ready"


def test_post_sends_json_body(base, capfd):
    body = '{"name": "boot"}'
    assert ctl.main(["post", _url(base, "/release"), body, "--timeout", "5"]) == 0
    assert base.seen == [("/release", "application/json", body.encode())]
    assert json.loads(capfd.readouterr().out) == {"got": body}
    # no body: still a well-formed POST
    assert ctl.main(["POST", _url(base, "/gate/flush")]) == 0
    assert base.seen[-1] == ("/gate/flush", None, b"")


def test_no_response_exits_22(base, capfd):
    with socket.socket() as s:          # a port nothing listens on
        s.bind(("127.0.0.1", 0))
        dead = s.getsockname()[1]
    assert ctl.main(["GET", f"http://127.0.0.1:{dead}/health"]) == 22
    t0 = time.monotonic()
    assert ctl.main(["GET", _url(base, "/slow"), "--timeout", "0.2"]) == 22
    assert time.monotonic() - t0 < 0.9
    out, err = capfd.readouterr()
    assert out == "" and err != ""


def test_module_entry_point_and_usage(base):
    run = lambda *a: subprocess.run([sys.executable, "-m", "rgym.ctl", *a],
                                    capture_output=True, text=True, timeout=30)
    ok = run("GET", _url(base, "/health"))
    assert ok.returncode == 0 and json.loads(ok.stdout) == {"ok": True}
    assert run("GET", _url(base, "/notready")).returncode == 22
    usage = run()
    assert usage.returncode == 2 and usage.stdout == "" and "usage" in usage.stderr.lower()
    assert run("GET", "file:///etc/hostname").returncode == 2
