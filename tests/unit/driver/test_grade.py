"""`rgym grade`: the artifacts assembly and the grade flow from a synthetic run directory with the container faked,
the grader image build of a task with and without a grader folder, grade.json's `budget` from a synthetic gate ledger
and the truth artifacts of a grader's grader.yaml checked against the registry, resolved, checked and bound.
No Docker, no network."""

import hashlib
import io
import json
import shutil
import subprocess
import tarfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from rgym import manifest
from rgym.driver import artifacts, cli, images, registry, selection, summary
from rgym.driver import episode as episode_mod
from rgym.driver import grade as grade_mod
from rgym.driver.grade import GradeError

ROOT = Path(__file__).resolve().parents[3]
SMOKE_TASK = ROOT / "tasks" / "probes" / "time-smoke"
UTC = timezone.utc

# ------------------------------------------------------------------ 1. assembly and the grade flow
T_ISO = "2026-10-09T18:20:01.656201Z"
NO_BUDGET = {"exhausted_at_iso": None, "reason": None}


def _ledger_row(seq, iso, *, ev="http", route="openai", outcome="ok", detail=None, leg="agent"):
    """A gate ledger row with the keys the budget reader looks at (the real rows carry many more)."""
    return json.dumps({"seq": seq, "ev": ev, "v_realtime_iso": iso, "leg": leg, "route": route,
                       "kind": "llm" if leg == "agent" and route == "openai" else "env", "status": 200,
                       "outcome": outcome, "detail": detail})


def _run_dir(tmp_path, *, ended=True):
    run_dir = tmp_path / "runs" / "ep1"
    ck_dir = run_dir / "checkpoints" / "ck-final"
    (ck_dir / "state").mkdir(parents=True)
    rec = {"id": "ck-final", "kind": "final", "sched_iso": "2026-10-09T18:18:00Z", "late": False,
           "t": 1791570001656201901, "t_iso": T_ISO, "wall_iso": "2026-10-09T18:20:01Z", "mode": "real",
           "envs": {"wallet": {"file": "state/wallet.tar", "sha256": "x", "bytes": 1}}, "journal": {},
           "ok": True, "errors": []}
    (ck_dir / "checkpoint.json").write_text(json.dumps(rec))
    row = {k: rec[k] for k in ("id", "kind", "sched_iso", "late", "t_iso", "wall_iso", "ok", "errors", "journal")}
    (run_dir / "checkpoints.jsonl").write_text(json.dumps(row) + "\n")
    with tarfile.open(ck_dir / "state" / "wallet.tar", "w") as tf:
        for name, data in (("state/", None), ("state/a0/", None), ("state/a0/trades.jsonl", b'{"coin": "BTC"}\n'),
                           ("state/a0/wallet.json", b'{"cash": 1}\n')):
            ti = tarfile.TarInfo(name)
            if data is None:
                ti.type, ti.mode = tarfile.DIRTYPE, 0o755
                tf.addfile(ti)
            else:
                ti.size, ti.mode = len(data), 0o644
                tf.addfile(ti, io.BytesIO(data))
    (run_dir / "episode.json").write_text(json.dumps({"episode": "ep1", "project": "p1", "mode": "real",
                                                      "created_wall_iso": "2026-10-09T06:18:26.601231Z"}))
    (run_dir / "first_run.json").write_text(json.dumps({"state": "started", "t_iso": "2026-10-09T06:18:34Z"}))
    (run_dir / "artifacts" / "clock").mkdir(parents=True)
    (run_dir / "artifacts" / "clock" / "state.json").write_text("{}")
    led = run_dir / "artifacts" / "ledger"             # a rotated segment and the current file, nothing exhausted
    led.mkdir()
    (led / "ledger-2026100906.jsonl").write_text(_ledger_row(1, "2026-10-09T06:18:40.000000Z") + "\n")
    (led / "ledger.jsonl").write_text(_ledger_row(2, "2026-10-09T18:00:00.000000Z", ev="http_begin") + "\n")
    if ended:
        (run_dir / "end.json").write_text(json.dumps({
            "checkpoint": "ck-final",
            "stats": {"llm": {"openai": {"usd": 2.5, "calls": 3}, "other": {"usd": 0.5}},
                      "metered": {"search": {"usd": 0.03, "requests": 6}}}}))
    return run_dir, rec


def _exp(task, routes=()):
    return SimpleNamespace(episode="ep1", mode="real", agent=SimpleNamespace(id="a0"),
                           world=SimpleNamespace(task="mytask", path=task / "task.yaml", routes=routes,
                                                 grader=manifest.Grader(task / "grader")),
                           clock=SimpleNamespace(start=None, end=datetime(2026, 10, 9, 18, 18, tzinfo=UTC)))


