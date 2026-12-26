"""Fixtures for the driver unit tests, validated without Docker. The smoke run is a run of the time-smoke probe
(tasks/probes/time-smoke) from a copy of the task under the test's tmp_path: the run config is a dict, and the
copy's task.yaml is a dict too, which a test edits before it loads the run."""

import hashlib
import io
import json
import os
import shutil
import sys
import tarfile
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from rgym import manifest
from rgym.driver import dotenv

ROOT = Path(__file__).resolve().parents[3]
SMOKE_TASK = ROOT / "tasks" / "probes" / "time-smoke"
KEY_ENV = {"OPENAI_API_KEY": "sk-upstream-test"}
NOW = datetime(2026, 10, 3, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def fake_images(monkeypatch):
    """No Docker in unit tests: every image exists with a stable id, and `docker tag` / `docker image rm`
    (the episode's pinned image tags) succeed. Returns the docker calls made."""
    import hashlib
    import subprocess
    from rgym.driver import episode as episode_mod
    calls = []
    monkeypatch.setattr(episode_mod, "_image_id",
                        lambda tag: "sha256:" + hashlib.sha256(tag.split(":rgym-p")[0].encode()).hexdigest())
    monkeypatch.setattr(episode_mod, "_docker",
                        lambda *a, **kw: calls.append(a) or subprocess.CompletedProcess(a, 0, b"", b""))
    return calls


@pytest.fixture
def root():
    return ROOT


class Smoke:
    """A copy of the time-smoke probe at `dir`. `task` is its task.yaml as a dict, which `write` puts back (load
    and create call it); `smoke("sim" | "real")` is a run config of the copy: the task's tests/configs/<mode>.yaml
    with `task_path` and a name, under the `command` harness; `codex(mode)` is the same run under Codex, which
    calls the task's mock provider."""

    def __init__(self, folder: Path):
        self.dir = folder
        self.task = yaml.safe_load((folder / "task.yaml").read_text())

    @property
    def world(self) -> dict:
        return self.task["world"]

    def __call__(self, mode: str = "sim") -> dict:
        cfg = yaml.safe_load((self.dir / "tests" / "configs" / f"{mode}.yaml").read_text())
        return {"schema": cfg.pop("schema"), "name": f"smoke-{mode}-001", "task_path": str(self.dir), **cfg}

    def codex(self, mode: str = "sim") -> dict:
        cfg = self(mode)
        cfg["agent"]["harness"] = "codex"
        return cfg

    def write(self) -> None:
        (self.dir / "task.yaml").write_text(yaml.safe_dump(self.task, sort_keys=False))

    def file(self, rel: str, text: str) -> str:
        """Write a file of the task's copy and return its path relative to task.yaml."""
        (self.dir / rel).parent.mkdir(parents=True, exist_ok=True)
        (self.dir / rel).write_text(text)
        return rel

    def create(self, cfg, runs_dir: Path, **kw):
        """Episode.create of the run config `cfg` after the task is written back, named after the config's
        `name` (a run config's name is otherwise stamped with the minute)."""
        from rgym.driver.episode import Episode
        self.write()
        kw["overrides"] = {"episode": cfg.get("name"), **(kw.get("overrides") or {})}
        return Episode.create(cfg, runs_dir=runs_dir, **kw)


@pytest.fixture
def smoke(tmp_path):
    folder = tmp_path / "tasks" / "probes" / "time-smoke"
    shutil.copytree(SMOKE_TASK, folder, ignore=shutil.ignore_patterns("__pycache__"))
    return Smoke(folder)


@pytest.fixture
def load(smoke):
    """load(run config) with the smoke task written back, a fixed driver environment and wall clock."""
    def run(cfg, flags=None, env=KEY_ENV, now=NOW, **kw):
        smoke.write()
        return manifest.load_run(cfg, flags, env=env, now=now, **kw)
    return run


# A package named huggingface_hub with the calls the remote makes. It is written to a folder and imported by
# name, so the test also sees what the process environment held when the package was imported.
STAND_IN = '''
import fnmatch, os, pathlib
from . import errors

AT_IMPORT = {k: os.environ.get(k) for k in ("HF_HUB_DISABLE_PROGRESS_BARS", "HF_XET_CACHE")}
__version__ = "1.2.0"
REPO = {}       # repository path -> bytes, at the one commit
CALLS = []      # (name, keyword arguments) of every call
RAISE = {}      # name -> the exception that call raises
LEFT_OUT = set()    # repository paths a download silently does not bring


class RepoFile:
    def __init__(self, path, size):
        self.path, self.size = path, size


class RepoFolder:
    def __init__(self, path):
        self.path = path


class HfApi:
    def __init__(self, **kw):
        CALLS.append(("HfApi", kw))

    def list_repo_tree(self, repo_id, path_in_repo=None, *, recursive=False, revision=None, repo_type=None,
                       token=None):
        CALLS.append(("list_repo_tree", dict(repo_id=repo_id, path_in_repo=path_in_repo, recursive=recursive,
                                             revision=revision, repo_type=repo_type, token=token)))
        if "list_repo_tree" in RAISE:
            raise RAISE["list_repo_tree"]
        prefix = path_in_repo + "/" if path_in_repo else ""
        yield RepoFolder(prefix + "nested")
        for path, data in sorted(REPO.items()):
            if path.startswith(prefix):
                yield RepoFile(path, len(data))


def snapshot_download(repo_id, *, repo_type=None, revision=None, local_dir=None, allow_patterns=None,
                      max_workers=8, token=None, library_name=None, library_version=None):
    CALLS.append(("snapshot_download", dict(repo_id=repo_id, repo_type=repo_type, revision=revision,
                                            local_dir=local_dir, allow_patterns=allow_patterns,
                                            max_workers=max_workers, token=token, library_name=library_name)))
    if "snapshot_download" in RAISE:
        raise RAISE["snapshot_download"]
    root = pathlib.Path(local_dir)
    (root / ".cache" / "huggingface").mkdir(parents=True, exist_ok=True)
    (root / ".cache" / "huggingface" / "tree.json").write_text("{}")
    for path, data in REPO.items():
        if path not in LEFT_OUT and any(fnmatch.fnmatch(path, p) for p in allow_patterns):
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_bytes(data)
    return str(root)


def hf_hub_download(repo_id, filename, *, repo_type=None, revision=None, local_dir=None, token=None,
                    library_name=None, library_version=None):
    CALLS.append(("hf_hub_download", dict(repo_id=repo_id, filename=filename, repo_type=repo_type,
                                          revision=revision, local_dir=local_dir, token=token)))
    if "hf_hub_download" in RAISE:
        raise RAISE["hf_hub_download"]
    to = pathlib.Path(local_dir) / filename
    to.parent.mkdir(parents=True, exist_ok=True)
    to.write_bytes(REPO[filename])
    return str(to)
'''
STAND_IN_ERRORS = '''
import types


class HfHubHTTPError(OSError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.response = types.SimpleNamespace(status_code=status)


class RepositoryNotFoundError(HfHubHTTPError): pass
class GatedRepoError(RepositoryNotFoundError): pass
class RevisionNotFoundError(HfHubHTTPError): pass
class EntryNotFoundError(Exception): pass
class LocalEntryNotFoundError(FileNotFoundError, EntryNotFoundError): pass
'''


@pytest.fixture
def bundled():
    """bundled({bundle: {path: bytes}}, *members) -> {path: bytes}: the .tar files and their bundles.json, as a
    remote's folder holds them. `members` are TarInfo without bytes that are put first into every bundle."""
    def make(bundles, *members):
        out, index = {}, {}
        for name, files in bundles.items():
            tar = io.BytesIO()
            with tarfile.open(fileobj=tar, mode="w") as archive:
                for member in members:
                    archive.addfile(member)
                for path, data in files.items():
                    info = tarfile.TarInfo(path)
                    info.size = len(data)
                    archive.addfile(info, io.BytesIO(data))
            out[name] = tar.getvalue()
            index[name] = {"bytes": len(out[name]), "sha256": hashlib.sha256(out[name]).hexdigest(),
                           "files": list(files)}
        return {**out, "bundles.json": json.dumps({"schema": "rgym/bundles/v1", "bundles": index}).encode()}
    return make


@pytest.fixture
def hub(tmp_path, monkeypatch):
    """The stand-in package, importable as huggingface_hub and not yet imported. Whatever the name held before,
    and the two variables the remote sets in the process for the client, come back afterwards."""
    package = tmp_path / "stand_in" / "huggingface_hub"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(STAND_IN)
    (package / "errors.py").write_text(STAND_IN_ERRORS)
    names = ("huggingface_hub", "huggingface_hub.errors")
    before = {n: sys.modules.pop(n) for n in names if n in sys.modules}
    set_by_remote = {v: os.environ.pop(v, None) for v in ("HF_HUB_DISABLE_PROGRESS_BARS", "HF_XET_CACHE")}
    monkeypatch.syspath_prepend(str(package.parent))
    for var in ("HF_TOKEN", "RGYM_UPSTREAM_HF_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("RGYM_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setattr(dotenv, "_file", {})
    yield lambda: sys.modules["huggingface_hub"]
    for n in names:
        sys.modules.pop(n, None)
    sys.modules.update(before)
    for var, value in set_by_remote.items():
        os.environ.pop(var, None)
        if value is not None:
            os.environ[var] = value
