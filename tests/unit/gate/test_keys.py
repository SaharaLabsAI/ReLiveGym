"""Reloading the gate's keys: the Unix socket, the
command ``python -m rgym.gate.keys``, the places a value is replaced in, and that no value is ever written."""
import asyncio
import json
import logging
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path

import aiohttp
import pytest

SECRET = "sk-upstream-test-9f3a7c"            # conftest.SECRET: the value of RGYM_TEST_UPSTREAM_KEY
OLD = {"RGYM_TEST_ACCOUNT": "acct-old-7d1e55", "RGYM_TEST_CRED": "cred-old-55aa91"}
NEW = {"RGYM_TEST_UPSTREAM_KEY": "sk-new-0b1c2d3e4f", "RGYM_TEST_ACCOUNT": "acct-new-91f0c2",
       "RGYM_TEST_CRED": "cred-new-c3d4e5", "RGYM_NOT_USED": "unused-value-77aa"}
CREDS = [{"host": "*.echo.example", "header": "X-Subscription-Token", "key_env": "RGYM_TEST_CRED"}]


@pytest.fixture
def sock():
    d = Path(tempfile.mkdtemp(prefix="owk", dir="/tmp"))        # AF_UNIX paths: 104 bytes on macOS
    yield d / "keys.sock"
    shutil.rmtree(d, ignore_errors=True)


async def _command(sock, data: bytes) -> tuple[int, bytes, bytes]:
    """``python -m rgym.gate.keys`` as the driver runs it: the object on stdin."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "rgym.gate.keys", env={**os.environ, "RGYM_GATE_KEYS_SOCKET": str(sock)},
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await asyncio.wait_for(proc.communicate(data), 30)
    return proc.returncode, out, err


async def _raw(sock, data: bytes) -> dict:
    """One exchange on the socket itself, without the command's own checks."""
    reader, writer = await asyncio.open_unix_connection(str(sock))
    writer.write(data)
    writer.write_eof()
    answer = await asyncio.wait_for(reader.read(), 5)
    writer.close()
    return json.loads(answer)


def _sent(h) -> dict:
    return {k.lower(): v for k, v in h.up.seen[-1]["headers"]}


async def test_a_reload_replaces_the_keys_wherever_the_gate_holds_them(make_gate, sock, caplog):
    caplog.set_level(logging.DEBUG)
    h = await make_gate(llm={"key_headers": [{"header": "X-Account-ID", "key_env": "RGYM_TEST_ACCOUNT"}]},
                        envs={"echo": {"credentials": CREDS}}, extra_env=OLD, gate_kw={"keys_socket": sock})
    target = f"http://api.echo.example:{h.up.port}"
    assert stat.S_IMODE(os.stat(sock).st_mode) == 0o600
    async with await h.llm_post() as r:
        assert r.status == 200 and await r.read()
    assert (_sent(h)["authorization"], _sent(h)["x-account-id"]) == (f"Bearer {SECRET}", OLD["RGYM_TEST_ACCOUNT"])

    code, out, err = await _command(sock, json.dumps(NEW, indent=2).encode())
    assert (code, err) == (0, b"")
    assert json.loads(out) == {"ok": True, "updated": ["RGYM_TEST_ACCOUNT", "RGYM_TEST_CRED", "RGYM_TEST_UPSTREAM_KEY"],
                               "unknown": ["RGYM_NOT_USED"]}
    async with await h.llm_post() as r:                         # the route's key and its key_headers value
        assert r.status == 200 and await r.read()
    assert (_sent(h)["authorization"], _sent(h)["x-account-id"]) == (
        f"Bearer {NEW['RGYM_TEST_UPSTREAM_KEY']}", NEW["RGYM_TEST_ACCOUNT"])
    status, _, body = await h.egress("GET", "/headers", target)             # the environment's credential;
    assert status == 200 and _sent(h)["x-subscription-token"] == NEW["RGYM_TEST_CRED"]
    assert NEW["RGYM_TEST_CRED"].encode() in body                 # ...the upstream quotes it back in its answer
    for value in (SECRET, NEW["RGYM_TEST_UPSTREAM_KEY"]):         # the redacted secrets: the new and the replaced
        async with h.session.get(h.url("api.openai.com", f"/v1/models?k={value}")) as r:
            assert r.status == 404
    await h.settle(lambda: len(h.rows("http")) == 3 and len(h.rows("refused")) == 2)
    assert [r["path"] for r in h.rows("refused")] == ["/v1/models?k=<redacted>"] * 2

    (row,) = h.rows("keys_reload")                              # the names, and how many it did not know
    assert (row["updated"], row["unknown"]) == (["RGYM_TEST_ACCOUNT", "RGYM_TEST_CRED", "RGYM_TEST_UPSTREAM_KEY"], 1)
    echoed = h.rows("http")[2]                                  # the answer that quotes the credential:
    assert echoed["leg"] == "world" and not (h.tmp / "ledger" / "bodies" / echoed["resp_sha256"]).exists()
    await h.gate.close()                                        # hashed, never stored
    files = [p for p in h.tmp.rglob("*") if p.is_file()]
    for value in (SECRET, *OLD.values(), *NEW.values()):        # no value in any file, any log line or the output
        assert not [p for p in files if value.encode() in p.read_bytes()], value
        assert value not in caplog.text and value.encode() not in out + err
    assert len(files) > 8 and not sock.exists()


