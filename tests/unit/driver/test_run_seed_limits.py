"""The driver parts for a service that launches runs: the run
seed tree with the task's `assets.run_file`, `--limits` on `main`, the rgym checkout in episode.json and
host.json, and `rgym run <episode>` grading an episode that ended ungraded, under status.json's `grading`
phase. No Docker: images, subnets, git and the grader are faked."""

import json
import os
import shutil
import stat
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from rgym import manifest
from rgym.driver import cli
from rgym.driver import compose as compose_mod
from rgym.driver import episode as episode_mod
from rgym.driver import grade as grade_mod
from rgym.driver import run as run_mod
from rgym.driver import worldinfo
from rgym.driver.episode import Episode, EpisodeError

SEED = "/etc/rgym/seed/files"


def _main_binds(text):
    """main's read-only binds as {target: source}."""
    main = yaml.safe_load(text)["services"]["main"]
    return {v["target"]: v["source"] for v in main["volumes"] if isinstance(v, dict) and v.get("type") == "bind"}


def _run_file_run(smoke):
    """A run of the smoke task, whose task has a file tree and a run file."""
    (smoke.dir / "common").mkdir(exist_ok=True)
    smoke.task["assets"] = {"files": ["common"], "run_file": {"path": "/workspace/run.json"}}
    return smoke("sim")


@pytest.fixture
def created(monkeypatch):
    monkeypatch.setattr(compose_mod, "docker_subnets", lambda: [])
    return monkeypatch


def test_the_run_file_is_a_seed_tree_bound_after_the_world_and_cli_trees(smoke, load, tmp_path, created):
    x = load(_run_file_run(smoke))
    binds = _main_binds(compose_mod.render(x, 0, "p0", seed_run="/r/seed-run"))
    assert (binds[f"{SEED}/0"], binds[f"{SEED}/1"]) == (str((smoke.dir / "common").resolve()), "/r/seed-run")
    binds = _main_binds(compose_mod.render(x, 0, "p0", seed_cli="/r/seed-cli", seed_run="/r/seed-run"))
    assert (binds[f"{SEED}/1"], binds[f"{SEED}/2"]) == ("/r/seed-cli", "/r/seed-run")

    ep = smoke.create(_run_file_run(smoke), tmp_path / "runs")
    f = ep.dir / "seed-run" / "workspace" / "run.json"
    assert json.loads(f.read_text()) == manifest.run_file_payload(ep.experiment)
    assert json.loads(f.read_text())["window"] == {"start": "2026-04-01T09:00:00Z", "end": "2026-04-01T12:00:00Z"}
    assert stat.S_IMODE(f.stat().st_mode) == 0o644 and f.read_text().endswith("}\n")
    binds = _main_binds((ep.dir / "docker-compose.yaml").read_text())
    assert binds[f"{SEED}/1"] == str((ep.dir / "seed-run").resolve()) and f"{SEED}/2" not in binds
    # a task without a run file: no tree, no bind
    del smoke.task["assets"]
    plain = smoke.create({**smoke("sim"), "name": "plain"}, tmp_path / "runs")
    assert not (plain.dir / "seed-run").exists()
    assert not any(t.startswith(SEED) for t in _main_binds((plain.dir / "docker-compose.yaml").read_text()))


