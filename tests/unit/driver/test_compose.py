"""Rendering of gate.yaml version 2 and docker-compose.yaml, for runs of the time-smoke probe. The golden files of
a whole run are tests/unit/driver/golden/run_configs/ (test_run_golden.py)."""

import json
import re
import tomllib
from pathlib import Path

import pytest
import yaml

from rgym import manifest
from rgym.driver import compose

KEY_ENV = {"OPENAI_API_KEY": "sk-upstream-test"}       # as conftest.py
PROJECT = "p3f9a1c0b7e"


def _keyed(smoke):
    """The smoke task's provider with a key, as a provider of a company has: the gate holds its variable."""
    smoke.world["providers"]["mock"]["key"] = {"env": "OPENAI_API_KEY"}


def test_the_journal_skips_the_profiles_record_paths(smoke, load):
    assert json.loads(compose.detector_env(load(smoke.codex()))["RGYM_JOURNAL_SKIP"]) == [
        "/home/agent/.codex/sessions", "/home/agent/cron-logs",          # codex.RECORD_PATHS, then JOURNAL_SKIP
        "/home/agent/.codex/*.sqlite-wal", "/home/agent/.codex/*.sqlite-shm", "/home/agent/.codex/thread_history_*.sqlite"]


def test_gate_yaml_v2_contract(smoke, load):
    real = smoke.codex("real")
    real["budgets"] = {"mock": {"budget_usd_per_day": 2.5}}
    gate = yaml.safe_load(manifest.render_gate_yaml(load(real), 7))
    assert gate["version"] == 2 and gate["mode"] == "real"
    assert gate["listen"] == {"agent_ip": "10.88.7.2", "agent_ports": [80, 443, 8443, 9443], "control_ip": "10.89.7.2",
                              "control_port": 7001, "world_ip": "10.89.7.2", "egress_port": 7003}
    assert gate["dns"] == {"answer_ipv4": "10.88.7.2", "ttl": 60, "resolve_unclaimed": True}
    (route,) = gate["routes"]
    assert route["kind"] == "llm" and (route["budget_usd"], route["budget_usd_per_day"]) == (5.0, 2.5)
    assert (route["profile_tool_types"], route["profile_resp_headers"]) == (["tool_search"], ["x-codex-turn-state"])
    echo, web = gate["environments"]
    assert set(echo) == {"name", "target", "ip", "claims", "default", "sources", "server_header", "store_bodies",
                         "world_frames", "policy", "signatures", "credentials", "budget_usd"}
    assert (echo["target"], echo["ip"], echo["default"]) == ("http://echo:8080", "10.89.7.16", False)
    assert (web["ip"], web["default"], web["policy"]) == ("10.89.7.17", True, "refuse")
    assert all(s["kind"] == "write" for s in web["signatures"]) and web["signatures"]
    sim = yaml.safe_load(manifest.render_gate_yaml(load(smoke("sim")), 7))
    assert sim["dns"]["resolve_unclaimed"] is False and sim["routes"][0]["profile_tool_types"] == []


def test_environment_services(smoke, load):
    doc = yaml.safe_load(compose.render(load(smoke("sim")), 5, "pabc"))
    assert doc["networks"]["worldnet"]["ipam"]["config"] == [{"subnet": "10.89.5.0/26", "ip_range": "10.89.5.48/28"}]
    echo = doc["services"]["echo"]
    assert echo["command"] == ["python", "-m", "rgym.env", "echo_env:Echo"] and echo["restart"] == "unless-stopped"
    assert echo["networks"] == {"worldnet": {"ipv4_address": "10.89.5.16"}}
    env = echo["environment"]
    assert {k: env[k] for k in ("RGYM_MODE", "RGYM_ENV_NAME", "RGYM_EGRESS", "RGYM_STATE_DIR", "RGYM_AGENT", "RGYM_EPISODE",
                                "PYTHONPATH")} == {
        "RGYM_MODE": "sim", "RGYM_ENV_NAME": "echo", "RGYM_EGRESS": "http://10.89.5.2:7003", "RGYM_STATE_DIR": "/state",
        "RGYM_AGENT": "a0", "RGYM_EPISODE": "smoke-sim-001", "PYTHONPATH": "/opt/rgym-env"}
    spec = json.loads(env["RGYM_ENV_SPEC"])
    assert spec["name"] == "echo" and spec["modes"] == {"real": "authored", "sim": "authored"}
    assert echo["volumes"][0] == {"type": "bind", "source": str(smoke.dir / "envs/echo"),
                                  "target": "/opt/rgym-env", "read_only": True}
    assert {"type": "volume", "source": "echostate", "target": "/state"} in echo["volumes"]
    assert "/rgym/health" in echo["healthcheck"]["test"][-1]
    assert doc["services"]["mockllm"]["networks"] == {"worldnet": {"ipv4_address": "10.89.5.18"}}
    assert doc["services"]["gate"]["restart"] == "unless-stopped" and doc["services"]["clock"]["cap_drop"] == ["NET_RAW"]
    assert list(doc["services"]["gate"]["depends_on"]) == ["clock", "echo", "web", "mockllm"]


