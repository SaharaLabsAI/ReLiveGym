"""Start an environment from its env.yaml's `entry`: the command of every environment's container.

    python -m rgym.env venue_env:Venue          import venue_env and serve its class Venue (runtime.run)
    python -m rgym.env rgym.env.passthrough     run the module as a program, as `python -m <module>` would

The class must be an Environment (runtime.py). The environment's folder is on PYTHONPATH in its container.
"""
from __future__ import annotations

import importlib
import runpy
import sys


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    asked = args in (["-h"], ["--help"])
    if asked or len(args) != 1 or args[0].startswith("-"):      # a flag is never a module's name
        print("usage: python -m rgym.env <module>[:<Class>]", file=sys.stdout if asked else sys.stderr)
        return 0 if asked else 2
    module, _, name = args[0].partition(":")
    if not name:
        runpy.run_module(module, run_name="__main__", alter_sys=True)
        return 0
    from .runtime import Environment, run
    cls = getattr(importlib.import_module(module), name, None)
    if not (isinstance(cls, type) and issubclass(cls, Environment)):
        print(f"rgym.env: {args[0]}: {name} is not an Environment class of {module}", file=sys.stderr)
        return 2
    run(cls)
    return 0


if __name__ == "__main__":
    sys.exit(main())