async def test_a_parked_request_goes_out_with_the_reloaded_key(make_gate, sock):
    h = await make_gate(gate_kw={"keys_socket": sock})
    h.gate.set_park(True)
    waiting = asyncio.ensure_future(h.llm_post())               # a long pause: its token runs out meanwhile
    await h.settle(lambda: h.gate.park.parked == 1)
    answer = await _raw(sock, json.dumps({"RGYM_TEST_UPSTREAM_KEY": "sk-fresh-5e6f7a8b"}).encode())
    assert answer == {"ok": True, "updated": ["RGYM_TEST_UPSTREAM_KEY"], "unknown": []}
    h.gate.set_park(False)
    async with await asyncio.wait_for(waiting, 5) as r:
        assert r.status == 200 and await r.read()
    assert _sent(h)["authorization"] == "Bearer sk-fresh-5e6f7a8b" and len(h.up.seen) == 1


async def test_a_refused_reload_changes_nothing_and_quotes_nothing(make_gate, sock, caplog):
    caplog.set_level(logging.DEBUG)
    h = await make_gate(gate_kw={"keys_socket": sock})
    marker = "sk-marker-4c5d6e"
    cases = [(b'{"RGYM_TEST_UPSTREAM_KEY": "' + marker.encode(), "bad_json"),             # cut off
             (json.dumps([marker]).encode(), "bad_json"),
             (json.dumps({"RGYM_TEST_UPSTREAM_KEY": marker + "\r\nX-Injected: 1"}).encode(), "bad_value"),
             (json.dumps({"RGYM_TEST_UPSTREAM_KEY": ""}).encode(), "bad_value"),
             (json.dumps({"RGYM_TEST_UPSTREAM_KEY": marker, "RGYM_OTHER": 7}).encode(), "bad_value"),
             (json.dumps({marker: "RGYM_TEST_UPSTREAM_KEY"}).encode(), "bad_name"),       # a value where a name goes
             (b'{"RGYM_TEST_UPSTREAM_KEY": "a", "RGYM_TEST_UPSTREAM_KEY": "' + marker.encode() + b'"}', "bad_json")]
    for data, code in cases:                                    # the gate's own checks
        answer = await _raw(sock, data)
        assert (answer["ok"], answer["error"]) == (False, code) and marker not in json.dumps(answer), data
    for data, _ in (cases[2], cases[5]):                        # the command's: 1, one line, nothing quoted
        status, out, err = await _command(sock, data)
        assert (status, out) == (1, b"") and err.count(b"\n") == 1 and marker.encode() not in err, data
    assert h.gate.cfg.keys == {"openai": SECRET} and h.gate.cfg.secrets == (SECRET,)
    assert h.rows("keys_reload") == [] and marker not in caplog.text
    async with await h.llm_post() as r:
        assert r.status == 200 and await r.read()
    assert _sent(h)["authorization"] == f"Bearer {SECRET}"


async def test_a_gate_without_its_socket_runs_on_and_the_command_fails_with_status_1(make_gate, sock):
    h = await make_gate(gate_kw={"keys_socket": sock.parent / "no-such-dir" / "keys.sock"})
    assert await h.control("GET", "/health") == {"ok": True}    # the socket could not be made: logged, not fatal
    async with await h.llm_post() as r:
        assert r.status == 200 and await r.read()
    status, out, err = await _command(sock, json.dumps({"RGYM_TEST_UPSTREAM_KEY": "sk-never-used-1a2b"}).encode())
    assert (status, out) == (1, b"") and err.count(b"\n") == 1 and b"sk-never-used" not in err
    async with aiohttp.ClientSession() as s:                    # and the keys are not an HTTP route
        async with s.post(f"http://127.0.0.1:{h.gate.control_port}/keys", json={}) as r:
            assert r.status == 404
