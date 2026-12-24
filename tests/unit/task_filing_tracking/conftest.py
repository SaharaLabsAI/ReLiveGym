"""The web filing tracking task's unit tests (tasks/relivegym/filing-tracking): the sheet runs as `python -m portfolio_env`
with its directory on PYTHONPATH (portfolio_env, portfolio_pages, nyse), the grader as `python /grader/grader.py` in its
own image. The sheet's directory and the edgar world's go on sys.path here (their module names are unique in the tree);
the grader is loaded by path under the module name `wf_grader`, because `grader` is other tasks' module name too.

    .venv/bin/python -m pytest tests/unit/task_filing_tracking -q
"""
import importlib.util
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
TASK = ROOT / "tasks" / "relivegym" / "filing-tracking"
for d in (TASK / "envs" / "portfolio", ROOT / "worlds" / "relivegym" / "edgar"):
    if str(d) not in sys.path:
        sys.path.insert(0, str(d))


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="session")
def grader():
    return load_module("wf_grader", TASK / "grader" / "grader.py")
