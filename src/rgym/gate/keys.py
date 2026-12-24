"""Reloading the gate's keys.

The gate gets its keys once, in its container's environment. A credential can run out or be replaced during a
long pause, so the driver must be able to hand the gate new values while it runs. Keys never travel over HTTP
and never touch a disk: they go through a Unix socket in the gate's own tmpfs, which no other container
mounts: secrets stay out of every container the agent or an environment controls.

The contract:

- **The socket** is ``/run/rgym/keys.sock`` (``SOCKET``; ``RGYM_GATE_KEYS_SOCKET`` names another path, for tests),
  mode 0600, made by the gate at its start (``KeysListener``). A gate that cannot make it logs that and runs
  on without key reloads.
- **One exchange per connection.** The client sends one JSON object ``{"<VARIABLE NAME>": "<value>", ...}``
  and closes its sending side. The gate answers with one line of JSON and closes.
- **The answer** is ``{"ok": true, "updated": [names], "unknown": [names]}``: the variables whose value the gate
  replaced wherever it holds it, and the names it does not use (they change nothing). A request the gate
  refuses changes nothing at all and is answered ``{"ok": false, "error": "<code>", "detail": "<text>"}``; the
  codes are ``bad_json``, ``bad_name``, ``bad_value``, ``too_large``, ``timeout`` and ``gate_error``.
- **The checks** (``parse``) are those the gate's configuration makes on the environment: a value is a
  non-empty string with no line break. A name must look like a variable name.
- **No value is logged anywhere.** Nothing here puts a value, or any text taken from the request, into a log
  line or an exception message; error texts name a variable only once it is known to look like a name. The
  gate's ledger row (``keys_reload``) has the names the gate uses and the number of the others.
- **The command** ``python -m rgym.gate.keys`` reads the object on stdin, sends it, prints the gate's answer on
  stdout and exits 0. Any failure, a refusal by the gate included, exits 1 with one line on stderr. The driver
  runs it inside the gate's container: ``docker compose exec -T gate python -m rgym.gate.keys``.

This module needs the standard library only, so the command starts fast and imports nothing of the gate.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import socket
import stat
import sys
from typing import Any, Callable, Mapping

log = logging.getLogger("rgym.gate")

SOCKET = "/run/rgym/keys.sock"
SOCKET_ENV = "RGYM_GATE_KEYS_SOCKET"
MAX_BYTES = 1 << 20                     # one request, and one answer
READ_TIMEOUT_S = 10.0                   # the gate's wait for a request to be complete (wall)
CLIENT_TIMEOUT_S = 30.0                 # the command's wait for the gate, per socket operation (wall)
_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,254}")       # matched whole (fullmatch)


class KeysError(Exception):
    """A request that is refused: ``code`` for the answer and the log, ``detail`` for the caller. Neither ever
    holds a value."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail


def _no_repeats(pairs: list[tuple[str, Any]]) -> dict:
    """``object_pairs_hook``: a name given twice is refused, since which value would count is not defined."""
    obj: dict = {}
    for k, v in pairs:
        if k in obj:
            raise KeysError("bad_json", "a name is given twice")
        obj[k] = v
    return obj


def parse(data: bytes) -> dict[str, str]:
    """The request's ``{variable name: value}``, checked; ``KeysError`` otherwise. The error never quotes the
    input, and names a variable only once it is known to look like a name."""
    if len(data) > MAX_BYTES:
        raise KeysError("too_large", f"the input is larger than {MAX_BYTES} bytes")
    try:
        obj = json.loads(data, object_pairs_hook=_no_repeats)
    except (ValueError, RecursionError):
        raise KeysError("bad_json", "the input is not JSON") from None      # the decoder's error holds the input
    if not isinstance(obj, dict):
        raise KeysError("bad_json", "the input must be one JSON object of variable name -> value")
    for name, value in obj.items():
        if not _NAME_RE.fullmatch(name):
            raise KeysError("bad_name", "a name is not a variable name (letters, digits and _)")
        if not isinstance(value, str) or not value:
            raise KeysError("bad_value", f"{name}: the value must be a non-empty string")
        if "\r" in value or "\n" in value:
            raise KeysError("bad_value", f"{name}: the value contains a line break")
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise KeysError("bad_value", f"{name}: the value is not valid text") from None
    return obj


