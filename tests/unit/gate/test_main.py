import asyncio
import json
import os
import shutil
import signal
import socket
import stat
import sys
import tempfile
from pathlib import Path

import aiohttp
import yaml

from rgym.clock.page import PageWriter, initial_values

START_NS = 1_775_034_000 * 1_000_000_000          # 2026-04-01T09:00:00Z
DAY = 86_400 * 10**9


def _free_ports(n: int) -> list[int]:
    socks = [socket.socket() for _ in range(n)]
    try:
        for s in socks:
            s.bind(("127.0.0.1", 0))
        return [s.getsockname()[1] for s in socks]
    finally:
        for s in socks:
            s.close()


async def _run(cfg_path, env):
    return await asyncio.create_subprocess_exec(
        sys.executable, "-m", "rgym.gate", env={**os.environ, "RGYM_GATE_CONFIG": str(cfg_path), **env},
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)


def _config(tmp_path, vt, port: int, plain: int, tls: int) -> dict:
    return {
        "version": 2, "episode": "unit-main", "agent": "a0", "mode": "sim",
        "listen": {"agent_ip": "127.0.0.1", "control_ip": "127.0.0.1", "control_port": port, "dns_port": 0,
                   "agent_ports": [plain, tls], "plain_ports": [plain], "world_ip": "127.0.0.1", "egress_port": 0},
        "dns": {"answer_ipv4": "127.0.0.1", "ttl": 60}, "page": str(vt / "now"),
        "clock_url": "http://127.0.0.1:9", "trust_dir": str(tmp_path / "trust"), "ca_dir": str(tmp_path / "ca"),
        "leaf_dir": str(tmp_path / "leaf"), "ledger_dir": str(tmp_path / "ledger"),
        "default_server_header": "nginx", "limits": {},
        "routes": [{"id": "openai", "hosts": ["api.openai.com"], "server_header": "cloudflare", "kind": "llm",
                    "target": "http://127.0.0.1:9", "key_env": "RGYM_TEST_MAIN_KEY"}],
        "environments": [{"name": "web", "target": "http://127.0.0.1:9", "ip": "127.0.0.1", "default": True}],
    }


async def _healthy(s: aiohttp.ClientSession, proc, port: int) -> bool:
    """Wait for the gate's /health on `port`; False when the gate exited because a port it was given was taken."""
    async with asyncio.timeout(20):
        while True:
            try:
                async with s.get(f"http://127.0.0.1:{port}/health") as r:
                    if r.status == 200:
                        assert await r.json() == {"ok": True}
                        return True
            except aiohttp.ClientError:
                pass
            if proc.returncode is not None:
                err = (await proc.stderr.read()).decode()
                assert "address already in use" in err.lower(), err
                return False
            await asyncio.sleep(0.05)


async def _started(tmp_path, vt, env: dict):
    """(the gate's process, its control port): `python -m rgym.gate` on ports picked free just before. Another
    socket can take one before the gate binds it, and the gate then exits: it is started again on new ports, up
    to five times, with the ledger that start wrote removed."""
    for _ in range(5):
        port, plain, tls = _free_ports(3)
        path = tmp_path / "gate.yaml"
        path.write_text(yaml.safe_dump(_config(tmp_path, vt, port, plain, tls)))
        proc = await _run(path, env)
        async with aiohttp.ClientSession() as s:
            if await _healthy(s, proc, port):
                return proc, port
        await proc.wait()
        shutil.rmtree(tmp_path / "ledger", ignore_errors=True)
    raise AssertionError("five starts found a port taken")


async def test_process_contract_with_a_real_page(tmp_path):
    """`python -m rgym.gate`: reads the clock's page, serves /health, exits 0 on SIGTERM with the ledger synced."""
    vt = tmp_path / "vtime"
    vt.mkdir()
    writer = PageWriter(vt, **initial_values("sim", start_ns=START_NS, short_wait_ns=100_000_000))   # rate 0/1
    port, plain, tls = _free_ports(3)
    path = tmp_path / "gate.yaml"
    path.write_text(yaml.safe_dump(_config(tmp_path, vt, port, plain, tls)))

    proc = await _run(path, {})                                  # key_env not set: refuses to start
    _, err = await asyncio.wait_for(proc.communicate(), 20)
    assert proc.returncode == 1 and b"RGYM_TEST_MAIN_KEY" in err and not (tmp_path / "ca").exists()

    proc, port = await _started(tmp_path, vt, {"RGYM_TEST_MAIN_KEY": "sk-main-test"})
    try:
        assert (tmp_path / "trust" / "nameserver").read_text() == "127.0.0.1\n"
        assert (tmp_path / "trust" / "ca.crt").read_bytes() == (tmp_path / "ca" / "ca.crt").read_bytes()
        proc.send_signal(signal.SIGTERM)
        assert await asyncio.wait_for(proc.wait(), 20) == 0
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        writer.close()
    row = json.loads((tmp_path / "ledger" / "ledger.jsonl").read_text().splitlines()[0])
    assert (row["seq"], row["ev"], row["mode"], row["episode"]) == (1, "gate_start", "sim", "unit-main")
    assert row["v_realtime_iso"] == "2026-04-01T09:00:00.000000Z" and len(row["config_sha256"]) == 64


