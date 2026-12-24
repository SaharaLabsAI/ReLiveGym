"""Packed run records: a collected run directory rewritten into a few objects, and back.

A stored run is 0.4-0.8 GB in thousands
of small files, mostly files no page reads, and opening one copied all of it. ``pack`` turns ``artifacts/`` and
``exec/`` of a run directory into (packed record layout, version 1):

    record.json                 the list of parts, read first
    artifacts/ledger/bodies/    src/rgym/bodypack.py's hourly packs and packs.jsonl, left in place (part "bodies")
    parts/journal.tar           artifacts/detector/journal/*.git/, each repository after `git repack -a -d`
    parts/workspace.tar.zst     artifacts/workspace/
    parts/logs.tar.zst          artifacts/compose.log
    parts/hot.tar.zst           exec/ and every other file under artifacts/: what the first screens read

Every other top-level file and folder (episode.json, checkpoints/, grades/, ...) is not touched. A part that
would be empty is left out. The final workspace is always its own part, although it is mostly the same tree as the
journal's last snapshot (it could be stored only when it differs): a reader of the workspace (a
check of its files, a download of one file of it, a review) then needs neither git nor the journal, and the cost
is a few to some tens of MB per run, compressed. A path belongs to the first part in record.json's "parts" whose
"holds" pattern matches it (``holder``; "**" is any number of path segments, "*" stays inside one). Tar members are
run-directory-relative paths, sorted, directories included, symlinks stored as symlinks, mode and mtime kept, uid/gid 0, PAX format; hard
links, devices and FIFOs are never stored. zstd is level 3 with long-distance matching and a 2^27 window, so a
reader needs ``zstandard.ZstdDecompressor(max_window_size=2**27)``. A record without record.json is the older
directory layout.

The order of ``pack`` is the safety argument: every part is written under a temporary name, synced and renamed, then
read back in a stream, each regular file's size and sha256 checked against what was read from its source; the
sources are walked again and must be unchanged (same entries, sizes, mtimes, ctimes, inodes); only then is
record.json written, and only after record.json are the sources removed, and only those the parts hold, each checked
once more just before it goes. A crash before record.json leaves the sources whole (a later pack starts over); a
crash after it leaves a record a later pack completes after checking every part's sha256 and comparing each
remaining source with its member. A failed check removes nothing but the parts it wrote. One pack or unpack of a run
runs at a time (an flock on the run directory), and none while a runner holds run.lock. parts/ is used only when
this module made it (the marker parts/.packing while a pack is under way) or it is empty. The journal's
repositories are repacked only when they hold no symlink, no special file, no commondir and no alternates, so git
never reaches outside them.

    pack(run_dir)                       record.json's content; None when there is nothing to pack
    unpack(run_dir)                     restore the directory layout; record.json's content, or None if not packed
    extract(part_path, dest, links=)    the one safe extractor of a part; returns counts
    holder(record, rel_path)            the part entry that holds a path, or None
    read_record(run_dir)                record.json, or None for a directory-layout record
    run_one(path, do_unpack)            pack or unpack one run directory; the one line the CLI prints
    PackError                           a refusal or a failed check

    python -m rgym.recordpack [--unpack] <run directory> ...
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import functools
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import BinaryIO, Callable, Iterator

import zstandard as zstd

from rgym import bodypack

__all__ = ["VERSION", "RECORD", "LAYOUT", "PackError", "pack", "unpack", "extract", "holder", "read_record", "run_one",
           "summary_line", "main"]

VERSION = 1
RECORD = "record.json"
PARTS = "parts"
MARKER = ".packing"                 # in parts/ while a pack is under way: this module made the folder
BODIES = "artifacts/ledger/bodies"
JOURNAL = "artifacts/detector/journal"
CHUNK = 1 << 20
GIT_TIMEOUT_S = 3600.0
_RAW_BODY = re.compile(r"^[0-9a-f]{64}$")
_PART_PATH = re.compile(r"^parts/[a-z]+\.tar(\.zst)?$")
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_SAFE_MODE = 0o1777                 # permission bits kept on extract: never setuid or setgid

# (name, kind, stored object, holds), in resolution order.
LAYOUT: tuple[tuple[str, str, str | None, tuple[str, ...]], ...] = (
    ("bodies", "files", None, (BODIES + "/**",)),
    ("journal", "tar", "parts/journal.tar", ("artifacts/detector/journal/*.git/**",)),
    ("workspace", "tar.zst", "parts/workspace.tar.zst", ("artifacts/workspace/**",)),
    ("logs", "tar.zst", "parts/logs.tar.zst", ("artifacts/compose.log",)),
    ("hot", "tar.zst", "parts/hot.tar.zst", ("exec/**", "artifacts/**")),
)

# The journal's repositories hold files an agent wrote: no system or user config, hooks off, no command a
# repository's own settings could start, no transport (so no lazy fetch of a missing object).
_GIT_FLAGS = ("-c", "safe.directory=*", "-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0",
              "-c", "maintenance.auto=false", "-c", "core.fsmonitor=false", "-c", "protocol.allow=never")
# A repository with one of these would make git read or write objects outside it.
_REPO_REDIRECTS = ("commondir", "objects/info/alternates", "objects/info/http-alternates")


class PackError(Exception):
    pass


# ------------------------------------------------------------------ resolution


@functools.lru_cache(maxsize=256)
def _segment_re(pattern: str) -> re.Pattern[str]:
    return re.compile("[^/]*".join(re.escape(p) for p in pattern.split("*")))


def _match(pat: tuple[str, ...], segs: tuple[str, ...]) -> bool:
    if not pat:
        return not segs
    if pat[0] == "**":
        return any(_match(pat[1:], segs[i:]) for i in range(len(segs) + 1))
    return bool(segs) and _segment_re(pat[0]).fullmatch(segs[0]) is not None and _match(pat[1:], segs[1:])


def _segments(rel_path: str) -> tuple[str, ...] | None:
    """The segments of a relative POSIX path; None for an absolute path, a ".." segment, a NUL byte or nothing."""
    if rel_path.startswith("/") or "\x00" in rel_path:
        return None
    segs = tuple(s for s in rel_path.split("/") if s not in ("", "."))
    return None if not segs or ".." in segs else segs


def holder(record: dict, rel_path: str) -> dict | None:
    """The first part of `record` whose "holds" matches the run-directory-relative `rel_path`, or None."""
    segs = _segments(rel_path)
    if segs is None:
        return None
    for part in record.get("parts") or ():
        for pattern in part.get("holds") or ():
            if _match(tuple(s for s in pattern.split("/") if s), segs):
                return part
    return None


_LAYOUT_RECORD = {"parts": [{"name": n, "holds": list(h)} for n, _, _, h in LAYOUT]}


# ------------------------------------------------------------------ small helpers


def read_record(run_dir: Path | str) -> dict | None:
    try:
        with open(Path(run_dir) / RECORD, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def _fsync_dir(d: Path) -> None:
    fd = os.open(d, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_json(path: Path, data: dict) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(json.dumps(data, indent=1) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    _fsync_dir(path.parent)


def _sha_file(path: Path) -> tuple[int, str]:
    h, n = hashlib.sha256(), 0
    with open(path, "rb") as f:
        while b := f.read(CHUNK):
            h.update(b)
            n += len(b)
    return n, h.hexdigest()


def _walk(run: Path, top: str) -> Iterator[tuple[str, os.stat_result]]:
    """(run-relative path, lstat) of `top` and everything under it; a symlink is never followed."""
    try:
        st = os.lstat(run / top)
    except FileNotFoundError:
        return
    stack = [(top, st)]
    while stack:
        rel, st = stack.pop()
        yield rel, st
        if stat.S_ISDIR(st.st_mode):
            with os.scandir(run / rel) as it:
                stack.extend((f"{rel}/{e.name}", e.stat(follow_symlinks=False)) for e in it)


def _count(run: Path, tops: tuple[str, ...]) -> dict:
    files = size = 0
    for top in tops:
        for _, st in _walk(run, top):
            if stat.S_ISREG(st.st_mode):
                files += 1
                size += st.st_size
    return {"files": files, "bytes": size}


@contextlib.contextmanager
def _run_lock(run: Path) -> Iterator[None]:
    """Hold run.lock's flock for the duration, so no runner starts; PackError while a runner holds it."""
    p = run / "run.lock"
    if not p.is_file():
        yield
        return
    fd = os.open(p, os.O_RDWR)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            text = os.read(fd, 64).decode("ascii", "replace").strip()
            raise PackError(f"a runner holds run.lock (pid {text or '?'}): the episode is not finished") from None
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextlib.contextmanager
def _locked(run: Path) -> Iterator[None]:
    """One pack or unpack of a run at a time: an exclusive flock on the run directory itself (so no file is added
    to the record), held for the whole call, then run.lock as `_run_lock`. PackError when either is held."""
    fd = os.open(run, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise PackError(f"{run}: another pack or unpack of this run is under way") from None
        with _run_lock(run):
            yield
    finally:
        os.close(fd)                            # drops the flock


def _real_dir(run: Path, rel: str) -> bool:
    """True when run/rel is a directory and no component of it is a symlink (each checked with lstat)."""
    cur = run
    for s in rel.split("/"):
        cur = cur / s
        try:
            if not stat.S_ISDIR(os.lstat(cur).st_mode):
                return False
        except OSError:
            return False
    return True


def _key(st: os.stat_result, ctime: bool = True) -> tuple:
    """What must not change between the walk of a source and its removal."""
    if stat.S_ISDIR(st.st_mode):
        return st.st_mode, st.st_ino
    return st.st_mode, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns if ctime else None


def _rmdir_if_empty(path: Path) -> None:
    with contextlib.suppress(FileNotFoundError, OSError):
        os.rmdir(path)


def _compressor() -> zstd.ZstdCompressor:
    params = zstd.ZstdCompressionParameters.from_level(bodypack.LEVEL, window_log=bodypack.WINDOW_LOG,
                                                       enable_ldm=True)
    return zstd.ZstdCompressor(compression_params=params)


def _decompressor(window_log: int | None = None) -> zstd.ZstdDecompressor:
    """A reader of this module's parts (window 2^27); `window_log` admits a larger window (src/rgym/runarchive.py)."""
    return zstd.ZstdDecompressor(max_window_size=1 << (window_log or bodypack.WINDOW_LOG))


class _HashReader:
    """A read-only file object that hashes what passes through it."""

    def __init__(self, raw: BinaryIO):
        self.raw, self.sha, self.n = raw, hashlib.sha256(), 0

    def read(self, size: int = -1) -> bytes:
        b = self.raw.read(size)
        self.sha.update(b)
        self.n += len(b)
        return b


# ------------------------------------------------------------------ journal repositories


def _git(repo: Path, home: str, *args: str, check: bool = True) -> str:
    env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"), "HOME": home, "XDG_CONFIG_HOME": home,
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_NO_REPLACE_OBJECTS": "1",
           "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
    r = subprocess.run(["git", f"--git-dir={repo}", *_GIT_FLAGS, *args], cwd=home, env=env, stdin=subprocess.DEVNULL,
                       capture_output=True, timeout=GIT_TIMEOUT_S)
    if check and r.returncode:
        lines = r.stderr.decode("utf-8", "replace").strip().splitlines()
        raise PackError(f"git {args[0]} failed: {lines[-1][:200] if lines else r.returncode}")
    return r.stdout.decode("utf-8", "replace")


def _refs(repo: Path, home: str) -> str:
    return (_git(repo, home, "for-each-ref", "--format=%(objectname) %(refname)")
            + "HEAD " + _git(repo, home, "rev-parse", "-q", "--verify", "HEAD", check=False))


def _outside_reach(repo: Path) -> str | None:
    """Why git could read or write outside `repo` (a commondir, alternates, a symlink or a special file anywhere in
    it), or None. A repository the journal made has none of these."""
    for name in _REPO_REDIRECTS:
        if os.path.lexists(repo / name):
            return f"has {name}"
    for dirpath, dirnames, filenames in os.walk(repo):           # never follows a symlink
        for n in dirnames + filenames:
            mode = os.lstat(os.path.join(dirpath, n)).st_mode
            if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                return f"holds a symlink or special file ({os.path.relpath(os.path.join(dirpath, n), repo)})"
    return None


def _repack(repo: Path, rel: str, home: str) -> str | None:
    """Fold a repository into one pack and check it; a note when that did not work (the repository stays).
    `repo` must be absolute: git runs with its cwd in `home`."""
    try:
        if why := _outside_reach(repo):
            return f"{rel}: not repacked, it {why}; stored as found"
        before = _refs(repo, home)
        _git(repo, home, "repack", "-a", "-d", "-l", "-q")
        _git(repo, home, "prune-packed", "-q")
        if _refs(repo, home) != before:
            return f"{rel}: refs changed during the repack; stored as found"
        _git(repo, home, "fsck", "--connectivity-only", "--no-progress")
    except (PackError, OSError, subprocess.TimeoutExpired) as e:
        return f"{rel}: not repacked or not checked ({e}); stored as found"
    return None


# ------------------------------------------------------------------ writing and checking parts


def _tarinfo(rel: str, st: os.stat_result, run: Path) -> tarfile.TarInfo:
    ti = tarfile.TarInfo(rel)
    ti.mode = stat.S_IMODE(st.st_mode)
    ti.mtime = st.st_mtime
    ti.uid = ti.gid = 0
    ti.uname = ti.gname = ""
    if stat.S_ISDIR(st.st_mode):
        ti.type = tarfile.DIRTYPE
    elif stat.S_ISLNK(st.st_mode):
        ti.type = tarfile.SYMTYPE
        ti.linkname = os.readlink(run / rel)
    else:
        ti.type = tarfile.REGTYPE
        ti.size = st.st_size
    return ti


def _write_part(run: Path, dest: Path, members: list[tuple[str, os.stat_result]], compress: bool) -> dict:
    """Write one part (temporary name, fsync, rename). Returns what each member must read back as:
    {path: ("f", size, sha256) | ("d",) | ("l", target)}."""
    expected: dict[str, tuple] = {}
    tmp = dest.with_name(f".{dest.name}.tmp")
    with open(tmp, "wb") as fh:
        out = _compressor().stream_writer(fh, closefd=False) if compress else fh
        with tarfile.open(fileobj=out, mode="w|", format=tarfile.PAX_FORMAT) as tar:
            for rel, st in members:
                ti = _tarinfo(rel, st, run)
                if ti.isdir():
                    tar.addfile(ti)
                    expected[rel] = ("d",)
                elif ti.issym():
                    tar.addfile(ti)
                    expected[rel] = ("l", ti.linkname)
                else:
                    fd = os.open(run / rel, os.O_RDONLY | os.O_NOFOLLOW)
                    with os.fdopen(fd, "rb") as src:
                        hr = _HashReader(src)
                        tar.addfile(ti, hr)
                        if src.read(1):
                            raise PackError(f"{rel} grew while it was packed")
                    expected[rel] = ("f", ti.size, hr.sha.hexdigest())
        if compress:
            out.close()
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, dest)
    _fsync_dir(dest.parent)
    return expected