def test_seed_folders_reach_the_agent_without_byte_code_as_the_lock_reads_them(smoke, tmp_path, created):
    seed = smoke.dir / "common"
    kept = {"workspace/tool.py": "print(1)\n", "workspace/.hidden": "x\n", "home/agent/notes.txt": "n\n"}
    left = {"workspace/pkg/__pycache__/tool.cpython-312.pyc": "the folder pip installed it in\n",
            "workspace/old.pyc": "b\n", "workspace/.DS_Store": "d\n"}
    for rel, text in {**kept, **left}.items():
        (seed / rel).parent.mkdir(parents=True, exist_ok=True)
        (seed / rel).write_text(text)
    (seed / "workspace" / "tool.py").chmod(0o755)
    smoke.task["assets"] = {"files": ["common"]}
    ep = smoke.create(smoke("sim"), tmp_path / "runs")
    # the compose file binds the run's copy, which holds what the task's lock holds, modes kept
    bound = Path(_main_binds((ep.dir / "docker-compose.yaml").read_text())[f"{SEED}/0"])
    assert bound == (ep.dir / "seed-files" / "0").resolve()
    copied = {p.relative_to(bound).as_posix() for p in bound.rglob("*") if p.is_file()}
    assert copied == set(kept) == {rel for rel, _ in worldinfo._files(seed)}
    assert not (bound / "workspace" / "pkg" / "__pycache__").exists()
    assert stat.S_IMODE((bound / "workspace" / "tool.py").stat().st_mode) == 0o755


def test_a_read_only_seed_folder_is_copied_rendered_again_and_removed_with_its_run(smoke, tmp_path, created):
    seed = smoke.dir / "common"
    (seed / "workspace" / "locked").mkdir(parents=True)
    (seed / "workspace" / "locked" / "a.txt").write_text("a\n")
    (seed / "workspace" / "locked").chmod(0o555)
    try:
        smoke.task["assets"] = {"files": ["common"]}
        ep = smoke.create(smoke("sim"), tmp_path / "runs")
        copy = ep.dir / "seed-files" / "0"
        assert stat.S_IMODE((copy / "workspace" / "locked").stat().st_mode) == 0o555   # modes kept
        ep._render(ep._x)               # a second render, as the subnet retry makes: the copy is made again
        assert (copy / "workspace" / "locked" / "a.txt").read_text() == "a\n"
        # a run made before its seed folders were copied into it: a render that keeps the seed trees binds the
        # world's folder, as such a run did
        episode_mod.remove_tree(ep.dir / "seed-files")
        ep._render(ep._x, keep_seeds=True)
        assert _main_binds((ep.dir / "docker-compose.yaml").read_text())[f"{SEED}/0"] == str(seed.resolve())
        ep._render(ep._x)
        if os.geteuid() != 0:           # the copy is the agent's view, so it stays read-only: a plain removal of the
            with pytest.raises(PermissionError):    # run directory fails (docs/reference/run-config.md, Deleting a run)
                shutil.rmtree(ep.dir)
        episode_mod.remove_tree(ep.dir)  # as `rgym bash` removes the run directory when its shell exits
        assert not ep.dir.exists()
    finally:
        (seed / "workspace" / "locked").chmod(0o755)


def test_limits_are_parsed_and_set_on_main_only(smoke, load):
    assert compose_mod.parse_limits("cpus=2,memory=4g,pids=4096") == {"cpus": 2.0, "memory": "4g", "pids": 4096}
    assert compose_mod.parse_limits("memory=512m") == {"memory": "512m"}
    for bad in ("", "cpus", "cpus=0", "cpus=nan", "memory=4G", "memory=04g", "memory=4", "pids=-1", "pids=1.5",
                "swap=1g", "cpus=1,cpus=2"):
        with pytest.raises(ValueError):
            compose_mod.parse_limits(bad)
    args = cli._parser().parse_args(["debug", "up", "run.yaml", "--limits", "cpus=0.5,pids=64"])
    assert args.limits == {"cpus": 0.5, "pids": 64}
    with pytest.raises(SystemExit):
        cli._parser().parse_args(["run", "run.yaml", "--limits", "memory=lots"])
    services = yaml.safe_load(compose_mod.render(load(smoke("sim")), 0, "p0",
                                                 limits={"cpus": 2.0, "memory": "4g", "pids": 4096}))["services"]
    assert {k: services["main"][k] for k in ("cpus", "mem_limit", "pids_limit")} == {
        "cpus": 2.0, "mem_limit": "4g", "pids_limit": 4096}
    others = [s for name, s in services.items() if name != "main"]
    assert others and not any(k in s for s in others for k in ("cpus", "mem_limit", "pids_limit"))


