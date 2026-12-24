"""``python -m rgym.gate``.

Exit status: 0 after SIGTERM or SIGINT; 1 when the configuration is invalid; 2 when the restore directory
(``RGYM_RESTORE_DIR``, default ``/etc/rgym/restore``) holds a carry for this gate that cannot be used
(src/rgym/gate/carry.py), with one line on stderr that says why. The
keys socket is ``RGYM_GATE_KEYS_SOCKET``, default ``/run/rgym/keys.sock`` (src/rgym/gate/keys.py)."""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
import time

from rgym.clock.page import PageReader

from . import keys
from .carry import RESTORE_DIR, RESTORE_DIR_ENV, CarryError
from .proxy import Gate
from .routes import ConfigError, GateConfig, load_config

PAGE_WAIT_S = 30.0


async def _open_page(path: str) -> PageReader:
    """The clock creates the page before it turns healthy; tolerate a short race anyway."""
    deadline = time.monotonic() + PAGE_WAIT_S
    while True:
        try:
            return PageReader(path)
        except (FileNotFoundError, ValueError):
            if time.monotonic() >= deadline:
                raise
            await asyncio.sleep(0.2)


async def run(cfg: GateConfig) -> None:
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    page = await _open_page(cfg.page)
    gate = Gate(cfg, page, restore_dir=os.environ.get(RESTORE_DIR_ENV) or RESTORE_DIR,
                keys_socket=os.environ.get(keys.SOCKET_ENV) or keys.SOCKET)
    try:
        await gate.start()
        await stop.wait()
    finally:
        await gate.close()          # stop accepting, fsync the ledger
        page.close()


def main() -> int:
    logging.basicConfig(level=logging.INFO, stream=sys.stderr,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    path = os.environ.get("RGYM_GATE_CONFIG", "/etc/rgym/gate.yaml")
    try:
        cfg = load_config(path)
    except (ConfigError, OSError) as e:
        print(f"gate: invalid configuration {path}:\n{e}", file=sys.stderr)
        return 1
    try:
        asyncio.run(run(cfg))
    except CarryError as e:         # starting a fork on wrong totals is worse than not starting
        print(f"gate: unusable restore state: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
