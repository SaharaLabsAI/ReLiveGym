"""The two probes probes/time-smoke and probes/codex-time, and the agent image's first-boot seeding."""

import importlib.util
import json
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

import pytest

from rgym import manifest

ROOT = Path(__file__).resolve().parents[3]
SMOKE = ROOT / "tasks" / "probes" / "time-smoke"
ECHO = SMOKE / "envs" / "echo"


def _echo_env(spec):
    mod_spec = importlib.util.spec_from_file_location("echo_env", ECHO / "echo_env.py")
    mod = importlib.util.module_from_spec(mod_spec)
    mod_spec.loader.exec_module(mod)
    return mod.Echo(spec, mode="sim", name="echo", state_dir="/nonexistent")


async def test_echo_is_authored_on_the_runtime():
    x = manifest.load_run(SMOKE / "tests" / "configs" / "sim.yaml", env={})
    spec = json.loads(next(e for e in x.world.environments if e.name == "echo").spec_json)
    client = TestClient(TestServer(_echo_env(spec).app()))
    await client.start_server()
    try:
        r = await client.get("/rgym/health")
        assert r.status == 200 and (await r.json())["env"] == "echo"
        gate = {"X-RGYM-Request": "r-1", "X-RGYM-Now": "2026-04-01T09:00:00.000000Z", "Host": "echo.example"}
        r = await client.get("/now", headers=gate)
        assert r.status == 200 and await r.read() == b"2026-04-01T09:00:00.000000Z\n"
        assert r.headers["X-RGYM-Provenance"] == "authored" and "Date" not in r.headers
        r = await client.get("/rgym/health", headers=gate)          # agent traffic never reaches /rgym/*
        assert r.status == 404
        r = await client.post("/now", headers=gate, data=b"{}")   # classifier none: a read, echo's own 404
        assert r.status == 404 and r.headers["X-RGYM-Provenance"] == "authored"
    finally:
        await client.close()


def test_the_codex_time_probe_loads():
    x = manifest.load_run(manifest.task_config(ROOT / "tasks" / "probes" / "codex-time", "codex"),
                          env={"OPENAI_API_KEY": "sk-1"})
    assert [e.name for e in x.world.environments] == ["web"] and x.world.default_env.default
    assert [(r.id, r.llm.target, r.llm.key_env) for r in x.world.routes] == [
        ("openai", "https://api.openai.com", "OPENAI_API_KEY")]
    assert (x.agent.profile, x.agent.cron, x.session.wakes, x.clock.preset) == ("codex", False, (), "instant-model-call")


def test_boot_seeds_before_the_shim_and_cron():
    boot = (ROOT / "images/agent/boot").read_text()
    seed, preload, cron = (boot.index("/var/lib/rgym-seed/done"), boot.index("/etc/ld.so.preload.tmp"),
                           boot.index("/usr/sbin/cron"))
    assert boot.startswith("#!/bin/sh\n") and seed < preload < cron
    assert boot.index("crontab -u agent") < preload and boot.index("crond.pid") < cron
