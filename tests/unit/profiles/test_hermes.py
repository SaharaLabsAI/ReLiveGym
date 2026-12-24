"""The Hermes profile's own rules (src/rgym/harness/hermes.py):
each kind of wake gets its session title, read back as the wake; the seeded config.yaml and .env; no
CLI feature."""

from types import SimpleNamespace

import pytest
import yaml

from rgym.manifest import Wake
from rgym.harness import hermes

HOST = "api.openai.com"


def test_session_titles_by_wake_kind_and_read_back():
    first = Wake(id="m1", limit_s=600, route_host=HOST, workdir="/workspace/m1")
    cron = Wake(id="watch", cadence="5 */6 * * *", route_host=HOST)
    unnamed = Wake(id=None, cadence="0 * * * *", route_host=HOST)
    assert " --oneshot -c m1 --create-if-missing -q " in hermes.render_firing("T", 600, "fresh", first)
    assert ' --oneshot -c "watch@T" --create-if-missing -q ' in hermes.render_firing("T", 600, "fresh", cron)
    assert " --oneshot -c watch --create-if-missing -q " in hermes.render_firing("T", 600, "last", cron)
    assert " -c " not in hermes.render_firing("T", 600, "fresh", unnamed)
    assert " --oneshot -c -q " in hermes.render_firing("T", 600, "last", unnamed)
    for argv, want in ((["hermes", "chat", "-c", "watch@2026-03-01T00:00Z", "-q", "x"], "watch"),
                       (["hermes", "chat", "--continue=m1", "-q", "x"], "m1"),
                       (["hermes", "chat", "-c", "-q", "x"], None),
                       (["hermes", "chat", "--oneshot", "-q", "x"], None)):
        assert hermes.wake_of(argv) == want


def test_the_seed_and_no_cli_feature():
    agent = SimpleNamespace(model="gpt-5.6-luna", reasoning_effort="medium", route_host=HOST, cli_features=())
    files = dict(hermes.render_home_files(agent, {}, None))
    on, env = yaml.safe_load(files[".hermes/config.yaml"]), files[".hermes/.env"]
    assert on["cron"] == {"allow_agent_scheduling": True, "output_retention": 0}     # upstream's own keys only
    assert on["model"] == {"provider": "openai-api", "default": "gpt-5.6-luna"}
    assert on["approvals"]["mode"] == "off" and on["agent"]["reasoning_effort"] == "medium"
    # the stall timeout: config.yaml for streamed and auxiliary calls, the .env cap for large Responses calls
    assert on["providers"] == {"openai-api": {"stale_timeout_seconds": hermes.STALL_TIMEOUT_S}}
    assert env == (f"OPENAI_API_KEY={hermes.PLACEHOLDER_KEY}\n"
                   f"HERMES_CODEX_HARD_TIMEOUT_SECONDS={hermes.STALL_TIMEOUT_S}\n")
    assert hermes.FEATURES == () and hermes.render_seed_files([]) == []
    with pytest.raises(ValueError, match="hermes has no CLI feature cron_review"):
        hermes.render_seed_files(["cron_review"])
