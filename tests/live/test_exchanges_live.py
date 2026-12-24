"""The candle recipe against the three venues' real endpoints: the quick start's window, 2026-03-01 to 2026-03-03,
gives 6 series of 576 candles in 8 requests. It touches the network, so it runs only when asked:

    .venv/bin/python -m pytest -m live tests/live/test_exchanges_live.py
"""
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from rgym import recipe

pytestmark = pytest.mark.live

ROOT = Path(__file__).resolve().parents[2]
RECIPE = ROOT / "worlds" / "relivegym" / "exchanges" / "build" / "recipe.py"
CANDLES = "relivegym-exchanges-candles-2026h1-v2"


def test_the_quick_start_window_from_the_three_endpoints(tmp_path):
    r = recipe.load_module(RECIPE, "exchanges_recipe_live")
    window = (datetime(2026, 3, 1, tzinfo=timezone.utc), datetime(2026, 3, 3, tzinfo=timezone.utc))
    run = recipe.Run(tmp_path / "out", tmp_path / "work", [CANDLES], window, ROOT)
    r.build(run)
    meta = json.loads((tmp_path / "out" / CANDLES / "meta.json").read_text())
    assert sorted((v, s, m["rows"]) for v, by in meta["candles"].items() for s, m in by.items()) == \
        sorted((v, s, 576) for v in ("binance", "okx", "kucoin")
               for s in (("BTCUSDT", "ETHUSDT") if v == "binance" else ("BTC-USDT", "ETH-USDT")))
    assert sum(s["requests"] for s in run.report()["sources"]) == 8
