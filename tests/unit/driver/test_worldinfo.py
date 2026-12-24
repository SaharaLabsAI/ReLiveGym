"""`rgym debug lock` (src/rgym/driver/worldinfo.py): the lock reads only committed files, is deterministic, and
check_lock names exactly the item that changed."""

import json
import os
import re
from pathlib import Path

import pytest

from rgym import manifest
from rgym.driver import artifacts, cli, worldinfo

HEX64 = re.compile(r"^[0-9a-f]{64}$")


@pytest.fixture
def world(tmp_path: Path) -> Path:
    """A tiny task, its task.yaml: one environment of its own with one data manifest, rgym's `web`, a file tree,
    an instruction, a wake message and an agent Dockerfile."""
    task = tmp_path / "toy"
    env = task / "envs" / "echo"
    (env / "artifacts").mkdir(parents=True)
    (env / "env.yaml").write_text(
        "schema: rgym/env/v1\nname: echo\nhosts: [echo.example]\ndefault: false\nmodes: {real: authored, sim: authored}\n"
        "config: {speed: 1, depth: 1}\ndata:\n  - {name: d, mount: /data/d, manifest: artifacts/d.rgym-artifact.json}\n")
    bytes_dir = tmp_path / "bytes"
    bytes_dir.mkdir()
    (bytes_dir / "a.txt").write_text("toy bytes\n")
    artifacts.write_manifest(env / "artifacts" / "d.rgym-artifact.json", artifacts.pack(bytes_dir))
    seed = task / "seed" / "common" / "workspace" / "notes"
    seed.mkdir(parents=True)
    (seed / "a.md").write_text("note\n")
    (seed / ".hidden").write_text("dot\n")
    (seed / ".DS_Store").write_text("junk\n")
    (seed / "__pycache__").mkdir()
    (seed / "__pycache__" / "x.pyc").write_text("junk\n")
    (task / "instruction.md").write_text("do the toy task\n")
    (task / "wake.md").write_text("wake up\n")
    (task / "agent").mkdir()
    (task / "agent" / "Dockerfile").write_text("FROM toy-base:dev\n")
    (task / "task.yaml").write_text(
        "schema: rgym/task/v1\nname: toy\nsummary: A tiny task.\nworld:\n  environments:\n"
        "    echo: {use: ./envs/echo, config: {speed: 2}}\n    web: {use: web}\n"
        "assets:\n  instruction: instruction.md\n  wake_messages: {setup: wake.md}\n  files: [seed/common]\n"
        "grader: null\nvariants:\n  w1: {window: {start: '2026-03-01T00:00:00Z', end: +1d}}\n")
    return task / "task.yaml"


def test_lock_is_deterministic(world, tmp_path):
    first = worldinfo.lock(world)
    assert first == worldinfo.lock(world)
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    worldinfo.write_lock(a, first)
    worldinfo.write_lock(b, worldinfo.lock(world))
    assert a.read_bytes() == b.read_bytes() and a.read_bytes().endswith(b"}\n")
    items = first["items"]
    assert set(items["seeds"]) == {"workspace/notes/a.md", "workspace/notes/.hidden"}
    assert set(items["agent_files"]) == {"instruction", "wake_messages/setup"}
    assert set(items["agent_image"]) == {"agent/Dockerfile"}
    assert items["services"]["echo"]["data"]["d"]["artifact"] is None
    assert HEX64.fullmatch(items["services"]["echo"]["data"]["d"]["digest"])


def test_check_lock_names_the_changed_item(world, tmp_path):
    out = tmp_path / "toy.lock.json"
    env_yaml = world.parent / "envs" / "echo" / "env.yaml"
    cases = [
        (world.parent / "seed" / "common" / "workspace" / "notes" / "a.md", "note\n", "changed note\n",
         ["seeds/workspace/notes/a.md"]),
        (env_yaml, "depth: 1", "depth: 3", ["services/echo/env"]),
        (env_yaml, "speed: 1", "speed: 3", []),         # the world entry's speed wins: the service is unchanged
        # a world entry's setting is part of the world file too
        (world, "config: {speed: 2}", "config: {speed: 5}", ["services/echo/env", "world"]),
        (world.parent / "wake.md", "wake up\n", "wake up now\n", ["agent_files/wake_messages/setup"]),
    ]
    for path, old, new, expected in cases:
        worldinfo.write_lock(out, worldinfo.lock(world))
        text = path.read_text()
        path.write_text(text.replace(old, new))
        assert worldinfo.check_lock(world, out) == expected
        path.write_text(text)
        assert worldinfo.check_lock(world, out) == []


