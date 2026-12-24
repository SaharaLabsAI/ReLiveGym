"""The recipe of the broker environment's data (web broker ops): Binance's 5-minute BTCUSDT and ETHUSDT spot candles
and the broker truth computed from them, from one run that asks Binance and no other venue.

    python worlds/relivegym/exchanges/build/binance.py --out DIR --work DIR \\
        --artifact relivegym-exchanges-binance-2026h1-v1 --artifact relivegym-broker-truth-v3 \\
        [--window 2026-04-01T00:00:00Z 2026-04-03T00:00:00Z]

`rgym data build relivegym-exchanges-binance-2026h1-v1` starts it this way (src/rgym/recipe.py describes the
interface). It is the code of the exchanges recipe beside it (recipe.py), which describes the files, the endpoint,
the window and why a build for a run that ends inside the broker's two weeks goes on to their end; this script
serves that code's two broker roles only. It needs no key and no variable.
"""
from __future__ import annotations

from pathlib import Path

from rgym import recipe

EXCHANGES = recipe.load_module(Path(__file__).resolve().with_name("recipe.py"), "rgym_exchanges_recipe")


def build(run: recipe.Run) -> None:
    EXCHANGES.build(run, serves=EXCHANGES.BROKER_ROLES)


if __name__ == "__main__":
    raise SystemExit(recipe.main(build, window=True))
