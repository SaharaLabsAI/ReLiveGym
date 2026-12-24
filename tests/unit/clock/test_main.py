"""Process contract of ``python -m rgym.clock``: the RGYM_* table and a start-to-jump run."""
import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from rgym import ctl
from rgym.clock import protocol as proto
from rgym.clock.page import NS, PageReader
from rgym.clock.service import ClockConfig, ClockService, ConfigError, parse_rfc3339_ns, scan_delta_ms


def test_config_defaults_follow_the_process_contract():
    cfg = ClockConfig.from_env({"RGYM_MODE": "sim", "RGYM_START": "2026-04-01T09:00:00Z"})
    assert cfg.start_ns == 1775034000 * NS and cfg.end_ns is None
    assert (cfg.rate_tools, cfg.rate_model) == ((1, 1), (1, 1_000_000))
    assert (cfg.short_wait_ms, cfg.flow_hold_ms, cfg.stall_s, cfg.watch_ms, cfg.settle_ms, cfg.ack_timeout_s) == \
        (100, 250, 30, 50, 10, 10)
    assert (cfg.quiescence, cfg.gate_url, cfg.detector_url) == ("detector", "http://gate:7001", "http://detector:7002")
    assert (cfg.scan_delta_ms, cfg.scan_max_wait_ms) == (None, 50)
    assert (str(cfg.vtime_dir), str(cfg.clock_log)) == ("/run/vtime", "/var/lib/rgym/clock/clock.jsonl")
    assert cfg.log_max_mb == 256
    assert (cfg.unvirtualized, cfg.jump_overshoot_us, cfg.jump_overshoot_seed) == ("hold", (0, 0), None)
    knobs = ClockConfig.from_env({"RGYM_MODE": "sim", "RGYM_START": "2026-04-01T09:00:00Z", "RGYM_UNVIRTUALIZED": "ignore",
                                  "RGYM_JUMP_OVERSHOOT_US": "50, 150.5", "RGYM_JUMP_OVERSHOOT_SEED": "42"})
    assert (knobs.unvirtualized, knobs.jump_overshoot_us, knobs.jump_overshoot_seed) == ("ignore", (50, 150.5), 42)
    assert ClockConfig.from_env({"RGYM_MODE": "real", "RGYM_CLOCK_LOG_MAX_MB": "0.5"}).log_max_mb == 0.5
    frozen = ClockConfig.from_env({"RGYM_MODE": "sim", "RGYM_START": "2026-04-01T11:00:00+02:00", "RGYM_END": "2026-04-01T12:00:00Z",
                                   "RGYM_RATE_TOOLS_NUM": "2", "RGYM_RATE_TOOLS_DEN": "2000000", "RGYM_SHORT_WAIT_MS": "0"})
    assert frozen.rate_tools == (1, 1_000_000) and frozen.start_ns == cfg.start_ns and frozen.end_ns == cfg.start_ns + 3 * 3600 * NS
    real = ClockConfig.from_env({"RGYM_MODE": "real", "RGYM_START": "garbage", "RGYM_RATE_TOOLS_NUM": "0"})
    assert real.start_ns is None and real.rate_tools == real.rate_model == (1, 1)     # ignored in real


def test_config_rejects_missing_and_invalid_variables():
    sim = {"RGYM_MODE": "sim", "RGYM_START": "2026-04-01T09:00:00Z"}
    for env in ({}, {"RGYM_MODE": "virtual"}, {"RGYM_MODE": "sim"}, {"RGYM_MODE": "sim", "RGYM_START": "2026-04-01T09:00:00"},
                {**sim, "RGYM_RATE_TOOLS_NUM": "0"}, {**sim, "RGYM_RATE_MODEL_DEN": "5000000000"},
                {**sim, "RGYM_RATE_MODEL_DEN": "4000000000"}, {**sim, "RGYM_QUIESCENCE": "none"},
                {**sim, "RGYM_STALL_S": "soon"}, {**sim, "RGYM_END": "tomorrow"}, {**sim, "RGYM_CLOCK_LOG_MAX_MB": "-1"},
                {**sim, "RGYM_UNVIRTUALIZED": "log"}, {**sim, "RGYM_JUMP_OVERSHOOT_US": "100"},
                {**sim, "RGYM_JUMP_OVERSHOOT_US": "150,50"}, {**sim, "RGYM_JUMP_OVERSHOOT_US": "-1,5"},
                {**sim, "RGYM_JUMP_OVERSHOOT_US": "a,b"}, {**sim, "RGYM_JUMP_OVERSHOOT_US": "0,inf"},
                {**sim, "RGYM_JUMP_OVERSHOOT_US": "0,2000000"}, {**sim, "RGYM_JUMP_OVERSHOOT_US": "1,2,3"},
                {**sim, "RGYM_JUMP_OVERSHOOT_SEED": "-3"}, {**sim, "RGYM_JUMP_OVERSHOOT_SEED": "x"}):
        with pytest.raises(ConfigError):
            ClockConfig.from_env(env)
    assert parse_rfc3339_ns("2026-04-01T09:00:00.123456789Z") == 1775034000 * NS + 123456789
    for naive in ("2026-04-01T09:00:00", "2026-04-01", "2026-13-01T00:00:00Z", 5, None):
        with pytest.raises(ValueError):
            parse_rfc3339_ns(naive)
    # default max(5, 2 x tick); a configured value below two ticks is raised to two ticks
    assert [scan_delta_ms(None, 1_000_000), scan_delta_ms(None, 4_000_000), scan_delta_ms(3, 4_000_000),
            scan_delta_ms(20, 4_000_000), scan_delta_ms(1, 1_000)] == [5, 8, 8, 20, 1]


