"""The archive of the agent's volumes: manifests, the blob store and the restore, which pause, continue and
fork use.

Pure Python and synchronous, with no aiohttp: the detector's scan (``TreeScan``, run in a
worker thread of the detector), the driver (``save_manifest``, ``BlobStore``, ``PackWriter``,
``parse_frames``) and the restore helper (``restore``) share this one module, so the scanner and
the restore agree on every field by construction.

Contract:

- **A manifest** is JSON lines (``ensure_ascii`` on, names decoded with ``os.fsdecode``, so a name
  that is not UTF-8 travels as lone surrogates and comes back with ``os.fsencode``). First line
  ``{"v": 1, "id", "t", "roots": {name: path}}``; one line per entry; last line ``{"end": true,
  "entries", "files", "bytes", "hashed_files", "hashed_bytes", "dur_ms"}``. An entry is ``r``
  (root name), ``p`` (path below the root, ``"."`` for the root), ``k`` (``d`` directory, ``f``
  regular file, ``l`` symbolic link, ``o`` anything else: listed, never stored), ``m`` (the
  permission and special bits), ``u``, ``g``, ``mt`` (the real modification time in ns), and for a
  file ``s``, ``h`` (sha256 of the content) and, above ``piece_file_min`` bytes, ``c`` (the sha256
  of each consecutive ``piece``-byte piece); ``l`` (a link's target); ``n`` (a hard-link group's
  name, for a file with more than one link: ``"<root>:<path of its first member>"``); ``err`` (an
  entry that could not be read: the errno name; a file with ``err`` has no ``h``). Within a root
  the entries are in byte order of the encoded path, so a directory precedes what it holds.
- **A blob** is one content: a small file's whole content, or one piece of a large file. Empty
  content needs no blob. A large file's whole ``h`` is for verification only.
- **The pack layout.** A checkpoint's new blobs are ``<checkpoint>/volumes/blobs.pack``
  (independent zstd frames, level 3, one per blob) and ``blobs.idx.jsonl`` beside it, one line
  ``{"h", "o", "cl", "l"}`` per blob (hash, offset, compressed length, length). A store is a list
  of ``checkpoints/`` folders, this episode's first, then its lineage's; a blob is stored once per
  store.
- **The blob stream** of ``POST /volumes/blobs``: per hash, the 32 raw digest bytes, the length as
  8 bytes big-endian, the content; length ``NO_SOURCE`` (2^64-1) with no content when the detector
  has no source.
- **The stat cache** (``<RGYM_DETECTOR_DIR>/volumes/index.jsonl``): one line per regular file
  ``{"r", "p", "s", "mt", "ct", "i", "h", "c"?}`` (size, modification and change time in ns,
  inode). A file whose size, both times and inode match is not read again.
- **Restore** recreates every entry with its owner (``lchown``), mode and modification time (the
  access time set to the same), never following a symbolic link; directories get their owner,
  mode and time last, deepest first, because writing into a directory moves its time.
"""

from __future__ import annotations

import errno as _errno
import hashlib
import io
import json
import os
import re
import stat
import time
from pathlib import Path
from typing import BinaryIO, Callable, Iterable, Iterator, Mapping, Sequence

PIECE = 8 << 20                    # a large file's piece
PIECE_FILE_MIN = 64 << 20          # files above this size are stored as pieces
NO_SOURCE = (1 << 64) - 1          # the frame length that says "no source for this hash"
MAX_HASHES = 2000                  # hashes per POST /volumes/blobs
VERSION = 1
LEVEL = 3
INDEX = "blobs.idx.jsonl"
PACK = "blobs.pack"
_READ = 1 << 20
_HEX = re.compile(r"^[0-9a-f]{64}$")
_EMPTY = hashlib.sha256(b"").hexdigest()


class SnapError(Exception):
    pass


def _zstd():
    """zstandard, imported on first use: the detector's scan and blob stream never compress, so
    its process does not load it."""
    import zstandard
    return zstandard


def dumps(obj) -> str:
    """One manifest or index line (no newline): compact, ``ensure_ascii`` on, so a name decoded
    with surrogates survives."""
    return json.dumps(obj, separators=(",", ":"))


