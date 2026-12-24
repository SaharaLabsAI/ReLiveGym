"""The price check task's unit tests (tasks/relivegym/price-check):
the desk runs as `python -m pricedesk_env` with its directory on PYTHONPATH, the grader as `python
/grader/grader.py` in its own image (the candle recipe that builds the truth is tested in
tests/unit/recipes/test_exchanges.py). The desk's directory goes on sys.path here (its module name is unique in
the tree); the grader is loaded by path under the module name `cpc_grader`, because `grader` is also other tasks' module name and one pytest process imports every suite.
The `exchanges` world is not tested here.

    .venv/bin/python -m pytest tests/unit/task_price_check
"""
import importlib.util
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
TASK = ROOT / "tasks" / "relivegym" / "price-check"
for p in (str(TASK / "envs" / "pricedesk"),):
    if p not in sys.path:
        sys.path.insert(0, p)


def load_module(name: str, path: Path):
    """Import `path` as module `name` (a fresh import each call)."""
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="session")
def cpc_grader():
    """The task's grader module (grader/grader.py), as `cpc_grader`."""
    return load_module("cpc_grader", TASK / "grader" / "grader.py")