def test_assemble_artifacts_and_grade_flow(tmp_path, monkeypatch, capsys):
    run_dir, rec = _run_dir(tmp_path)
    task = tmp_path / "mytask"
    (task / "grader").mkdir(parents=True)
    (task / "grader" / "Dockerfile").write_text("FROM python:3.12-slim\n")
    exp = _exp(task)

    # --- assembly: the stripped tar layout, no journal, the clock copied, grade.json's fields
    dest = tmp_path / "dest"
    info = grade_mod.assemble_artifacts(run_dir, exp, rec, dest)
    assert (dest / "state/wallet/a0/trades.jsonl").read_text() == '{"coin": "BTC"}\n'
    assert (dest / "state/wallet/a0/wallet.json").is_file() and not (dest / "state/wallet/state").exists()
    assert not (dest / "workspace").exists() and not (dest / "journal").exists()
    assert (dest / "clock/state.json").is_file()
    assert info["warnings"] == []
    assert (info["episode"], info["task"], info["mode"], info["agent"]) == ("ep1", "mytask", "real", "a0")
    assert info["checkpoint"] == {"id": "ck-final", "t_iso": T_ISO, "sched_iso": "2026-10-09T18:18:00Z"}
    assert info["window"] == {"start_iso": "2026-10-09T06:18:34Z", "end_iso": "2026-10-09T18:18:00Z"}
    assert info["spend"] == {"llm_usd": 3.0, "metered_usd": 0.03, "source": "end.json",
                             "by_route": {"openai": 2.5, "other": 0.5, "search": 0.03}}
    assert info["budget"] == {} and info["truth"] == {}       # no model routes, no grader.yaml
    assert (info["fork"], info["lineage"]) == (None, [])        # no fork
    assert json.loads((dest / "grade.json").read_text()) == info
    # not ended: status.json's spend, split by the world's model routes; the window start from episode.json
    run2, rec2 = _run_dir(tmp_path / "two", ended=False)
    (run2 / "first_run.json").unlink()
    (run2 / "status.json").write_text(json.dumps({"spend": {"openai": {"usd": 1.0, "usd_day": 1.0},
                                                            "search": {"usd": 0.02, "requests": 4}}}))
    exp2 = _exp(task, routes=(SimpleNamespace(id="openai"),))
    info2 = grade_mod.assemble_artifacts(run2, exp2, rec2, tmp_path / "dest2")
    assert info2["spend"] == {"llm_usd": 1.0, "metered_usd": 0.02, "source": "status.json",
                              "by_route": {"openai": 1.0, "search": 0.02}}
    assert info2["window"]["start_iso"] == "2026-10-09T06:18:26Z"
    assert info2["budget"] == {"openai": NO_BUDGET}            # every model route, null when never exhausted

    # --- the grade flow with the container faked: --no-build, the default checkpoint
    ep = SimpleNamespace(name="ep1", dir=run_dir, experiment=exp)
    seen = {}

    def fake_run(image, artifacts, verifier_dir, log_path, binds=(), rc=0):
        artifacts, verifier_dir = Path(artifacts), Path(verifier_dir)
        seen.update(image=image, artifacts=artifacts, verifier=verifier_dir, binds=list(binds))
        assert (artifacts / "grade.json").is_file() and (artifacts / "state/wallet/a0/trades.jsonl").is_file()
        verifier_dir.mkdir(parents=True, exist_ok=True)
        (verifier_dir / "reward.json").write_text(json.dumps({"score": 0.01, "provisional": False,
                                                              "net_pnl_usdc": 500.0, "trades": 3}))
        Path(log_path).write_text("line one\nboom\n")
        return rc
    monkeypatch.setattr(grade_mod, "run_container", fake_run)
    out = io.StringIO()
    reward = grade_mod.grade(ep, None, build=False, out=out)
    assert reward["score"] == 0.01
    assert seen["image"] == "rgym-grader-mytask:dev" and seen["binds"] == []
    assert seen["artifacts"] == run_dir / "grades/ck-final/artifacts"
    assert seen["verifier"] == run_dir / "grades/ck-final/verifier"
    rows = [json.loads(line) for line in (run_dir / "scores.jsonl").read_text().splitlines()]
    assert len(rows) == 1 and rows[0].pop("wall_iso")
    assert rows[0] == {"checkpoint": "ck-final", "t_iso": T_ISO, "score": 0.01, "provisional": False,
                       "net_pnl_usdc": 500.0, "trades": 3, "image": "rgym-grader-mytask:dev",
                       "image_id": episode_mod.image_id("rgym-grader-mytask:dev")}
    art = run_dir / "grades/ck-final/artifacts"
    assert (art / "grade.json").is_file() and not (art / "state").exists()        # the copies are dropped
    grade_mod.grade(ep, "ck-final", build=False, keep_artifacts=True, out=io.StringIO())
    assert (art / "state").is_dir()                                                # kept
    assert len((run_dir / "scores.jsonl").read_text().splitlines()) == 2
    assert "failed" not in out.getvalue()
    # a checkpoint that failed is graded all the same, and its score line names the failure
    ck_file = run_dir / "checkpoints/ck-final/checkpoint.json"
    ck_file.write_text(json.dumps({**rec, "ok": False, "errors": ["journal cron: [Errno 32] Broken pipe"]}))
    out = io.StringIO()
    grade_mod.grade(ep, None, build=False, out=out)
    assert "failed" in out.getvalue() and "journal cron: [Errno 32] Broken pipe" in out.getvalue()
    ck_file.write_text(json.dumps(rec))

    # failures: the grader's exit with the log tail, an unknown checkpoint, a task without a grader
    monkeypatch.setattr(grade_mod, "run_container", lambda *a, **kw: fake_run(*a, rc=3))
    with pytest.raises(GradeError, match="exited 3") as e:
        grade_mod.grade(ep, None, build=False, out=io.StringIO())
    assert "boom" in str(e.value) and e.value.exit_code == 3     # `rgym grade` exits with the grader's own code
    with pytest.raises(GradeError, match="no checkpoint 'ck-nope'"):
        grade_mod.grade(ep, "ck-nope", build=False, out=io.StringIO())
    (task / "grader" / "Dockerfile").unlink()
    assert not grade_mod.has_grader(exp)
    with pytest.raises(GradeError, match="task mytask has no grader") as e:
        grade_mod.grade(ep, None, build=False, out=io.StringIO())
    assert e.value.exit_code == 2
    assert not grade_mod.has_grader(SimpleNamespace(mode="real"))               # the runner's fake episodes

    # the verb: prints reward.json, exit 0; the no-grader exit is 2
    monkeypatch.setattr(cli, "_open", lambda args: ep)
    assert cli.main(["grade", "ep1", "--no-build"]) == 2
    assert "has no grader" in capsys.readouterr().err
    (task / "grader" / "Dockerfile").write_text("FROM python:3.12-slim\n")
    monkeypatch.setattr(grade_mod, "run_container", fake_run)
    assert cli.main(["grade", "ep1", "--no-build", "--keep-artifacts"]) == 0
    assert json.loads(capsys.readouterr().out)["score"] == 0.01