def test_comment_and_format_edits_change_nothing(world, tmp_path):
    out = tmp_path / "toy.lock.json"
    worldinfo.write_lock(out, worldinfo.lock(world))
    env_yaml = world.parent / "envs" / "echo" / "env.yaml"
    env_yaml.write_text("# a comment\n" + env_yaml.read_text().replace(
        "config: {speed: 1, depth: 1}", "config:\n  depth: 1   # same values\n  speed: 1"))
    world.write_text(world.read_text().replace("schema: rgym/task/v1\n", "# toy task\nschema:   rgym/task/v1\n\n"))
    assert "# same values" in env_yaml.read_text() and "# toy task" in world.read_text()
    assert worldinfo.check_lock(world, out) == []


def test_lock_ignores_loader_only_changes_and_refuses_symlinks(world, tmp_path, monkeypatch):
    before = worldinfo.lock(world)
    monkeypatch.setattr(manifest, "CAPTURE_DEFAULTS", dict(manifest.CAPTURE_DEFAULTS, store_bodies="hash_only"))
    assert worldinfo.diff(before, worldinfo.lock(world)) == []
    (world.parent / "seed" / "common" / "workspace" / "link.md").symlink_to(tmp_path / "bytes" / "a.txt")
    with pytest.raises(worldinfo.WorldInfoError):
        worldinfo.lock(world)


def test_cli_lock_check_exit_codes(world, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli.dotenv, "load", lambda *a, **kw: [])
    out = tmp_path / "toy.lock.json"
    assert cli.main(["debug", "lock", str(world), "--check", "--out", str(out)]) == 1     # no lock yet
    assert cli.main(["debug", "lock", str(world)]) == 0
    default = world.with_name("task.lock.json")
    assert default.is_file() and json.loads(default.read_text())["version"] == 1
    assert cli.main(["debug", "lock", str(world), "--out", str(out)]) == 0
    assert cli.main(["debug", "lock", str(world), "--check", "--out", str(out)]) == 0
    (world.parent / "instruction.md").write_text("another task\n")
    capsys.readouterr()
    assert cli.main(["debug", "lock", str(world), "--check", "--out", str(out)]) == 1
    assert capsys.readouterr().out.split() == ["agent_files/instruction"]


def test_a_tasks_lock_takes_its_data_from_the_reader_of_declared_data(tmp_path):
    """A task.yaml (or its folder) locks like a world file: its world with no variant, each environment's data
    as the reader of declared data gives it, and no truth entry of its grader."""
    import shutil
    example = Path(__file__).resolve().parent / "fixtures" / "example" / "tasks" / "relivegym" / "price-check"
    task = shutil.copytree(example, tmp_path / "tasks" / "relivegym" / "price-check")
    lock = worldinfo.lock(task)
    assert lock == worldinfo.lock(task / "task.yaml") and lock["world"] == str(task / "task.yaml")
    assert worldinfo.default_lock_path(task) == worldinfo.default_lock_path(task / "task.yaml") == task / "task.lock.json"
    services = lock["items"]["services"]
    declared = {d.name: d for d in artifacts.declared_in(task) if d.env == "exchanges"}
    assert set(declared) == {"candles", "traces"}
    assert services["exchanges"]["data"] == {name: {"artifact": d.artifact,
                                                    "digest": artifacts.read_manifest(d.manifest)["digest"]}
                                             for name, d in declared.items()}
    assert "grader" not in services and set(lock["items"]["agent_files"]) == {"instruction", "wake_messages/start"}
    out = tmp_path / "task.lock.json"
    worldinfo.write_lock(out, lock)
    desk = task / "envs" / "pricedesk" / "env.yaml"
    desk.write_text(desk.read_text().replace("symbols: [BTC, ETH]", "symbols: [BTC]"))
    assert worldinfo.check_lock(task, out) == ["services/pricedesk/env"]


def test_a_world_file_locks_as_a_task_does(world, tmp_path):
    """A world.yaml of schema rgym/world/v1 locks its environments and their data, with no task's files."""
    wf = world.parent / "world.yaml"
    wf.write_text("schema: rgym/world/v1\nenvironments:\n  echo: {use: ./envs/echo, config: {speed: 2}}\n"
                  "  web: {use: web}\n")
    lock = worldinfo.lock(wf)
    assert lock["world"] == str(wf) and set(lock["items"]["services"]) == {"echo", "web"}
    assert lock["items"]["services"]["echo"]["data"]["d"]["artifact"] is None and not lock["items"].get("agent_files")


