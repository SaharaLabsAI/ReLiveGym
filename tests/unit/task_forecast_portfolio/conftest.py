"""The forecast portfolio task's unit tests (tasks/relivegym/forecast-portfolio): the environment runs as `python -m forecasts_env` with its directory
on PYTHONPATH, the grader as `python /grader/grader.py` in its own image, the data build as a script. The
environment directory goes on sys.path here (`store` is its byte-for-byte copy of the polymarket world's
reader, the same bytes whichever task's copy another suite puts first; its page module is `pages`, not
`templates`, because the newswire's `templates` shares one pytest sys.path); the grader is loaded by path
under the module name `fp_grader`, because `grader` is also other tasks' module name and one pytest process
imports every suite.

The fixture source tree fixtures/source/ holds six real rows of the source data's questions.jsonl (five of
the mar roster: 661700 active at the start and resolved 187 s in, 1220550 active at the start and resolved
at 07:16:21, 1395537 with its deadline 03-03 before its settlement 05-27, 1469744 arriving at 00:16:05 and
never resolved, 1486033 arriving 03-02T23:19:29 and closed after the window; and 1999720, which opens after
the window end, off the roster), their hourly series, and a cell naming the five; `polymarket_store` builds
the world's store from it once per session with the world's own build.py (the bnpm and resolution sources
empty), so the environment tests read exactly what the real store would hold for these ids.

The constants a test module needs are repeated there: pytest runs in importlib mode, so a test file cannot import
this one (pyproject.toml).

    .venv/bin/python -m pytest tests/unit/task_forecast_portfolio -q
"""
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
TASK = ROOT / "tasks" / "relivegym" / "forecast-portfolio"
POLYMARKET = ROOT / "worlds" / "relivegym" / "polymarket"
SOURCE = HERE / "fixtures" / "source"
for p in (str(TASK / "envs" / "forecasts"),):
    if p not in sys.path:
        sys.path.insert(0, p)


def load_module(name: str, path: Path):
    """Import `path` as module `name` (a fresh import each call), registered so dataclasses resolve."""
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
def polymarket_store(tmp_path_factory) -> Path:
    """The store of the fixture source (the six questions, no series), built once."""
    return build_store(SOURCE, tmp_path_factory.mktemp("polymarket"))


@pytest.fixture(scope="session")
def fp_grader():
    """The task's grader module (grader/grader.py), as `fp_grader`."""
    return load_module("fp_grader", TASK / "grader" / "grader.py")