def test_a_task_with_a_task_yaml_is_graded_from_its_grader_folder(tmp_path, monkeypatch):
    run_dir, _ = _run_dir(tmp_path)
    task = tmp_path / "mytask"
    (task / "grader").mkdir(parents=True)
    (task / "grader" / "Dockerfile").write_text("FROM python:3.12-slim\n")
    exp = _exp(task)
    ep = SimpleNamespace(name="ep1", dir=run_dir, experiment=exp)
    builds = []
    monkeypatch.setattr(grade_mod, "_build", lambda build, log: builds.append(build))
    monkeypatch.setattr(grade_mod, "run_container", lambda image, artifacts, verifier, log, binds=(): (
        Path(verifier, "reward.json").write_text('{"score": 1}'), 0)[1])
    out = io.StringIO()
    assert grade_mod.has_grader(exp) and grade_mod.grade(ep, None, out=out) == {"score": 1}
    assert [(b.tag, b.context) for b in builds] == [("rgym-grader-mytask:dev", str(task / "grader"))]
    # the runner's own grade at the window end uses the grader's image that is there, and builds it only when it
    # is missing; `rgym grade` builds it again
    for here, built in ((True, 0), (False, 1)):
        builds.clear()
        monkeypatch.setattr(images, "image_exists", lambda tag: here)
        assert grade_mod.grade(ep, None, build=grade_mod.IF_MISSING, out=io.StringIO()) == {"score": 1}
        assert len(builds) == built
    builds.clear()
    assert grade_mod.grade(ep, None, out=io.StringIO()) == {"score": 1} and len(builds) == 1
    # each score row names the grader's image by its tag and by its id, so a grade by an older build is found
    monkeypatch.setattr(episode_mod, "_image_id", lambda ref: "sha256:" + "b" * 64 if ref == "rgym-grader-mytask:dev"
                        else None)
    grade_mod.grade(ep, None, out=io.StringIO())
    row = json.loads((run_dir / "scores.jsonl").read_text().splitlines()[-1])
    assert (row["image"], row["image_id"]) == ("rgym-grader-mytask:dev", "sha256:" + "b" * 64)
    # the grader is a task's code and writes a folder of the host: a result that is a link to another file of the
    # host is refused, and nothing of that file reaches the scores or a summary
    secret = tmp_path / "host.json"
    secret.write_text('{"score": 0.5, "refresh_token": "FAKE-TOKEN"}')
    monkeypatch.setattr(grade_mod, "run_container", lambda image, artifacts, verifier, log, binds=(): (
        Path(verifier, "reward.json").symlink_to(secret), 0)[1])
    with pytest.raises(GradeError, match="reward.json is not a regular file"):
        grade_mod.grade(ep, None, out=io.StringIO())
    assert "FAKE-TOKEN" not in (run_dir / "scores.jsonl").read_text() and summary._reward(run_dir) is None
    (task / "grader" / "Dockerfile").unlink()
    exp.run_config = {"task": "mygroup/mytask"}                 # a run made from a run config: the public name
    with pytest.raises(GradeError, match=r"task mygroup/mytask has no grader \(grader/Dockerfile\)"):
        grade_mod.grade(ep, None, out=io.StringIO())


