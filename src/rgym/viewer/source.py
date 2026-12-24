"""Reading the record.

`JsonlTail` is the line follower, offered to agent readers: only complete lines are
read, so a line still being written waits for its newline, and the cursor is a byte offset. A `.zst`
file is read whole (a cold, finished file), with the offset counted in decompressed bytes.

The core's side:
- `Layout`: where each stream is, in the `artifacts` or the `volumes` layout, from src/rgym/record.py, and
  `Layout.run_rel`, a path as the parts protocol names it (relative to the run directory);
- `Tail`: `tail -F` of one file: complete lines with their offsets; on an inode change the open file is
  read to its end, then the new one from 0;
- `LedgerTail`, `ClockTail`, `HourlyTail`: the file sets of the record, followed; ledger and clock rows are
  de-duplicated by `seq` (`SeqSet`);
- `walk_under`, `open_under`, `clean_rel`: the path guards. Below a layout's base, every path
  component is opened with O_NOFOLLOW: the agent controls what is under its workspace and home.
"""
from __future__ import annotations

import errno
import json
import os
import re
import stat
from pathlib import Path, PurePosixPath
from typing import Iterator

from rgym import record
from rgym.manifest import JOURNAL_ROOTS

__all__ = ["JsonlTail", "Layout", "Tail", "SeqSet", "LedgerTail", "ClockTail", "HourlyTail", "PathRefused",
           "clean_rel", "walk_under", "open_under", "read_under", "read_json", "ended"]

MAX_READ = 64 << 20         # bytes per read() call; the rest comes on the next call
CHUNK = 1 << 20


class JsonlTail:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.compressed = self.path.suffix == ".zst"

    def _data(self, offset: int, limit: int) -> bytes:
        if self.compressed:
            import zstandard
            with open(self.path, "rb") as f:
                return zstandard.ZstdDecompressor().stream_reader(f).read()[offset:offset + limit]
        with open(self.path, "rb") as f:
            f.seek(offset)
            return f.read(limit)

    def read(self, offset: int = 0) -> tuple[list[str], int]:
        """The complete lines after byte `offset` (newline stripped, UTF-8 with replacement) and the
        offset after the last of them. A missing file reads as nothing."""
        try:
            data = self._data(offset, MAX_READ)
        except FileNotFoundError:
            return [], offset
        end = data.rfind(b"\n")
        if end < 0:
            return [], offset
        chunk = data[:end + 1]
        return [b.decode("utf-8", "replace") for b in chunk.split(b"\n")[:-1]], offset + len(chunk)

    def lines(self, start: int = 0, limit: int = 500) -> list[str]:
        """Complete lines `start` .. `start + limit - 1` (0-based), for raw views."""
        out: list[str] = []
        offset, n = 0, 0
        while len(out) < limit:
            batch, nxt = self.read(offset)
            if not batch:
                break
            for line in batch:
                if n >= start:
                    out.append(line)
                    if len(out) >= limit:
                        break
                n += 1
            offset = nxt
        return out


# ------------------------------------------------------------------ guards

class PathRefused(ValueError):
    """A path guard (the API answers 403)."""


def clean_rel(path: str) -> PurePosixPath:
    """A relative, normalized path with no `..`, `.` or empty component, or PathRefused."""
    if not path or "\0" in path or path.startswith("/") or "\\" in path:
        raise PathRefused(f"not a relative path: {path!r:.200}")
    parts = path.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise PathRefused(f"not a normalized path: {path!r:.200}")
    return PurePosixPath(*parts)


def _open_at(name: str, flags: int, dir_fd: int) -> int:
    """os.open with O_NOFOLLOW; a symlink is ELOOP on every platform (macOS says ENOTDIR with O_DIRECTORY)."""
    try:
        return os.open(name, flags | os.O_NOFOLLOW, dir_fd=dir_fd)
    except OSError as e:
        if e.errno != errno.ELOOP:
            try:
                if stat.S_ISLNK(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode):
                    raise OSError(errno.ELOOP, f"{name}: a symlink") from None
            except FileNotFoundError:
                pass
        raise


def walk_under(base: Path, rel: PurePosixPath | str) -> tuple[int, str]:
    """(fd of the parent directory, last component) of `base/rel`, every directory below `base`
    opened with O_NOFOLLOW. The caller closes the fd. OSError on the way: ELOOP for a symlink."""
    parts = PurePosixPath(rel).parts
    fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for p in parts[:-1]:
            nxt = _open_at(p, os.O_RDONLY | os.O_DIRECTORY, fd)
            os.close(fd)
            fd = nxt
    except BaseException:
        os.close(fd)
        raise
    return fd, parts[-1] if parts else "."


def open_under(base: Path, rel: PurePosixPath | str, flags: int = os.O_RDONLY) -> int:
    """An fd of the regular file `base/rel`, no component below `base` followed if it is a symlink."""
    parent, name = walk_under(base, rel)
    try:
        return _open_at(name, flags | os.O_NONBLOCK, parent)
    finally:
        os.close(parent)


