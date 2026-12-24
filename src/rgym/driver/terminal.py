"""The question rgym asks at the terminal before it downloads data, runs a recipe or starts a run.

    ask(question) -> True | False | None     `[Y/n]`, read once; None when standard input is no terminal
"""

from __future__ import annotations

import sys

__all__ = ["ask"]


def ask(question: str) -> bool | None:
    """Ask `question` once at the terminal: True for Enter, `y` or `yes`; False for any other answer and for the
    end of input (Ctrl-D, or an input that closed), which is never taken for consent; None when standard input is
    no terminal, so that nothing can be asked."""
    if not sys.stdin.isatty():
        return None
    print(f"rgym: {question} [Y/n] ", end="", file=sys.stderr, flush=True)
    line = sys.stdin.readline()
    if not line:                                # the end of input: no answer, and so no
        print(file=sys.stderr, flush=True)
        return False
    return line.strip().lower() in ("", "y", "yes")