# ------------------------------------------------------------------ 2. the grader image
def test_grader_build_with_and_without_a_grader_folder(tmp_path):
    assert images.grader_build(SMOKE_TASK) is None                  # `grader: null`
    task = tmp_path / "tasks" / "smoke-graded"
    shutil.copytree(SMOKE_TASK, task, ignore=shutil.ignore_patterns("__pycache__"))
    doc = yaml.safe_load((task / "task.yaml").read_text())
    doc["name"] = "smoke-graded"
    del doc["grader"]                                                # left out: the grader/ folder, when there is one
    (task / "task.yaml").write_text(yaml.safe_dump(doc, sort_keys=False))
    (task / "grader").mkdir()
    (task / "grader" / "Dockerfile").write_text("FROM python:3.12-slim\nCOPY grader.py /grader/grader.py\n")
    b = images.grader_build(task / "task.yaml")
    d = (task / "grader").resolve()
    assert b == images.ImageBuild("grader:smoke-graded", "rgym-grader-smoke-graded:dev", str(d / "Dockerfile"),
                                  needs=(), context=str(d))
    assert b.argv() == ["docker", "build", "-f", str(d / "Dockerfile"), "-t", "rgym-grader-smoke-graded:dev", str(d)]
    assert grade_mod.grader_image("smoke-graded") == b.tag
    # `rgym build --task` builds it last, after the agent layer
    root = tmp_path / "tree"
    (root / "images/core").mkdir(parents=True)
    (root / "images/core/Dockerfile").write_text("FROM scratch\n")
    (task / "agent").mkdir()
    (task / "agent/Dockerfile").write_text("FROM rgym-agent-codex:dev\n")
    calls = []

    def run(argv, cwd=None, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0)
    built = images.build(only=["core"], root=root, run=run, exists=lambda tag: True, worlds=[task / "task.yaml"])
    assert built == ["rgym-core:dev", "rgym-agent-smoke-graded:dev", "rgym-grader-smoke-graded:dev"]
    assert calls[-1] == b.argv()
    # the verbs parse
    for argv in (["grade", "--help"], ["run", "--help"]):
        with pytest.raises(SystemExit) as e:
            cli.main(argv)
        assert e.value.code == 0


# ------------------------------------------------------------------ 3. the budget field
def test_budget_from_the_ledger(tmp_path):
    run_dir, rec = _run_dir(tmp_path)
    led = run_dir / "artifacts" / "ledger"
    exp = _exp(tmp_path / "mytask", routes=(SimpleNamespace(id="openai"), SimpleNamespace(id="other")))
    # two model routes, one exhausted: the earliest http row wins across the files (the later file holds
    # the earlier time); an environment's row, a begin row and a row still being written do not count
    (led / "ledger-2026100907.jsonl").write_text("\n".join([
        _ledger_row(3, "2026-10-09T07:30:00.000000Z", outcome="budget_exhausted", detail="budget_usd"),
        _ledger_row(4, "2026-10-09T07:31:00.000000Z", route="markets", outcome="budget_exhausted", detail="budget_usd"),
        _ledger_row(5, "2026-10-09T07:32:00.000000Z", ev="http_begin", outcome="budget_exhausted")]) + "\n")
    (led / "ledger.jsonl").write_text(
        _ledger_row(6, "2026-10-09T07:10:00.000000Z", outcome="budget_exhausted", detail="budget_usd_per_day")
        + "\n" + '{"seq": 7, "ev": "ht')
    info = grade_mod.assemble_artifacts(run_dir, exp, rec, tmp_path / "dest")
    assert info["budget"] == {"openai": {"exhausted_at_iso": "2026-10-09T07:10:00.000000Z",
                                         "reason": "budget_usd_per_day"}, "other": NO_BUDGET}
    assert info["warnings"] == []
    assert json.loads((tmp_path / "dest" / "grade.json").read_text())["budget"] == info["budget"]
    # a ledger that cannot be read: null for every route and a warning; no ledger at all: the same
    (led / "ledger.jsonl").unlink()
    (led / "ledger.jsonl").mkdir()
    info = grade_mod.assemble_artifacts(run_dir, exp, rec, tmp_path / "dest")
    assert info["budget"] == {"openai": NO_BUDGET, "other": NO_BUDGET}
    assert len(info["warnings"]) == 1 and "budget" in info["warnings"][0]
    shutil.rmtree(led)
    info = grade_mod.assemble_artifacts(run_dir, exp, rec, tmp_path / "dest")
    assert info["budget"] == {"openai": NO_BUDGET, "other": NO_BUDGET} and len(info["warnings"]) == 1
    assert info["process"] is None