def test_limits_and_the_checkout_are_recorded_and_survive_a_re_render(smoke, tmp_path, created):
    root = str(manifest.ROOT)
    created.setattr(episode_mod, "_git", lambda *a: f"{root}\nabc123\n" if a[0] == "rev-parse" else " M src/rgym/x.py\n")
    ep = smoke.create(smoke("sim"), tmp_path / "runs", overrides={"limits": "cpus=1.5,memory=512m"})
    meta = json.loads((ep.dir / "episode.json").read_text())
    assert meta["overrides"]["limits"] == {"cpus": 1.5, "memory": "512m"}
    assert meta["rgym"] == {"commit": "abc123", "dirty": True} and "content_digest" not in meta
    again = Episode.open(ep.dir)
    again._render(3)                                    # a subnet retry loads the run again and re-renders
    main = yaml.safe_load((ep.dir / "docker-compose.yaml").read_text())["services"]["main"]
    assert (main["cpus"], main["mem_limit"], "pids_limit" in main) == (1.5, "512m", False)
    assert json.loads((ep.dir / "episode.json").read_text())["rgym"] == meta["rgym"]
    assert run_mod.host_info()["rgym_commit"] == "abc123"
    with pytest.raises(EpisodeError, match="limits"):
        smoke.create({**smoke("sim"), "name": "bad"}, tmp_path / "runs", overrides={"limits": "pids=0"})
    created.setattr(episode_mod, "_git", lambda *a: None)       # no git, or not a checkout: null, never an error
    other = smoke.create({**smoke("sim"), "name": "nogit"}, tmp_path / "runs")
    assert json.loads((other.dir / "episode.json").read_text())["rgym"] == {"commit": None, "dirty": None}
    assert episode_mod.rgym_provenance() == {"commit": None, "dirty": None}