def test_wait_socket_connections_are_bounded_by_a_constant(monkeypatch):
    """A regression: Docker gives the clock container a descriptor limit of 1048576; max_conns followed it."""
    import resource

    from rgym.clock.__main__ import MAX_WAIT_CONNS, _raise_fd_limit, max_wait_conns
    raised = []
    monkeypatch.setattr(resource, "setrlimit", lambda which, limits: raised.append(limits))
    for soft, hard, nofile in ((1048576, 1048576, 1048576), (1024, 1048576, 65536), (1024, resource.RLIM_INFINITY, 65536),
                               (resource.RLIM_INFINITY, resource.RLIM_INFINITY, 65536), (256, 4096, 4096), (256, 256, 256)):
        monkeypatch.setattr(resource, "getrlimit", lambda which, soft=soft, hard=hard: (soft, hard))
        assert _raise_fd_limit() == nofile, (soft, hard)
        assert max_wait_conns(nofile) == min(nofile - 128, 4096), (soft, hard)
    assert MAX_WAIT_CONNS == 4096 and max_wait_conns(1048576) == 4096
    assert ClockService(ClockConfig(mode="real")).max_conns == 4096                              # the built-in default
    assert [max_wait_conns(n) for n in (4224, 4223, 100, 10, 0)] == [4096, 4095, 50, 8, 8]      # the reserve, the floor
    assert raised == [(65536, 1048576), (65536, resource.RLIM_INFINITY), (4096, 4096)]


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_process_starts_held_serves_health_and_jumps_after_release(kit):
    d = kit.short_dir()
    port = _free_port()
    env = {**os.environ, "RGYM_MODE": "sim", "RGYM_START": "2026-04-01T09:00:00Z", "RGYM_END": "2026-04-01T12:00:00Z",
           "RGYM_RATE_TOOLS_NUM": "1", "RGYM_RATE_TOOLS_DEN": "1000000", "RGYM_QUIESCENCE": "registered-only",
           "RGYM_VTIME_DIR": str(d / "vtime"), "RGYM_CLOCK_LOG": str(d / "state" / "clock.jsonl")}
    proc = subprocess.Popen([sys.executable, "-m", "rgym.clock", "--host", "127.0.0.1", "--port", str(port)],
                            env=env, stderr=subprocess.PIPE)
    url = f"http://127.0.0.1:{port}"
    call = lambda method, path, body=None: json.loads(
        ctl.request(method, url + path, None if body is None else json.dumps(body).encode(), 5)[1])
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                if ctl.request("GET", url + "/health", None, 1)[0] == 200:
                    break
            except OSError:
                pass
            assert proc.poll() is None and time.monotonic() < deadline, "clock did not come up"
            time.sleep(0.02)
        st = call("GET", "/state")
        assert st["holds"] == ["boot"] and st["v_realtime_iso"] == "2026-04-01T09:00:00.000000Z" and st["rate"] == [0, 1]
        vt = d / "vtime"
        assert (vt / "now").stat().st_size == 128 and (vt / "segments").stat().st_size == 33_554_432
        assert (vt / "sock").stat().st_mode & 0o777 == 0o666

        reader = PageReader(vt / "now")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(str(vt / "sock"))
        sock.settimeout(5)
        v0 = reader.now()[0]
        sock.sendall(proto.pack_wait(kind=proto.KIND_SLEEP, id=1, deadline_vmono_ns=v0 + 3600 * NS, pid=os.getpid(), tid=1))
        assert call("POST", "/release", {"name": "boot"})["holds"] == []
        wake = proto.unpack(sock.recv(32))
        assert (wake.op, wake.id) == (proto.OP_WAKE, 1) and wake.deadline_vmono_ns >= v0 + 3600 * NS
        log = call("GET", "/log")["rows"]             # the jump row is on disk before the WAKE is sent
        jump = [r for r in log if r["ev"] == "jump"][0]
        assert jump["woken"][0]["id"] == 1 and jump["to_realtime_iso"] == "2026-04-01T10:00:00.000000Z"
        assert log[0]["ev"] == "start" and log[0]["provider"] == "registered-only" and log[0]["holds"] == ["boot"]
        assert [json.loads(x) for x in Path(env["RGYM_CLOCK_LOG"]).read_text().splitlines()][:len(log)] == log
        sock.sendall(proto.pack_cancel(1))
        sock.close()
    finally:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
    assert proc.returncode == 0, proc.stderr.read().decode()

    bad = subprocess.run([sys.executable, "-m", "rgym.clock"], env={**os.environ, "RGYM_MODE": "sim", "RGYM_START": ""},
                         capture_output=True, timeout=20)
    assert bad.returncode == 2 and b"RGYM_START" in bad.stderr
