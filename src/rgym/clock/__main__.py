"""``python -m rgym.clock``: the clock process.

Configuration is the RGYM_* variables read by ``ClockConfig.from_env``. The process is not under
the shim. It creates the page, the segment table and the wait socket in RGYM_VTIME_DIR, then
serves the control API on 0.0.0.0:7000. ``--host`` / ``--port`` exist for running it outside the stack.

With a time state in ``$RGYM_RESTORE_DIR/clock/`` (default ``/etc/rgym/restore``) the clock starts
from it (``rgym.clock.timestate``). A state that is present and unusable ends the process with
status 2 and one line on stderr, as an invalid RGYM_* variable does.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import signal
import sys

from aiohttp import web

from .control import make_app
from .service import MAX_WAIT_CONNS, ClockConfig, ClockService, ConfigError, RestoreError

FD_RESERVE = 128            # descriptors never given to wait-socket clients (control API, log, peers)


def _raise_fd_limit() -> int:
    """One descriptor per client thread: lift the soft limit towards the hard one (no further
    than 65536) and return the soft limit in force."""
    try:
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        want = 65536 if hard == resource.RLIM_INFINITY else min(hard, 65536)
        if soft == resource.RLIM_INFINITY or soft >= want:
            return 65536 if soft == resource.RLIM_INFINITY else soft
        resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
        return want
    except (ImportError, OSError, ValueError):
        return 1024


def max_wait_conns(nofile: int) -> int:
    """``min(descriptor limit - 128, 4096)``, at least 8. The reserve keeps the control API, the
    log and the peers working whatever the clients do. The constant bounds the work per event:
    every ``service()`` and ``drain_all()`` is linear in the connections (about 3 ms at 4096),
    and the descriptor limit of a container is about a million. Real use is one connection per
    thread that has made a timed wait."""
    return max(8, min(nofile - min(FD_RESERVE, nofile // 2), MAX_WAIT_CONNS))


async def run(cfg: ClockConfig, host: str, port: int) -> None:
    os.makedirs(cfg.vtime_dir, mode=0o755, exist_ok=True)
    try:
        os.chmod(cfg.vtime_dir, 0o755)             # only the clock writes here
    except OSError:
        pass
    os.makedirs(cfg.clock_log.parent, exist_ok=True)
    svc = ClockService(cfg)
    # Excess wait-socket connections are closed at accept; the shim then runs that wait on real time.
    svc.max_conns = max_wait_conns(_raise_fd_limit())
    svc.start()
    runner = web.AppRunner(make_app(svc), access_log=None, handle_signals=False, shutdown_timeout=1.0)
    await runner.setup()
    await web.TCPSite(runner, host, port, reuse_address=True).start()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    restored = "" if svc.restored is None else f" restored={svc.restored['v_realtime_iso']}"
    print(f"rgym.clock: mode={cfg.mode} provider={svc.provider.name} dir={cfg.vtime_dir} "
          f"control={host}:{port} log={cfg.clock_log}{restored}", file=sys.stderr, flush=True)
    try:
        await stop.wait()
    finally:
        await svc.stop()                           # resolves pending long polls, so the HTTP shutdown is quick
        await runner.cleanup()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m rgym.clock", description="rgym clock service")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=7000)
    args = parser.parse_args(argv)
    try:
        cfg = ClockConfig.from_env()
    except ConfigError as e:
        print(f"rgym.clock: {e}", file=sys.stderr)
        return 2
    try:
        asyncio.run(run(cfg, args.host, args.port))
    except RestoreError as e:                      # a time state that is present and unusable
        print(f"rgym.clock: {e}", file=sys.stderr)
        return 2
    except OSError as e:
        print(f"rgym.clock: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
