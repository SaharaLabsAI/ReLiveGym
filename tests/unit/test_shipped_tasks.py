"""rgym's own tasks (tasks/<group>/<name>/): each is found by its name, loads, and has a card; each config it
ships, and each of its tests/configs/, loads as a run of that task would. The template of a program the user
writes (configs/command.yaml) is refused until the user's folder beside it exists, and loads once it does."""
import sys
import shutil
from pathlib import Path

import pytest

from rgym import discovery, manifest

TREE = Path(__file__).resolve().parents[2]
NAMES = ["probes/browser", "probes/codex-time", "probes/time", "probes/time-smoke", "relivegym/breakout-news",
         "relivegym/broker-ops", "relivegym/daily-digest", "relivegym/filing-tracking", "relivegym/forecast-portfolio",
         "relivegym/popularity-prediction", "relivegym/price-check", "relivegym/resolution-detection"]
KEYS = {"OPENAI_API_KEY": "sk-1", "ANTHROPIC_API_KEY": "sk-ant-1", "OPENROUTER_API_KEY": "sk-or-1",
        "BRAVE_API_KEY": "brave-1"}


def _configs():
    for name in NAMES:
        task = TREE / "tasks" / name
        for config, path in manifest.task_configs(task).items():
            yield name, config, path
        for path in sorted((task / manifest.TEST_CONFIGS_DIR).glob("*.yaml")):
            yield name, f"tests/{path.stem}", path


CONFIGS = list(_configs())


def test_every_task_is_found_by_its_name_and_loads(monkeypatch):
    monkeypatch.chdir(TREE)
    assert [f.name for f in discovery.tasks() if f.origin == "rgym"] == NAMES
    for name in NAMES:
        task = manifest.load_task(manifest.find_task(name))
        assert task.public_name == name and task.summary and (task.dir / "README.md").is_file()
    assert len(CONFIGS) == 71


@pytest.mark.parametrize("task,config,path", CONFIGS, ids=[f"{t}:{c}" for t, c, _ in CONFIGS])
def test_every_config_loads(task, config, path, tmp_path):
    if config != "command":
        x = manifest.load_run(path, env=KEYS)
        assert x.world.task == task.replace("/", ".")
        return
    with pytest.raises(manifest.ManifestError, match=r"agent\.assets\.files\[0\]: \./my_agent does not exist"):
        manifest.load_run(path, env=KEYS)
    copy = shutil.copytree(TREE / "tasks" / task, tmp_path / "tasks" / task)
    (copy / "configs" / "my_agent").mkdir()
    x = manifest.load_run(copy / "configs" / "command.yaml", env=KEYS)
    assert x.agent.profile == "command" and x.agent.model is None


def test_the_cards_and_the_refusals_name_what_runs_a_probe_and_what_runs_the_template(tmp_path, monkeypatch,
                                                                                       capsys):
    """A probe with no config and no instruction for a harness is pointed to its test configs, not to --harness;
    the `command` template's row says how to run it from a folder of your own; a recipe that needs a variable
    that is not set says so in the tasks list where the published copy cannot be fetched."""
    from rgym.driver import cli, listing
    monkeypatch.chdir(TREE)
    monkeypatch.setenv("RGYM_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    monkeypatch.setitem(sys.modules, "huggingface_hub", None)       # no client: the published copy is out of reach
    sim = "rgym run tasks/probes/time-smoke/tests/configs/sim.yaml"
    assert listing.tasks_show("probes/time-smoke") == 0
    out = capsys.readouterr().out
    assert sim in out and "a run names a harness" not in out
    for argv in (["run", "probes/time-smoke", "--dry-run"], ["run", "probes/time-smoke", "--harness", "codex",
                                                             "--model", "rgym-mock", "--dry-run"]):
        assert cli.main(argv) == 2
        assert sim in capsys.readouterr().err
    assert listing.tasks_show("relivegym/price-check") == 0
    out = capsys.readouterr().out
    assert "a template for your own program" in out and "add `task: relivegym/price-check`" in out
    assert listing.tasks_list() == 0
    line = next(x for x in capsys.readouterr().out.splitlines() if x.startswith("relivegym/filing-tracking "))
    assert line.endswith("data: to build (needs SEC_USER_AGENT)")