def test_process_checks_from_the_ledger(tmp_path):
    """Refusals per host and NXDOMAIN names, up to the checkpoint's time (T_ISO, 18:20:01)."""
    run_dir, rec = _run_dir(tmp_path)
    row = lambda seq, iso, **kw: json.dumps({"seq": seq, "v_realtime_iso": iso, **kw})   # noqa: E731
    (run_dir / "artifacts" / "ledger" / "ledger.jsonl").write_text("\n".join([
        row(1, "2026-10-09T18:00:00.000000Z", ev="dns", qname="example.com", rcode="NXDOMAIN"),
        row(2, "2026-10-09T18:00:00.000100Z", ev="refused", stage="dns", host="example.com", reason="unroutable"),
        row(3, "2026-10-09T18:00:01.000000Z", ev="refused", stage="http", host="example.com", reason="unroutable"),
        row(4, "2026-10-09T18:00:02.000000Z", ev="dns", qname="proxy-news.internal", rcode="NOERROR"),
        row(5, "2026-10-09T19:00:00.000000Z", ev="refused", stage="tls", host="later.example", reason="unroutable"),
    ]) + "\n")
    info = grade_mod.assemble_artifacts(run_dir, _exp(tmp_path / "mytask"), rec, tmp_path / "dest")
    assert info["process"] == {"refused": {"example.com": {"dns:unroutable": 1, "http:unroutable": 1}},
                               "nxdomain": {"example.com": 1}}


def test_a_fork_gives_its_time_and_lineage(tmp_path):
    """A fork's grade: grade.json's `fork` and `lineage`, while the window starts at the root's start."""
    run_dir, rec = _run_dir(tmp_path)
    task = tmp_path / "mytask"
    (task / "grader").mkdir(parents=True)
    (task / "grader" / "Dockerfile").write_text("FROM python:3.12-slim\n")
    meta = json.loads((run_dir / "episode.json").read_text())
    root = {"episode": "ep0", "checkpoint": "ck-a", "t": 1791540000123456789, "t_iso": "2026-10-09T10:00:00Z"}
    parent = {"episode": "ep0-f1", "checkpoint": "ck-pause-20261009T120000Z", "t_iso": "2026-10-09T12:00:00Z",
              "dir": "/runs/ep0-f1", "lost_processes": []}                          # no `t`: from t_iso
    (run_dir / "episode.json").write_text(json.dumps({**meta, "parent": parent, "lineage": [root, parent]}))
    exp = _exp(task)
    exp.clock.start = datetime(2026, 10, 9, 6, tzinfo=UTC)
    parent_ms = int(datetime(2026, 10, 9, 12, tzinfo=UTC).timestamp() * 1000)
    info = grade_mod.assemble_artifacts(run_dir, exp, rec, tmp_path / "dest")
    assert info["fork"] == {"parent": "ep0-f1", "checkpoint": "ck-pause-20261009T120000Z", "t_ms": parent_ms,
                            "t_iso": "2026-10-09T12:00:00Z"}
    assert info["lineage"] == [{"episode": "ep0", "checkpoint": "ck-a", "t_ms": 1791540000123},
                               {"episode": "ep0-f1", "checkpoint": "ck-pause-20261009T120000Z", "t_ms": parent_ms}]
    assert info["window"]["start_iso"] == "2026-10-09T06:00:00Z"


# ------------------------------------------------------------------ 4. truth artifacts
def _register(path, name, m):
    """A registry file with one entry, `name` for the manifest `m`."""
    path.write_text(yaml.safe_dump([{"name": name, "family": registry.family_of(name), "digest": m["digest"],
                                     "bytes": m["bytes"], "files": m["count"], "audience": "grader",
                                     "licence": "check"}]))


def _truth_task(tmp_path, monkeypatch):
    """A task with a grader, one truth artifact packed from a small tree, grader/grader.yaml naming it and a
    registry holding it (the registry file pointed at tmp_path's)."""
    task = tmp_path / "mytask"
    (task / "grader").mkdir(parents=True)
    (task / "grader" / "Dockerfile").write_text("FROM python:3.12-slim\n")
    tree = tmp_path / "labels_src"
    (tree / "sub").mkdir(parents=True)
    (tree / "labels.jsonl").write_text('{"id": 1}\n')
    (tree / "sub" / "x.csv").write_text("a,b\n")
    m = artifacts.pack(tree)
    artifacts.write_manifest(task / "grader" / "labels.rgym-artifact.json", m)
    (task / "grader" / "grader.yaml").write_text(yaml.safe_dump({"schema": "rgym/grader/v1", "data": [
        {"name": "labels", "artifact": "mytask-truth-v1", "manifest": "labels.rgym-artifact.json"}]}))
    _register(tmp_path / "registry.yaml", "mytask-truth-v1", m)
    monkeypatch.setattr(registry, "DEFAULT", tmp_path / "registry.yaml")
    return task, tree, m