class KeysListener:
    """The gate's end of the keys socket. ``apply(values)`` is called with a checked request and returns the
    answer (``Gate.reload_keys``); it runs in one loop step, so a reload is applied whole or not at all."""

    def __init__(self, path: str | os.PathLike, apply: Callable[[dict[str, str]], dict]) -> None:
        self.path = os.fspath(path)
        self._apply = apply
        self._server: asyncio.AbstractServer | None = None
        self._writers: set[asyncio.StreamWriter] = set()        # open connections, closed with the listener

    async def start(self) -> bool:
        """Listen on the socket; False (and one log line) when it cannot be made."""
        try:
            try:
                if stat.S_ISSOCK(os.lstat(self.path).st_mode):
                    os.unlink(self.path)        # left by an earlier gate process: nobody listens on it
            except FileNotFoundError:
                pass
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                old = os.umask(0o177)           # the socket is 0600 from the moment it exists
                try:
                    sock.bind(self.path)
                finally:
                    os.umask(old)
                os.chmod(self.path, 0o600)
                self._server = await asyncio.start_unix_server(self._serve, sock=sock)
            except BaseException:
                sock.close()
                raise
        except OSError as e:
            log.warning("keys socket %s cannot be made (%s): the keys cannot be reloaded", self.path,
                        type(e).__name__)
            return False
        return True

    async def close(self) -> None:
        """Stop listening, drop the open connections and remove the socket. It never waits long: the gate's
        stop must reach the ledger's fsync."""
        if self._server is None:
            return
        self._server.close()
        for w in list(self._writers):
            w.close()
        try:
            await asyncio.wait_for(self._server.wait_closed(), 1.0)
        except TimeoutError:
            pass
        self._server = None
        try:
            os.unlink(self.path)
        except OSError:
            pass

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.add(writer)
        try:
            try:
                async with asyncio.timeout(READ_TIMEOUT_S):
                    data = await _read_all(reader)
                answer = self._apply(parse(data))
            except KeysError as e:
                log.warning("keys reload refused: %s", e.code)
                answer = {"ok": False, "error": e.code, "detail": e.detail}
            except TimeoutError:
                log.warning("keys reload refused: timeout")
                answer = {"ok": False, "error": "timeout", "detail": "the request was not complete in time"}
            except OSError:
                raise                           # the client went away
            except Exception as e:              # the type alone: a message could quote what was sent
                log.error("keys reload failed: %s", type(e).__name__)
                answer = {"ok": False, "error": "gate_error", "detail": type(e).__name__}
            writer.write(json.dumps(answer, separators=(",", ":")).encode() + b"\n")
            await writer.drain()
        except OSError:                         # the client went away: there is nobody to answer
            pass
        finally:
            self._writers.discard(writer)
            writer.close()


async def _read_all(reader: asyncio.StreamReader) -> bytes:
    """The request: everything up to the end of the client's sending side, at most ``MAX_BYTES``."""
    buf = bytearray()
    while chunk := await reader.read(65536):
        buf += chunk
        if len(buf) > MAX_BYTES:
            raise KeysError("too_large", f"the input is larger than {MAX_BYTES} bytes")
    return bytes(buf)


def request(path: str, values: Mapping[str, str], timeout: float = CLIENT_TIMEOUT_S) -> dict:
    """One exchange with the gate at ``path``: its answer. ``OSError`` when the socket cannot be reached or
    used, ``KeysError`` when the answer is not one."""
    buf = bytearray()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(path)
        s.sendall(json.dumps(values, separators=(",", ":")).encode())
        s.shutdown(socket.SHUT_WR)
        while chunk := s.recv(65536):
            buf += chunk
            if len(buf) > MAX_BYTES:
                raise KeysError("bad_answer", "the gate's answer is too large")
    try:
        answer = json.loads(buf)
    except (ValueError, RecursionError):
        raise KeysError("bad_answer", "the gate's answer is not JSON") from None
    if not isinstance(answer, dict):
        raise KeysError("bad_answer", "the gate's answer is not a JSON object")
    return answer


def main(argv: list[str] | None = None) -> int:
    """``python -m rgym.gate.keys``: stdin to the gate, the gate's answer to stdout; 0, or 1 with one line on
    stderr."""
    argv = sys.argv[1:] if argv is None else argv
    path = os.environ.get(SOCKET_ENV) or SOCKET

    def fail(text: str) -> int:
        print(f"rgym.gate.keys: {text}", file=sys.stderr)
        return 1

    if argv:
        return fail("no arguments are taken: one JSON object {\"<VARIABLE NAME>\": \"<value>\", ...} on stdin")
    try:
        values = parse(sys.stdin.buffer.read(MAX_BYTES + 1))
        answer = request(path, values)
    except KeysError as e:
        return fail(e.detail)
    except OSError as e:
        return fail(f"the gate's keys socket {path} cannot be used ({type(e).__name__})")
    except Exception as e:                      # the type alone: a message could quote the input
        return fail(f"failed ({type(e).__name__})")
    if answer.get("ok") is not True:
        return fail(f"the gate refused the keys ({answer.get('error')}): {answer.get('detail')}")
    print(json.dumps(answer, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
