"""Metering of environment credentials: a price per request, declared
in env.yaml, and the environment's budget for the episode.

A request is charged when it went out with a credential and the upstream accepted it: a status below 400,
or no answer after the request head was written (as model routes bill). The totals are rebuilt
from the ledger's `metered` objects when the gate starts, on top of the totals a fork carries from its parent
when the ledger starts with them (`state`, `restore`; src/rgym/gate/carry.py)."""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class EnvMeter:
    budget_usd: float | None
    requests: int = 0                         # charged requests
    spent: float = 0.0
    unpriced: int = 0                         # charged requests with no declared price

    def exhausted(self) -> bool:
        return self.budget_usd is not None and self.spent >= self.budget_usd

    def charge(self, usd: float | None) -> float:
        self.requests += 1
        if usd is None:
            self.unpriced += 1
        else:
            self.spent += usd
        return self.spent

    def replay(self, metered: dict) -> None:
        """Fold one ledger row's ``metered`` object into the totals (a restarted gate)."""
        if metered.get("charged"):
            usd = metered.get("usd")
            self.charge(usd if isinstance(usd, (int, float)) and not isinstance(usd, bool) else None)

    def state(self) -> dict:
        """The counters as a fork carries them: what ``restore`` needs to go on from here (the budget is the
        new gate's own). ``usd`` is the exact sum, not the rounded one of ``stats``."""
        return {"requests": self.requests, "usd": self.spent, "unpriced": self.unpriced}

    def restore(self, state: dict) -> None:
        """Start from a carried ``state()`` (a checked one: ``carry.check_meters``); ``replay`` then folds
        later rows in."""
        self.requests, self.spent, self.unpriced = state["requests"], float(state["usd"]), state["unpriced"]

    def stats(self) -> dict:
        return {"requests": self.requests, "usd": None if self.unpriced else round(self.spent, 6),
                "budget_usd": self.budget_usd}
