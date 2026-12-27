"""`rgym build` plans and runs the docker commands (docker itself is faked); the CLI images and the
CLI-neutral task layers."""

import subprocess

import pytest

from rgym import manifest
from rgym.driver import cli, images


def _tree(tmp_path, agent=True):
    (tmp_path / "images/core").mkdir(parents=True)
    (tmp_path / "images/core/Dockerfile").write_text("FROM scratch\n")
    if agent:
        (tmp_path / "images/agent").mkdir(parents=True)
        (tmp_path / "images/agent/Dockerfile").write_text("FROM scratch\n")
    return tmp_path


def _task_yaml(task, envs):
    """task.yaml of the task in the folder `task`: its environments, each a folder under envs/ (one of whose env.yaml
    says it is the default), one variant, no grader unless it has a grader/ folder."""
    import yaml
    doc = {"schema": "rgym/task/v1", "name": task.name, "summary": "A task of the build tests.",
           "world": {"environments": {n: {"use": f"./envs/{n}"} for n in envs}},
           "variants": {"w1": {"window": {"start": "2026-03-01T00:00:00Z", "end": "+1d"}}}}
    if not (task / "grader").is_dir():
        doc["grader"] = None
    (task / "task.yaml").write_text(yaml.safe_dump(doc, sort_keys=False))
    return task / "task.yaml"


def _fake_run(calls, rc=0):
    def run(argv, cwd=None, **kw):
        calls.append((argv, cwd))
        return subprocess.CompletedProcess(argv, rc)
    return run


def test_build_runs_spec_commands_in_order(tmp_path):
    root, calls = _tree(tmp_path), []
    built = images.build(clis=["codex"], root=root, run=_fake_run(calls), exists=lambda tag: True)
    assert built == ["rgym-core:dev", "rgym-agent-base:dev", "rgym-agent-codex:dev"]
    assert [c[0] for c in calls] == [
        "docker build -f images/core/Dockerfile -t rgym-core:dev .".split(),
        "docker build -f images/agent/Dockerfile --target base -t rgym-agent-base:dev .".split(),
        "docker build -f images/agent/Dockerfile --target codex -t rgym-agent-codex:dev .".split(),
    ]
    assert all(cwd == root for _, cwd in calls)
    # without --harness no harness image is built; an unknown one is refused
    assert [b.key for b in images.plan()] == ["core", "agent-base"]
    with pytest.raises(images.BuildError, match="unknown CLI"):
        images.plan(["no-such-cli"])


def test_codex_starts_from_the_published_codex_build_image(tmp_path):
    root, calls = _tree(tmp_path), []
    ref, tag = "ghcr.io/saharalabsai/rgym-codex-glibc:0.180.0", "rgym-codex-glibc:0.180.0"
    images.build(clis=["codex"], root=root, run=_fake_run(calls), exists=lambda tag: False)
    argvs = [argv for argv, _ in calls]
    assert argvs[2:4] == [["docker", "pull", ref], ["docker", "tag", ref, tag]] and "rgym-agent-codex:dev" in argvs[4]
    # one that is on the machine, compiled here for one, is used as it is
    calls.clear()
    images.build(clis=["codex"], root=root, run=_fake_run(calls), exists=lambda t: t == tag)
    assert not any("pull" in argv for argv, _ in calls)
    # where the download fails, the command that compiles it is given
    calls.clear()
    with pytest.raises(images.BuildError, match="could not be downloaded.*docker build -f images/agent/codex.Dockerfile"):
        images.build(only=["agent-codex"], root=root, run=_fake_run(calls, rc=1), exists=lambda tag: False)
    assert [argv for argv, _ in calls] == [["docker", "pull", ref]]