def _open_tar_stream(raw: BinaryIO, head: bytes, window_log: int | None = None) -> BinaryIO:
    return _decompressor(window_log).stream_reader(raw) if head == _ZSTD_MAGIC else raw


def _verify_part(path: Path, expected: dict[str, tuple], window_log: int | None = None) -> tuple[int, str]:
    """Read a part back in a stream; every member must match `expected` exactly. Returns (bytes, sha256) of
    the stored object. PackError on any difference. `window_log` as _decompressor's."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(4)
            fh.seek(0)
            hr = _HashReader(fh)
            seen: set[str] = set()
            with tarfile.open(fileobj=_open_tar_stream(hr, head, window_log), mode="r|") as tar:
                for m in tar:
                    want = expected.get(m.name)
                    if want is None or m.name in seen:
                        raise PackError(f"unexpected member {m.name}")
                    seen.add(m.name)
                    if want[0] == "d":
                        ok = m.isdir()
                    elif want[0] == "l":
                        ok = m.issym() and m.linkname == want[1]
                    else:
                        ok = m.isreg() and m.size == want[1]
                        if ok:
                            h, f = hashlib.sha256(), tar.extractfile(m)
                            while b := f.read(CHUNK):
                                h.update(b)
                            ok = h.hexdigest() == want[2]
                    if not ok:
                        raise PackError(f"member {m.name} did not read back as its source")
            if len(seen) != len(expected):
                raise PackError(f"{len(expected) - len(seen)} members missing")
            while hr.read(CHUNK):
                pass
            return hr.n, hr.sha.hexdigest()
    except PackError as e:
        raise PackError(f"{path.name}: {e}") from None
    except Exception as e:                      # a corrupt stream: tar, zstd or I/O errors alike
        raise PackError(f"{path.name}: did not read back ({type(e).__name__}: {e})") from None


def _bodies_part(run: Path) -> dict | None:
    if not _real_dir(run, BODIES):                # a symlink on the way: the hot part stores it as one
        return None
    rows = []
    for rel, st in sorted(_walk(run, BODIES)):
        if stat.S_ISREG(st.st_mode):
            size, sha = _sha_file(run / rel)
            rows.append({"path": rel, "bytes": size, "sha256": sha})
    if not rows:
        return None
    return {"name": "bodies", "kind": "files", "holds": list(LAYOUT[0][3]),
            "bytes": sum(r["bytes"] for r in rows), "files": len(rows), "files_list": rows}


_PART_NAMES = frozenset(Path(p).name for _, _, p, _ in LAYOUT if p)


def _ours(name: str) -> bool:
    """A name this module writes in parts/: a part, a part's temporary name, or the marker."""
    return name == MARKER or name in _PART_NAMES or (name.startswith(".") and name.endswith(".tmp")
                                                     and name[1:-4] in _PART_NAMES)