def test_main_seeds_and_volumes(smoke, load):
    (smoke.dir / "seed").mkdir()
    smoke.task["assets"] = {"instruction": smoke.file("instr.md", "Work until {{window.end}}.\n"), "files": ["seed"],
                            "tools": {"mcp_servers": {"ddg": {"command": "ddg"}}}}
    cfg = smoke.codex("real")
    cfg["window"]["end"] = "2026-11-02T00:00:00Z"
    cfg["agent"].update(cron=True, effort="high",
                        schedule={"wakes": [{"id": "tick", "cron": "0 * * * *", "message": None}]})
    doc = yaml.safe_load(compose.render(load(cfg), 2, "pabc"))
    main = doc["services"]["main"]
    assert [c["target"] for c in main["configs"]] == [
        "/etc/rgym/seed/home/.codex/config.toml", "/etc/rgym/seed/home/.codex/tick.config.toml",
        "/etc/rgym/seed/AGENTS.md", "/etc/rgym/seed/crontab", "/etc/rgym/cron-enabled"]
    cfg_toml = tomllib.loads(doc["configs"]["rgym_seed_home_0"]["content"])
    assert cfg_toml["model_reasoning_effort"] == "high" and "ddg" in cfg_toml["mcp_servers"]
    assert doc["configs"]["rgym_seed_agents"]["content"] == "Work until 2026-11-02T00:00:00Z.\n"
    assert "3300 codex exec" in doc["configs"]["rgym_seed_crontab"]["content"]
    targets = [v["target"] for v in main["volumes"]]
    assert {"/workspace", "/home/agent", "/var/spool/cron/crontabs", "/var/lib/rgym-seed"} <= set(targets)
    assert main["volumes"][-1] == {"type": "bind", "source": str(smoke.dir / "seed"),
                                   "target": "/etc/rgym/seed/files/0", "read_only": True}
    assert not any("/etc/codex" in t for t in targets + [c["target"] for c in main["configs"]])
    # nothing that states the mode or the harness reaches main
    assert not {"environment", "dns", "ports", "cap_add", "cap_drop", "security_opt", "user", "privileged"} & set(main)
    # the user's own program with no instruction and no cron service: no harness seed, no configs key at all
    del smoke.task["assets"]
    plain = yaml.safe_load(compose.render(load(smoke("real")), 2, "pabc"))
    assert "configs" not in plain["services"]["main"] and "rgym_seed_home_0" not in plain["configs"]