def test_another_codex_version_is_downloaded_or_compiled(tmp_path, monkeypatch):
    """`codex@VERSION`: the published image when there is one, else a compile here; the harness image keeps its tag."""
    root, tag = _tree(tmp_path), "rgym-codex-glibc:0.199.0"
    layer = "docker build -f images/agent/Dockerfile --target codex --build-arg CODEX_VERSION=0.199.0 -t rgym-agent-codex:dev ."
    for absent, first in ((False, f"docker pull ghcr.io/saharalabsai/{tag}"),
                          (True, "docker build -f images/agent/codex.Dockerfile --build-arg CODEX_VERSION=0.199.0 "
                                 f"-t {tag} .")):
        calls = []
        monkeypatch.setattr(images, "_absent", lambda ref: absent)
        assert images.build(clis=["codex@0.199.0"], root=root, run=_fake_run(calls), exists=lambda t: False)[-1] == \
            "rgym-agent-codex:dev"
        argvs = [" ".join(argv) for argv, _ in calls]
        assert argvs[2] == first and argvs[-1] == layer
    assert images.plan(["codex@0.199.0"], ["agent-codex"]) == [images.cli_build("codex", "0.199.0")]
    for bad, why in (("opencode@2.1.0", "only codex takes a version"), ("codex@latest", "written codex@")):
        with pytest.raises(images.BuildError, match=why):
            images.plan([bad])
    assert images.plan(["codex", f"codex@{images.tested_version('codex')}"]) == images.plan(["codex"])
    with pytest.raises(images.BuildError, match="two versions"):
        images.plan(["codex", "codex@0.199.0"])


def test_the_image_recipes_build_the_codex_version_rgym_is_tested_with():
    from pathlib import Path
    agent = Path(__file__).resolve().parents[3] / "images" / "agent"
    v = images.tested_version("codex")
    assert f"\nARG CODEX_VERSION={v}\n" in (agent / "codex.Dockerfile").read_text()
    assert f"\nARG CODEX_VERSION={v}\n" in (agent / "Dockerfile").read_text()
    assert f"\nTESTED={v}\n" in (agent / "codex" / "pincheck.sh").read_text()


def test_a_layer_made_from_an_earlier_harness_image_is_outdated(tmp_path, monkeypatch):
    world = _neutral_task(tmp_path)
    (b,) = images.agent_builds(world, ["codex"])
    here = {"rgym-agent-codex:dev": ["base", "codex-1"], b.tag: ["base", "codex-1", "layer"]}
    monkeypatch.setattr(images, "_layers", here.get)
    assert not images.outdated(b)
    here["rgym-agent-codex:dev"] = ["base", "codex-2"]              # `rgym build --harness codex@...`
    assert images.outdated(b)
    df = world.parent / "agent" / "Dockerfile"                      # a last stage on another image says nothing
    df.write_text(df.read_text() + "FROM debian\n")
    assert not images.outdated(b)
    del here["rgym-agent-codex:dev"]
    assert not images.outdated(images.agent_builds(_neutral_task(tmp_path / "b"), ["codex"])[0])


def test_failures_stop_the_build(tmp_path):
    calls = []
    with pytest.raises(images.BuildError):          # docker build fails
        images.build(root=_tree(tmp_path / "a"), run=_fake_run(calls, rc=1))
    assert len(calls) == 1
    calls.clear()
    with pytest.raises(images.BuildError):          # Dockerfile not there
        images.build(root=_tree(tmp_path / "b", agent=False), run=_fake_run(calls))
    assert len(calls) == 1                          # the core image was built first


def test_cli_build_only_core(monkeypatch, capsys):
    seen = {}
    monkeypatch.setattr(images, "build", lambda clis, only, worlds: seen.update(clis=clis, only=only,
                                                                                worlds=worlds) or ["rgym-core:dev"])
    # Docker is asked first whether it answers, as `rgym run` asks: a stopped daemon builds nothing
    monkeypatch.setattr("rgym.driver.episode.docker_problem", lambda: "Docker is not reachable: no daemon")
    assert cli.main(["build", "--only", "core"]) == 1 and seen == {}
    assert capsys.readouterr().err.strip() == "rgym: Docker is not reachable: no daemon"
    monkeypatch.setattr("rgym.driver.episode.docker_problem", lambda: None)
    assert cli.main(["build", "--only", "core"]) == 0
    assert seen == {"clis": (), "only": ["core"], "worlds": ()}
    assert capsys.readouterr().out.split() == ["rgym-core:dev"]
    assert cli.main(["build", "--task", "w.yaml"]) == 0 and seen["worlds"] == ["w.yaml"]
    assert cli.main(["build", "--harness", "codex", "--harness", "codex,codex"]) == 0 and seen["clis"] == ["codex"] * 3
    with pytest.raises(SystemExit):
        cli.main(["build", "--harness", "codex,nosuch"])
    for gone in (["--cli", "codex"], ["--world", "w.yaml"], ["--codex"]):       # the flags' earlier names
        with pytest.raises(SystemExit):
            cli.main(["build", *gone])