def _start_parts(run: Path) -> None:
    """Make parts/ with the marker in it. A parts/ that a pack which never finished left (the marker is there) is
    cleared first, an empty one is used; any other is the run's own and refused."""
    d = run / PARTS
    try:
        st = os.lstat(d)
    except FileNotFoundError:
        os.mkdir(d)
    else:
        names = os.listdir(d) if stat.S_ISDIR(st.st_mode) else None
        if names is None or (names and (MARKER not in names or not all(_ours(n) for n in names))):
            raise PackError(f"{d} exists and was not made by rgym pack; nothing packed")
        for n in names:
            if n != MARKER:
                os.unlink(d / n)
    os.close(os.open(d / MARKER, os.O_WRONLY | os.O_CREAT, 0o644))
    _fsync_dir(d)


def _clear_parts(run: Path) -> None:
    """Remove what this module wrote in parts/ (a failed pack), and parts/ itself when that leaves it empty."""
    if not _real_dir(run, PARTS):
        return
    for n in os.listdir(run / PARTS):
        if _ours(n):
            os.unlink(run / PARTS / n)
    _rmdir_if_empty(run / PARTS)


def _end_marker(run: Path) -> None:
    with contextlib.suppress(FileNotFoundError):
        os.unlink(run / PARTS / MARKER)
        _fsync_dir(run / PARTS)


