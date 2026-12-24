"""Connection notices to the detector.

Each accepted agent-port connection gets an id, ``conn``. The detector maps
``{conn, port, gate_port}`` to the process that owns the socket, and the offline
summaries join the gate's rows to that process through ``client.conn``.

The accept path only calls ``notify()``, which appends to a list and never waits.
One sender task posts to ``<detector_url>/conn`` as soon as a notice is queued: the
detector must find the socket while it is still open, and a short request's
connection closes within milliseconds. Notices that arrive while a post is in
flight leave together in the next one (at most BATCH_MAX). A failed batch is
dropped and counted, never retried: the detector resolves a closed socket from its
samples, and a late notice is worth little.
"""
from __future__ import annotations

import asyncio
import logging
import uuid

import aiohttp

log = logging.getLogger("rgym.gate")

BATCH_MAX = 100
POST_TIMEOUT_S = 2.0
QUEUE_MAX = 10_000                  # notices waiting while a post is slow; more are dropped and counted


def new_conn_id() -> str:
    """``c-`` and 12 hex characters."""
    return "c-" + uuid.uuid4().hex[:12]


class ConnNotifier:
    """Single sender task for connection notices. With no ``detector_url`` it is off: ``notify``
    does nothing and nothing is sent."""

    def __init__(self, detector_url: str | None) -> None:
        self._url = None if detector_url is None else detector_url.rstrip("/") + "/conn"
        self._queue: list[dict] = []
        self._ready = asyncio.Event()       # the queue is not empty
        self._task: asyncio.Task | None = None
        self._session: aiohttp.ClientSession | None = None
        self.sent = 0
        self.dropped = 0

    @property
    def enabled(self) -> bool:
        return self._url is not None

    def stats(self) -> dict:
        return {"sent": self.sent, "dropped": self.dropped}

    def start(self) -> None:
        if not self.enabled:
            return
        self._session = aiohttp.ClientSession(trust_env=False, cookie_jar=aiohttp.DummyCookieJar(),
                                              timeout=aiohttp.ClientTimeout(total=POST_TIMEOUT_S))
        self._task = asyncio.get_running_loop().create_task(self._run())

    def notify(self, conn: str, port: int | None, gate_port: int, t: int) -> None:
        """Queue one notice. Called on the accept path: it never waits."""
        if not self.enabled:
            return
        if len(self._queue) >= QUEUE_MAX:
            self.dropped += 1
            return
        self._queue.append({"conn": conn, "port": port, "gate_port": gate_port, "t": t})
        self._ready.set()

    async def _run(self) -> None:
        assert self._session is not None and self._url is not None
        while True:
            await self._ready.wait()
            batch = self._queue[:BATCH_MAX]
            del self._queue[:BATCH_MAX]
            if not self._queue:
                self._ready.clear()
            try:
                async with self._session.post(self._url, json={"conns": batch}) as r:
                    await r.read()
                    if not 200 <= r.status < 300:
                        raise aiohttp.ClientError(f"status {r.status}")
                self.sent += len(batch)
            except Exception as e:                  # the sender outlives any failure
                self.dropped += len(batch)
                log.debug("connection notices dropped (%d): %r", len(batch), e)

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        if self._session is not None:
            await self._session.close()