def test_a_task_named_on_the_command_line_builds_its_layer_and_its_grader(tmp_path, monkeypatch):
    """`rgym build --task` takes a task as every command does: a name, or its folder as a path; the builds read
    the task's task.yaml."""
    from pathlib import Path
    example = Path(__file__).resolve().parent / "fixtures" / "example"
    monkeypatch.chdir(example)
    task_file = cli._task_file("relivegym/price-check")
    assert task_file == str(example / "tasks" / "relivegym" / "price-check" / "task.yaml")
    assert cli._task_file("./tasks/relivegym/price-check") == task_file and cli._task_file("w.yaml") == "w.yaml"
    garden = Path(__file__).resolve().parents[3] / "examples" / "garden" / "world.yaml"     # a world, by name or folder
    assert Path(cli._task_file("examples/garden")).resolve() == Path(cli._task_file(str(garden.parent))) == garden
    with pytest.raises(manifest.ManifestError, match="task"):
        cli._task_file("examples/nosuch")
    root, calls = _tree(tmp_path / "tree"), []
    built = images.build(clis=["codex"], worlds=[task_file], root=root, run=_fake_run(calls), exists=lambda tag: True)
    assert built[2:] == ["rgym-agent-codex:dev", "rgym-agent-relivegym.price-check-codex:dev",
                         "rgym-grader-relivegym.price-check:dev"]
    assert "RGYM_HARNESS_IMAGE=rgym-agent-codex:dev" in calls[3][0]


def test_world_environment_images(tmp_path):
    """An env.yaml naming a Dockerfile is built with its directory as the context, after the core image."""
    root, calls = _tree(tmp_path / "tree"), []
    task = tmp_path / "mytask"
    for name, image in (("bank", "Dockerfile"), ("plain", None)):
        (task / "envs" / name).mkdir(parents=True)
        (task / "envs" / name / "env.yaml").write_text(
            f"schema: rgym/env/v1\nname: {name}\nimage: {image or 'null'}\ndefault: {str(name == 'plain').lower()}\n"
            "modes: {real: pass-through, sim: refuse}\n")
    (task / "envs/bank/Dockerfile").write_text("FROM rgym-core:dev\n")
    built = images.build(only=["core"], root=root, run=_fake_run(calls), exists=lambda tag: False,
                         worlds=[_task_yaml(task, ("bank", "plain"))])
    assert built == ["rgym-core:dev", "rgym-env-mytask-bank:dev"]
    d = (task / "envs/bank").resolve()
    assert calls[1][0] == ["docker", "build", "-f", str(d / "Dockerfile"), "-t", "rgym-env-mytask-bank:dev", str(d)]


def test_world_builds_the_tasks_agent_layer_last(tmp_path):
    """<task>/agent/Dockerfile is rgym-agent-<task>:dev, built after the environment images, and it
    needs the image of its FROM line."""
    root, calls = _tree(tmp_path / "tree"), []
    task = tmp_path / "mytask"
    (task / "envs" / "plain").mkdir(parents=True)
    (task / "envs/plain/env.yaml").write_text("schema: rgym/env/v1\nname: plain\ndefault: true\n"
                                              "modes: {real: pass-through, sim: refuse}\n")
    (task / "agent").mkdir()
    (task / "agent/Dockerfile").write_text("# layer\nFROM rgym-agent-codex:dev\nRUN true\n")
    built = images.build(only=["core"], root=root, run=_fake_run(calls), exists=lambda tag: True,
                         worlds=[_task_yaml(task, ("plain",))])
    assert built == ["rgym-core:dev", "rgym-agent-mytask:dev"]
    d = (task / "agent").resolve()
    assert calls[-1][0] == ["docker", "build", "-f", str(d / "Dockerfile"), "--build-context",
                            "rgym-layers=images/agent/layers", "-t", "rgym-agent-mytask:dev", str(d)]
    with pytest.raises(images.BuildError, match="rgym build --harness codex"):
        images.build(only=["core"], root=root, run=_fake_run([]), exists=lambda tag: False,
                     worlds=[task / "task.yaml"])