def test_the_checkout_is_found_under_a_path_with_spaces_and_its_status_takes_no_index_lock(tmp_path, monkeypatch):
    root = tmp_path / "My Projects" / "rgym"
    root.mkdir(parents=True)
    git = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t"]
    for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "start"]):
        subprocess.run(git + args, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    sha = subprocess.run(git + ["rev-parse", "HEAD"], check=True, stdout=subprocess.PIPE).stdout.decode().strip()
    monkeypatch.setattr(manifest, "ROOT", root)
    calls, real = [], episode_mod._git
    monkeypatch.setattr(episode_mod, "_git", lambda *a: calls.append(a) or real(*a))
    assert episode_mod.rgym_provenance() == {"commit": sha, "dirty": False}
    assert calls[-1][:2] == ("--no-optional-locks", "status")       # no index refresh: nothing written


class _Ended:
    """An episode that has ended (end.json, a status.json left by the ending runner) and was never graded."""

    def __init__(self, d):
        self.name, self.dir, self.mode, self.status = "ep1", Path(d), "sim", "down"
        self.dir.mkdir(parents=True)
        self._created = "2026-10-06T14:20:00.000000Z"
        self.experiment = SimpleNamespace(
            mode="sim", checkpoints=None, session=SimpleNamespace(first_run="setup"),
            clock=SimpleNamespace(start=datetime(2026, 6, 1, tzinfo=timezone.utc),
                                  end=datetime(2026, 6, 2, tzinfo=timezone.utc)))
        self.clock = SimpleNamespace(state=lambda: pytest.fail("the stack is down: no clock call"))
        self.events, self.downs = [], []
        (self.dir / "end.json").write_text(json.dumps({"checkpoint": "ck-final", "checkpoint_ok": True,
                                                       "stats": {"llm": {"openai": {"usd": 0.3, "usd_day": 0.3}}}}))
        (self.dir / "status.json").write_text(json.dumps({"phase": "ended", "problems": ["not running: gate"],
                                                          "last_checkpoint": {"id": "ck-x", "ok": True}}))

    def infra(self, ev, **kw):
        self.events.append(ev)

    def down(self, **kw):
        self.downs.append(kw)


def test_run_grades_an_episode_that_ended_ungraded(tmp_path, monkeypatch, capsys):
    ep = _Ended(tmp_path / "runs" / "ep1")
    monkeypatch.setattr(run_mod.Episode, "open", classmethod(lambda cls, t, runs_dir: ep))
    monkeypatch.setattr(grade_mod, "has_grader", lambda exp: True)
    monkeypatch.setattr(cli.dotenv, "load", lambda: None)
    seen = []

    def grade(e, ck, out, consent, build):
        assert consent is True          # the run's own grade: what was agreed to before the run answers it
        assert build == grade_mod.IF_MISSING    # and it builds the grader's image only when that is missing
        seen.append((ck, json.loads((e.dir / "status.json").read_text())["phase"]))
        reward = e.dir / run_mod.FINAL_REWARD
        reward.parent.mkdir(parents=True)
        reward.write_text('{"score": 0.25}')
        return {"score": 0.25}
    monkeypatch.setattr(grade_mod, "grade", grade)
    assert cli.main(["--runs-dir", str(tmp_path / "runs"), "resume", "ep1"]) == 0
    assert capsys.readouterr().out == "ended\n"
    assert seen == [("ck-final", "grading")]
    st = json.loads((ep.dir / "status.json").read_text())
    assert (st["phase"], st["ended"], st["grade"]) == ("ended", True, {"ok": True, "score": 0.25})
    assert st["spend"] == {"openai": {"usd": 0.3, "usd_day": 0.3}}           # end.json's readings
    assert (st["last_checkpoint"], st["problems"]) == ({"id": "ck-x", "ok": True}, ["not running: gate"])
    assert ep.downs == [{"volumes": True}]          # then the clean-up the ending runner never reached
    assert cli.main(["--runs-dir", str(tmp_path / "runs"), "resume", "ep1"]) == 0 and len(seen) == 1   # graded once

    # --no-grade leaves it; a failed grade is recorded and changes no exit code
    (ep.dir / run_mod.FINAL_REWARD).unlink()
    assert cli.main(["--runs-dir", str(tmp_path / "runs"), "resume", "ep1", "--no-grade"]) == 0 and len(seen) == 1
    monkeypatch.setattr(grade_mod, "grade", lambda e, ck, **kw: (_ for _ in ()).throw(grade_mod.GradeError("boom")))
    assert cli.main(["--runs-dir", str(tmp_path / "runs"), "resume", "ep1"]) == 0
    assert json.loads((ep.dir / "status.json").read_text())["grade"] == {"ok": False, "score": None}
    assert ep.events == ["grade_failed"]
    # `rgym run` makes a run and takes no run's name: a name that is no task is refused
    assert cli.main(["--runs-dir", str(tmp_path / "runs"), "run", "ep1", "--limits", "cpus=1"]) == 2


def test_resume_of_an_ended_run_whose_file_no_longer_loads_prints_ended(tmp_path, monkeypatch, capsys):
    def unloadable(self):
        raise manifest.ManifestError("OPENAI_API_KEY is not set (provider openai)")

    class Unloadable(_Ended):                   # a grader-less task's episode, run again without its key
        experiment = property(unloadable, lambda self, v: None)
    ep = Unloadable(tmp_path / "runs" / "ep1")
    monkeypatch.setattr(run_mod.Episode, "open", classmethod(lambda cls, t, runs_dir: ep))
    monkeypatch.setattr(cli.dotenv, "load", lambda: None)
    monkeypatch.setattr(grade_mod, "grade", lambda *a, **k: pytest.fail("a run that does not load is not graded"))
    assert cli.main(["--runs-dir", str(tmp_path / "runs"), "resume", "ep1"]) == 0
    out = capsys.readouterr()
    assert out.out == "ended\n" and "ep1" in out.err
    assert json.loads((ep.dir / "status.json").read_text())["phase"] == "ended"