def _unlink(path: Path, is_dir: bool) -> None:
    """os.rmdir or os.unlink; when a read-only parent is what stops it, the parent is made writable first."""
    op = os.rmdir if is_dir else os.unlink
    try:
        op(path)
    except PermissionError:
        os.chmod(path.parent, stat.S_IMODE(os.lstat(path.parent).st_mode) | stat.S_IRWXU)
        op(path)


def _delete(run: Path, sources: dict[str, os.stat_result]) -> list[str]:
    """Remove `sources` (run-relative path -> the lstat it was checked with), deepest first: a file or symlink only
    while its lstat still matches, a directory only once empty, nothing under a parent that is not a real
    directory. Returns the paths kept because they changed."""
    kept: list[str] = []
    real: dict[str, bool] = {}
    for rel in sorted(sources, reverse=True):              # a child sorts after its parent
        parent = rel.rpartition("/")[0]
        if parent and not real.setdefault(parent, _real_dir(run, parent)):
            kept.append(rel)
            continue
        try:
            now = os.lstat(run / rel)
        except FileNotFoundError:
            continue
        same_links = now.st_nlink == sources[rel].st_nlink   # removing another hard link to it moves its ctime
        if stat.S_ISDIR(now.st_mode) and stat.S_ISDIR(sources[rel].st_mode):
            with contextlib.suppress(OSError):             # not empty: it holds bodies or something kept
                _unlink(run / rel, True)
        elif _key(now, same_links) == _key(sources[rel], same_links):
            _unlink(run / rel, False)
        else:
            kept.append(rel)
    return kept


