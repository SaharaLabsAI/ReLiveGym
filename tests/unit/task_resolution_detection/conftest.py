"""The resolution detection task's unit tests (tasks/relivegym/resolution-detection): the board runs as
`python -m questions_env` with its directory on PYTHONPATH (questions_env, questions_pages and the store.py copy),
the grader as `python /grader/grader.py` in its own image. The board's directory
goes on sys.path here (its module names are unique in the tree: the newswire world has a `templates.py`, so
the board's pages module is `questions_pages`); the grader is loaded by path under the module name
`rd_grader`, because `grader` is also other tasks' module name and one pytest process imports every suite.

    .venv/bin/python -m pytest tests/unit/task_resolution_detection -q

Fixtures: `fixtures/make_store.py` (a world store from questions.jsonl rows).
"""
import importlib.util
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
TASK = ROOT / "tasks" / "relivegym" / "resolution-detection"
QUESTIONS = TASK / "envs" / "questions"
FIXTURES = HERE / "fixtures"
if str(QUESTIONS) not in sys.path:
    sys.path.insert(0, str(QUESTIONS))


def load_module(name: str, path: Path):
    """Import `path` as module `name` (a fresh import each call)."""
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="session")
def task_dir() -> Path:
    return TASK


@pytest.fixture(scope="session")
def fixtures() -> Path:
    return FIXTURES


@pytest.fixture(scope="session")
def rd_grader():
    """The task's grader module (grader/grader.py), as `rd_grader`."""
    return load_module("rd_grader", TASK / "grader" / "grader.py")


@pytest.fixture(scope="session")
def make_store():
    """`write_store(path, rows)`: a polymarket world store from questions.jsonl rows (fixtures/make_store.py)."""
    return load_module("rd_make_store", FIXTURES / "make_store.py")

