"""The park: model requests kept back before they go to the provider.

A pause freezes the agent's container. A model call frozen in mid-answer is dropped by the provider during a
long pause, and the CLI then retries it and pays for it twice. So the driver first turns the park on
(``POST /park {"on": true}``), waits until no model exchange is with the provider (``upstream`` is 0), and only
then freezes. Turning the park off lets the kept requests go.

The contract:

- **The park point** is in the model routes' path (``Gate._model``), after a request has been read and has
  passed the policy and budget checks, and before its begin row. Nothing of a waiting request is in the ledger
  or with the provider.
- **While the park is on,** a request that reaches the point waits there for as long as the park lasts. Nothing
  here times it out. It keeps its unit of ``model_inflight``, which its handler took before it read the body,
  so the clock sees a model call in flight.
- **Turning the park off** lets the waiting requests go in the order they arrived at the gate. Each goes on in
  a loop step of its own, in that order, and a request that reaches the point in the meantime goes after them.
- **A request that was let go stays let go,** also when the park is turned on again before it has gone on.
- **A waiting request whose task is cancelled** (its client went away, or the gate stops) leaves no trace here.
  Its handler ends it as the client abort it is: no upstream call, nothing billed.
- **``upstream``** is the number of model exchanges that have passed the point and whose ``http`` row is not
  written yet, the background usage capture of an aborted stream included. It is what a drain waits for. A
  request just let go counts from that moment, so the number never misses one that is on its way out.

- **Wall limits on a client's side** (the TLS handshake, the request's head and body, a write that waits for the
  client to read, an idle kept connection) do not run while the park is on. The driver freezes the agent's
  container while the park is on, and a frozen agent must find its connections as it left them: a request the
  freeze caught half sent is finished after the pause, not cut by the gate during it. Such a limit starts
  again, in full, when the park is turned off (``limit``, and ``respite`` for a limit kept by its own timer).

Everything runs on the event-loop thread, so nothing here needs a lock.
"""
from __future__ import annotations

import asyncio
import time
from typing import Callable


class _Limit:
    """One wall limit on a client's side of a connection: ``async with park.limit(seconds): …`` raises
    TimeoutError as ``asyncio.timeout`` does, but its time does not run while the park is on."""

    def __init__(self, park: "Park", seconds: float | None) -> None:
        self._park, self._seconds = park, seconds
        self._timeout: asyncio.Timeout | None = None

    async def __aenter__(self) -> "_Limit":
        held = self._seconds is None or self._park.on
        self._timeout = asyncio.timeout(None if held else self._seconds)
        await self._timeout.__aenter__()
        if self._seconds is not None:
            self._park._limits.add(self)
        return self

    async def __aexit__(self, et, ev, tb) -> bool | None:
        self._park._limits.discard(self)
        return await self._timeout.__aexit__(et, ev, tb)

    def turned(self, on: bool) -> None:
        """The park was turned on (the limit stops) or off (it starts again, in full)."""
        try:
            self._timeout.reschedule(None if on else asyncio.get_running_loop().time() + self._seconds)
        except RuntimeError:                    # it ran out, or its block ended, in this very loop step
            pass


class Park:
    """The gate's park: its switch, the requests waiting at it and the count of exchanges beyond it."""

    def __init__(self) -> None:
        self.on = False
        self._limits: set[_Limit] = set()       # the wall limits on clients that are running now (`limit`)
        self._off_at: float | None = None       # monotonic time of the last turn-off (`respite`)
        # each waiting request's wake-up -> its arrival number. A request leaves this map when it is let go
        # (`set`) or, if its task is cancelled, when that task next runs (`wait`): until then its wake-up is
        # here, cancelled, and it is no longer counted as parked.
        self._waiting: dict[asyncio.Future, int] = {}
        self._leaving = 0                       # let go, not yet gone on from the park point
        self._past = 0                          # past the park point, `http` row not written

    @property
    def parked(self) -> int:
        """Requests waiting at the park point now."""
        return sum(1 for fut in self._waiting if not fut.done())

    @property
    def upstream(self) -> int:
        """Model exchanges past the park point and not finished, those just let go included."""
        return self._past + self._leaving

    def state(self) -> dict:
        """The ``park`` object of ``GET /stats``: the switch and the two counts as they are now."""
        return {"on": self.on, "parked": self.parked, "upstream": self.upstream}

    def set(self, on: bool) -> dict:
        """Turn the park on or off. The answer (of ``POST /park``) is ``{"on", "parked", "upstream"}``: the new
        ``on``, and the two counts as the call found them. So turning the park off answers, as ``parked``, the
        number of requests it lets go, and as ``upstream`` the exchanges that were already beyond the point.

        Turning it off wakes the waiting requests in the order of their arrival numbers: their tasks then run
        one after the other in that order, each up to its first wait beyond the point, which is after its
        begin row and the start of its upstream request."""
        found = {"on": on, "parked": self.parked, "upstream": self.upstream}
        was, self.on = self.on, on
        if was != on:
            if not on:
                self._off_at = time.monotonic()
            for lim in list(self._limits):
                lim.turned(on)
        if was and not on:
            for fut in sorted(self._waiting, key=self._waiting.__getitem__):
                if fut.done():                  # its client left in this very loop step: its task takes it out
                    continue
                del self._waiting[fut]
                self._leaving += 1
                fut.set_result(None)
        return found

    async def wait(self, arrival: int, left: Callable[[float], None]) -> bool:
        """The park point. Returns False at once when the park is off, else waits until it is turned off and
        returns True.

        ``arrival`` orders the requests that are let go together (the gate's request count at handler entry).
        ``left(seconds)`` is called once for a request that waited, when it stops waiting, whether it was let
        go or its task was cancelled; it is never called for a request that did not wait."""
        while not self.on:
            if not self._leaving:
                return False
            # the park was just turned off and the requests it let go have not gone on yet: they go first
            await asyncio.sleep(0)
        fut = asyncio.get_running_loop().create_future()
        self._waiting[fut] = arrival
        since = time.monotonic()
        try:
            await fut
        finally:
            if fut in self._waiting:            # cancelled while it waited
                del self._waiting[fut]
            else:                               # let go (even if its task is cancelled as it leaves)
                self._leaving -= 1
            left(time.monotonic() - since)
        return True

    def limit(self, seconds: float | None) -> _Limit:
        """``async with park.limit(seconds):`` bounds something a client must do in wall time (send the rest of
        its request, read what the gate writes). TimeoutError when the block has had ``seconds`` with the park
        off, counted from its start or from the park's last turn-off, whichever is later. None: no limit."""
        return _Limit(self, seconds)

    def respite(self, seconds: float) -> float | None:
        """For a limit of ``seconds`` that is kept by a timer of its own, asked when that timer fires: None
        when the limit has really run out, else the seconds to wait before asking again (all of them while the
        park is on; what is left of them counted from the park's last turn-off)."""
        if self.on:
            return seconds
        if self._off_at is not None:
            left = seconds - (time.monotonic() - self._off_at)
            if left > 0:
                return left
        return None

    def passed(self) -> None:
        """An exchange goes on from the park point: it counts as upstream until ``done()``."""
        self._past += 1

    def done(self) -> None:
        """An exchange that had passed the point is finished (its ``http`` row is being written)."""
        self._past -= 1