def read_under(base: Path, rel: PurePosixPath | str, limit: int) -> tuple[bytes, int]:
    """(at most `limit` bytes, file size) of the regular file `base/rel`; OSError otherwise."""
    fd = open_under(base, rel)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise IsADirectoryError(f"{rel}: not a regular file")
        out, off = [], 0
        while off < limit:
            b = os.pread(fd, min(CHUNK, limit - off), off)
            if not b:
                break
            out.append(b)
            off += len(b)
        return b"".join(out), st.st_size
    finally:
        os.close(fd)


def read_json(path: Path) -> dict | list | None:
    """A JSON file of the run directory, or None when it is missing or torn."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def ended(run: Path) -> bool:
    """`end.json` exists and names the artifacts, which then win over the volumes (its path string is not used:
    run dirs move)."""
    end = read_json(Path(run) / "end.json")
    return isinstance(end, dict) and bool(end.get("artifacts"))


# ------------------------------------------------------------------ layouts

class Layout:
    """Where the record is: `artifacts` (`<run>/artifacts/<artifact>`) or `volumes`
    (`<vol_root>/<volume>/<sub>`). Both see the run directory."""

    def __init__(self, run: Path, volumes: Path | None, profile: str | None):
        self.run = Path(run)
        self.volumes = Path(volumes) if volumes is not None else None
        self.kind = "volumes" if volumes is not None else "artifacts"
        self.profile = profile if profile not in (None, "none") else None
        self.streams = {s.name: s for s in record.streams(self.profile)}

    def path(self, name: str) -> Path:
        return record.resolve(self.streams[name], self.run, self.volumes)

    def base(self, name: str) -> Path:
        """The trusted directory a stream's paths are opened under: its volume, or artifacts/."""
        s = self.streams[name]
        if self.volumes is None or s.volume is None:
            return self.run / "artifacts"
        return self.volumes / s.volume

    def rel(self, name: str, *more: str) -> PurePosixPath:
        """The path of `name` (and `more` below it) relative to `base(name)`."""
        return PurePosixPath(os.path.relpath(self.path(name), self.base(name)), *more)

    def present(self, name: str) -> bool:
        return self.path(name).exists()

    def run_rel(self, path: Path | str) -> str:
        """`path` relative to the run directory, as a POSIX path (what the parts protocol asks for)."""
        return Path(os.path.relpath(path, self.run)).as_posix()

    def roots(self) -> dict[str, Path]:
        """The profile's streams that exist, for its reader."""
        return {s.artifact: self.path(s.name) for s in self.streams.values()
                if s.owner != "harness" and self.path(s.name).exists()}

    def live_root(self, journal_root: str) -> tuple[Path, PurePosixPath] | None:
        """(base, rel) of a journal root's live tree (workspace, home, cron), volumes layout only."""
        if self.volumes is None or journal_root not in JOURNAL_ROOTS:
            return None
        volume, sub = record.volume_of(JOURNAL_ROOTS[journal_root], "main")
        if volume is None:
            return None
        return self.volumes / volume, PurePosixPath(sub)


# ------------------------------------------------------------------ following

class Tail:
    """`tail -F` of one file: complete lines with their byte offsets. The file stays open; when the path
    names another inode, the open file is read to its end, then the new file from 0. `base`: the
    trusted directory under which every component is opened with O_NOFOLLOW."""

    def __init__(self, path: Path, base: Path | None = None):
        self.path = Path(path)
        self.base = Path(base) if base is not None else self.path.parent
        self.rel = PurePosixPath(os.path.relpath(self.path, self.base))
        self.fd: int | None = None
        self.ino: tuple[int, int] | None = None
        self.offset = 0

    def _open(self) -> bool:
        try:
            self.fd = open_under(self.base, self.rel)
        except OSError:
            return False
        st = os.fstat(self.fd)
        self.ino, self.offset = (st.st_dev, st.st_ino), 0
        return True

    def _drain(self) -> Iterator[tuple[int, bytes]]:
        buf, start = b"", self.offset
        while True:
            b = os.pread(self.fd, CHUNK, start + len(buf))
            if not b:
                return
            buf += b
            end = buf.rfind(b"\n")
            if end < 0:
                continue
            pos = 0
            while pos <= end:
                nl = buf.index(b"\n", pos)
                yield start + pos, buf[pos:nl]
                pos = nl + 1
            start += end + 1
            buf = buf[end + 1:]
            self.offset = start

    def poll(self) -> Iterator[tuple[int, bytes]]:
        """(offset, line) of the complete lines written since the last poll. Consume it whole."""
        if self.fd is None and not self._open():
            return
        yield from self._drain()
        try:
            st = os.stat(self.path, follow_symlinks=False)
            now = (st.st_dev, st.st_ino)
        except OSError:
            now = None
        if now != self.ino:
            yield from self._drain()            # the rotated file is complete
            self.close()
            if now is not None and self._open():
                yield from self._drain()

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def _rows(lines: Iterator[tuple[int, bytes]]) -> Iterator[tuple[int, dict]]:
    for off, line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            yield off, row