def test_truth_artifacts_resolved_checked_and_bound(tmp_path, monkeypatch):
    task, tree, m = _truth_task(tmp_path, monkeypatch)
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.setenv("RGYM_DATA_ROOT", str(root))
    monkeypatch.delenv("RGYM_DATA_GRADER_LABELS", raising=False)
    mpath = task / "grader" / "labels.rgym-artifact.json"
    # nothing on the host: what the entry's routes allow (none: the link and the variable), with the grader's
    # manifest, whose file is not named after the artifact
    with pytest.raises(GradeError, match="rgym debug data link mytask-truth-v1") as e:
        grade_mod.resolve_truth(task)
    assert f"--manifest {mpath}" in str(e.value) and "RGYM_DATA_GRADER_LABELS" in str(e.value)
    # the override, then $RGYM_DATA_ROOT/<artifact>-<digest12> (a top-level symlink followed)
    monkeypatch.setenv("RGYM_DATA_GRADER_LABELS", str(tree))
    expect = {"labels": {"path": str(tree.resolve()), "digest": m["digest"], "mount": "/artifacts/truth/labels",
                         "origin": "registered"}}
    assert grade_mod.resolve_truth(task) == expect
    # the same variable as an environment's data entry (an environment named `grader`): refused
    with pytest.raises(GradeError, match="RGYM_DATA_GRADER_LABELS"):
        grade_mod.resolve_truth(task, [("RGYM_DATA_GRADER_LABELS", "grader", {"name": "labels"})])
    monkeypatch.delenv("RGYM_DATA_GRADER_LABELS")
    (root / f"mytask-truth-v1-{m['digest'][:12]}").symlink_to(tree)
    assert grade_mod.resolve_truth(task) == expect
    # the registry: a manifest that is not the entry's, or a name the registry does not hold, is named
    # before the host is searched
    _register(tmp_path / "registry.yaml", "mytask-truth-v1", {**m, "digest": "0" * 64})
    with pytest.raises(GradeError, match="registry"):
        grade_mod.resolve_truth(task)
    _register(tmp_path / "registry.yaml", "mytask-other-v1", m)
    with pytest.raises(GradeError, match="registry"):
        grade_mod.resolve_truth(task)
    _register(tmp_path / "registry.yaml", "mytask-truth-v1", m)
    assert grade_mod.resolve_truth(task) == expect
    # an entry registered for the agent is not a grader's truth
    reg = tmp_path / "registry.yaml"
    reg.write_text(reg.read_text().replace("audience: grader", "audience: agent"))
    with pytest.raises(GradeError, match="audience"):
        grade_mod.resolve_truth(task)
    _register(reg, "mytask-truth-v1", m)
    # a tree that does not match its manifest is refused; a bad specification is named: every field of a bad
    # entry, a mount inside the grader's own binds, a mount inside another entry's
    (tree / "extra.txt").write_text("x")
    with pytest.raises(GradeError, match="extra.txt: not in the manifest"):
        grade_mod.resolve_truth(task)
    (tree / "extra.txt").unlink()
    spec = task / "grader" / "grader.yaml"
    good = yaml.safe_load(spec.read_text())
    ok = good["data"][0]
    spec.write_text(yaml.safe_dump({"schema": "rgym/grader/v1", "data": good["data"] + [
        {"name": "labels", "mount": "artifacts/x", "artifact": "", "manifest": "gone.json", "colour": 1},
        {**ok, "name": "state", "mount": "/artifacts/state"},
        {**ok, "name": "nested", "mount": "/artifacts/truth/labels/sub"}]}))
    with pytest.raises(GradeError) as e:
        grade_mod.resolve_truth(task)
    assert all(k in str(e.value) for k in ("data[1].name", "data[1].mount", "data[1].artifact", "data[2].mount",
                                           "data[3].mount"))
    assert "data[1]: unknown key colour" in str(e.value) and "name, mount, artifact" in str(e.value)
    assert "data[2].name" not in str(e.value) and "data[3].artifact" not in str(e.value)
    spec.write_text(yaml.safe_dump(good))
    # through grade(): resolved before the copies, recorded in grade.json, bound read-only at its mount; the
    # default mount lies inside the read-only /artifacts bind, so its empty mountpoint is made under the
    # artifacts for the container and dropped after the grade
    run_dir, rec = _run_dir(tmp_path)
    ep = SimpleNamespace(name="ep1", dir=run_dir, experiment=_exp(task))
    art = run_dir / "grades/ck-final/artifacts"
    seen = {}

    def fake_run(image, inputs, verifier_dir, log_path, binds=()):
        point = Path(inputs) / "truth" / "labels"
        seen.update(binds=list(binds), truth=json.loads((Path(inputs) / "grade.json").read_text())["truth"],
                    mountpoint=point.is_dir() and not any(point.iterdir()))
        Path(verifier_dir).mkdir(parents=True, exist_ok=True)
        (Path(verifier_dir) / "reward.json").write_text(json.dumps({"score": 1.0}))
        return 0
    real_run = grade_mod.run_container
    monkeypatch.setattr(grade_mod, "run_container", fake_run)
    assert grade_mod.grade(ep, None, build=False, out=io.StringIO())["score"] == 1.0
    assert seen["binds"] == [(str(tree.resolve()), "/artifacts/truth/labels")] and seen["mountpoint"]
    assert not (art / "truth").exists()
    # a mount outside /artifacts: nothing is made under the artifacts
    good["data"][0]["mount"] = "/truth/labels"
    spec.write_text(yaml.safe_dump(good))
    out = io.StringIO()
    assert grade_mod.grade(ep, None, build=False, out=out)["score"] == 1.0
    assert seen["truth"] == {"labels": {"path": str(tree.resolve()), "digest": m["digest"], "mount": "/truth/labels",
                                        "origin": "registered"}}
    assert seen["binds"] == [(str(tree.resolve()), "/truth/labels")] and not seen["mountpoint"]
    assert "/truth/labels" in out.getvalue() and not (art / "truth").exists()
    shutil.rmtree(root)
    with pytest.raises(GradeError, match="is not on this host"):
        grade_mod.grade(ep, None, build=False, out=io.StringIO())
    assert not (art / "state").exists()      # it stopped before the copies
    # the container command carries the bind
    argv = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: argv.extend(cmd) or subprocess.CompletedProcess(cmd, 0))
    real_run("img", tmp_path / "art", tmp_path / "ver", tmp_path / "log", binds=[(tree, "/truth/labels")])
    assert argv[argv.index("-v") + 1] == f"{(tmp_path / 'art').resolve()}:/artifacts:ro"
    assert f"{tree.resolve()}:/truth/labels:ro" in argv and argv[-1] == "img"


