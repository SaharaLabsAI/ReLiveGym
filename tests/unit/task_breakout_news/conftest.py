"""The breakout news task's unit tests (tasks/relivegym/breakout-news): the two environments run as `python -m newswire_env` /
`python -m markets_env` with their directories on PYTHONPATH, the grader as `python /grader/grader.py` in its
own image, the data build as a script. The environment directories go on sys.path here (their module names are
unique in the tree; the newswire is the world worlds/relivegym/newswire; `store` is the
markets environment's byte-for-byte copy of the polymarket world's reader, so whichever copy another suite
puts first on sys.path is the same bytes); the grader is loaded by path under the module name `bnpm_grader`,
because `grader` is also another task's module name and one pytest process imports both suites.

The fixture source tree fixtures/source/ is the real w10 roster carved from the task's original release data;
`polymarket_store` builds the world's store from it once per session with the world's own build.py.

    .venv/bin/python -m pytest tests/unit/task_breakout_news
"""
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
TASK = ROOT / "tasks" / "relivegym" / "breakout-news"
NEWSWIRE = ROOT / "worlds" / "relivegym" / "newswire"
POLYMARKET = ROOT / "worlds" / "relivegym" / "polymarket"
SOURCE = HERE / "fixtures" / "source"
for p in (str(NEWSWIRE), str(TASK / "envs" / "markets")):
    if p not in sys.path:
        sys.path.insert(0, p)


def load_module(name: str, path: Path):
    """Import `path` as module `name` (a fresh import each call)."""
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def build_store(source: Path, out: Path, date: str = "2026-10-15") -> Path:
    """The polymarket world's build.py on `source` into `out`; returns the sqlite file."""
    subprocess.run([sys.executable, str(POLYMARKET / "build.py"), "--source", str(source), "--out", str(out),
                    "--date", date], capture_output=True, text=True, check=True)
    return out / "polymarket.sqlite"


@pytest.fixture(scope="session")
def task_dir() -> Path:
    return TASK


@pytest.fixture(scope="session")
def store_builder():
    """build_store(source, out) -> the sqlite file: the polymarket world's build.py on a source tree."""
    return build_store


@pytest.fixture(scope="session")
def polymarket_store(tmp_path_factory) -> Path:
    """The store of the fixture source (the 8 w10 markets with their carved series), built once."""
    return build_store(SOURCE, tmp_path_factory.mktemp("polymarket"))


@pytest.fixture(scope="session")
def bnpm_grader():
    """The task's grader module (grader/grader.py), as `bnpm_grader`."""
    return load_module("bnpm_grader", TASK / "grader" / "grader.py")
