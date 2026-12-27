"""The `rgym` command line through `main([...])`: how the argument of `rgym run` is read, the flags over a config
over a variant, a dry run, the list of what a run needs and does not find, the span refusal, `status`, `stop` and
`resume` against a stand-in runner, the listings and cards of `rgym tasks`, `rgym envs` and `rgym harnesses`, the
commands under `rgym debug`, the flags and commands that are gone, and that every command a message of the driver
names is one the parser takes. The run itself is a stand-in; no Docker."""

import ast
import fcntl
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from rgym import manifest
from rgym.driver import cli, episode, images, needs
from rgym.driver import run as run_mod
from rgym.driver.episode import ExecResult

EXAMPLE = Path(__file__).resolve().parent / "fixtures" / "example"
PRICE_CHECK = EXAMPLE / "tasks" / "relivegym" / "price-check"
SRC = Path(cli.__file__).resolve().parents[1]
KEYS = {"OPENAI_API_KEY": "sk-1", "ANTHROPIC_API_KEY": "sk-2", "OPENROUTER_API_KEY": "sk-3"}
CODEX = ["--harness", "codex", "--model", "gpt-5.6-luna"]


@pytest.fixture
def fake_open(monkeypatch):
    calls = []

    class Ep:
        clock = SimpleNamespace(state=lambda: {"holds": ["boot"]})
        name = "ep1"

        def exec(self, cmd, **kw):
            calls.append(("exec", cmd, kw))
            return ExecResult(exit_code=7, stdout="o\n", stderr="e\n", wall_s=0.1, pid=None, n=1)

        def run_cli(self, prompt, **kw):
            calls.append(("run_cli", prompt, kw))
            return ExecResult(exit_code=0, stdout="{}\n", stderr="", wall_s=0.1, pid=None, n=1)

        def down(self, **kw):
            calls.append(("down", kw))

        def resume(self, **kw):
            calls.append(("resume", kw))

    monkeypatch.setattr(episode.Episode, "open", classmethod(lambda cls, name, runs_dir: Ep()))
    return calls