def test_truth_from_an_environment_data_entry(tmp_path, monkeypatch):
    """`{name, env, data}` grades on the data the run's environment was given, read from the run's record (here
    written by hand: an artifact kept by day, of which the run was given two days): the recorded folder, checked
    for the recorded days only, whatever the host variable says now; the days go into grade.json."""
    task, _, _ = _truth_task(tmp_path, monkeypatch)
    tree = tmp_path / "market"                  # the base file and three days; the run was given 03-02 and 03-03
    (tree / "book").mkdir(parents=True)
    (tree / "meta.json").write_text("{}")
    for day in (1, 2, 3):
        (tree / "book" / f"2026030{day}.jsonl").write_text("x" * day)
    m = artifacts.pack(tree)
    env_dir = tmp_path / "envs" / "market-smoke"
    env_dir.mkdir(parents=True)
    artifacts.write_manifest(env_dir / "world.rgym-artifact.json", m)
    (tree / "book" / "20260301.jsonl").unlink()                 # a day the run was not given: never asked for
    (task / "grader" / "grader.yaml").write_text(yaml.safe_dump({"schema": "rgym/grader/v1", "data": [
        {"name": "world", "env": ["market", "venue"], "data": "world"}]}))
    var = "RGYM_DATA_VENUE_WORLD"
    data_vars = [(var, "venue", {"name": "world", "manifest": "world.rgym-artifact.json", "artifact": "mytask-world-v1"})]
    layout = {"base": ["meta.json"], "day_files": ["<stream>/<YYYYMMDD>.jsonl"]}
    fetch = {"venue.world": {"core": {"streams": ["book"], "from": "start day - 1", "to": "last day"}}}
    days = {"core": {"first": "2026-03-02", "last": "2026-03-03"}}
    given = selection.files_of(m, layout, fetch["venue.world"], days)
    record = {"venue.world": {
        "path": str(tree), "artifact": "mytask-world-v1", "digest": m["digest"], "resolved": "override",
        "origin": "registered", "verified": False, "remotes": [], "build": None, "layout": layout,
        "selection": {"whole": False, "parts": days, "files": len(given), "bytes": sum(r["size"] for r in given),
                      "digest": selection.selection_digest(given)}}}
    monkeypatch.setenv(var, str(tmp_path / "elsewhere"))        # set since the run was made: it changes nothing
    expect = {"world": {"path": str(tree), "digest": m["digest"], "mount": "/artifacts/truth/world", "days": days,
                        "origin": "registered"}}

    def resolve(rec=record, **kw):
        return grade_mod.resolve_truth(task, data_vars, {"venue": env_dir}, record=rec, fetch=fetch, **kw)
    assert resolve() == expect
    # a record written before runs took days has no selection: the whole artifact, and days null
    old = {k: v for k, v in record["venue.world"].items() if k in ("path", "digest", "artifact", "resolved")}
    with pytest.raises(GradeError, match="book/20260301.jsonl: missing"):
        resolve({"venue.world": old})
    (tree / "book" / "20260301.jsonl").write_text("x")
    assert resolve({"venue.world": old})["world"]["days"] is None
    # a day the run was given that is gone refuses the grade, by name; so does a run that recorded no such entry,
    # or whose config left it out
    (tree / "book" / "20260303.jsonl").unlink()
    with pytest.raises(GradeError, match=r"no longer what the run was given[\s\S]*book/20260303.jsonl: missing"):
        resolve()
    with pytest.raises(GradeError, match="holds no entry venue.world"):
        resolve({})
    with pytest.raises(GradeError, match="leaves out"):
        resolve(left_out=["venue.world"])
    with pytest.raises(GradeError, match="none of which"):
        grade_mod.resolve_truth(task, [], {}, record=record)
    (task / "grader" / "grader.yaml").write_text(yaml.safe_dump({"schema": "rgym/grader/v1", "data": [
        {"name": "world", "env": "venue", "data": "world", "artifact": "mytask-world-v1"}]}))
    with pytest.raises(GradeError, match="give one"):
        resolve()