def test_dollar_escaping(smoke, load):
    _keyed(smoke)
    script = smoke.file("script.json", '[{"exec": "echo $HOME ${PATH} $$ \\"q\\" \\\\ tab\\there"}]\n')
    smoke.world["services"]["mockllm"]["files"] = {script: "/etc/rgym/script.json"}
    smoke.world["services"]["mockllm"]["env"]["GREETING"] = "a$b c"
    smoke.world["providers"]["mock"]["server_header"] = "srv/$1"
    smoke.world["environments"]["echo"]["config"] = {"note": "${secret:x}"}
    smoke.world["providers"]["mock"]["prices"]["m$x"] = {"input": 1.0, "cached_input": 0.1, "output": 2.0}  # priced
    cfg = smoke.codex()
    cfg["agent"]["model"] = "m$x"
    e = load(cfg)
    text = compose.render(e, 0, PROJECT)
    # the only interpolation left in the file is the key variable
    assert re.findall(r"(?<!\$)\$(?!\$)\{?\w+\}?", text) == ["${OPENAI_API_KEY}"]

    def interpolate(s):                     # what Compose does to a value
        return s.replace("$$", "$")
    doc = yaml.safe_load(text)
    assert interpolate(doc["configs"]["mockllm_0"]["content"]) == (smoke.dir / script).read_text()
    gate_text = interpolate(doc["configs"]["gate_yaml"]["content"])
    assert gate_text == manifest.render_gate_yaml(e, 0)
    assert yaml.safe_load(gate_text)["routes"][0]["server_header"] == "srv/$1"
    assert 'model = "m$x"' in interpolate(doc["configs"]["rgym_seed_home_0"]["content"])
    assert interpolate(doc["services"]["mockllm"]["environment"]["GREETING"]) == "a$b c"
    spec = json.loads(interpolate(doc["services"]["echo"]["environment"]["RGYM_ENV_SPEC"]))
    assert spec["config"] == {"note": "${secret:x}"}
    assert doc["services"]["gate"]["environment"]["OPENAI_API_KEY"] == "${OPENAI_API_KEY}"


def test_world_without_services_or_llm(smoke, load):
    smoke.task["world"] = {"environments": {"web": {"use": "web"}}, "models": []}
    cfg = smoke("sim")
    del cfg["agent"]["model"], cfg["budgets"]
    e = load(cfg, env={})
    assert yaml.safe_load(manifest.render_gate_yaml(e, 0))["routes"] == []
    doc = yaml.safe_load(compose.render(e, 0, PROJECT))
    assert set(doc["services"]) == {"clock", "web", "gate", "main", "detector"}
    assert doc["services"]["gate"]["environment"] == {"RGYM_GATE_CONFIG": "/etc/rgym/gate.yaml"}
    assert list(doc["services"]["gate"]["depends_on"]) == ["clock", "web"]


def test_subnets_of_docker_inspect_output():
    nets = [{"Name": "bridge", "IPAM": {"Config": [{"Subnet": "172.17.0.0/16", "Gateway": "172.17.0.1"}]}},
            {"Name": "host", "IPAM": {"Config": []}}, {"Name": "none", "IPAM": {"Config": None}},
            {"Name": "p1_agentnet", "IPAM": {"Config": [{"Subnet": "10.88.0.0/28", "IPRange": "10.88.0.8/29"}]}},
            {"Name": "p1_worldnet", "IPAM": {"Config": [{"Subnet": "10.89.0.0/26"}]}}]
    subnets = compose.subnets_of(nets)
    assert subnets == ["172.17.0.0/16", "10.88.0.0/28", "10.89.0.0/26"]
    assert manifest.pick_subnet_x(subnets) == 1


def test_parse_ps_formats():
    line = '{"Service":"clock","State":"running"}\n{"Service":"gate","State":"exited"}\n'
    assert [r["Service"] for r in compose.parse_ps(line)] == ["clock", "gate"]
    assert compose.parse_ps('[{"Service":"clock","State":"running"}]')[0]["State"] == "running"
    assert compose.parse_ps("") == []


def test_names_that_yaml_or_compose_would_reinterpret(smoke, load):
    """Regressions: a service named like a YAML keyword, `$` in a target path and in the image."""
    _keyed(smoke)
    script = smoke.file("script.json", "[]\n")
    smoke.world["services"]["on"] = {"module": "rgym.services.echo", "env": {"NO": "1", "y": "2"},
                                     "files": {script: "/etc/rgym/$cript.json"}}
    smoke.world["services"]["null"] = {"module": "rgym.services.echo"}
    cfg = smoke("sim")
    cfg["agent"]["image"] = "reg/img:${TAG}"
    e = load(cfg)
    text = compose.render(e, 0, PROJECT)
    doc = yaml.safe_load(text)
    # PyYAML (Episode.open) reads the names back as strings, not as True / None
    assert [s for s in doc["services"] if s not in ("main", "clock", "gate", "detector")] == [
        "echo", "web", "mockllm", "on", "null"]
    assert set(doc["services"]["gate"]["depends_on"]) == {"clock", "echo", "web", "mockllm", "on", "null"}
    assert doc["services"]["on"]["environment"] == {"RGYM_STATE_DIR": "/state", "NO": "1", "y": "2"}
    # Compose turns `$$` back into `$`; a single `$` would be interpolated away
    assert doc["services"]["on"]["configs"][0]["target"] == "/etc/rgym/$$cript.json"
    assert doc["services"]["main"]["image"] == "reg/img:$${TAG}"
    assert re.findall(r"(?<!\$)\$(?!\$)\{?\w+\}?", text) == ["${OPENAI_API_KEY}"]