def errname(e: OSError) -> str:
    """The errno name of an error (``EACCES``), or its type's name when it has no errno."""
    return _errno.errorcode.get(e.errno or 0) or type(e).__name__


def is_hash(h) -> bool:
    return isinstance(h, str) and bool(_HEX.match(h))


# --------------------------------------------------------------------------
# manifests
# --------------------------------------------------------------------------
def _lines(path: Path | str) -> Iterator[bytes]:
    path = str(path)
    with open(path, "rb") as fh:
        if path.endswith(".zst"):
            with io.BufferedReader(_zstd().ZstdDecompressor().stream_reader(fh), _READ) as r:
                yield from r
        else:
            yield from fh


def read_manifest(path: Path | str) -> Iterator[dict]:
    """Every line of a manifest (``manifest.jsonl.zst`` or plain ``.jsonl``), the first and the
    last included. SnapError on a line that is not a JSON object."""
    for n, line in enumerate(_lines(path), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError as e:
            raise SnapError(f"{path}: line {n}: {e}") from None
        if not isinstance(row, dict):
            raise SnapError(f"{path}: line {n}: not a JSON object")
        yield row


def blob_hashes(entry: dict) -> list[str]:
    """The blobs one entry needs: a file's pieces, or its whole content; none for anything else,
    for an empty file and for an entry with ``err``."""
    if entry.get("k") != "f" or "err" in entry or not entry.get("s"):
        return []
    return list(entry["c"]) if entry.get("c") else [entry["h"]]


def save_manifest(chunks: Iterable[bytes], path: Path | str) -> tuple[dict, dict]:
    """Write the NDJSON body of ``POST /volumes/scan`` (any chunking) to ``path`` as zstd, through
    a temporary file renamed at the end. Returns (first line, last line). SnapError, and nothing
    at ``path``, when the body has no ``v: 1`` first line or no ``end`` last line (incomplete)."""
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    first = last = None
    rest = b""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(tmp, "wb") as fh:
            with _zstd().ZstdCompressor(level=LEVEL).stream_writer(fh, closefd=False) as w:
                def line(raw: bytes) -> None:
                    nonlocal first, last
                    if not raw.strip():
                        return
                    try:
                        row = json.loads(raw)
                    except ValueError as e:
                        raise SnapError(f"scan body: a line is not JSON: {e}") from None
                    if first is None:
                        if not isinstance(row, dict) or row.get("v") != VERSION:
                            raise SnapError("scan body: the first line is not a v1 header")
                        first = row
                    elif last is not None:
                        raise SnapError("scan body: a line after the end line")
                    elif isinstance(row, dict) and row.get("end") is True:
                        last = row
                    w.write(raw if raw.endswith(b"\n") else raw + b"\n")
                for chunk in chunks:
                    rest += chunk
                    *full, rest = rest.split(b"\n")
                    for raw in full:
                        line(raw + b"\n")
                if rest:
                    line(rest)
            fh.flush()
            os.fsync(fh.fileno())
        if first is None or last is None:
            raise SnapError("scan body: incomplete (no end line)")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()
    return first, last


# --------------------------------------------------------------------------
# the stat cache
# --------------------------------------------------------------------------
def load_index(path: Path | str) -> dict[tuple[str, str], dict]:
    """``{(root, path): row}`` of a stat cache file. SnapError on a line that is not a cache row."""
    out: dict[tuple[str, str], dict] = {}
    with open(path, "rb") as fh:
        for n, line in enumerate(fh, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                ok = (isinstance(row, dict) and isinstance(row.get("r"), str) and isinstance(row.get("p"), str)
                      and all(isinstance(row.get(k), int) and not isinstance(row.get(k), bool)
                              for k in ("s", "mt", "ct", "i"))
                      and is_hash(row.get("h"))
                      and (row.get("c") is None or (isinstance(row["c"], list) and all(map(is_hash, row["c"])))))
            except ValueError:
                ok = False
            if not ok:
                raise SnapError(f"{path}: line {n}: not a stat cache row")
            out[(row["r"], row["p"])] = row
    return out


def write_index(path: Path | str, rows: Iterable[dict]) -> None:
    """Replace the stat cache file atomically (temporary file, fsync, rename)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="ascii") as fh:
        for row in rows:
            fh.write(dumps(row) + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def _index_row(r: str, p: str, st: os.stat_result, h: str, c: list[str] | None) -> dict:
    row = {"r": r, "p": p, "s": st.st_size, "mt": st.st_mtime_ns, "ct": st.st_ctime_ns, "i": st.st_ino, "h": h}
    if c:
        row["c"] = c
    return row


# --------------------------------------------------------------------------
# scanning (the detector's side)
# --------------------------------------------------------------------------
class _Changed(OSError):
    """A path that was a regular file at lstat and is something else at open (real mode)."""

    def __init__(self):
        super().__init__(_errno.ESTALE, "changed while scanned")


def hash_file(path: bytes, *, piece: int = PIECE, piece_file_min: int = PIECE_FILE_MIN,
              expect: os.stat_result | None = None) -> tuple[int, str, list[str] | None, os.stat_result, bool]:
    """Read a regular file once, never through a symbolic link: (bytes read, sha256, piece hashes
    or None, the fstat taken before reading, stable). ``stable`` is False when the file changed
    while it was read (real mode); such a result is reported but never cached."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or (expect is not None and st.st_ino != expect.st_ino):
            raise _Changed()
        pieces_wanted = st.st_size > piece_file_min
        while True:
            os.lseek(fd, 0, os.SEEK_SET)
            whole, pieces, cur, in_piece, n = hashlib.sha256(), [], hashlib.sha256(), 0, 0
            while True:
                b = os.read(fd, _READ)
                if not b:
                    break
                whole.update(b)
                n += len(b)
                if pieces_wanted:
                    view = memoryview(b)
                    while view:
                        take = min(len(view), piece - in_piece)
                        cur.update(view[:take])
                        in_piece += take
                        view = view[take:]
                        if in_piece == piece:
                            pieces.append(cur.hexdigest())
                            cur, in_piece = hashlib.sha256(), 0
            if n > piece_file_min and not pieces_wanted:
                pieces_wanted = True          # it grew past the threshold while read: once more
                continue
            break
        if pieces_wanted and in_piece:
            pieces.append(cur.hexdigest())
        after = os.fstat(fd)
    finally:
        os.close(fd)
    stable = (n == st.st_size and after.st_size == st.st_size and after.st_mtime_ns == st.st_mtime_ns
              and after.st_ctime_ns == st.st_ctime_ns)
    return n, whole.hexdigest(), (pieces if n > piece_file_min else None), st, stable


class TreeScan:
    """One scan of the roots ``{name: path}`` (in their order). ``entries()`` yields the manifest's
    entry lines as it walks; afterwards ``sources`` maps each blob hash to ``(file path, offset,
    length)``, ``index`` holds the new stat cache rows and ``stats`` the counts of the end line.

    ``cache`` is the stat cache of the previous scan (``{(root, path): row}``); ``piece`` and
    ``piece_file_min`` are parameters so tests stay small. ``hasher`` replaces ``hash_file``
    as the reader (tests count the reads)."""

    def __init__(self, roots: Mapping[str, str | Path], *, cache: Mapping[tuple[str, str], dict] | None = None,
                 piece: int = PIECE, piece_file_min: int = PIECE_FILE_MIN,
                 hasher: Callable[..., tuple] | None = None):
        self.roots = {n: os.fsencode(str(p)) for n, p in roots.items()}
        self.cache = cache or {}
        self.piece = piece
        self.piece_file_min = piece_file_min
        self._hash = hasher or hash_file
        self.sources: dict[str, tuple[bytes, int, int]] = {}
        self.index: list[dict] = []
        self.stats = {"entries": 0, "files": 0, "bytes": 0, "hashed_files": 0, "hashed_bytes": 0}
        self._groups: dict[tuple[int, int], tuple[str, dict]] = {}   # (dev, ino) -> group name, file fields
        self._t0 = time.monotonic()

    def end_line(self) -> dict:
        return {"end": True, **self.stats, "dur_ms": round((time.monotonic() - self._t0) * 1000, 1)}

    # ---- the walk ------------------------------------------------------------------
    def entries(self) -> Iterator[dict]:
        for name, top in self.roots.items():
            yield from self._root(name, top)

    def _root(self, name: str, top: bytes) -> Iterator[dict]:
        try:
            st = os.lstat(top)
        except OSError as e:
            yield self._count({"r": name, "p": ".", "k": "o", "err": errname(e)})
            return
        entry, children = self._entry(name, b".", top, st)
        yield self._count(entry)
        stack = [iter(children)] if children is not None else []
        while stack:
            item = next(stack[-1], None)
            if item is None:
                stack.pop()
                continue
            _, kind, rel, full, st, slot = item
            if kind == "sub":                         # the subtree of a directory listed earlier
                if slot[0] is not None:
                    stack.append(iter(slot[0]))
                    slot[0] = None
                continue
            entry, children = self._entry(name, rel, full, st)
            yield self._count(entry)
            if slot is not None:
                slot[0] = children

    def _count(self, entry: dict) -> dict:
        self.stats["entries"] += 1
        return entry

    @staticmethod
    def _list(rel: bytes, full: bytes) -> list:
        """A directory's children as sort items ``(key, kind, rel, full, lstat, slot)``: each child
        at its name, and a directory's subtree at its name plus ``/``, so the walk comes out in
        byte order of the encoded full path (``a``, ``a-b``, ``a/x``). A directory's own item and
        its subtree item share ``slot``, which receives the children when the directory's entry
        is made (an unreadable directory leaves it empty)."""
        items = []
        with os.scandir(full) as it:
            for de in it:
                child_rel = de.name if rel == b"." else rel + b"/" + de.name
                child_full = full + b"/" + de.name
                try:
                    st = os.lstat(child_full)
                except FileNotFoundError:             # removed since the listing (real mode): not there
                    continue
                if stat.S_ISDIR(st.st_mode):
                    slot = [None]
                    items.append((de.name, "self", child_rel, child_full, st, slot))
                    items.append((de.name + b"/", "sub", child_rel, child_full, st, slot))
                else:
                    items.append((de.name, "self", child_rel, child_full, st, None))
        items.sort(key=lambda x: x[0])
        return items

    def _entry(self, name: str, rel: bytes, full: bytes, st: os.stat_result) -> tuple[dict, list | None]:
        """One entry line, and for a readable directory its sorted children."""
        mode = st.st_mode
        k = "d" if stat.S_ISDIR(mode) else "f" if stat.S_ISREG(mode) else "l" if stat.S_ISLNK(mode) else "o"
        e = {"r": name, "p": os.fsdecode(rel), "k": k, "m": stat.S_IMODE(mode), "u": st.st_uid, "g": st.st_gid,
             "mt": st.st_mtime_ns}
        children = None
        try:
            if k == "d":
                children = self._list(rel, full)
            elif k == "l":
                e["l"] = os.fsdecode(os.readlink(full))
            elif k == "f":
                self._file(e, name, full, st)
        except OSError as ex:
            e["err"] = errname(ex)
            children = None
        return e, children

    def _file(self, e: dict, name: str, full: bytes, st: os.stat_result) -> None:
        self.stats["files"] += 1
        key = (st.st_dev, st.st_ino)
        if st.st_nlink > 1 and key in self._groups:       # a later member of a hard-link group
            group, fields = self._groups[key]
            e.update(fields)
            e["n"] = group
            self.stats["bytes"] += fields["s"]
            return
        row = self.cache.get((name, e["p"]))
        if (row is not None and row["s"] == st.st_size and row["mt"] == st.st_mtime_ns
                and row["ct"] == st.st_ctime_ns and row["i"] == st.st_ino
                and bool(row.get("c")) == (st.st_size > self.piece_file_min)):
            n, h, c, stable = row["s"], row["h"], row.get("c"), True
        else:
            n, h, c, st2, stable = self._hash(full, piece=self.piece, piece_file_min=self.piece_file_min,
                                              expect=st)
            self.stats["hashed_files"] += 1
            self.stats["hashed_bytes"] += n
            if (st2.st_size, st2.st_mtime_ns, st2.st_ctime_ns) != (st.st_size, st.st_mtime_ns, st.st_ctime_ns):
                stable = False                        # changed between lstat and open (real mode)
        fields = {"s": n, "h": h}
        if c:
            fields["c"] = c
        e.update(fields)
        self.stats["bytes"] += n
        if stable:
            self.index.append(_index_row(name, e["p"], st, h, c))
        if c:
            for i, ph in enumerate(c):
                off = i * self.piece
                self.sources.setdefault(ph, (full, off, min(self.piece, n - off)))
        elif n:
            self.sources.setdefault(h, (full, 0, n))
        if st.st_nlink > 1:
            group = f"{name}:{e['p']}"
            self._groups[key] = (group, fields)
            e["n"] = group


class SourceReader:
    """The bytes of one blob source ``(path, offset, length)``, read a chunk per ``read()``, never
    through a symbolic link. The file is opened at construction (OSError when it is gone).
    Exactly ``length`` bytes come out: a file that shrank since the scan (real mode) is padded
    with zeros, so a frame keeps its stated length and the driver's hash check catches it."""

    def __init__(self, src: tuple[bytes, int, int], *, chunk: int = _READ):
        path, off, self.left = src
        self.chunk = chunk
        self._fd: int | None = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                                       | getattr(os, "O_CLOEXEC", 0))
        try:
            os.lseek(self._fd, off, os.SEEK_SET)
        except OSError:
            self.close()
            raise

    def read(self) -> bytes:
        """The next chunk; b"" at the end."""
        if not self.left:
            self.close()
            return b""
        b = b""
        if self._fd is not None:
            b = os.read(self._fd, min(self.chunk, self.left))
            if not b:
                self.close()
        if not b:
            b = bytes(min(self.chunk, self.left))
        self.left -= len(b)
        return b

    def close(self) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None


def read_source(src: tuple[bytes, int, int], *, chunk: int = _READ) -> Iterator[bytes]:
    """The chunks of one blob source (``SourceReader`` as an iterator)."""
    r = SourceReader(src, chunk=chunk)
    try:
        while b := r.read():
            yield b
    finally:
        r.close()


def frame_header(h: str, length: int | None) -> bytes:
    """The 40-byte head of one frame of the blob stream (``None``: no source)."""
    return bytes.fromhex(h) + (NO_SOURCE if length is None else length).to_bytes(8, "big")


def parse_frames(stream: BinaryIO) -> Iterator[tuple[str, bytes | None]]:
    """The frames of a ``POST /volumes/blobs`` body from a file-like object: (hash, content), the
    content None when the detector had no source. SnapError on a body cut inside a frame."""
    def exact(n: int) -> bytes:
        parts, left = [], n
        while left:
            b = stream.read(min(left, _READ * 8))
            if not b:
                raise SnapError(f"blob stream: cut short ({n - left} of {n} bytes)")
            parts.append(b)
            left -= len(b)
        return b"".join(parts)

    while True:
        head = stream.read(40)
        if not head:
            return
        if len(head) < 40:
            head += exact(40 - len(head))
        h, length = head[:32].hex(), int.from_bytes(head[32:], "big")
        if length == NO_SOURCE:
            yield h, None
        else:
            yield h, exact(length)


# --------------------------------------------------------------------------
# the blob store (the driver's side)
# --------------------------------------------------------------------------
class BlobStore:
    """The blobs of an episode and its lineage: ``dirs`` are ``checkpoints/`` folders, this
    episode's first. A blob is looked up in every ``*/volumes/blobs.idx.jsonl`` under them; the
    first folder that holds it wins."""

    def __init__(self, dirs: Sequence[Path | str]):
        self.dirs = [Path(d) for d in dirs]
        self._idx: dict[str, tuple[Path, int, int, int]] = {}
        self._files: dict[Path, BinaryIO] = {}
        for d in self.dirs:
            for idx in sorted(d.glob(f"*/volumes/{INDEX}")):
                self._load(idx)

    def _load(self, idx: Path) -> None:
        pack = idx.with_name(PACK)
        for n, line in enumerate(idx.read_bytes().splitlines(), 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                h, o, cl, ln = row["h"], row["o"], row["cl"], row["l"]
                if not (is_hash(h) and all(isinstance(x, int) and x >= 0 for x in (o, cl, ln))):
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                raise SnapError(f"{idx}: line {n}: not an index row") from None
            self._idx.setdefault(h, (pack, o, cl, ln))

    def has(self, h: str) -> bool:
        return h in self._idx

    def missing(self, manifest_path: Path | str) -> list[str]:
        """The blobs the manifest needs and no folder holds, each once, in manifest order."""
        out, seen = [], set()
        for e in read_manifest(manifest_path):
            if "p" not in e:
                continue
            for h in blob_hashes(e):
                if h not in seen:
                    seen.add(h)
                    if h not in self._idx:
                        out.append(h)
        return out

    def read(self, h: str) -> bytes:
        """One blob, its sha256 checked. SnapError when no folder holds it or it is damaged."""
        loc = self._idx.get(h)
        if loc is None:
            raise SnapError(f"blob {h}: in no store")
        pack, o, cl, ln = loc
        f = self._files.get(pack)
        if f is None:
            f = self._files[pack] = open(pack, "rb")
        f.seek(o)
        raw = f.read(cl)
        zstd = _zstd()
        try:
            data = zstd.ZstdDecompressor().decompress(raw, max_output_size=max(ln, 1))
        except zstd.ZstdError as e:
            raise SnapError(f"blob {h}: {pack}: {e}") from None
        if len(data) != ln or hashlib.sha256(data).hexdigest() != h:
            raise SnapError(f"blob {h}: {pack}: damaged (length or hash differs)")
        return data

    def open_writer(self, checkpoint_dir: Path | str) -> "PackWriter":
        return PackWriter(self, Path(checkpoint_dir))

    def close(self) -> None:
        for f in self._files.values():
            f.close()
        self._files.clear()

    def __enter__(self) -> "BlobStore":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _register(self, pack: Path, rows: list[dict]) -> None:
        for r in rows:
            self._idx.setdefault(r["h"], (pack, r["o"], r["cl"], r["l"]))


class PackWriter:
    """The new blobs of one checkpoint, as a context manager. ``add`` writes a blob the store does
    not hold yet; on a clean close ``<checkpoint>/volumes/blobs.pack`` and ``blobs.idx.jsonl`` are
    complete and fsynced (the index renamed last, so an index always names a whole pack), and the
    store knows the new blobs. Nothing is left behind when no blob was added, or when the block
    raised."""

    def __init__(self, store: BlobStore, checkpoint_dir: Path):
        self.store = store
        self.dir = Path(checkpoint_dir) / "volumes"
        self.pack = self.dir / PACK
        self.idx = self.dir / INDEX
        if self.pack.exists() or self.idx.exists():
            raise SnapError(f"{self.dir}: already holds a pack")
        self._tmp_pack = self.dir / (PACK + ".tmp")
        self._tmp_idx = self.dir / (INDEX + ".tmp")
        self._f: BinaryIO | None = None
        self._rows: list[dict] = []
        self._new: set[str] = set()
        self._off = 0
        self._cctx = _zstd().ZstdCompressor(level=LEVEL, write_content_size=True)
        self.closed = False

    def add(self, h: str, content: bytes) -> None:
        """Store one blob unless the store (any folder) or this pack holds it. SnapError when the
        content's sha256 is not ``h``."""
        if self.closed:
            raise SnapError("the pack is closed")
        if hashlib.sha256(content).hexdigest() != h:
            raise SnapError(f"blob {h}: the content's sha256 differs")
        if h in self._new or self.store.has(h):
            return
        if self._f is None:
            self.dir.mkdir(parents=True, exist_ok=True)
            self._f = open(self._tmp_pack, "wb")
        frame = self._cctx.compress(content)
        self._f.write(frame)
        self._rows.append({"h": h, "o": self._off, "cl": len(frame), "l": len(content)})
        self._off += len(frame)
        self._new.add(h)

    @property
    def added(self) -> int:
        return len(self._rows)

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        if self._f is None:
            return
        f, self._f = self._f, None
        try:
            f.flush()
            os.fsync(f.fileno())
        finally:
            f.close()
        with open(self._tmp_idx, "w", encoding="ascii") as fi:
            for r in self._rows:
                fi.write(dumps(r) + "\n")
            fi.flush()
            os.fsync(fi.fileno())
        os.replace(self._tmp_pack, self.pack)
        os.replace(self._tmp_idx, self.idx)
        _fsync_dir(self.dir)
        self.store._register(self.pack, self._rows)

    def abort(self) -> None:
        """Drop everything written so far."""
        self.closed = True
        if self._f is not None:
            self._f.close()
            self._f = None
        for p in (self._tmp_pack, self._tmp_idx):
            try:
                p.unlink()
            except FileNotFoundError:
                pass

    def __enter__(self) -> "PackWriter":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if exc_type is None:
            self.close()
        else:
            self.abort()


def _fsync_dir(d: Path) -> None:
    try:
        fd = os.open(d, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


# --------------------------------------------------------------------------
# restore (the restore helper's side)
# --------------------------------------------------------------------------
def _rel(p) -> bytes:
    """A manifest path as bytes; SnapError for an absolute path, a ``..`` or empty component, or
    a NUL byte."""
    if p == ".":
        return b"."
    if not isinstance(p, str) or not p:
        raise SnapError(f"path {p!r}: refused")
    b = os.fsencode(p)
    if b.startswith(b"/") or b"\0" in b or any(s in (b"", b".", b"..") for s in b.split(b"/")):
        raise SnapError(f"path {p!r}: refused (absolute, '..', an empty component or NUL)")
    return b


def _parent(rel: bytes) -> bytes:
    return rel.rpartition(b"/")[0] or b"."


def _int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _entry_ok(e: dict) -> bool:
    """Every field restore reads from an entry it restores is there with its type."""
    if not all(_int(e.get(k)) for k in ("m", "u", "g", "mt")):
        return False
    if e["k"] == "l":
        return isinstance(e.get("l"), str)
    if e["k"] == "f":
        c = e.get("c")
        return (_int(e.get("s")) and e["s"] >= 0 and is_hash(e.get("h"))
                and (c is None or (isinstance(c, list) and bool(c) and all(map(is_hash, c))))
                and (e.get("n") is None or isinstance(e["n"], str)))
    return True


class _Owners:
    """lchown as told: off, or on; EPERM is tolerated (and counted) only when not root."""

    def __init__(self, on: bool):
        self.on = on
        self.root = hasattr(os, "geteuid") and os.geteuid() == 0
        self.failed = 0

    def __call__(self, target, u: int, g: int, *, fd: bool = False) -> None:
        if not self.on:
            return
        try:
            if fd:
                os.fchown(target, u, g)
            else:
                os.chown(target, u, g, follow_symlinks=False)
        except PermissionError:
            if self.root:
                raise
            self.failed += 1


def restore(manifest_path: Path | str, store: BlobStore, roots: Mapping[str, Path | str], *,
            index_out: Path | None = None, owners: bool = True) -> dict:
    """Recreate a manifest's entries under ``roots`` (``{root name: existing empty directory}``).

    A first pass checks the whole manifest before anything is written: the header, the end line,
    every path, every root, and that the store holds every blob. The second pass creates
    directories, files (content from the store, the whole file's sha256 checked against ``h``),
    symbolic links and hard links (later members of a group link to the first), setting owner,
    mode and modification time (the access time the same); directories, the root entry ``"."``
    included, get theirs last, deepest first. Entries of kind ``o`` and entries with ``err`` are
    skipped and counted. With ``index_out``, the detector's stat cache is written from the files
    as restored, after every change to them. ``owners=False`` skips lchown; when not root a
    refused lchown is counted, as root it is an error. Returns counts; raises SnapError (the rest
    left undone) on a bad manifest, a missing blob or a hash that does not match."""
    dests = {name: os.fsencode(str(p)) for name, p in roots.items()}
    for name, d in dests.items():
        try:
            st = os.lstat(d)
        except OSError as e:
            raise SnapError(f"root {name}: {os.fsdecode(d)}: {e.strerror}") from None
        if not stat.S_ISDIR(st.st_mode):
            raise SnapError(f"root {name}: {os.fsdecode(d)} is not a directory")
        if os.listdir(d):
            raise SnapError(f"root {name}: {os.fsdecode(d)} is not empty")

    # ---- pass 1: check everything ----------------------------------------------------
    header = end = None
    need: list[str] = []
    seen: set[str] = set()
    for row in read_manifest(manifest_path):
        if header is None:
            if row.get("v") != VERSION:
                raise SnapError(f"{manifest_path}: not a v{VERSION} manifest")
            header = row
            continue
        if end is not None:
            raise SnapError(f"{manifest_path}: a line after the end line")
        if row.get("end") is True:
            end = row
            continue
        if row.get("r") not in dests:
            raise SnapError(f"{manifest_path}: root {row.get('r')!r} has no destination")
        _rel(row.get("p"))
        if row.get("k") not in ("d", "f", "l", "o"):
            raise SnapError(f"{manifest_path}: {row.get('p')!r}: unknown kind {row.get('k')!r}")
        if row["k"] != "o" and "err" not in row and not _entry_ok(row):
            raise SnapError(f"{manifest_path}: {row.get('p')!r}: a malformed {row['k']!r} entry")
        for h in blob_hashes(row):
            if h not in seen:
                seen.add(h)
                if not store.has(h):
                    need.append(h)
    if header is None or end is None:
        raise SnapError(f"{manifest_path}: incomplete (no header or no end line)")
    if need:
        raise SnapError(f"{len(need)} blob(s) in no store, the first {need[0]}")

    # ---- pass 2: write -------------------------------------------------------------
    chown = _Owners(owners)
    counts = {"entries": 0, "dirs": 0, "files": 0, "symlinks": 0, "hardlinks": 0, "bytes": 0,
              "skipped_other": 0, "skipped_err": 0}
    made: set[tuple[str, bytes]] = {(name, b".") for name in dests}
    dirs: list[tuple[int, bytes, dict]] = []
    groups: dict[str, bytes] = {}
    files: list[tuple[str, str, bytes, str, list | None]] = []
    for e in read_manifest(manifest_path):
        if "p" not in e:
            continue
        counts["entries"] += 1
        if e["k"] == "o":
            counts["skipped_other"] += 1
            continue
        if "err" in e:
            counts["skipped_err"] += 1
            continue
        r, rel = e["r"], _rel(e["p"])
        full = dests[r] if rel == b"." else dests[r] + b"/" + rel
        if rel == b".":
            if e["k"] != "d":
                raise SnapError(f"root {r}: the root entry is not a directory")
            dirs.append((0, full, e))
            continue
        if (r, _parent(rel)) not in made:
            raise SnapError(f"{r}:{e['p']}: its directory was not restored before it")
        if e["k"] == "d":
            os.mkdir(full, 0o700)
            made.add((r, rel))
            dirs.append((rel.count(b"/") + 1, full, e))
            counts["dirs"] += 1
        elif e["k"] == "l":
            os.symlink(os.fsencode(e["l"]), full)
            chown(full, e["u"], e["g"])
            os.utime(full, ns=(e["mt"], e["mt"]), follow_symlinks=False)
            counts["symlinks"] += 1
        else:
            first = groups.get(e["n"]) if e.get("n") else None
            if first is not None:
                os.link(first, full, follow_symlinks=False)
                counts["hardlinks"] += 1
            else:
                _write_file(full, e, store, chown)
                if e.get("n"):
                    groups[e["n"]] = full
                counts["files"] += 1
                counts["bytes"] += e["s"]
            files.append((r, e["p"], full, e["h"], e.get("c")))
    for _, full, e in sorted(dirs, key=lambda x: -x[0]):
        chown(full, e["u"], e["g"])                   # owner first: chown may clear the special bits
        os.chmod(full, e["m"])                        # a directory this call made (or the checked root)
        os.utime(full, ns=(e["mt"], e["mt"]), follow_symlinks=False)
    if index_out is not None:
        write_index(index_out, (_index_row(r, p, os.lstat(full), h, c) for r, p, full, h, c in files))
    counts["owners_refused"] = chown.failed
    return counts


def _write_file(full: bytes, e: dict, store: BlobStore, chown: _Owners) -> None:
    """One regular file: content from the store (checked), then owner, mode and time on its fd."""
    fd = os.open(full, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0), 0o600)
    try:
        whole, n = hashlib.sha256(), 0
        for h in blob_hashes(e):
            data = store.read(h)
            whole.update(data)
            n += len(data)
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
        if n != e["s"] or (n and whole.hexdigest() != e["h"]) or (not n and e["h"] != _EMPTY):
            raise SnapError(f"{e['r']}:{e['p']}: the restored content does not match its hash")
        chown(fd, e["u"], e["g"], fd=True)
        os.fchmod(fd, e["m"])
        os.utime(fd, ns=(e["mt"], e["mt"]))
    finally:
        os.close(fd)