@pytest.fixture
def example(tmp_path, monkeypatch):
    """A copy of the example task under <tmp_path>/tasks, with the current folder there (where a task's name is
    looked for), the three providers' keys, an empty data folder, no user folder of provider files, and a runs
    folder, which is returned as the `--runs-dir` arguments. `rgym run` gets a stand-in for the runner's start:
    `started` holds each call."""
    shutil.copytree(EXAMPLE / "tasks", tmp_path / "tasks")
    monkeypatch.chdir(tmp_path)
    for name, value in KEYS.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("RGYM_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setenv("RGYM_CONFIG_DIR", str(tmp_path / "user"))
    monkeypatch.setattr(cli.dotenv, "load", lambda: None)
    started = []

    def start(cls, target, **kw):
        started.append((target, kw))
        return SimpleNamespace(ep=SimpleNamespace(name=kw.get("episode") or "made-up"), run=lambda: 0)
    monkeypatch.setattr(run_mod.Runner, "start", classmethod(start))
    return SimpleNamespace(runs=["--runs-dir", str(tmp_path / "runs")], started=started, root=tmp_path,
                           task=tmp_path / "tasks" / "relivegym" / "price-check")


# The example task has the name of rgym's own copy of the task, and the current folder's copy is the one found: a
# command that looks the name up says so on standard error. Assertions on the rest of that output drop the line.
HIDES = "rgym: task relivegym/price-check comes from ./tasks/relivegym/price-check, not from rgym"


def _unhidden(err: str) -> str:
    return "\n".join(line for line in err.splitlines() if line != HIDES).strip()


def _config(task, name, **keys):
    (task / "configs" / f"{name}.yaml").write_text(yaml.safe_dump(
        {"schema": "rgym/run/v1", "agent": {"harness": "codex", "model": "gpt-5.6-luna"}, **keys}, sort_keys=False))


def _dry(capsys, example, *argv):
    """A dry run through main: (exit code, the effective run config, the resolved schedule, standard error)."""
    capsys.readouterr()
    code = cli.main([*example.runs, "run", *argv, "--dry-run"])
    out = capsys.readouterr()
    docs = list(yaml.safe_load_all(out.out)) if code == 0 else [None, None]
    return code, docs[0], docs[1], out.err


def _named(text):
    """The `rgym ...` commands a text names in backticks."""
    return re.findall(r"`(rgym [^`]*)`", text)


def _untaken(command):
    """What of the command a text names the parser does not have: `(its command words, the word or flag)` for
    each word that is no command of its group and each flag that is no flag of the command. A text may name a
    command without its arguments (`rgym resume`), so the arguments themselves are not parsed here."""
    parser, path = cli._parser(), []
    words = [w for w in re.sub(r"[\[\]<>|…\\]|\.\.\.", " ", command).split()[1:] if w != "--"]
    while words and not words[0].startswith("-"):
        choices = next((a.choices for a in parser._actions if isinstance(a.choices, dict)), None)
        if choices is None:
            break                       # the command's own arguments start here
        if words[0] not in choices:
            return [(" ".join(path), words[0])]
        parser, path, words = choices[words[0]], [*path, words[0]], words[1:]
    flags = {s for a in parser._actions for s in a.option_strings}
    return [(" ".join(path), w.split("=")[0]) for w in words if w.startswith("--") and w.split("=")[0] not in flags]


def _taken(command):
    return not _untaken(command)


# ------------------------------------------------------------------ rgym run: the argument, the layers, a dry run
def test_each_form_of_the_run_argument_gives_the_run_it_names_and_a_dry_run_starts_nothing(example, capsys):
    # a task by name with a harness; a task's folder with one of its configs; a run config's file
    code, by_name, schedule, err = _dry(capsys, example, "relivegym/price-check", *CODEX)
    assert code == 0 and (by_name["task"], by_name["variant"]) == ("relivegym/price-check", "quickstart")
    assert (by_name["agent"]["harness"], by_name["agent"]["model"]) == ("codex", "gpt-5.6-luna")
    assert schedule["schema"] == "rgym/schedule/v1" and schedule["harness"] == "codex" and len(schedule["start"]) == 1
    # what the run uses, with where its data stands; Docker was not asked, and no key is no refusal here
    assert re.search(r"data\s+exchanges.candles\s+2026-03-01 → 2026-03-03\s+no published copy; built from", err)
    assert re.search(r"truth\s+closes\s+built with exchanges.candles", err) and "rgym-core" in err
    assert "rgym-agent-relivegym.price-check-codex" in err and "nothing was started" in err
    assert re.search(r"image\s+rgym-agent-codex\s+the harness's image", err)    # what the task's layer is built on
    assert "  OPENAI_API_KEY -> https://api.openai.com (provider openai)" in err.splitlines()   # where a key goes
    assert err.splitlines().count(HIDES) == 1       # the task is looked up more than once, and said once
    code, by_path, _, _ = _dry(capsys, example, "./tasks/relivegym/price-check", "--config", "quickstart")
    assert code == 0 and by_path["agent"]["effort"] == "medium" and by_path["task_path"] == str(example.task)
    code, by_file, _, _ = _dry(capsys, example, "tasks/relivegym/price-check/configs/codex.yaml")
    assert code == 0 and (by_file["variant"], by_file["budgets"]["openai"]["budget_usd"]) == ("s001", 20)
    os.environ.pop("OPENAI_API_KEY")
    code, _, _, err = _dry(capsys, example, "relivegym/price-check", *CODEX)
    assert code == 0 and "warning: OPENAI_API_KEY is not set (provider openai)" in err
    os.environ["OPENAI_API_KEY"] = "sk-1"
    # what is refused, each with exit code 2: a task with no harness, no config and no default; a config of a
    # task given with a file; a file that is not there (never a run's name); a name that is no task
    for argv, said in ((["relivegym/price-check"], "name a harness (--harness) or one of its configs (--config "
                                                   "claude-code, codex, command, hermes, opencode, quickstart)"),
                       (["tasks/relivegym/price-check/configs/codex.yaml", "--config", "codex"], "is a run config"),
                       (["nowhere.yaml"], "nowhere.yaml does not load:\n  - cannot be read"),
                       (["relivegym/nosuch", *CODEX], "no task relivegym/nosuch")):
        code, _, _, err = _dry(capsys, example, *argv)
        assert code == 2 and said in err and all(line.startswith(("rgym: ", "  ")) for line in err.splitlines()), argv
    # a parser's error of several lines is one problem of the file: its later lines stand under its first
    (example.root / "bad.yaml").write_text("a: [\n")
    code, _, _, err = _dry(capsys, example, "bad.yaml")
    head, first, *rest = err.splitlines()
    assert code == 2 and head == "rgym: bad.yaml does not load:" and first.startswith("  - is not valid YAML: ")
    assert rest and all(line.startswith("    ") for line in rest)
    assert example.started == [] and not (example.root / "runs").exists()


def test_a_flag_lies_over_the_config_over_the_variant_and_the_runner_is_given_the_flags(example, capsys, monkeypatch):
    _config(example.task, "mine", variant="s001", budgets={"openai": {"budget_usd": 9}}, clock={"preset": "skip-idle"})
    code, plain, _, _ = _dry(capsys, example, "relivegym/price-check", "--config", "mine")
    # the config over the variant's defaults (s001: a budget of 20, and the task's clock preset)
    assert code == 0 and plain["budgets"]["openai"] == {"budget_usd": 9, "budget_usd_per_day": 20}
    assert (plain["variant"], plain["clock"]["preset"], plain["window"]["end"]) == (
        "s001", "skip-idle", "2026-03-15T00:00:00Z")
    flags = ["--variant", "quickstart", "--budget", "7", "--preset", "frozen", "--effort", "high", "--at-end", "pause",
             "--limits", "cpus=2,pids=64"]
    code, flagged, _, _ = _dry(capsys, example, "relivegym/price-check", "--config", "mine", *flags)
    assert code == 0 and flagged["budgets"]["openai"] == {"budget_usd": 7.0, "budget_usd_per_day": 7.0}
    assert (flagged["variant"], flagged["window"]["end"], flagged["agent"]["effort"]) == (
        "quickstart", "2026-03-03T00:00:00Z", "high")
    assert (flagged["clock"]["preset"], flagged["clock"]["at_end"]) == ("frozen", "pause")
    assert flagged["limits"] == {"cpus": 2.0, "memory": None, "pids": 64}
    # a run that lacks nothing is started: the runner gets the source, the flags, the name and its own settings
    monkeypatch.setattr(needs, "prepare", lambda exp, **kw: needs.Prepared(None))
    monkeypatch.setattr(images, "image_exists", lambda tag: True)
    assert cli.main([*example.runs, "run", "relivegym/price-check", "--config", "mine", *flags, "--name", "my-run",
                     "--keep-volumes", "--no-grade", "--grace", "5", "--poll", "1"]) == 0
    assert capsys.readouterr().out == "my-run\n"                # the run's name, for a script
    (target, kw), = example.started
    assert target == example.task / "configs" / "mine.yaml" and kw["episode"] == "my-run"
    assert kw["flags"] == {"variant": "quickstart", "budget": 7.0, "preset": "frozen", "effort": "high",
                           "at_end": "pause", "limits": {"cpus": 2.0, "pids": 64}}
    assert (kw["keep_volumes"], kw["no_grade"], kw["grace_s"], kw["poll_s"], kw["timeout_s"]) == (True, True, 5, 1, 180)


def test_the_runner_s_wall_seconds_are_positive_and_its_grace_may_be_none(capsys):
    parse = cli._parser().parse_args
    assert parse(["run", "relivegym/price-check", "--grace", "0"]).grace == 0
    for flag, value in (("--poll", "0"), ("--timeout", "-5"), ("--grace", "-1"), ("--poll", "nan")):
        with pytest.raises(SystemExit) as e:        # a poll of 0 would spin the runner's loop
            parse(["run", "relivegym/price-check", flag, value])
        assert e.value.code == 2 and f"argument {flag}:" in capsys.readouterr().err


# ------------------------------------------------------------------ what a run needs and does not find; the span
def test_a_run_lists_what_it_lacks_and_is_refused_where_it_cannot_ask(example, capsys, monkeypatch):
    here = {"rgym-agent-codex:dev"}
    monkeypatch.setattr(images, "image_exists", lambda tag: tag in here)
    # the list, then the question; this is no terminal, so nothing is asked and the command to run is named
    assert cli.main([*example.runs, "run", "relivegym/price-check", *CODEX]) == 2
    err = capsys.readouterr().err
    rows = {line.split()[1]: line for line in err.splitlines() if line.startswith("  ")}
    assert list(rows) == ["exchanges.candles", "exchanges.traces", "closes", "rgym-core",
                          "rgym-agent-relivegym.price-check-codex", "rgym-grader-relivegym.price-check"]
    assert [line.split()[0] for line in rows.values()] == ["data", "data", "truth", "image", "image", "image"]
    # data that only a recipe gives is built by the run, for its window; the traces and the truth by the same
    # recipe run
    assert "2026-03-01 → 2026-03-03" in rows["exchanges.candles"] and "built from" in rows["exchanges.candles"]
    assert all("built with exchanges.candles" in rows[entry] for entry in ("exchanges.traces", "closes"))
    # the images are built by the run after the yes: the core image, the task's layer, the grader
    assert [re.split(r" {4,}", line)[-1] for line in list(rows.values())[3:]] == [
        "built here (a few minutes)", "built here (a few minutes)", "built here"]
    again = re.search(r"run again with --yes: (rgym .*)$", err, re.M)[1]
    cli._parser().parse_args(again.split()[1:])
    assert again.endswith("--yes") and "1 recipe to run, 3 images to build" in err
    # a run that is not graded lists no truth and no grader; a harness image is never built for a run: its own
    # refusal
    assert cli.main([*example.runs, "run", "relivegym/price-check", *CODEX, "--no-grade"]) == 2
    err = capsys.readouterr().err
    assert "closes" not in err and "rgym-grader" not in err and "2 images to build" in err
    here.clear()
    assert cli.main([*example.runs, "run", "relivegym/price-check", *CODEX]) == 1
    refusal = capsys.readouterr().err
    assert HIDES in refusal.splitlines()
    assert _unhidden(refusal) == ("rgym: image rgym-agent-codex is not on this machine: rgym build --harness codex")
    cli._parser().parse_args(["build", "--harness", "codex"])
    assert example.started == [] and not (example.root / "runs").exists()


def test_docker_that_does_not_answer_is_said_before_any_image_is_called_missing(example, capsys, monkeypatch):
    said = "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?"
    monkeypatch.setattr(images, "image_exists", lambda tag: False)      # as every image looks with Docker down
    monkeypatch.setattr(episode, "_docker", lambda *a, **kw: subprocess.CompletedProcess(a, 1, b"", said.encode()))
    assert cli.main([*example.runs, "run", "relivegym/price-check", *CODEX]) == 1
    assert _unhidden(capsys.readouterr().err) == f"rgym: Docker is not reachable: {said}"
    # the driver's own guard, where a run that is made or brought back does not find its images, says the same
    assert str(episode._images_missing("image(s) not on this machine: x")) == f"Docker is not reachable: {said}"

    def absent(*a, **kw):               # a machine with no docker command
        raise FileNotFoundError(2, "No such file or directory", "docker")
    monkeypatch.setattr(episode, "_docker", absent)
    assert cli.main([*example.runs, "run", "relivegym/price-check", *CODEX]) == 1
    assert _unhidden(capsys.readouterr().err) == f"rgym: {episode.NO_DOCKER}"
    # and a command that asks Docker with no check of its own ends on the same line, not on a traceback
    collected = []
    monkeypatch.setattr(episode.Episode, "open", classmethod(lambda cls, name, runs_dir: SimpleNamespace(
        down=absent, collect=lambda: collected.append(name))))
    assert cli.main(["debug", "down", "ep1"]) == 1 and capsys.readouterr().err == f"rgym: {episode.NO_DOCKER}\n"
    # a build says it in the same words; a collect copies nothing, so that no folder of errors passes for a record
    with pytest.raises(images.BuildError) as err:
        images.build(exists=lambda tag: True, run=absent)
    assert str(err.value) == episode.NO_DOCKER
    assert cli.main(["debug", "collect", "ep1"]) == 1 and collected == []
    assert capsys.readouterr().err == f"rgym: {episode.NO_DOCKER}; nothing was collected\n"
    # Docker answers: an image that is not there is called missing
    monkeypatch.setattr(episode, "_docker", lambda *a, **kw: subprocess.CompletedProcess(a, 0, b"29.0\n", b""))
    assert str(episode._images_missing("image x is not on this machine")) == "image x is not on this machine"
    assert cli.main([*example.runs, "run", "relivegym/price-check", *CODEX]) == 1
    assert "image rgym-agent-codex is not on this machine" in capsys.readouterr().err and example.started == []


def test_a_window_outside_an_environment_s_span_is_refused_at_the_run_and_at_a_moved_end(example, capsys, monkeypatch):
    _config(example.task, "late", window={"start": "2026-08-01T00:00:00Z", "end": "2026-08-03T00:00:00Z"})
    assert cli.main([*example.runs, "run", "relivegym/price-check", "--config", "late"]) == 2
    refusal = capsys.readouterr()
    assert _unhidden(refusal.err) == (
        "rgym: run window 2026-08-01T00:00:00Z → 2026-08-03T00:00:00Z is outside the data of environment exchanges "
        "(relivegym/exchanges), which covers 2026-03-01T00:00:00Z → 2026-08-01T00:00:00Z")
    # a dry run says the same and prints nothing a script would take for a run that starts
    assert cli.main([*example.runs, "run", "relivegym/price-check", "--config", "late", "--dry-run"]) == 2
    assert capsys.readouterr() == refusal
    assert example.started == []
    # an end that a continue or a fork would move past the span: the same check, with the new end
    exp = manifest.load_run(example.task / "configs" / "codex.yaml")
    episode.check_spans(exp)
    episode.check_spans(exp, end=manifest.parse_time("2026-08-01T00:00:00Z"))
    with pytest.raises(episode.SpanError, match="2026-03-01T00:00:00Z → 2026-09-01T00:00:00Z is outside"):
        episode.check_spans(exp, end=manifest.parse_time("2026-09-01T00:00:00Z"))
    asked = []
    ep = SimpleNamespace(name="ep1", experiment=exp, dir=example.root, pause_record=lambda: None, data={},
                         cont=lambda **kw: asked.append(kw), check_up=lambda: None)
    monkeypatch.setattr(episode.Episode, "open", classmethod(lambda cls, name, runs_dir: ep))
    assert cli.main(["continue", "ep1", "--end", "2026-09-01T00:00:00Z"]) == 2 and asked == []
    assert "outside the data of environment exchanges" in capsys.readouterr().err
    # in real mode nothing is checked
    episode.check_spans(SimpleNamespace(mode="real"))


# ------------------------------------------------------------------ status, stop, resume
def test_status_prints_a_readable_report_and_its_json_renames_four_keys(tmp_path, monkeypatch, capsys):
    d = tmp_path / "runs" / "ep1"
    d.mkdir(parents=True)
    written = {"episode": "ep1", "mode": "sim", "page_iso": "2026-03-01T18:02:11.000000Z",
               "clock_end_iso": "2026-03-03T00:00:00Z", "phase": "running", "next_checkpoint": "2026-03-02T00:00:00Z",
               "last_checkpoint": None, "spend": {"openai": {"usd": 0.21, "usd_day": 0.21}},
               "provenance_mismatches": 0, "problems": ["not running: gate (exited)"]}
    (d / "status.json").write_text(json.dumps(written))
    route = SimpleNamespace(id="openai", llm=SimpleNamespace(budget_usd=3))
    ep = SimpleNamespace(
        name="ep1", dir=d, status="up", environments=["desk"], pause_record=lambda: None,
        experiment=SimpleNamespace(mode="sim", clock=SimpleNamespace(preset="skip-idle", end=None),
                                   world=SimpleNamespace(routes=(route,))),
        _compose=SimpleNamespace(ps=lambda: [{"Service": "main", "State": "running"}]),
        clock=SimpleNamespace(env_health=lambda name: {"ok": True}))
    monkeypatch.setattr(episode.Episode, "open", classmethod(lambda cls, name, runs_dir: ep))
    monkeypatch.setattr(cli.dotenv, "load", lambda: None)
    assert cli.main(["status", "ep1", "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert list(shown) == ["run", "mode", "time_iso", "window_end_iso", "phase", "next_checkpoint", "last_checkpoint",
                           "spend", "label_mismatches", "problems"]
    assert list(shown.values()) == list(written.values())       # the values are status.json's, key for key
    assert json.loads((d / "status.json").read_text()) == written       # the file keeps the runner's own names
    assert cli.main(["status", "ep1"]) == 0
    report = capsys.readouterr().out.splitlines()
    assert report[0] == "run ep1: running, and no runner follows it (sim, skip-idle)"
    said = {line.split()[0]: " ".join(line.split()[1:]) for line in report[1:]}
    assert said["time"] == "2026-03-01T18:02Z; window end 2026-03-03T00:00Z"
    assert said["spend"] == "openai $0.21 of $3.00" and said["checkpoints"] == "0; next 2026-03-02T00:00Z"
    assert said["containers"] == "main running" and said["environment"] == "desk: ok"
    assert said["problem"] == "not running: gate (exited)" and "stop" not in said
    # a stop request that no runner has carried out yet is in the report, with what ends the run
    (d / "stop.request").write_text(json.dumps({"by": "ana@example.com"}))
    assert cli.main(["status", "ep1"]) == 0
    waiting, = [line for line in capsys.readouterr().out.splitlines() if line.split()[0] == "stop"]
    assert "requested by ana@example.com" in waiting and _named(waiting) == ["rgym resume ep1"]


def test_a_name_that_is_found_nowhere_says_which_command_lists_the_names(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli.dotenv, "load", lambda: None)
    assert cli.main(["run", "nosuch/task", "--harness", "codex", "--dry-run"]) == 2
    assert capsys.readouterr().err.splitlines()[-1] == "rgym: `rgym tasks list` prints the names rgym finds"
    assert cli.main(["data", "status", "nosuch"]) == 2
    assert "nosuch is neither a registered artifact nor a task" in capsys.readouterr().err


def test_a_run_that_is_not_there_is_said_as_given_and_a_path_is_never_looked_for_under_the_runs_folder(
        tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli.dotenv, "load", lambda: None)
    (tmp_path / "empty").mkdir()
    assert cli.main(["status", "./mine/runs/demo"]) == 2
    err = capsys.readouterr().err
    assert "./mine/runs/demo is not a run directory" in err and "runs/mine" not in err and "Errno" not in err
    assert cli.main(["debug", "summary", "./empty"]) == 2         # a folder with no run, refused as by every command
    assert cli.main(["status", "nosuch"]) == 2 and "nosuch is not a run under runs/" in capsys.readouterr().err


def test_stop_asks_the_runner_that_follows_a_run_and_ends_the_run_itself_when_none_does(tmp_path, capsys, monkeypatch):
    d = tmp_path / "runs" / "ep1"
    d.mkdir(parents=True)
    runs = ["--runs-dir", str(tmp_path / "runs")]
    started = []
    monkeypatch.setattr(cli.dotenv, "load", lambda: None)
    monkeypatch.setattr(run_mod.Runner, "start", classmethod(
        lambda cls, target, **kw: started.append((target, kw)) or SimpleNamespace(run=lambda: 0)))
    assert cli.main([*runs, "stop", "ep1", "--by", "ana@example.com"]) == 2      # no such run
    assert cli.main([*runs, "fork", "ep1"]) == 2                                 # nor for a fork: the folder, once
    assert capsys.readouterr().err.splitlines()[-1].startswith(f"rgym: ep1 is not a run under {d.parent}/")
    (d / "episode.json").write_text("{}")
    capsys.readouterr()
    # a folder that does not open as a run: refused before a request is written or printed
    assert cli.main([*runs, "stop", "ep1"]) == 2 and not (d / "stop.request").exists()
    assert capsys.readouterr().out == "" and started == []
    monkeypatch.setattr(episode.Episode, "open", classmethod(lambda cls, name, runs_dir: SimpleNamespace(name=name)))
    # no runner follows the run: the request is written, and this command attaches a runner that ends the run
    assert cli.main([*runs, "stop", "ep1", "--by", "ana@example.com"]) == 0
    out = capsys.readouterr()
    req = json.loads((d / "stop.request").read_text())
    assert req["by"] == "ana@example.com" and req["requested_wall_iso"].endswith("Z")
    said = json.loads(out.out)
    assert (said["run"], said["ended"], said["requested"], said["runner_pid"]) == ("ep1", False, True, None)
    assert "no runner follows ep1" in out.err and started == [("ep1", {"runs_dir": tmp_path / "runs"})]
    # a runner follows it (it holds run.lock): the request is its to carry out, and nothing is attached here
    fd = os.open(d / "run.lock", os.O_CREAT | os.O_RDWR)
    os.write(fd, b"4242\n")
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        assert cli.main([*runs, "stop", "ep1"]) == 0 and len(started) == 1
        assert json.loads(capsys.readouterr().out)["runner_pid"] == 4242
    finally:
        os.close(fd)
    # a run that cannot be brought back is not stopped, and its request does not wait for the next resume
    def fails(cls, target, **kw):
        raise episode.EpisodeError("ep1: pinned image(s) changed or gone")
    monkeypatch.setattr(run_mod.Runner, "start", classmethod(fails))
    assert cli.main([*runs, "stop", "ep1"]) == 1 and not (d / "stop.request").exists()
    out = capsys.readouterr()
    assert out.out == "" and out.err.splitlines()[-2:] == [     # a request that is withdrawn is not printed
        "rgym: ep1 could not be brought back, so it is not stopped and the stop request is withdrawn:",
        "rgym: ep1: pinned image(s) changed or gone"]
    (d / "end.json").write_text("{}")
    assert cli.main([*runs, "stop", "ep1"]) == 0 and len(started) == 1
    assert json.loads(capsys.readouterr().out) == {"run": "ep1", "ended": True, "requested": False}


def test_resume_follows_a_run_with_a_runner_and_debug_resume_attaches_none(fake_open, monkeypatch, capsys):
    started = []
    monkeypatch.setattr(run_mod.Runner, "start", classmethod(
        lambda cls, target, **kw: started.append((target, kw)) or SimpleNamespace(run=lambda: 3)))
    # the runner's start and its loop: the exit code is the loop's
    assert cli.main(["--runs-dir", "r", "resume", "ep1", "--wake", "nightly", "--grace", "5", "--no-grade"]) == 3
    assert started == [("ep1", {"runs_dir": Path("r"), "timeout_s": 180, "wake": "nightly", "grace_s": 5.0,
                                "poll_s": 30.0, "no_grade": True})]
    monkeypatch.setattr(run_mod.Runner, "start", classmethod(lambda cls, target, **kw: None))
    assert cli.main(["resume", "ep1"]) == 0 and capsys.readouterr().out == "ended\n"   # a run that has ended
    assert cli.main(["resume", "my-run.yaml"]) == 2 and "rgym run my-run.yaml" in capsys.readouterr().err
    # the step by hand: the stack comes back, and no runner is started
    assert cli.main(["debug", "resume", "ep1", "--wake", ""]) == 0
    assert fake_open[-1] == ("resume", {"timeout_s": 180, "wake": ""}) and capsys.readouterr().out == "ep1\n"


def test_a_wake_named_for_a_run_whose_schedule_has_no_wakes_is_refused(tmp_path, monkeypatch, capsys):
    quiet = manifest.load_run(PRICE_CHECK / "tests" / "configs" / "timeprobe.yaml", env=KEYS)    # the user's program
    with pytest.raises(episode.EpisodeError) as err:
        episode.Episode.check_wake(SimpleNamespace(name="demo-run", experiment=quiet))
    assert str(err.value) == ("run demo-run has no wakes; its restart commands are agent.schedule.restart in its "
                              "run config")
    woken = manifest.load_run(PRICE_CHECK / "configs" / "codex.yaml", env=KEYS)
    episode.Episode.check_wake(SimpleNamespace(name="demo-run", experiment=woken))
    # `rgym resume RUN --wake ID`: the flag does not go with the run, so exit code 2, and before the runner says
    # anything of the run's containers or starts them
    ep = SimpleNamespace(name="demo-run", experiment=quiet, dir=tmp_path)
    ep.check_wake = lambda: episode.Episode.check_wake(ep)
    monkeypatch.setattr(episode.Episode, "open", classmethod(lambda cls, name, runs_dir: ep))
    monkeypatch.setattr(cli.dotenv, "load", lambda: None)
    assert cli.main(["resume", "demo-run", "--wake", "nightly"]) == 2
    assert capsys.readouterr().err == f"rgym: {err.value}\n"


# ------------------------------------------------------------------ the commands under rgym debug
def test_exec_splits_at_the_double_dash(fake_open, capsys):
    assert cli.main(["debug", "exec", "ep1", "-u", "root", "--no-hold", "--", "ls", "-la"]) == 7
    assert fake_open[-1] == ("exec", ["ls", "-la"], {"user": "root", "hold": False, "timeout_s": None})
    out = capsys.readouterr()
    assert (out.out, out.err) == ("o\n", "e\n")
    cli.main(["debug", "exec", "ep1", "--", "date -u; sleep 5"])   # one argument is a shell line
    assert fake_open[-1] == ("exec", "date -u; sleep 5", {"user": "agent", "hold": True, "timeout_s": None})
    assert cli.main(["debug", "exec", "ep1"]) == 2                  # no command
    assert cli.main(["status", "ep1", "--", "ls"]) == 2             # no other command takes one


def test_run_harness_state_down(fake_open, capsys, monkeypatch):
    assert cli.main(["debug", "run-harness", "ep1", "-m", "rgym-mock", "--resume", "t1", "go on"]) == 0
    assert fake_open[-1] == ("run_cli", "go on", {"model": "rgym-mock", "resume": "t1", "timeout_s": None})
    monkeypatch.setattr("sys.stdin", SimpleNamespace(read=lambda: "from stdin"))
    cli.main(["debug", "run-harness", "ep1", "-m", "rgym-mock", "-"])
    assert fake_open[-1][:2] == ("run_cli", "from stdin")
    capsys.readouterr()
    assert cli.main(["debug", "state", "ep1"]) == 0 and '"boot"' in capsys.readouterr().out
    assert cli.main(["debug", "down", "ep1"]) == 0 and fake_open[-1] == ("down", {"purge": False, "force": False})
    assert cli.main(["debug", "down", "ep1", "--force"]) == 2        # --force goes with --volumes or --purge
    # the volumes without the pins, as the runner's clean-up removes them; and with the pins
    assert cli.main(["debug", "down", "ep1", "--volumes"]) == 0
    assert fake_open[-1] == ("down", {"purge": False, "force": False, "volumes": True})
    assert cli.main(["debug", "down", "ep1", "--purge", "--force"]) == 0
    assert fake_open[-1] == ("down", {"purge": True, "force": True})


def test_build_and_lock_take_a_task_that_is_declared_in_a_task_yaml(example, monkeypatch, capsys):
    real = images.build
    monkeypatch.setattr(images, "build", lambda **kw: real(
        **kw, exists=lambda tag: True, run=lambda argv, cwd: subprocess.CompletedProcess(argv, 0)))
    monkeypatch.setattr("rgym.driver.episode.docker_problem", lambda: None)
    # without --harness: the layers of the harnesses the task's own configs name, and its grader
    assert cli.main(["build", "--task", "relivegym/price-check"]) == 0
    built = capsys.readouterr().out.split()
    assert {"rgym-agent-relivegym.price-check-codex:dev", "rgym-agent-relivegym.price-check-command:dev",
            "rgym-grader-relivegym.price-check:dev"} <= set(built)
    lock = str(example.root / "lock.json")
    assert cli.main(["debug", "lock", "relivegym/price-check", "--out", lock]) == 0
    assert cli.main(["debug", "lock", "relivegym/price-check", "--out", lock, "--check"]) == 0
    # a task that its name finds outside the current folder (an installed package's, rgym's own): no lock file is
    # written beside it unless --out says where; a path is taken at its word
    (example.root / "elsewhere").mkdir()
    monkeypatch.chdir(example.root / "elsewhere")
    monkeypatch.setattr(manifest, "find_task", lambda ref: example.task / "task.yaml")
    capsys.readouterr()
    assert cli.main(["debug", "lock", "relivegym/price-check"]) == 2 and not (example.task / "task.lock.json").exists()
    assert "outside the current folder" in capsys.readouterr().err
    assert cli.main(["debug", "lock", str(example.task)]) == 0 and (example.task / "task.lock.json").is_file()


def _out(capsys, *argv):
    """A command through main: (exit code, standard output, standard error)."""
    capsys.readouterr()
    code = cli.main(list(argv))
    said = capsys.readouterr()
    return code, said.out, said.err


def test_the_listings_and_the_cards_of_a_task_an_environment_and_a_harness(example, capsys, monkeypatch):
    # one line per task: its name, where it comes from, the length of its default variant, the state of its data;
    # the current folder's copy of the task hides rgym's own, and says so
    code, out, err = _out(capsys, "tasks", "list")
    rows = {line.split()[0]: re.split(r" {3,}", line.rstrip()) for line in out.splitlines()}
    assert code == 0 and rows["relivegym/price-check"] == [
        "relivegym/price-check", "./tasks/relivegym/price-check (hides rgym's)", "2 days", "data: to build"]
    assert rows["relivegym/broker-ops"][1] == "rgym"
    # the environments a world can name, rgym's own among them; a task's own environment has no name
    code, out, err = _out(capsys, "envs", "list")
    assert code == 0 and {("web", "rgym"), ("relivegym/exchanges", "rgym")} <= {tuple(line.split()) for line in
                                                                              out.splitlines()}
    assert "pricedesk" not in out
    code, out, err = _out(capsys, "harnesses", "list")
    assert [line.split()[:2] for line in out.splitlines()] == [[n, "rgym"] for n in (
        "codex", "opencode", "claude-code", "hermes", "command")] and "OpenAI's Codex" in out
    # the task's card: variants with their windows, each config with its harness, model and command, each
    # environment with its data and where that stands, the grader with its truth
    card = json.loads(_out(capsys, "tasks", "show", "./tasks/relivegym/price-check", "--json")[1])
    assert (card["name"], card["origin"], card["default_variant"]) == ("relivegym/price-check", ".", "quickstart")
    assert [c["harness"] for c in card["configs"]] == ["claude-code", "codex", "command", "hermes", "opencode", "codex"]
    assert [(r["entry"], r["route"]) for r in card["data"]] == [("exchanges.candles", "build"),
                                                              ("exchanges.traces", "built with"),
                                                              ("grader.closes", "built with")]
    candles = re.escape(card["data"][0]["artifact"])            # the artifact rgym's own environment names
    code, out, err = _out(capsys, "tasks", "show", "relivegym/price-check")
    assert code == 0 and "variants (default: quickstart)" in out
    assert re.search(r"s001\s+2026-03-01T00:00:00Z → 2026-03-15T00:00:00Z\s+14 days", out)
    assert re.search(r"codex\s+codex\s+gpt-5.6-luna\s+s001\s+rgym run relivegym/price-check --config codex", out)
    assert re.search(rf"data candles at /data/candles\s+{candles}\s+build-only\s+missing\s+whole: \d+ files", out)
    assert re.search(r"truth closes\s+relivegym-crypto-truth-v2\s+build-only\s+missing", out)
    assert "pricedesk   the task's own (envs/pricedesk)" in out and "rgym-grader-relivegym.price-check:dev" in out
    for command in _named(out):                 # the commands the card names are ones the parser takes
        cli._parser().parse_args(command.split()[1:])
    # the data of the task's run, as the card's last line names the command: a folder in place is `present`,
    # and a truth is made by the recipe run that builds the run's data, whatever copy of it is here
    truth = json.loads((example.task / "grader" / "relivegym-crypto-truth-v2.rgym-artifact.json").read_text())
    folder = example.root / "data" / f"relivegym-crypto-truth-v2-{truth['digest'][:12]}"
    for row in truth["files"]:
        (folder / row["path"]).parent.mkdir(parents=True, exist_ok=True)
        (folder / row["path"]).write_bytes(b"\0" * row["size"])
    code, out, err = _out(capsys, "data", "status", "relivegym/price-check", "--json")
    assert code == 0 and [(r["entry"], r["state"], r["route"]) for r in json.loads(out)] == [
        ("exchanges.candles", "missing", "build"), ("exchanges.traces", "missing", "built with"),
        ("grader.closes", "present", "built with")]
    # an environment: where it comes from, its hosts, modes, span and data, then the file as loaded
    code, out, err = _out(capsys, "envs", "show", "examples/garden")        # a world's name: said, not guessed at
    assert code == 2 and err == ("rgym: examples/garden is a world, not an environment: `rgym bash --world "
                                 "examples/garden` opens a shell in it, and its world.yaml names its environments\n")
    code, out, err = _out(capsys, "envs", "show", "relivegym/exchanges")
    assert code == 0 and out.startswith("relivegym/exchanges   rgym\n") and "api.binance.com, " in out
    assert "sim: replay; real: cannot run" in out and "2026-03-01T00:00:00Z → 2026-08-01T00:00:00Z" in out
    assert re.search(rf"data candles at /data/candles\s+{candles}\s+build-only\s+missing", out)
    loaded = yaml.safe_load(out.split("env.yaml as loaded:\n")[1])
    assert loaded["name"] == "exchanges" and loaded["writes"]["policy"] == "refuse"
    own = json.loads(_out(capsys, "envs", "show", "./tasks/relivegym/price-check/envs/pricedesk", "--json")[1])
    assert (own["name"], own["origin"], own["spec"]["hosts"], own["data"]) == ("pricedesk", None,
                                                                              ["pricedesk.example"], [])
    # a harness: what it runs, what it can call, and its image; Docker is asked only when it answers
    asked = []
    monkeypatch.setattr(episode, "_image_id", lambda tag: asked.append(tag))
    code, out, err = _out(capsys, "harnesses", "show", "codex")
    assert code == 0 and "openai (api.openai.com)" in out and "/workspace/AGENTS.md" in out
    assert "rgym-agent-codex:dev: not on this machine; `rgym build --harness codex` builds it" in out
    assert f"tested with {images.tested_version('codex')}; `rgym build --harness codex@VERSION` installs another" in out
    monkeypatch.setattr(episode, "docker_problem", lambda: episode.NO_DOCKER)
    card = json.loads(_out(capsys, "harnesses", "show", "command", "--json")[1])
    assert (card["image"], card["image_here"], card["providers"]) == ("rgym-agent-base:dev", None, None)
    assert card["image_not_checked"] == episode.NO_DOCKER and asked == ["rgym-agent-codex:dev"]
    # a name that is not found: exit 2, with the names that are close to it
    for argv, close in ((["tasks", "show", "relivgym/price-chek"], "did you mean relivegym/price-check?"),
                        (["envs", "show", "exchanges"], "did you mean relivegym/exchanges?"),
                        (["harnesses", "show", "claude"], "did you mean claude-code?"),
                        (["tasks", "show", "nothing/alike"], "`rgym tasks list` prints the names rgym finds")):
        code, out, err = _out(capsys, *argv)
        assert (code, out) == (2, "") and close in err, argv
    # a task that does not load keeps its line in the listing, and its card is the loader's report
    (example.task / "task.yaml").write_text("schema: rgym/task/v1\nname: price-check\nvariants: 5\n")
    code, out, err = _out(capsys, "tasks", "list")
    assert code == 0 and "does not load: `rgym tasks show relivegym/price-check` says why" in out
    code, out, err = _out(capsys, "tasks", "show", "relivegym/price-check")
    assert (code, out) == (2, "") and "task.yaml does not load" in err


def test_up_reports_every_problem_of_a_run_config(tmp_path, capsys):
    smoke = Path(__file__).resolve().parents[3] / "tasks" / "probes" / "time-smoke"
    bad = tmp_path / "run.yaml"
    bad.write_text(f"schema: rgym/run/v1\nname: BAD\ntask_path: {smoke}\nclock: {{short_wait_ms: -1}}\n"
                   "agent: {harness: command, hostname: a.b}\n")
    assert cli.main(["--runs-dir", str(tmp_path / "runs"), "debug", "up", str(bad)]) == 2
    err = capsys.readouterr().err
    assert "name:" in err and "clock.short_wait_ms" in err and "agent.hostname" in err
    assert not (tmp_path / "runs").exists()


def test_probe_runs_in_the_cli_runs_dir(monkeypatch, tmp_path):
    from rgym.driver import probe
    seen = []
    monkeypatch.setattr(probe, "main", lambda argv: seen.append(list(argv)) or 0)
    assert cli.main(["--runs-dir", str(tmp_path / "r"), "debug", "probe", "real.yaml", "sim.yaml"]) == 0
    assert cli.main(["debug", "probe", "real.yaml", "sim.yaml"]) == 0
    assert seen == [["--runs-dir", str(tmp_path / "r"), "real.yaml", "sim.yaml"],
                    ["--runs-dir", "runs", "real.yaml", "sim.yaml"]]
    # the argv is one the probe's own parser takes
    parsed = []
    monkeypatch.undo()
    monkeypatch.setattr(probe, "run_probe", lambda real, sim, runs_dir: parsed.append((real, sim, runs_dir)) or
                        probe.ProbeResult(equal=True, diff=[], transcripts=(tmp_path / "a", tmp_path / "b")))
    assert cli.main(["--runs-dir", str(tmp_path / "r"), "debug", "probe", "real.yaml", "sim.yaml"]) == 0
    assert parsed == [("real.yaml", "sim.yaml", tmp_path / "r")]


# ------------------------------------------------------------------ what is gone, and what the messages name
def test_the_flags_and_commands_that_are_gone_are_refused(example, capsys):
    gone = (["run", "x.yaml", "--episode", "e"], ["run", "x.yaml", "--model-auth", "api_key"],
            ["debug", "up", "x.yaml", "--model-auth", "api_key"], ["fork", "r", "--episode", "e"],
            ["fork", "r", "--model-auth", "api_key"], ["build", "--codex"], ["codex", "r", "-m", "m", "p"],
            ["up", "x.yaml"], ["run-cli", "r", "-m", "m", "p"], ["pack", "r"], ["summary", "r"], ["end", "r"],
            ["down", "r"], ["exec", "r"], ["state", "r"], ["collect", "r"], ["checkpoint", "r"], ["probe", "a", "b"],
            ["world", "lock", "w.yaml"], ["data", "link", "n", "d"], ["data", "gc", "--dry-run"],
            ["debug", "describe", "w.yaml"], ["world", "describe", "w.yaml"])
    for argv in gone:
        with pytest.raises(SystemExit) as err:
            cli.main(argv)
        assert err.value.code == 2, argv
    capsys.readouterr()
    # `rgym run` makes a run: the name of a run that exists is refused with the command that comes back to it
    (example.root / "runs" / "ep1").mkdir(parents=True)
    (example.root / "runs" / "ep1" / "episode.json").write_text("{}")
    assert cli.main([*example.runs, "run", "ep1"]) == 2
    assert _named(capsys.readouterr().err) == ["rgym resume ep1"]
    # so is that name for a new run, by the run and by its dry run: wrong input, before Docker is asked anything
    for more in ([], ["--dry-run"]):
        assert cli.main([*example.runs, "run", "relivegym/price-check", *CODEX, "--name", "ep1", *more]) == 2
        out = capsys.readouterr()
        assert out.out == "" and "a run's name is used once" in out.err and _named(out.err) == ["rgym resume ep1"]
    # a file with no schema line is no run config: refused with the line it lacks
    older = example.root / "old.yaml"
    older.write_text("episode: e1\nmode: sim\nworld: w.yaml\n")
    assert cli.main([*example.runs, "run", str(older), "--harness", "codex"]) == 2
    assert "schema: is required (rgym/run/v1)" in capsys.readouterr().err


def _literals(tree):
    """The string literals of a module that are not docstrings, an f-string's fields as `X`."""
    docs = {id(n.body[0].value) for n in ast.walk(tree)
            if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and n.body
            and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
    inside = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            inside |= {id(v) for v in node.values}
            yield "".join(v.value if isinstance(v, ast.Constant) else "X" for v in node.values)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs | inside:
            yield node.value


def test_every_command_a_message_or_a_help_text_names_is_one_the_parser_takes(tmp_path):
    """The data messages are checked where they are made (test_recipes.py); here, every `rgym ...` in backticks
    in a string of the package: the refusals and hints of a run, the runner's lines, the help texts."""
    assert _taken("rgym resume ep1") and _taken("rgym build --harness codex --task t") and _taken("rgym debug down")
    assert not _taken("rgym build --cli codex") and not _taken("rgym up x.yaml") and not _taken("rgym debug nosuch r")
    named = {}
    for f in sorted(SRC.rglob("*.py")):
        for text in _literals(ast.parse(f.read_text(encoding="utf-8"))):
            for c in _named(" ".join(text.split())):
                named.setdefault(c, f.name)
    assert {"rgym build", "rgym resume X", "rgym stop X", "rgym fork X", "rgym debug lock"} <= set(named)
    assert [(c, f) for c, f in named.items() if not _taken(c)] == []
    # the lines the runner prints, and the list's rows, name whole commands: each parses as it is
    exp = manifest.load_run(PRICE_CHECK / "configs" / "codex.yaml", env=KEYS)
    said = [n.fix for n in needs.missing(exp, exists=lambda tag: False)] + [episode._build_hint("codex")]
    said.append(f"`{needs.build_command(exp)}`")
    for c in [c for line in said for c in _named(line)]:
        cli._parser().parse_args(c.split()[1:])


# The commands docs/reference/cli.md names only to say that the release does not have them, by their first word
NOT_IN_RELEASE = {"new", "env"}
# A word the page writes in capitals where a command is due (`rgym COMMAND --help`)
PLACEHOLDERS = {"COMMAND"}


def test_the_reference_page_and_the_parser_name_the_same_commands_and_flags():
    page = (SRC.parents[1] / "docs" / "reference" / "cli.md").read_text(encoding="utf-8")
    spans = re.findall(r"`+(rgym [^`]*)`+", page) + re.findall(r"^\$? ?(rgym \S.*)$", page, flags=re.M)
    named = {" ".join(c.split()) for c in spans if c.split()[1] not in NOT_IN_RELEASE}
    assert {"rgym run", "rgym debug down RUN [--volumes \\| --purge] [--force]", "rgym resume RUN"} <= named
    unknown = {(c, problem) for c in named for problem in _untaken(c) if problem[1] not in PLACEHOLDERS}
    assert unknown == set()
    # and the other way: every command of the parser is on the page under its whole name, and every flag of
    # every command is on the page
    written = set(re.findall(r"(?<![\w-])--[a-z][a-z-]*", page))
    commands = set()

    def flags(parser, path):
        out = {(path, s) for a in parser._actions for s in a.option_strings if s.startswith("--") and s != "--help"}
        groups = [a.choices for a in parser._actions if isinstance(a.choices, dict)]
        if path and not groups:
            commands.add(path)
        for name, child in ((n, c) for group in groups for n, c in group.items()):
            out |= flags(child, f"{path} {name}".strip())
        return out
    assert sorted((path, flag) for path, flag in flags(cli._parser(), "") if flag not in written) == []
    assert {"run", "data status", "tasks list", "envs show", "harnesses show", "debug probe",
            "debug data unlink"} <= commands
    text = " ".join(page.split())
    assert sorted(c for c in commands if not re.search(rf"rgym {re.escape(c)}(?![\w-])", text)) == []