def test_a_tasks_tag_name_comes_from_its_public_name_or_its_folder(tmp_path):
    """`<group>/<name>` is written `<group>.<name>` in a tag; a folder gives the name by the path's shape, and the
    environment and grader tags carry it too."""
    from rgym import manifest
    assert images.task_tag("relivegym/price-check") == "relivegym.price-check" and images.task_tag("garden") == "garden"
    assert images.task_tag_of(tmp_path / "tasks" / "relivegym" / "price-check") == "relivegym.price-check"
    assert images.task_tag_of(tmp_path / "tasks" / "smoke") == "smoke" == images.task_tag_of(tmp_path / "x" / "smoke")
    assert images.task_image("relivegym.price-check", "codex") == "rgym-agent-relivegym.price-check-codex:dev"
    assert images.task_image("relivegym.price-check", "command") == "rgym-agent-relivegym.price-check-command:dev"
    assert manifest.RE_TAG_PART.fullmatch("relivegym.price-check")
    task = tmp_path / "tasks" / "probes" / "bank-check"
    (task / "envs" / "bank").mkdir(parents=True)
    (task / "envs/bank/env.yaml").write_text("schema: rgym/env/v1\nname: bank\nimage: Dockerfile\ndefault: true\n"
                                             "modes: {real: pass-through, sim: refuse}\n")
    (task / "envs/bank/Dockerfile").write_text("FROM rgym-core:dev\n")
    (task / "grader").mkdir()
    (task / "grader/Dockerfile").write_text("FROM python:3.12-slim\n")
    world = images._world(_task_yaml(task, ("bank",)))
    assert world.task == "probes.bank-check" and world.environments[0].image == "rgym-env-probes.bank-check-bank:dev"
    assert images.grader_build(task / "task.yaml").tag == "rgym-grader-probes.bank-check:dev"
    # the name patterns: a task's name is words joined by single dashes, a group has no dash at all
    ok, bad = ("price-check", "time", "codex-time", "a" * 32), ("price_check", "a--b", "-a", "a-", "Time", "a.b", "a" * 33)
    assert all(manifest.RE_TASK.fullmatch(n) for n in ok) and not any(manifest.RE_TASK.fullmatch(n) for n in bad)
    assert manifest.RE_PREFIX.fullmatch("relivegym") and not manifest.RE_PREFIX.fullmatch("relive-gym")


def _neutral_task(tmp_path, harnesses=()):
    """A task whose agent layer starts from the harness's image, with a shipped config for each of `harnesses`."""
    task = tmp_path / "mytask"
    (task / "envs" / "plain").mkdir(parents=True)
    (task / "envs/plain/env.yaml").write_text("schema: rgym/env/v1\nname: plain\ndefault: true\n"
                                              "modes: {real: pass-through, sim: refuse}\n")
    (task / "agent").mkdir()
    (task / "agent/Dockerfile").write_text("# layer\nARG RGYM_HARNESS_IMAGE\nFROM ${RGYM_HARNESS_IMAGE}\nRUN true\n")
    (task / "configs").mkdir()
    for i, harness in enumerate(harnesses):
        (task / "configs" / f"c{i}.yaml").write_text(f"schema: rgym/run/v1\nagent: {{harness: {harness}}}\n")
    (task / "configs" / "broken.yaml").write_text("agent: [\n")               # passed over
    return _task_yaml(task, ("plain",))