def test_sidecars_and_host_variables(smoke, load, tmp_path):
    """A sidecar runs beside its environment on worldnet and egress, labelled, its mounts bound read-only from the
    directories host variables name; host_env reaches the environment by reference only. Nothing of either is a value
    in the file, and the gate never holds them."""
    d = tmp_path / "tun"
    d.mkdir()
    (d / "x_env.py").write_text("")
    spec = {"schema": "rgym/env/v1", "name": "tun", "entry": "x_env", "hosts": ["proxy-x.internal"],
            "modes": {"real": None, "sim": "replay"},
            "sidecars": [{"name": "tunnel", "image": "cloudflare/cloudflared:2026.10.1", "port": 5432, "user": "0",
                          "command": ["access", "tcp", "--url", "0.0.0.0:5432", "--id", "${OPENAI_API_KEY}$HOME"],
                          "env": {"HOME": "/home/nonroot"},
                          "mounts": [{"host_var": "RGYM_HOST_X_DIR", "target": "/home/nonroot/.cloudflared"}]}],
            "host_env": ["RGYM_HOST_X_PASS"]}
    (d / "env.yaml").write_text(yaml.safe_dump(spec))
    _keyed(smoke)
    smoke.world["environments"]["tun"] = {"use": str(d)}
    cfg = smoke("sim")
    host = tmp_path / "tokens"
    host.mkdir()
    env = {**KEY_ENV, "RGYM_HOST_X_PASS": "s3cret", "RGYM_HOST_X_DIR": str(host)}
    e = load(cfg, env=env)
    assert e.host_vars == ("RGYM_HOST_X_PASS", "RGYM_HOST_X_DIR") and "cloudflare/cloudflared:2026.10.1" in e.env_images
    text = compose.render(e, 0, PROJECT)
    assert "s3cret" not in text and str(host) not in text
    doc = yaml.safe_load(text)
    side, tun = doc["services"]["tun-tunnel"], doc["services"]["tun"]
    assert side["labels"] == {manifest.SIDECAR_LABEL: "tun"} and set(side["networks"]) == {"worldnet", "egress"}
    assert side["volumes"] == [{"type": "bind", "source": "${RGYM_HOST_X_DIR}", "target": "/home/nonroot/.cloudflared",
                                "read_only": True}]
    # Compose fills `$NAME` from the host's variables, the user's keys among them: a command is written escaped,
    # and the only references left in the file are the gate's key variables and the declared host variables
    assert side["command"] == ["access", "tcp", "--url", "0.0.0.0:5432", "--id", "$${OPENAI_API_KEY}$$HOME"]
    assert set(re.findall(r"(?<!\$)\$(?!\$)\{?(\w+)\}?", text)) == {
        "OPENAI_API_KEY", "RGYM_HOST_X_DIR", "RGYM_HOST_X_PASS"}
    assert side["user"] == "0"
    assert tun["environment"]["RGYM_HOST_X_PASS"] == "${RGYM_HOST_X_PASS}" and tun["environment"]["RGYM_SIDECAR_TUNNEL"] == "tun-tunnel:5432"
    assert tun["depends_on"]["tun-tunnel"] == {"condition": "service_started"}
    assert not any(k.startswith("RGYM_X") for k in doc["services"]["gate"]["environment"])
    with pytest.raises(manifest.ManifestError, match="RGYM_HOST_X_PASS is not set"):
        load(cfg, env={**KEY_ENV, "RGYM_HOST_X_DIR": str(host)})
    spec["sidecars"][0]["image"] = "cloudflare/cloudflared:latest"
    spec["sidecars"][0]["env"] = {"A: b\n    privileged": "true"}     # a name that would write keys of its own
    (d / "env.yaml").write_text(yaml.safe_dump(spec))
    with pytest.raises(manifest.ManifestError, match="pinned") as err:
        load(cfg, env=env)
    assert "bad variable name" in str(err.value)
