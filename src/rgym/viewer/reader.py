"""Agent readers: the one framework-specific part of the viewer.

A CLI profile exposes `READER`, an object with the methods of `Reader`. It turns that framework's session
store into items, plain dicts of the kinds in `KINDS`. The core, the API and the page work on items only.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

__all__ = ["Cursor", "Item", "SessionRef", "Reader", "KINDS", "COMMON", "validate_item"]

Cursor = Any            # opaque to the core: any JSON value (a byte offset, a row id, ...)
Item = dict


@dataclass(frozen=True)
class SessionRef:
    id: str
    start: int | None = None        # container ns, when the store gives it cheaply
    parent: str | None = None       # the parent session of a sub-agent
    location: str = ""              # reader-defined: a file, a database row id, ...


class Reader(Protocol):
    """The five methods below, and optionally `stamp(ref) -> Any`: a value that changes whenever the
    session's store does, which the index compares between polls to decide whether a read session is read
    again (in place of the size and mtime of `ref.location` as a file; a stamp of None is unknown). A
    store that is no file per session, such as a database row, provides it."""

    def sessions(self, roots: dict[str, Path]) -> list[SessionRef]:
        """Every session in the store; cheap, called on every poll. `roots` maps the profile's
        RECORD_PATHS artifact names to their paths in the current layout (a missing one is absent)."""

    def read(self, ref: SessionRef, cursor: Cursor | None) -> tuple[list[Item], Cursor]:
        """The items after `cursor` (None: from the start) and the new cursor. Reading in steps gives
        the same items as one read; a record that is not complete yet is not read."""

    def running(self, ref: SessionRef, roots: dict[str, Path]) -> list[Item]:
        """What has started and not finished (live only); may be []."""

    def raw(self, ref: SessionRef, start: int, limit: int) -> list[str]:
        """The store's own records (lines or rows, as text), from record `start`."""

    def session_of_request(self, row: dict) -> str | None:
        """The session a ledger row belongs to, when `llm.response_id` does not say."""


COMMON = ("seq", "t", "kind")
# kind -> the optional fields an item of that kind may carry; readers fill what their store has
KINDS: dict[str, tuple[str, ...]] = {
    "session": ("id", "parent", "cli", "cli_version", "source", "cwd"),
    "context": ("turn_id", "model", "effort", "approval_policy", "sandbox"),
    "instruction": ("path", "text"),
    "turn_start": ("turn_id",),
    "turn_end": ("turn_id", "duration_ms", "last_message", "aborted"),
    "prompt": ("text",),
    "message": ("text", "phase"),
    "reasoning": ("summary", "encrypted"),
    "tool_call": ("call_id", "name", "server", "input"),
    "tool_output": ("call_id", "text", "error"),
    "command": ("call_id", "argv", "cwd", "status", "exit_code", "error", "duration_ms", "output"),
    "file_change": ("call_id", "changes", "status"),
    "model_call": ("response_id", "usage", "usd", "status", "dur_wall_ms", "ledger_seq"),
    "other": ("type", "raw"),
}
_FILE_OPS = ("add", "update", "delete")
_USAGE = ("input", "cached", "cache_write", "output", "reasoning")


def validate_item(item: Any) -> list[str]:
    """Problems with one item against `KINDS` ([] when it conforms). `t_iso` is added by the core."""
    if not isinstance(item, dict):
        return ["not a dict"]
    errs: list[str] = []
    kind = item.get("kind")
    if kind not in KINDS:
        return [f"unknown kind {kind!r}"]
    if not isinstance(item.get("seq"), int) or isinstance(item.get("seq"), bool):
        errs.append("seq is not an int")
    t = item.get("t")
    if t is not None and (not isinstance(t, int) or isinstance(t, bool)):
        errs.append("t is not an int or None")
    extra = set(item) - set(COMMON) - set(KINDS[kind]) - {"t_iso"}
    if extra:
        errs.append(f"{kind}: fields not in KINDS: {sorted(extra)}")
    if kind == "file_change":
        for ch in item.get("changes") or []:
            if not isinstance(ch, dict) or not isinstance(ch.get("path"), str) or ch.get("op") not in _FILE_OPS:
                errs.append(f"file_change: bad change {ch!r:.80}")
    if kind == "model_call" and item.get("usage") is not None:
        u = item["usage"]
        if not isinstance(u, dict) or set(u) - set(_USAGE):
            errs.append(f"model_call: usage keys not in {_USAGE}")
    if kind == "reasoning" and item.get("summary") is not None and not isinstance(item["summary"], list):
        errs.append("reasoning: summary is not a list")
    if kind == "command" and item.get("argv") is not None and not isinstance(item["argv"], list):
        errs.append("command: argv is not a list")
    return errs