def _sources(run: Path) -> dict[str, os.stat_result]:
    """Every entry under artifacts/ and exec/ that a tar part holds (all but the bodies), with its lstat."""
    return {rel: st for top in ("artifacts", "exec") for rel, st in _walk(run, top)
            if (holder(_LAYOUT_RECORD, rel) or {}).get("name") not in (None, "bodies")}


def _changed(run: Path, sources: dict[str, os.stat_result]) -> str | None:
    """What changed under artifacts/ or exec/ since `sources` was walked, or None."""
    now = _sources(run)
    if diff := sorted(now.keys() ^ sources.keys()):
        return f"{diff[0]} appeared or went away"
    return next((f"{rel} changed" for rel, st in sources.items() if _key(now[rel]) != _key(st)), None)


def _tar_entries(run: Path, record: dict) -> list[dict]:
    """record.json's tar parts, each checked on disk against its recorded size and sha256 (PackError otherwise)."""
    tars = [p for p in record.get("parts") or () if p.get("kind") != "files"]
    for p in tars:
        rel = str(p.get("path"))
        ok = bool(_PART_PATH.match(rel)) and _real_dir(run, PARTS)
        try:
            ok = ok and stat.S_ISREG(os.lstat(run / rel).st_mode) and _sha_file(run / rel) == (p.get("bytes"),
                                                                                              p.get("sha256"))
        except FileNotFoundError:
            ok = False
        if not ok:
            raise PackError(f"{rel}: missing, or its size or sha256 differs from record.json; nothing changed")
    return tars


