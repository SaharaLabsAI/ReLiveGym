"""The command harness (src/rgym/harness/command.py): the user's own program, started by the lines of a run config's
schedule. The example task's template config, configs/command.yaml, loaded with a program of the test's own in
./my_agent; the module's own facts; and the agent base image, which carries the launcher. No Docker."""

import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from rgym import harness, manifest
from rgym.driver import compose, worldinfo
from rgym.driver.episode import Episode, EpisodeError
from rgym.harness import command

PRICE_CHECK = (Path(__file__).resolve().parents[1] / "driver" / "fixtures" / "example" / "tasks" / "relivegym"
               / "price-check")
NOW = datetime(2100, 1, 1, tzinfo=timezone.utc)
DOCKERFILE = Path(__file__).resolve().parents[3] / "images" / "agent" / "Dockerfile"
HEADER = "SHELL=/bin/bash\nPATH=/usr/local/bin:/usr/bin:/bin\n"


def _template(tmp_path) -> Path:
    """The example task copied under <tmp_path>/tasks/relivegym/, with a made-up program in configs/my_agent:
    a tree rooted at / of the agent's container, as the template's comment says."""
    task = tmp_path / "tasks" / "relivegym" / "price-check"
    shutil.copytree(PRICE_CHECK, task)
    agent = task / "configs" / "my_agent" / "workspace" / "agent"
    agent.mkdir(parents=True)
    (agent / "setup.py").write_text("print('setup')\n")
    (agent / "report.py").write_text("print('report')\n")
    return task / "configs" / "command.yaml"


def test_the_template_config_loads_with_a_program_of_the_user_s_own(tmp_path):
    config = _template(tmp_path)
    x = manifest.load_run(config, env={"OPENAI_API_KEY": "sk-1"}, now=NOW, for_create=True)
    # the image: the task's layer on the agent base, which carries the launcher
    assert x.agent.profile == "command" and x.agent.image == "rgym-agent-relivegym.price-check-command:dev"
    assert x.agent.firing_root == "program" and compose.detector_env(x)["RGYM_FIRING_ROOT"] == "program"
    # what is seeded: the instruction at /workspace/AGENTS.md, the crontab of the schedule's one line, and the
    # program's tree after the task's own
    seeded = {target: text for _, target, text in compose.seed_configs(x)}
    line = ("2 * * * * cd /workspace && flock -n /home/agent/.agent.lock timeout 3300 python3 agent/report.py "
            ">>/home/agent/cron-logs/agent.log 2>&1")
    assert seeded["/etc/rgym/seed/crontab"] == HEADER + line + "\n"
    assert seeded["/etc/rgym/seed/AGENTS.md"] == x.instruction and "<command that starts your agent>" in x.instruction
    assert not any(t.startswith("/etc/rgym/seed/home/") for t in seeded)       # nothing of rgym's in the home
    assert x.world.agent.seed[-1] == config.parent / "my_agent"
    # the schedule: the start command once, the crontab line as written, no wake
    plan = manifest.resolve_schedule(x).as_json()
    assert [s["command"] for s in plan["start"]] == [
        "cd /workspace && python3 agent/setup.py >>/home/agent/cron-logs/agent.log 2>&1"]
    assert [row["line"] for row in plan["crontab"]["lines"]] == [line] and not x.session.wakes
    # providers: every one of the task whose key is set; the others are named as left out
    assert [r.id for r in x.world.routes] == ["openai"]
    assert any("leaves out" in w and "anthropic" in w and "openrouter" in w for w in map(str, x.warnings))
    # with no key at all the run still loads, and the program can call no model
    bare = manifest.load_run(config, env={}, now=NOW, for_create=True)
    assert bare.world.routes == () and any("can call no model" in str(w) for w in bare.warnings)


def test_the_template_names_its_folder_when_the_folder_is_missing(tmp_path):
    config = _template(tmp_path)
    shutil.rmtree(config.parent / "my_agent")
    with pytest.raises(manifest.ManifestError) as err:
        manifest.load_run(config, env={}, now=NOW)
    assert "agent.assets.files[0]: ./my_agent does not exist" in str(err.value)


def test_the_module_says_what_differs():
    """`command` is one of the harnesses, the last; the facts a reader of a record needs are its own, and the
    harness's card follows from the module."""
    assert harness.get("command") is command and harness.NAMES[-1] == "command"
    assert (command.INSTRUCTION_FILE, command.FIRING_ROOT, command.RECORD_PATHS) == (
        "/workspace/AGENTS.md", "program", (("cron-logs", "/home/agent/cron-logs"),))
    assert command.wake_of(["program", "--wake", "tick", "go"]) == "tick" and command.wake_of(["program"]) is None
    assert harness.any_provider("command") and not harness.any_provider("codex")
    assert not harness.takes_wakes("command") and harness.takes_wakes("codex")
    assert harness.image("command") is None and command.validate_effort("low") and command.validate_effort(None) is None
    assert command.run_command(agent=None) == command.RUN_TEXT
    with pytest.raises(ValueError):
        command.exec_argv("go")
    card = worldinfo.describe_harness("command")
    assert (card["providers"], card["wakes"], card["image"], card["instruction_file"]) == (
        None, False, command.BASE_IMAGE, "/workspace/AGENTS.md")


def test_run_harness_on_a_run_of_the_users_program_is_refused(tmp_path):
    """The command harness has no command of its own to run: `rgym debug run-harness` says how to start one."""
    run = tmp_path / "run"
    run.mkdir()
    (run / "run.yaml").write_text(yaml.safe_dump({"schema": "rgym/run/v1", "agent": {"harness": "command"}}))
    ep = SimpleNamespace(name="e", dir=run, _exp=None, exec=lambda argv, **kw: argv)    # opened from disk
    ep._profile = lambda: Episode._profile(ep)
    with pytest.raises(EpisodeError, match="no command of its own"):
        Episode.run_cli(ep, "go", model="m")


def test_the_agent_base_image_carries_the_launcher():
    stages = {m.group(1): m.group(2) for m in re.finditer(r"^FROM \S+ AS (\S+)\n(.*?)(?=^FROM |\Z)",
                                                          DOCKERFILE.read_text(encoding="utf-8"), re.M | re.S)}
    copy = "COPY --chmod=0755 images/agent/program/program /usr/local/bin/program"
    assert copy in stages["base"] and command.BASE_IMAGE == "rgym-agent-base:dev"
    assert "program" not in stages              # no image of its own: the command harness runs on the base
