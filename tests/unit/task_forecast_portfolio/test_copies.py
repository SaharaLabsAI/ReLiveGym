"""The environment's two copies of the polymarket world's files (worlds/relivegym/polymarket/README.md: a
container mounts only its own directory, so the reader and the manifest are copied byte for byte; the
loader refuses a `../` manifest path). Change the world's files, then refresh the copies; never edit a copy."""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
ENV = ROOT / "tasks" / "relivegym" / "forecast-portfolio" / "envs" / "forecasts"
POLYMARKET = ROOT / "worlds" / "relivegym" / "polymarket"
MANIFEST = "relivegym-polymarket-2026h1-v3.rgym-artifact.json"


def test_store_and_manifest_are_the_worlds_bytes():
    assert (ENV / "store.py").read_bytes() == (POLYMARKET / "store.py").read_bytes()
    assert (ENV / MANIFEST).read_bytes() == (POLYMARKET / "artifacts" / MANIFEST).read_bytes()