def _same_on_disk(run: Path, part: Path) -> dict[str, os.stat_result]:
    """The members of `part` whose source is still on disk and equal: a file by size and sha256, a symlink by its
    target, a directory by being one. Run-relative path -> lstat."""
    same: dict[str, os.stat_result] = {}
    with open(part, "rb") as fh:
        head = fh.read(4)
        fh.seek(0)
        with tarfile.open(fileobj=_open_tar_stream(fh, head), mode="r|") as tar:
            for m in tar:
                if _segments(m.name) is None:
                    raise PackError(f"{part.name}: member {m.name!r} has an unsafe name")
                try:
                    st = os.lstat(run / m.name)
                except FileNotFoundError:
                    continue
                if m.isdir():
                    ok = stat.S_ISDIR(st.st_mode)
                elif m.issym():
                    ok = stat.S_ISLNK(st.st_mode) and os.readlink(run / m.name) == m.linkname
                else:
                    ok = m.isreg() and stat.S_ISREG(st.st_mode) and st.st_size == m.size
                    if ok:
                        h, f = hashlib.sha256(), tar.extractfile(m)
                        while b := f.read(CHUNK):
                            h.update(b)
                        ok = _sha_file(run / m.name)[1] == h.hexdigest()
                if ok:
                    same[m.name] = st
    return same


def _resume(run: Path, record: dict) -> None:
    """Finish the removal an interrupted pack left: every part checked against record.json first, then each source
    removed only when it equals its member. PackError (record and parts kept) when anything is left over."""
    tars = _tar_entries(run, record)
    same: dict[str, os.stat_result] = {}
    for p in tars:
        same.update(_same_on_disk(run, run / p["path"]))
    left = _sources(run)
    for rel, st in left.items():          # devices, FIFOs and sockets were noted, never stored: they hold no data
        if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode)):
            same[rel] = st
    _end_marker(run)
    kept = _delete(run, same) + [r for r, st in left.items() if r not in same and not stat.S_ISDIR(st.st_mode)]
    if kept:
        raise PackError(f"{len(kept)} entries under artifacts/ or exec/ differ from the parts and were kept "
                        f"(record.json stays): {', '.join(sorted(kept)[:3])}")


# ------------------------------------------------------------------ pack and unpack