async def test_process_contract_of_a_fork_start_and_a_key_reload(tmp_path):
    """`python -m rgym.gate` with a restore directory and a keys socket in its environment:
    the carry is the ledger's first row
    and the spend counters start from it; `python -m rgym.gate.keys` replaces a key through the socket."""
    vt = tmp_path / "vtime"
    vt.mkdir()
    writer = PageWriter(vt, **initial_values("sim", start_ns=START_NS, short_wait_ns=100_000_000))
    meters = {"version": 1, "environments": {}, "routes": {"openai": {
        "calls": 5, "input_tokens": 500, "cached_input_tokens": 0, "output_tokens": 50, "usd": 0.25,
        "unpriced_calls": 0, "day": START_NS // DAY, "usd_day": 0.125}}}
    parent = {"episode": "unit-parent", "checkpoint": "ck-0002", "t_ns": START_NS}
    (tmp_path / "restore" / "gate").mkdir(parents=True)
    (tmp_path / "restore" / "gate" / "carry.json").write_text(
        json.dumps({"version": 1, "parent": parent, "meters": meters}))
    short = Path(tempfile.mkdtemp(prefix="owk", dir="/tmp"))      # AF_UNIX paths: 104 bytes on macOS
    env = {"RGYM_TEST_MAIN_KEY": "sk-main-test", "RGYM_RESTORE_DIR": str(tmp_path / "restore"),
           "RGYM_GATE_KEYS_SOCKET": str(short / "keys.sock")}

    proc, port = await _started(tmp_path, vt, env)
    try:
        async with aiohttp.ClientSession() as s:
            async with s.get(f"http://127.0.0.1:{port}/meters") as r:
                assert (await r.json())["meters"] == meters
        mode = os.stat(short / "keys.sock").st_mode
        assert stat.S_ISSOCK(mode) and stat.S_IMODE(mode) == 0o600
        keys = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "rgym.gate.keys", env={**os.environ, **env}, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await asyncio.wait_for(keys.communicate(b'{"RGYM_TEST_MAIN_KEY": "sk-main-fresh"}'), 20)
        assert (keys.returncode, err) == (0, b"")
        assert json.loads(out) == {"ok": True, "updated": ["RGYM_TEST_MAIN_KEY"], "unknown": []}
        proc.send_signal(signal.SIGTERM)
        assert await asyncio.wait_for(proc.wait(), 20) == 0
        assert not (short / "keys.sock").exists()
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        writer.close()
        shutil.rmtree(short, ignore_errors=True)
    text = (tmp_path / "ledger" / "ledger.jsonl").read_text()
    fork, start, reload = (json.loads(line) for line in text.splitlines())
    assert (fork["seq"], fork["ev"], fork["parent"], fork["meters"]) == (1, "fork", parent, meters)
    assert (start["ev"], start["budgets"]["openai"]) == ("gate_start", {"calls": 5, "usd": 0.25, "usd_day": 0.125})
    assert (reload["ev"], reload["updated"], reload["unknown"]) == ("keys_reload", ["RGYM_TEST_MAIN_KEY"], 0)
    assert "sk-main" not in text and "sk-main" not in (await proc.stderr.read()).decode()


async def test_a_gate_process_whose_picked_port_was_taken_meanwhile_is_started_again(tmp_path, monkeypatch):
    vt = tmp_path / "vtime"
    vt.mkdir()
    writer = PageWriter(vt, **initial_values("sim", start_ns=START_NS, short_wait_ns=100_000_000))
    taken = socket.socket()
    taken.bind(("127.0.0.1", 0))
    taken.listen()
    real, picks = _free_ports, []

    def pick(n):
        picks.append(n)
        ports = real(n)
        return [ports[0], taken.getsockname()[1], ports[2]] if len(picks) == 1 else ports
    monkeypatch.setitem(globals(), "_free_ports", pick)
    try:
        proc, _ = await _started(tmp_path, vt, {"RGYM_TEST_MAIN_KEY": "sk-main-test"})
        proc.send_signal(signal.SIGTERM)
        assert await asyncio.wait_for(proc.wait(), 20) == 0
    finally:
        taken.close()
        writer.close()
    rows = [json.loads(line) for line in (tmp_path / "ledger" / "ledger.jsonl").read_text().splitlines()]
    assert len(picks) == 2 and [r["ev"] for r in rows].count("gate_start") == 1   # the failed start's ledger went