class SeqSet:
    """The seqs seen of a gap-free sequence: the highest, and the ranges below it not seen yet."""

    def __init__(self):
        self.top = 0
        self.holes: list[tuple[int, int]] = []          # [a, b)

    def add(self, seq: int) -> bool:
        """True the first time `seq` is added."""
        if seq > self.top:
            if seq > self.top + 1:
                self.holes.append((self.top + 1, seq))
            self.top = seq
            return True
        for i, (a, b) in enumerate(self.holes):
            if a <= seq < b:
                self.holes[i:i + 1] = [r for r in ((a, seq), (seq + 1, b)) if r[0] < r[1]]
                return True
        return False

    def covers(self, first: int, last: int) -> bool:
        return last <= self.top and not any(a <= last and first < b for a, b in self.holes)


class LedgerTail:
    """The ledger: the files in `manifest.jsonl` order, then `ledger.jsonl`, followed. Yields
    (file name, offset, row); a rotation is read through the open file and the manifest both, and the
    rows are de-duplicated by `seq`."""

    def __init__(self, base: Path, rel: PurePosixPath):
        self.base, self.rel = base, rel
        self.manifest = Tail(base / rel / "manifest.jsonl", base)
        self.current = Tail(base / rel / "ledger.jsonl", base)
        self.seen = SeqSet()
        self.entries: list[dict] = []           # manifest rows, in order

    def poll(self) -> Iterator[tuple[str, int, dict]]:
        for _, entry in _rows(self.manifest.poll()):
            name = entry.get("file")
            if not isinstance(name, str) or "/" in name:
                continue
            self.entries.append(entry)
            first, last = entry.get("first_seq"), entry.get("last_seq")
            if isinstance(first, int) and isinstance(last, int) and self.seen.covers(first, last):
                continue
            seg = Tail(self.base / self.rel / name, self.base)
            for off, row in _rows(seg.poll()):
                if isinstance(row.get("seq"), int) and self.seen.add(row["seq"]):
                    yield name, off, row
            seg.close()
        for off, row in _rows(self.current.poll()):
            if isinstance(row.get("seq"), int) and self.seen.add(row["seq"]):
                yield "ledger.jsonl", off, row

    def file_of(self, seq: int, name: str) -> str:
        """Where row `seq`, read from `name`, is now: a row read from ledger.jsonl may have rotated."""
        if name != "ledger.jsonl":
            return name
        for e in self.entries:
            if isinstance(e.get("first_seq"), int) and e["first_seq"] <= seq <= (e.get("last_seq") or -1):
                return e["file"]
        return name

    def close(self) -> None:
        self.manifest.close()
        self.current.close()


class ClockTail:
    """The clock log: the rotated `clock.jsonl.<n>`, then `clock.jsonl`, followed; rows
    de-duplicated by `seq`. The clock numbers rotated files in rotation order (src/rgym/clock/service.py
    `ClockLog.rotate`), so `.1` is the oldest."""

    def __init__(self, base: Path, rel: PurePosixPath):
        self.base, self.dir = base, base / rel
        self.current = Tail(self.dir / "clock.jsonl", base)
        self.done: set[str] = set()
        self.seen = SeqSet()

    def poll(self) -> Iterator[dict]:
        try:
            names = os.listdir(self.dir)
        except OSError:
            names = []
        rotated = sorted((int(n.rsplit(".", 1)[1]), n) for n in names
                         if re.fullmatch(r"clock\.jsonl\.\d+", n) and n not in self.done)
        for _, n in rotated:
            seg = Tail(self.dir / n, self.base)
            for _, row in _rows(seg.poll()):
                if not isinstance(row.get("seq"), int) or self.seen.add(row["seq"]):
                    yield row
            seg.close()
            self.done.add(n)
        for _, row in _rows(self.current.poll()):
            if not isinstance(row.get("seq"), int) or self.seen.add(row["seq"]):
                yield row

    def close(self) -> None:
        self.current.close()


class HourlyTail:
    """`<prefix>-<YYYYMMDDHH>.jsonl` files of a detector directory, by name. The newest two are
    followed; an older one is read to its end once more when it drops out."""

    KEEP = 2

    def __init__(self, base: Path, rel: PurePosixPath, prefix: str):
        self.base, self.dir = base, base / rel
        self.pattern = re.compile(re.escape(prefix) + r"-\d{10}\.jsonl")
        self.tails: dict[str, Tail] = {}
        self.done: set[str] = set()

    def poll(self) -> Iterator[dict]:
        try:
            names = sorted(n for n in os.listdir(self.dir) if self.pattern.fullmatch(n))
        except OSError:
            return
        live = set(names[-self.KEEP:])
        for n in names:
            if n in self.done:
                continue
            t = self.tails.get(n) or self.tails.setdefault(n, Tail(self.dir / n, self.base))
            for _, row in _rows(t.poll()):
                yield row
            if n not in live:
                t.close()
                del self.tails[n]
                self.done.add(n)

    def close(self) -> None:
        for t in self.tails.values():
            t.close()