def pack(run_dir: Path | str) -> dict | None:
    """Pack a collected run directory (see the module doc). Returns record.json's content; None when there is no
    artifacts/ or exec/. Raises PackError (with every source in place) on a refusal or a failed check."""
    run = Path(run_dir).resolve()               # git runs elsewhere: the journal's paths must be absolute
    if not (run / "episode.json").is_file():
        raise PackError(f"{run}: no episode.json, not a run directory")
    with _locked(run):
        record = read_record(run)
        if record is not None:                  # packed before: finish an interrupted removal
            _resume(run, record)
            return record
        if not os.path.lexists(run / "artifacts") and not os.path.lexists(run / "exec"):
            return None
        before = _count(run, ("artifacts", "exec"))
        if _real_dir(run, BODIES) and any(_RAW_BODY.match(n) for n in os.listdir(run / BODIES)):
            bodypack.pack(run / BODIES)
        notes: list[str] = []
        repos = sorted(p for p in (run / JOURNAL).iterdir()
                       if p.name.endswith(".git") and stat.S_ISDIR(os.lstat(p).st_mode)) \
            if _real_dir(run, JOURNAL) else []
        if repos:
            with tempfile.TemporaryDirectory(prefix="rgym-recordpack-git-") as home:
                for repo in repos:
                    if note := _repack(repo, str(repo.relative_to(run)), home):
                        notes.append(note)

        sources = _sources(run)
        members: dict[str, list[tuple[str, os.stat_result]]] = {}
        skipped = 0
        for rel, st in sorted(sources.items()):
            if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode)):
                skipped += 1                    # removed with the rest: a device, FIFO or socket holds no data
                continue
            members.setdefault(holder(_LAYOUT_RECORD, rel)["name"], []).append((rel, st))
        if skipped:
            notes.append(f"{skipped} devices, FIFOs or sockets not stored")

        written: list[tuple[tuple, Path, dict]] = []
        entries: list[dict] = []
        _start_parts(run)                       # outside the try: a refused parts/ is the run's own, never cleared
        try:
            for spec in LAYOUT:
                name, kind, obj, _ = spec
                if kind != "files" and members.get(name):
                    expected = _write_part(run, run / obj, members[name], compress=kind == "tar.zst")
                    written.append((spec, run / obj, expected))
            for (name, kind, obj, holds), path, expected in written:
                size, sha = _verify_part(path, expected)
                files = [v for v in expected.values() if v[0] == "f"]
                entries.append({"name": name, "kind": kind, "path": obj, "holds": list(holds), "bytes": size,
                                "sha256": sha, "raw_bytes": sum(v[1] for v in files), "files": len(files)})
            if why := _changed(run, sources):
                raise PackError(f"{why} while it was packed; nothing removed")
        except BaseException:
            _clear_parts(run)
            raise
        if bodies_entry := _bodies_part(run):
            entries.insert(0, bodies_entry)
        after = {"files": sum(p["files"] if p["kind"] == "files" else 1 for p in entries),
                 "bytes": sum(p["bytes"] for p in entries)}
        record = {"version": VERSION, "packed_wall_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                  "before": before, "after": after, "parts": entries, "notes": notes}
        _write_json(run / RECORD, record)
        _end_marker(run)
        if kept := _delete(run, sources):
            raise PackError(f"{len(kept)} entries changed after they were packed and were kept (record.json stays):"
                            f" {', '.join(sorted(kept)[:3])}")
        return record


def unpack(run_dir: Path | str) -> dict | None:
    """Restore the directory layout from the parts, then remove record.json and parts/. Returns the record it
    unpacked; None when the directory is not packed. The bodies part stays as src/rgym/bodypack.py's packs
    (`python -m rgym.bodypack --unpack` restores raw body files)."""
    run = Path(run_dir).resolve()
    with _locked(run):
        record = read_record(run)
        if record is None:
            return None
        tars = _tar_entries(run, record)
        for p in sorted(tars, key=lambda p: p["name"] == "hot"):     # hot last: it holds the shared folders
            extract(run / p["path"], run, links=True)
        os.unlink(run / RECORD)
        _fsync_dir(run)
        for p in tars:
            os.unlink(run / p["path"])
        _end_marker(run)
        _rmdir_if_empty(run / PARTS)
        return record


# ------------------------------------------------------------------ the safe extractor


def _safe_parent(dest: Path, segs: tuple[str, ...], opened: dict[Path, int]) -> Path:
    """dest/segs[:-1], each component checked with lstat and created when missing; never through a symlink. An
    existing directory the owner cannot write into (an interrupted extract set its mode) gets u+rwx, and its old
    mode goes into `opened`."""
    cur = dest
    for s in segs[:-1]:
        cur = cur / s
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            os.mkdir(cur)
            continue
        if stat.S_ISLNK(st.st_mode):
            raise PackError(f"{'/'.join(segs)}: refused, {cur} is a symlink")
        if not stat.S_ISDIR(st.st_mode):
            raise PackError(f"{'/'.join(segs)}: refused, {cur} is not a directory")
        if st.st_mode & stat.S_IRWXU != stat.S_IRWXU:
            opened.setdefault(cur, stat.S_IMODE(st.st_mode))
            os.chmod(cur, stat.S_IMODE(st.st_mode) | stat.S_IRWXU)
    return cur


def _clear_target(target: Path, want_dir: bool) -> bool:
    """Make room for a member: unlink a file or symlink there. True when a directory is already there."""
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        return False
    if stat.S_ISDIR(st.st_mode):
        if not want_dir:
            raise PackError(f"{target}: refused, a directory is in the way")
        return True
    os.unlink(target)
    return False


def extract(part_path: Path | str, dest: Path | str, *, links: bool, window_log: int | None = None,
            only: Callable[[str], bool] | None = None) -> dict:
    """Unpack one part (tar or tar.zst) under `dest`, never writing outside it. Refuses absolute names, ".."
    segments, NUL bytes, writes through a symlink, hard links, devices and FIFOs. PackError for a refused member, a
    member that cannot be written (a name too long) and an unreadable part alike; members before it stay written.
    links=False drops symlink members, links=True recreates them. Returns {files, dirs, symlinks, dropped_links,
    bytes}. `window_log` admits a zstd window larger than this module's own (src/rgym/runarchive.py's archives).
    `only`: write just the members whose name it accepts (the others are read past, never written); every member
    is still checked as above."""
    dest = Path(dest)
    stats = {"files": 0, "dirs": 0, "symlinks": 0, "dropped_links": 0, "bytes": 0}
    dirs: list[tuple[Path, int, float]] = []
    opened: dict[Path, int] = {}
    try:
        dest.mkdir(parents=True, exist_ok=True)
        _extract_into(Path(part_path), dest, links, stats, dirs, opened, window_log, only)
    except PackError:
        raise
    except (OSError, ValueError, tarfile.TarError, zstd.ZstdError) as e:
        raise PackError(f"{part_path}: {type(e).__name__}: {e}") from None
    finally:
        member_dirs = {d for d, _, _ in dirs}
        for d, mode in opened.items():           # opened only to write into; a member directory gets its own mode
            if d not in member_dirs:
                with contextlib.suppress(OSError):
                    os.chmod(d, mode)
    return stats


def _extract_into(part_path: Path, dest: Path, links: bool, stats: dict, dirs: list[tuple[Path, int, float]],
                  opened: dict[Path, int], window_log: int | None = None,
                  only: Callable[[str], bool] | None = None) -> None:
    """extract's work: counts go into `stats`, member directories into `dirs`, opened ones into `opened`."""
    with open(part_path, "rb") as fh:
        head = fh.read(4)
        fh.seek(0)
        with tarfile.open(fileobj=_open_tar_stream(fh, head, window_log), mode="r|") as tar:
            for m in tar:
                segs = _segments(m.name)
                if segs is None:
                    raise PackError(f"{m.name!r}: refused, an absolute name, '..', a NUL byte or no name")
                if not (m.isreg() or m.isdir() or m.issym()):
                    raise PackError(f"{m.name}: refused, a hard link, device or FIFO")
                if only is not None and not only(m.name):
                    continue
                if m.issym() and not links:
                    stats["dropped_links"] += 1
                    continue
                target = _safe_parent(dest, segs, opened) / segs[-1]
                exists_as_dir = _clear_target(target, m.isdir())
                if m.isdir():
                    if not exists_as_dir:
                        os.mkdir(target, 0o700)
                    dirs.append((target, m.mode & _SAFE_MODE, m.mtime))
                    stats["dirs"] += 1
                elif m.issym():
                    os.symlink(m.linkname, target)
                    with contextlib.suppress(NotImplementedError, OSError):
                        os.utime(target, (m.mtime, m.mtime), follow_symlinks=False)
                    stats["symlinks"] += 1
                else:
                    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                    with os.fdopen(fd, "wb") as out:
                        src = tar.extractfile(m)
                        while b := src.read(CHUNK):
                            out.write(b)
                        os.fchmod(out.fileno(), m.mode & _SAFE_MODE)
                    os.utime(target, (m.mtime, m.mtime), follow_symlinks=False)
                    stats["files"] += 1
                    stats["bytes"] += m.size
    for d, mode, mtime in reversed(dirs):        # children first, so writing them does not move a parent's mtime
        os.chmod(d, mode)                        # a directory this call made or checked with lstat
        os.utime(d, (mtime, mtime), follow_symlinks=False)


# ------------------------------------------------------------------ command line


def summary_line(record: dict) -> str:
    """parts, files before -> after, bytes before -> after."""
    b, a = record["before"], record["after"]
    return (f"{len(record['parts'])} parts ({', '.join(p['name'] for p in record['parts'])}), "
            f"{b['files']} -> {a['files']} files, {b['bytes'] / 1e6:.1f} MB -> {a['bytes'] / 1e6:.1f} MB")


def run_one(path: Path | str, do_unpack: bool) -> str:
    """One CLI line for one run directory (pack, or unpack with `do_unpack`)."""
    t0 = time.monotonic()
    if do_unpack:
        r = unpack(path)
        return "not packed" if r is None else f"unpacked {len(r['parts'])} parts in {time.monotonic() - t0:.1f} s"
    r = pack(path)
    return "nothing to pack" if r is None else f"{summary_line(r)} in {time.monotonic() - t0:.1f} s"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m rgym.recordpack", description=__doc__.split("\n\n")[0])
    ap.add_argument("--unpack", action="store_true", help="restore the directory layout instead")
    ap.add_argument("paths", nargs="+", help="run directories")
    a = ap.parse_args(argv)
    rc = 0
    for p in a.paths:
        try:
            print(f"{p}: {run_one(p, a.unpack)}")
        except (PackError, OSError, ValueError) as e:
            print(f"{p}: {e}", file=sys.stderr)
            rc = 1
    return rc


if __name__ == "__main__":
    sys.exit(main())
