"""What a run brings beside its task, for a service that launches runs: a run config's own `agent.assets`, the
schedule's own crontab lines, the task's `assets.run_file`, and a provider budget for a run that names no model,
on runs of the time-smoke probe."""

import json
from pathlib import Path

import pytest
import yaml

from rgym import manifest, harness as profiles
from rgym.manifest import ManifestError

MARKET = Path(__file__).resolve().parent / "fixtures" / "market"     # a made-up venue
DIGEST = "sha256:" + "ab" * 32


def _errors(load, cfg, **kw):
    with pytest.raises(ManifestError) as e:
        load(cfg, **kw)
    return e.value.errors


def _cron_run(smoke, messages=True):
    """A Codex run of the smoke task with a first-run wake and an hourly one (each wake's message is its id, or
    none)."""
    cfg = smoke.codex("sim")
    cfg["agent"].update(cron=True, schedule={"first_run": "setup", "wakes": [
        {"id": "setup", "limit": "1h"}, {"id": "hourly", "cron": "0 * * * *"}]})
    if not messages:
        for w in cfg["agent"]["schedule"]["wakes"]:
            w["message"] = None
    return cfg


def _assets(tmp_path):
    """A staged submission outside the task's folder: an instruction, a file tree and two wake messages."""
    (tmp_path / "tree" / "workspace").mkdir(parents=True)
    (tmp_path / "AGENTS.md").write_text("Trade until {{window.end}}.\n")
    (tmp_path / "wakes").mkdir()
    (tmp_path / "wakes" / "setup.md").write_text("Set up.\n")
    (tmp_path / "wakes" / "hourly.md").write_text("The run's hour.\n")
    return {"instruction": str(tmp_path / "AGENTS.md"), "files": [str(tmp_path / "tree")],
            "wake_messages": {"setup": str(tmp_path / "wakes" / "setup.md"),
                              "hourly": str(tmp_path / "wakes" / "hourly.md")},
            "digest": DIGEST}


def test_a_run_s_assets_land_after_the_task_s_and_survive_the_reload(smoke, load, tmp_path):
    (smoke.dir / "common").mkdir()
    smoke.task["assets"] = {"files": ["common"],
                            "wake_messages": {"hourly": smoke.file("hourly.md", "The task's hour.\n")}}
    cfg = _cron_run(smoke)
    cfg["agent"]["assets"] = _assets(tmp_path / "stage")
    x = load(cfg)
    assert x.world.agent.seed == ((smoke.dir / "common").resolve(), (tmp_path / "stage" / "tree").resolve())
    assert x.instruction == "Trade until 2026-04-01T12:00:00Z.\n"           # rendered with the window
    assert x.wake_messages == {"setup": "Set up.\n", "hourly": "The run's hour.\n"}   # the run's names win
    assert x.content_digest == DIGEST
    # the run directory's copy, read from elsewhere, gives the same run
    kept = tmp_path / "runs" / "run.yaml"
    kept.parent.mkdir()
    kept.write_text(x.source_text)
    y = load(kept, recorded=True)
    assert (y.world.agent.seed, y.instruction, y.wake_messages, y.content_digest) == (
        x.world.agent.seed, x.instruction, x.wake_messages, x.content_digest)
    assert load(smoke("sim")).content_digest is None


def test_a_missing_asset_or_a_bad_digest_is_refused(smoke, load, tmp_path):
    cfg = _cron_run(smoke)
    cfg["agent"]["assets"] = _assets(tmp_path)
    cfg["agent"]["assets"].update(instruction=str(tmp_path / "missing.md"), files=[str(tmp_path / "nosuch")],
                                  digest="sha256:abc")
    cfg["agent"]["assets"]["wake_messages"]["setup"] = str(tmp_path / "wakes/nosuch.md")
    errs = _errors(load, cfg)
    for where in ("agent.assets.instruction:", "agent.assets.files[0]:", "agent.assets.wake_messages.setup:",
                  "agent.assets.digest:"):
        assert any(e.startswith(where) for e in errs), (where, errs)


def test_crontab_lines_follow_the_wake_lines_and_bad_ones_are_refused(smoke, load):
    cfg = _cron_run(smoke, messages=False)
    lines = ["*/15 * * * * /workspace/bin/poll >>/tmp/poll.log 2>&1", "@daily /workspace/bin/rotate"]
    cfg["agent"]["schedule"]["crontab"] = lines
    x = load(cfg)
    tab = profiles.get("codex").render_crontab(x.session).splitlines()
    assert tab[2].startswith("0 * * * * ") and tab[3:] == lines
    assert x.session.crontab_extra == tuple(lines)
    for bad in ("0 * * * * date +%s", "@reboot /workspace/bin/daemon", "FOO=bar", "0 * * * *", "61 * * * * x",
                "0 * * * * a\nb"):
        cfg["agent"]["schedule"]["crontab"] = [bad]
        assert any(e.startswith("agent.schedule.crontab[0]:") for e in _errors(load, cfg)), bad
    plain = smoke("sim")                        # the user's program: its own lines, and the cron service runs them
    plain["agent"].update(cron=True, schedule={"crontab": ["@daily x"]})
    assert load(plain).session.crontab_extra == ("@daily x",)
    plain["agent"]["cron"] = False
    assert any(e.startswith("agent.schedule:") and "cron service" in e for e in _errors(load, plain))


def test_the_run_file_payload_carries_the_window_and_the_environments_config(smoke, load):
    cfg = smoke("sim")
    cfg["window"] = {"start": "2026-06-01T00:00:00Z", "end": "2026-07-01T00:00:00Z"}
    cfg["clock"] = {"preset": "frozen"}
    assert manifest.run_file_payload(load(cfg)) is None
    smoke.world["environments"]["market"] = {"use": str(MARKET), "config": {"paper": {"initial_balance_usdc": 25000}}}
    smoke.task["assets"] = {"run_file": {"path": "/workspace/run.json", "config": {"account": "market.paper"}}}
    payload = manifest.run_file_payload(load(cfg))
    paper = yaml.safe_load((MARKET / "env.yaml").read_text())["config"]["paper"]
    assert payload == {"agent": "a0",                     # no mode, no run name: twins' files are the same
                       "window": {"start": "2026-06-01T00:00:00Z", "end": "2026-07-01T00:00:00Z"},
                       "account": {**paper, "initial_balance_usdc": 25000}}
    assert json.loads(json.dumps(payload)) == payload
    smoke.task["assets"]["run_file"] = {"path": "/etc/run.json", "config": {"account": "market.nosuch",
                                                                           "other": "nope.paper"}}
    errs = _errors(load, cfg)
    for where in ("assets.run_file.path:", "assets.run_file.config.account:", "assets.run_file.config.other:"):
        assert any(e.startswith(where) for e in errs), (where, errs)


def test_a_run_of_the_users_program_that_names_no_model_takes_a_provider_budget(smoke, load):
    cfg = smoke("sim")
    del cfg["agent"]["model"]
    cfg["budgets"] = {"mock": {"budget_usd": 2.0, "budget_usd_per_day": 1.0}}
    x = load(cfg)
    assert [(r.id, r.llm.budget_usd, r.llm.budget_usd_per_day) for r in x.world.routes] == [("mock", 2.0, 1.0)]
    assert x.agent.route_host is None