def test_a_tasks_lock_pins_what_each_variant_and_each_harness_is_given(tmp_path):
    """Every run of a task has a variant and a harness: an instruction that a variant or one harness gets in place
    of the task's is a file the lock pins, as is a variant's own file tree."""
    import shutil
    example = Path(__file__).resolve().parent / "fixtures" / "example" / "tasks" / "relivegym" / "price-check"
    task = shutil.copytree(example, tmp_path / "tasks" / "relivegym" / "price-check")
    (task / "instructions" / "q.md").write_text("the quickstart's own instruction\n")
    (task / "instructions" / "codex.md").write_text("the instruction codex gets\n")
    (task / "assets" / "q" / "workspace").mkdir(parents=True)
    (task / "assets" / "q" / "workspace" / "notes.md").write_text("notes\n")
    text = (task / "task.yaml").read_text()
    (task / "task.yaml").write_text(text.replace(
        "  instruction: instructions/default.md\n",
        "  instruction: {default: instructions/default.md, codex: instructions/codex.md}\n").replace(
        "  quickstart:\n", "  quickstart:\n    assets: {instruction: instructions/q.md, files: [assets/q]}\n"))
    out = tmp_path / "task.lock.json"
    worldinfo.write_lock(out, worldinfo.lock(task))
    for rel, item in [("instructions/q.md", "variants/quickstart/instruction"),
                      ("instructions/codex.md", "agent_files/instructions/codex"),
                      ("assets/q/workspace/notes.md", "variants/quickstart/seeds/workspace/notes.md")]:
        before = (task / rel).read_text()
        (task / rel).write_text(before + "changed\n")
        assert worldinfo.check_lock(task, out) == [item]
        (task / rel).write_text(before)
    assert worldinfo.check_lock(task, out) == []


def test_a_tasks_lock_pins_the_instructions_of_the_wakes_of_its_default_schedules(tmp_path):
    """A wake of the task's default schedule, or of a variant's own, installs an instruction file at its workdir:
    each file it names, one harness's own included, is a file the lock pins."""
    import shutil
    example = Path(__file__).resolve().parent / "fixtures" / "example" / "tasks" / "relivegym" / "price-check"
    task = shutil.copytree(example, tmp_path / "tasks" / "relivegym" / "price-check")
    for name in ("w.md", "w_codex.md", "s.md"):
        (task / "instructions" / name).write_text(f"{name}\n")
    deep = "{id: deep, limit: 1h, message: null, workdir: /workspace/deep, cron: '5 * * * *', instruction: %s}"
    text = (task / "task.yaml").read_text()
    (task / "task.yaml").write_text(text.replace(
        "    defaults: {budget_usd: 20, budget_usd_per_day: 20}\n",
        "    defaults:\n"
        "      budget_usd: 20\n"
        "      budget_usd_per_day: 20\n"
        "      schedule: {first_run: start, wakes: [{id: start, limit: window}, %s]}\n"
        % (deep % "instructions/s.md")).replace(
        "      - {id: start, limit: window}\n",
        "      - {id: start, limit: window}\n      - %s\n"
        % (deep % "{default: instructions/w.md, codex: instructions/w_codex.md}")))
    out = tmp_path / "task.lock.json"
    worldinfo.write_lock(out, worldinfo.lock(task))
    for rel, item in [("instructions/w.md", "agent_files/wake_instructions/deep"),
                      ("instructions/w_codex.md", "agent_files/wake_instructions/deep/codex"),
                      ("instructions/s.md", "variants/s001/wake_instructions/deep")]:
        before = (task / rel).read_text()
        (task / rel).write_text(before + "changed\n")
        assert worldinfo.check_lock(task, out) == [item]
        (task / rel).write_text(before)
    assert worldinfo.check_lock(task, out) == []


def test_a_world_file_that_is_not_yaml_is_refused_without_a_traceback(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli.dotenv, "load", lambda *a, **kw: [])
    bad = tmp_path / "world.yaml"
    bad.write_text("schema: rgym/world/v1\nenvironments: [\n")
    assert cli.main(["debug", "lock", str(bad)]) == 2
    assert "is not valid YAML" in capsys.readouterr().err