def test_truth_with_a_published_copy_is_fetched_at_the_grade(tmp_path, monkeypatch, capsys):
    """Truth that is not on this machine and has a published copy (here a folder of this machine) is listed at the
    grade and fetched after one question; `--yes` fetches it without asking, and so does the runner's own grade of
    a run whose list before it started was agreed to; with no terminal and no yes the grade is refused with the
    command to run."""
    from rgym.driver import needs
    task, tree, m = _truth_task(tmp_path, monkeypatch)
    reg = tmp_path / "registry.yaml"
    reg.write_text(yaml.safe_dump([{**yaml.safe_load(reg.read_text())[0], "status": "public", "licence": "made up",
                                    "sources": [{"name": "made up"}], "remotes": [f"file://{tree}"]}]))
    root = tmp_path / "root"
    monkeypatch.setenv("RGYM_DATA_ROOT", str(root))
    monkeypatch.delenv("RGYM_DATA_GRADER_LABELS", raising=False)
    run_dir, _ = _run_dir(tmp_path)
    ep = SimpleNamespace(name="ep1", dir=run_dir, experiment=_exp(task), data={}, data_consent=False)
    seen = []

    def fake_run(image, inputs, verifier_dir, log_path, binds=()):
        seen.append(list(binds))
        Path(verifier_dir).mkdir(parents=True, exist_ok=True)
        (Path(verifier_dir) / "reward.json").write_text(json.dumps({"score": 1.0}))
        return 0
    monkeypatch.setattr(grade_mod, "run_container", fake_run)
    monkeypatch.setattr(cli, "_open", lambda args: ep)
    folder = root / artifacts.dir_name("mytask-truth-v1", m["digest"])
    # no terminal and no --yes: the list, then the refusal with the command to run; nothing is fetched
    monkeypatch.setattr(needs, "_ask", lambda question: None)
    assert cli.main(["grade", "ep1", "--no-build"]) == 2
    err = capsys.readouterr().err
    assert "the grader's truth is not on this machine" in err and f"from the folder {tree}" in err
    assert "run again with --yes: rgym grade ep1 --no-build --yes" in err
    assert not folder.exists() and seen == []
    # an answer of no fetches nothing; --yes fetches it and the grade binds the fetched folder
    monkeypatch.setattr(needs, "_ask", lambda question: False)
    with pytest.raises(GradeError, match="nothing was fetched"):
        grade_mod.grade(ep, None, build=False, out=io.StringIO())
    assert cli.main(["grade", "ep1", "--no-build", "--yes"]) == 0
    assert seen[-1] == [(str(folder), "/artifacts/truth/labels")]
    # a run whose list was agreed to before it started: a grade by hand still asks; the runner's own, at the
    # window's end, is graded without a question
    shutil.rmtree(folder)
    ep.data_consent = True
    with pytest.raises(GradeError, match="nothing was fetched"):
        grade_mod.grade(ep, None, build=False, out=io.StringIO())
    monkeypatch.setattr(needs, "_ask", lambda question: pytest.fail("the list before the run was agreed to"))
    assert grade_mod.grade(ep, None, build=False, consent=True, out=io.StringIO())["score"] == 1.0
    assert artifacts.check(folder, m) == []
