"""The popularity prediction task's unit tests (tasks/relivegym/popularity-prediction): the grader is loaded by path
under the module name `rp_grader` (`grader` is also other tasks' module name and one pytest process imports every
suite); the configs are loaded by the run loader. The truth's recipe is tested in tests/unit/recipes/test_reddit.py.

    .venv/bin/python -m pytest tests/unit/task_popularity_prediction
"""
import importlib.util
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
TASK = ROOT / "tasks" / "relivegym" / "popularity-prediction"


def load_module(name: str, path: Path):
    """Import `path` as module `name` (a fresh import each call)."""
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="session")
def rp_grader():
    """The task's grader module (grader/grader.py), as `rp_grader`."""
    return load_module("rp_grader", TASK / "grader" / "grader.py")
