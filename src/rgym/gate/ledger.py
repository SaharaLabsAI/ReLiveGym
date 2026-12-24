"""Gate ledger v2.

- ``ledger.jsonl`` is the current UTC hour on the page clock. At the top of the
  hour it is renamed ``ledger-YYYYMMDDHH.jsonl`` and one line
  ``{file, rows, first_seq, last_seq, sha256}`` is appended to ``manifest.jsonl``.
  ``seq`` is gap-free from 1 across files and across restarts.
- Bodies: ``bodies/<sha256>``, content-addressed. `collect` packs them by hour after the run
  (src/rgym/bodypack.py); readers go through ``bodypack.read``.
- WebSocket frames: ``ws/<conn>/<YYYYMMDDHH>.jsonl.zst``, one zstd stream per
  connection and hour, flushed (as a complete zstd frame) every few seconds.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

import zstandard

from rgym.clock.page import iso

Now = Callable[[], tuple[int, int]]             # the page: () -> (vmono_ns, v_realtime_ns)
HOUR_NS = 3_600 * 1_000_000_000
DAY_NS = 24 * HOUR_NS
CURRENT = "ledger.jsonl"
MANIFEST = "manifest.jsonl"


def hour_of(v_realtime_ns: int) -> int:
    return v_realtime_ns // HOUR_NS


def hour_name(hour: int) -> str:
    return time.strftime("%Y%m%d%H", time.gmtime(hour * 3600))


def _scan(path: Path) -> dict:
    """Rows, first/last seq, latest row time and sha256 of an existing ledger file."""
    out = {"rows": 0, "first_seq": None, "last_seq": None, "max_v": None, "sha": hashlib.sha256()}
    try:
        f = open(path, "rb")
    except OSError:
        return out
    with f:
        for line in f:
            out["sha"].update(line)
            try:
                row = json.loads(line)
                seq = int(row["seq"])
            except (ValueError, KeyError, TypeError):
                continue
            out["rows"] += 1
            if out["first_seq"] is None:
                out["first_seq"] = seq
            out["last_seq"] = seq
            v = row.get("v_realtime_ns")
            if isinstance(v, int) and (out["max_v"] is None or v > out["max_v"]):
                out["max_v"] = v
    return out


def _manifest(dir_: Path) -> list[dict]:
    try:
        text = (dir_ / MANIFEST).read_text()
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


class Ledger:
    """One ``os.write`` per row on an ``O_APPEND`` descriptor; ``seq`` is gap-free from 1."""

    def __init__(self, ledger_dir: str | os.PathLike, *, now: Now, episode: str, agent: str,
                 secrets: tuple[str, ...] = ()) -> None:
        self.dir = Path(ledger_dir)
        self.bodies = self.dir / "bodies"
        self.bodies.mkdir(parents=True, exist_ok=True)
        self.ws_dir = self.dir / "ws"
        self.path = self.dir / CURRENT
        self._now = now
        self._common = {"episode": episode, "agent": agent}
        self.set_secrets(secrets)
        self._recover_manifest()
        cur = _scan(self.path)
        self._rows, self._first_seq, self._hash = cur["rows"], cur["first_seq"], cur["sha"]
        # rows are written within one hour (some carry an earlier request start): the latest names it
        self._file_hour = hour_of(cur["max_v"]) if cur["max_v"] is not None else None
        if cur["last_seq"] is not None:
            self.seq = cur["last_seq"]
        else:
            self.seq = max((int(m.get("last_seq") or 0) for m in _manifest(self.dir)), default=0)
        self._fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        self._tmp_n = 0

    # ---- rows ------------------------------------------------------------------
    def write(self, ev: str, v_realtime_ns: int | None = None, **fields: Any) -> int:
        """Append one row; ``v_realtime_ns`` defaults to the page time now. Returns its ``seq``."""
        now_v = self._now()[1]
        self.maybe_rotate(now_v)
        if v_realtime_ns is None:
            v_realtime_ns = now_v
        seq = self.seq + 1                      # committed after the write: a failed write leaves no gap
        row = {"seq": seq, "ev": ev, "t_wall_ns": time.time_ns(), "v_realtime_ns": v_realtime_ns,
               "v_realtime_iso": iso(v_realtime_ns), **self._common, **fields}
        line = json.dumps(row, separators=(",", ":"), ensure_ascii=False)
        line = self.scrub(line)
        data = line.encode("utf-8", "replace") + b"\n"
        os.write(self._fd, data)
        self.seq = seq
        self._hash.update(data)
        self._rows += 1
        if self._first_seq is None:
            self._first_seq = seq
        if self._file_hour is None:
            self._file_hour = hour_of(now_v)
        return seq

    def scrub(self, text: str) -> str:
        for s in self._secrets:                 # belt and braces: nothing written ever carries key material
            if s in text:
                text = text.replace(s, "<redacted>")
        return text

    def set_secrets(self, secrets: Iterable[str]) -> None:
        """The values that are never written: redacted in rows and frames, and a body in which one occurs is
        not stored. Called again when the gate's keys are reloaded
        (src/rgym/gate/keys.py), with the new values and the replaced
        ones. Rows, frames and the bodies begun from then on use the new set; a body sink that is already open
        keeps the set it was made with, which is the set of the exchange it belongs to. The longest value is
        redacted first, so that a value which contains another one leaves no part of itself behind."""
        self._secrets = tuple(sorted((s for s in secrets if s), key=len, reverse=True))
        self._secret_bytes = tuple(s.encode() for s in self._secrets)

    def flush(self) -> int:
        os.fsync(self._fd)
        return self.seq

    def close(self) -> None:
        if self._fd >= 0:
            try:
                os.fsync(self._fd)
            finally:
                os.close(self._fd)
                self._fd = -1

    # ---- rotation --------------------------------------------------------------
    def maybe_rotate(self, now_v: int | None = None) -> str | None:
        """Rotate when the page clock has entered a later UTC hour than the current file's rows."""
        if now_v is None:
            now_v = self._now()[1]
        if self._file_hour is None or self._rows == 0 or hour_of(now_v) <= self._file_hour:
            return None
        return self._rotate()

    def _rotate(self) -> str:
        name = f"ledger-{hour_name(self._file_hour)}.jsonl"
        n = 0
        while (self.dir / name).exists():       # only after a clock step back: never overwrite a segment
            n += 1
            name = f"ledger-{hour_name(self._file_hour)}.{n}.jsonl"
        entry = {"file": name, "rows": self._rows, "first_seq": self._first_seq, "last_seq": self.seq,
                 "sha256": self._hash.hexdigest()}
        os.fsync(self._fd)
        os.close(self._fd)
        self._fd = -1
        try:
            os.replace(self.path, self.dir / name)
            self._rows, self._first_seq, self._hash, self._file_hour = 0, None, hashlib.sha256(), None
        finally:                                # whatever failed, rows keep a descriptor to go to
            self._fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        self._append_manifest(entry)            # if this fails, the next start lists the segment (_recover_manifest)
        return name

    def _append_manifest(self, entry: dict) -> None:
        fd = os.open(self.dir / MANIFEST, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            os.write(fd, (json.dumps(entry, separators=(",", ":")) + "\n").encode())
            os.fsync(fd)
        finally:
            os.close(fd)

    def _recover_manifest(self) -> None:
        """A crash between a rename and its manifest line leaves a segment the manifest does not list."""
        listed = {m.get("file") for m in _manifest(self.dir)}
        for p in sorted(self.dir.glob("ledger-*.jsonl")):
            if p.name not in listed:
                s = _scan(p)
                self._append_manifest({"file": p.name, "rows": s["rows"], "first_seq": s["first_seq"],
                                       "last_seq": s["last_seq"], "sha256": s["sha"].hexdigest()})

    def files(self) -> list[Path]:
        """Rotated segments in manifest order, then the current file."""
        out = [self.dir / m["file"] for m in _manifest(self.dir) if isinstance(m.get("file"), str)]
        return [p for p in out if p.exists()] + [self.path]

    def iter_rows(self, contains: bytes | None = None) -> Iterator[dict]:
        """Every row, oldest first, as a stream; ``contains`` skips lines without that byte string."""
        for p in self.files():
            try:
                f = open(p, "rb")
            except OSError:
                continue
            with f:
                for line in f:
                    if contains is not None and contains not in line:
                        continue
                    try:
                        yield json.loads(line)
                    except ValueError:
                        continue

    # ---- bodies ----------------------------------------------------------------
    def sink(self, store: bool) -> "BodySink":
        self._tmp_n += 1
        return BodySink(self.bodies, f".tmp.{os.getpid()}.{self._tmp_n}", store, self._secret_bytes)

    def put(self, body: bytes, store: bool) -> str | None:
        """Hash (and store) one complete body; ``None`` for an empty one."""
        s = self.sink(store)
        s.write(body)
        return s.commit()

    # ---- frames ----------------------------------------------------------------
    def frames(self, conn: str, keep: bool) -> "FrameLog":
        return FrameLog(self.ws_dir / conn, keep, self.scrub if self._secrets else None)


class BodySink:
    """Incremental hash of a body, written to a temp file and renamed to its sha256 on commit.

    An existing target is a dedupe. A body in which a secret occurs is hashed but never stored.
    """

    def __init__(self, bodies: Path, tmp_name: str, store: bool, secrets: tuple[bytes, ...] = ()) -> None:
        self._bodies = bodies
        self._tmp = bodies / tmp_name
        self._store = store
        self._secrets = secrets
        self._keep = max((len(s) for s in secrets), default=1) - 1
        self._tail = b""
        self._hash = hashlib.sha256()
        self._f = None
        self.n = 0
        self.tainted = False
        self._done = False

    def write(self, chunk: bytes) -> None:
        if not chunk or self._done:
            return
        self.n += len(chunk)
        self._hash.update(chunk)
        if not self._store or self.tainted:
            return
        if self._secrets:
            window = self._tail + chunk
            if any(s in window for s in self._secrets):
                self.tainted = True
                self._drop()
                return
            self._tail = window[-self._keep:] if self._keep else b""
        if self._f is None:
            self._f = open(self._tmp, "wb", buffering=0)
        self._f.write(chunk)

    def _drop(self) -> None:
        if self._f is not None:
            self._f.close()
            self._f = None
            try:
                os.unlink(self._tmp)
            except OSError:
                pass

    def commit(self) -> str | None:
        """Finish; returns the hex digest, or ``None`` when no byte was written."""
        if self._done:
            return self._digest
        self._done = True
        self._digest = self._hash.hexdigest() if self.n else None
        if self._f is not None:
            self._f.close()
            self._f = None
            target = self._bodies / self._digest
            if target.exists():
                os.unlink(self._tmp)
            else:
                os.replace(self._tmp, target)
        return self._digest


class FrameLog:
    """Frames of one WebSocket connection: counts always, lines only when ``keep``.

    Lines are ``{t, dir, op, data}`` (``data`` is the text, or base64 for binary, ping and pong payloads;
    a close adds ``code``). One zstd stream per page-clock hour; ``flush`` ends a zstd frame so the file
    is always readable up to the last flush."""

    def __init__(self, dir_: Path, keep: bool, scrub: Callable[[str], str] | None = None) -> None:
        self.dir = dir_
        self.keep = keep
        self._scrub = scrub
        self._hour: int | None = None
        self._w = None
        self._dirty = False
        self.frames = {"c2s": 0, "s2c": 0}
        self.bytes = {"c2s": 0, "s2c": 0}

    def write(self, t: int, direction: str, op: str, data: Any, code: int | None = None) -> None:
        payload = data.encode("utf-8", "surrogateescape") if isinstance(data, str) else bytes(data or b"")
        if op != "close":
            self.frames[direction] += 1
            self.bytes[direction] += len(payload)
        if not self.keep:
            return
        if op == "text":
            text = data
        elif op == "close":
            text = data if isinstance(data, str) else ""
        else:
            text = base64.b64encode(payload).decode()
        row: dict[str, Any] = {"t": t, "dir": direction, "op": op, "data": text}
        if code is not None:
            row["code"] = code
        line = json.dumps(row, separators=(",", ":"), ensure_ascii=False)
        if self._scrub is not None:
            line = self._scrub(line)
        h = hour_of(t)
        if self._w is None or h != self._hour:
            self._open(h)
        self._w.write(line.encode("utf-8", "replace") + b"\n")
        self._dirty = True

    def _open(self, hour: int) -> None:
        self.close()
        self.dir.mkdir(parents=True, exist_ok=True)
        f = open(self.dir / f"{hour_name(hour)}.jsonl.zst", "ab")
        self._w = zstandard.ZstdCompressor(level=3).stream_writer(f, closefd=True)
        self._hour = hour

    def flush(self) -> None:
        if self._w is not None and self._dirty:
            self._w.flush(zstandard.FLUSH_FRAME)
            self._dirty = False

    def tick(self, now_v: int, flush: bool = True) -> None:
        """Periodic: close the file once the page clock has left its hour, else flush (when ``flush``)."""
        if self._w is None:
            return
        if hour_of(now_v) != self._hour:
            self.close()
        elif flush:
            self.flush()

    def close(self) -> None:
        if self._w is not None:
            try:
                self._w.close()                 # ends the frame and closes the file
            finally:
                self._w = None
                self._hour = None
                self._dirty = False
