"""The edgar world's unit tests (worlds/relivegym/edgar): the environment runs in-process through rgym.env.conformance on
fixtures/snapshot (two companies carved from the real snapshot by fixtures/carve.py). The world directory goes on
sys.path as the container has it (PYTHONPATH=/opt/rgym-env); its module names (edgar_env, edgar_store) are unique.

    .venv/bin/python -m pytest tests/unit/world_edgar
"""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
WORLD = ROOT / "worlds" / "relivegym" / "edgar"
SNAPSHOT = HERE / "fixtures" / "snapshot"
if str(WORLD) not in sys.path:
    sys.path.insert(0, str(WORLD))