def test_a_cli_neutral_layer_is_built_from_the_clis_image(tmp_path):
    """`--build-arg RGYM_HARNESS_IMAGE=<IMAGE>`, the CLI's tag suffix, the CLI's image as its need."""
    root, calls = _tree(tmp_path / "tree"), []
    world = _neutral_task(tmp_path)
    built = images.build(clis=["codex"], only=["core"], root=root, run=_fake_run(calls), exists=lambda tag: True,
                         worlds=[world])
    d = world.parent.resolve() / "agent"
    assert built == ["rgym-core:dev", "rgym-agent-mytask-codex:dev"]           # every CLI's name is in its tag
    assert calls[-1][0] == ["docker", "build", "-f", str(d / "Dockerfile"), "--build-arg",
                            "RGYM_HARNESS_IMAGE=rgym-agent-codex:dev", "--build-context", "rgym-layers=images/agent/layers",
                            "-t", "rgym-agent-mytask-codex:dev", str(d)]
    (b,) = images.agent_builds(world, ["codex"])
    assert b.needs == ("rgym-agent-codex:dev",)
    # `command`: the same layer on the agent base, which carries no CLI and has no image of its own to build
    (c,) = images.agent_builds(world, ["command"])
    assert (c.tag, c.needs, c.build_args) == ("rgym-agent-mytask-command:dev", ("rgym-agent-base:dev",),
                                              (("RGYM_HARNESS_IMAGE", "rgym-agent-base:dev"),))
    assert [x.key for x in images.plan(["command"])] == ["core", "agent-base"]
    (cc,) = images.agent_builds(world, ["claude-code"])
    assert (cc.tag, cc.needs) == ("rgym-agent-mytask-claude-code:dev", ("rgym-agent-claude-code:dev",))
    with pytest.raises(images.BuildError, match="rgym build --harness codex"):    # the CLI image is not there
        images.build(clis=["codex"], only=["core"], root=root, run=_fake_run([]), exists=lambda tag: False,
                     worlds=[world])


def test_without_cli_the_layers_are_the_ones_the_configs_name(tmp_path):
    """No --harness: a layer per harness a shipped config names; none named, none built. A tag is built once."""
    world = _neutral_task(tmp_path, harnesses=["codex", "codex"])
    assert images.task_clis(world) == ("codex",)
    assert [b.tag for b in images.agent_builds(world)] == ["rgym-agent-mytask-codex:dev"]
    root, calls = _tree(tmp_path / "tree"), []
    built = images.build(clis=["codex"], only=["core", "agent-codex"], root=root, run=_fake_run(calls),
                         exists=lambda tag: True, worlds=[world, world])
    assert built == ["rgym-core:dev", "rgym-agent-codex:dev", "rgym-agent-mytask-codex:dev"]
    bare = _neutral_task(tmp_path / "bare")
    assert images.task_clis(bare) == () and images.agent_builds(bare) == []


def test_a_tasks_harnesses_come_from_its_run_configs(tmp_path):
    """A task in rgym's format: the layers built without --harness are the harnesses its configs/ name, in the order of
    rgym.harness.NAMES; a config that does not parse, or names none, adds nothing; tests/configs/ are not shipped."""
    task = tmp_path / "tasks" / "mytask"
    (task / "configs" / "own").mkdir(parents=True)
    (task / "tests" / "configs").mkdir(parents=True)
    (task / "task.yaml").write_text("schema: rgym/task/v1\n")
    (task / "configs" / "a.yaml").write_text("schema: rgym/run/v1\nagent: {harness: command}\n")
    (task / "configs" / "own" / "run.yaml").write_text("schema: rgym/run/v1\nagent: {harness: codex}\n")
    (task / "configs" / "bad.yaml").write_text(": not yaml [")
    (task / "configs" / "none.yaml").write_text("schema: rgym/run/v1\nagent: codex\n")
    (task / "tests" / "configs" / "probe.yaml").write_text("agent: {harness: hermes}\n")
    assert images.task_clis(task) == images.task_clis(task / "task.yaml") == ("codex", "command")
    (task / "configs" / "a.yaml").unlink()
    (task / "configs" / "own" / "run.yaml").unlink()
    assert images.task_clis(task) == ()
