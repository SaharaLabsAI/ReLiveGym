"""The question before a download, a recipe build or a run (src/rgym/driver/terminal.py), at a pseudo-terminal."""

import io
import os
import sys

import pytest

from rgym.driver import terminal


def typed(monkeypatch, keys: bytes) -> int:
    """A pseudo-terminal as standard input, with `keys` typed at it; its other end, for the caller to close."""
    master, slave = os.openpty()
    os.write(master, keys)
    monkeypatch.setattr(sys, "stdin", os.fdopen(slave, "r"))
    return master


@pytest.mark.parametrize("keys, answer", [(b"\x04", False),          # Ctrl-D: the end of input is no consent
                                          (b"\n", True), (b"yes\n", True), (b"n\n", False)])
def test_the_end_of_input_is_no_and_only_enter_takes_the_default(monkeypatch, keys, answer):
    master = typed(monkeypatch, keys)
    try:
        assert terminal.ask("fetch it now?") is answer
    finally:
        os.close(master)
        sys.stdin.close()


def test_nothing_is_asked_when_input_is_no_terminal(monkeypatch):
    monkeypatch.setattr(sys, "stdin", io.StringIO("y\n"))
    assert terminal.ask("build it now?") is None
