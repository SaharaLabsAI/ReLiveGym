"""The environment runtime.

    __main__.py     `python -m rgym.env <entry>`: start an environment from its env.yaml's `entry`
    runtime.py      Environment base class, request context, write handling, state endpoints, run()
    passthrough.py  HTTP and WebSocket pass-through via the gate's world egress; `python -m rgym.env.passthrough`
    signatures.py   signature matching, shared with the gate's egress guard
    streams.py      timers on virtual time and the WebSocket stream helper (server push)
    rules/generic.yaml  the generic classifier's rules, as documented data
    conformance.py  test helpers: an Environment in-process against a fake egress

`Drop` (runtime.py) is re-exported here, loaded on first use so that importing `rgym.env.signatures`
(the gate, the driver) does not load the runtime's aiohttp server.
"""
from typing import Any

__all__ = ["Drop"]


def __getattr__(name: str) -> Any:
    if name == "Drop":
        from .runtime import Drop
        return Drop
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
