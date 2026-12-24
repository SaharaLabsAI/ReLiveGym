"""The restore helper: fills a fork's new
volumes before its stack starts. ``python -m rgym.restore <plan.json>`` runs it as root in a one-shot
container of the harness image.

The plan:

    {"version": 1,
     "manifest": "/src/0/<id>/volumes/manifest.jsonl.zst",
     "stores": ["/src/0", "/src/1"],                 # checkpoints/ folders, the parent's first
     "roots": {"workspace": "/vol/workspace", "home": "/vol/home", "cron": "/vol/cronspool"},
     "envs": [{"name": "market", "tar": "/src/0/<id>/state/market.tar", "dest": "/vol/env/market"}],
     "files": [{"src": "/src/0/<id>/gate/ca/ca.key", "dest": "/vol/cakey/ca.key", "mode": 384}],
     "seed_marker": "/vol/seedstate/done",
     "index_out": "/restore/detector/index.jsonl",
     "restored": {"parent": "<episode>", "checkpoint": "<id>", "t_ns": 1780272000000000000}}

In order, after checking that every destination is an empty directory (a missing one is made):

- **Environments.** Each tar is an environment's ``/rgym/snapshot`` (members under ``state/``). It is
  extracted with that first component stripped, modes, owners and times kept, refusing a member
  that would land outside ``dest`` (an absolute name, ``..``, a write through a symbolic link, a
  hard link to outside, a device). The ``state`` member itself gives ``dest`` its owner, mode and
  time. Any ``.rgym-restored*.json`` it brought is removed, then ``<dest>/.rgym-restored.json`` holds
  the plan's ``restored`` object (owned like ``dest``).
- **Volumes.** ``rgym.volsnap.restore`` with the manifest, the stores, the roots and ``index_out``.
- **Files** (optional). Each regular file ``src`` is copied to ``dest`` with the given ``mode`` (an
  integer, default 0o600), owned by root; ``dest`` must not exist. A fork's gate gets its parent's
  certificate authority this way (the gate loads an authority it finds, ``rgym.gate.ca.ensure``), so
  what the agent's tools stored about it in the restored volumes stays valid.
- **Seed marker.** The file is created empty, last, so boot seeds nothing.

``run`` returns the counts; the command prints them as one JSON line and exits 0, or prints a
message on stderr and exits 1.
"""

from __future__ import annotations

import json
import os
import stat
import tarfile
from pathlib import Path
from typing import Mapping

from rgym import volsnap

VERSION = 1
MARKER = ".rgym-restored.json"
_CHUNK = 1 << 20


class RestoreError(Exception):
    pass


def _owners_policy() -> bool:
    return hasattr(os, "geteuid") and os.geteuid() == 0


def _chown(path: str | Path, uid: int, gid: int) -> None:
    """lchown; as root a refusal is an error, otherwise it is skipped (tests run unprivileged)."""
    try:
        os.chown(path, uid, gid, follow_symlinks=False)
    except PermissionError:
        if _owners_policy():
            raise


def _empty_dir(path: Path, what: str) -> None:
    """Make ``path`` when missing; RestoreError when it is not an empty directory."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        path.mkdir(parents=True)
        return
    if not stat.S_ISDIR(st.st_mode):
        raise RestoreError(f"{what}: {path} is not a directory")
    if os.listdir(path):
        raise RestoreError(f"{what}: {path} is not empty")


def _segments(name: str) -> tuple[str, ...] | None:
    """A member name below ``state/`` as segments: () for ``state`` itself; None when refused
    (absolute, ``..``, NUL, not under ``state``)."""
    if name.startswith("/") or "\x00" in name:
        return None
    segs = tuple(s for s in name.split("/") if s not in ("", "."))
    if not segs or segs[0] != "state" or ".." in segs:
        return None
    return segs[1:]


def _parent(dest: Path, segs: tuple[str, ...], made: set[Path], *, create: bool = True) -> Path:
    """dest/segs[:-1], every component a directory this extraction made (so never a symbolic
    link). A missing one is made when ``create``; anything else in the way is refused."""
    cur = dest
    for s in segs[:-1]:
        cur = cur / s
        if cur in made:
            continue
        if create and not os.path.lexists(cur):
            os.mkdir(cur, 0o700)
            made.add(cur)
            continue
        raise RestoreError(f"{'/'.join(segs)}: refused, {cur} is not a directory of this snapshot")
    return cur


def extract_env(tar_path: str | Path, dest: str | Path, restored: dict) -> dict:
    """One environment's snapshot into the empty directory ``dest`` (see the module docstring).
    Returns {files, dirs, symlinks, hardlinks, bytes}."""
    dest = Path(dest)
    _empty_dir(dest, "env")
    counts = {"files": 0, "dirs": 0, "symlinks": 0, "hardlinks": 0, "bytes": 0}
    made: set[Path] = {dest}
    dirs: list[tuple[Path, tarfile.TarInfo]] = []
    top: tarfile.TarInfo | None = None
    with tarfile.open(tar_path, mode="r|*") as tar:
        for m in tar:
            segs = _segments(m.name)
            if segs is None:
                raise RestoreError(f"{tar_path}: member {m.name!r}: refused (outside state/, absolute or '..')")
            if not segs:
                if not m.isdir():
                    raise RestoreError(f"{tar_path}: member {m.name!r}: state is not a directory")
                top = m
                continue
            if not (m.isreg() or m.isdir() or m.issym() or m.islnk()):
                raise RestoreError(f"{tar_path}: member {m.name!r}: refused (a device or FIFO)")
            target = _parent(dest, segs, made) / segs[-1]
            if os.path.lexists(target):
                if m.isdir() and target in made and target.is_dir():
                    dirs.append((target, m))          # listed twice: the later entry's metadata
                    continue
                raise RestoreError(f"{tar_path}: member {m.name!r}: refused, {target} exists")
            if m.isdir():
                os.mkdir(target, 0o700)
                made.add(target)
                dirs.append((target, m))
                counts["dirs"] += 1
            elif m.issym():
                os.symlink(m.linkname, target)
                _chown(target, m.uid, m.gid)
                os.utime(target, (m.mtime, m.mtime), follow_symlinks=False)
                counts["symlinks"] += 1
            elif m.islnk():
                lsegs = _segments(m.linkname)
                if not lsegs:
                    raise RestoreError(f"{tar_path}: member {m.name!r}: refused, a hard link to {m.linkname!r}")
                src = _parent(dest, lsegs, made, create=False) / lsegs[-1]
                if not stat.S_ISREG(os.lstat(src).st_mode):
                    raise RestoreError(f"{tar_path}: member {m.name!r}: refused, its target is not a file")
                os.link(src, target, follow_symlinks=False)
                counts["hardlinks"] += 1
            else:
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "wb") as out:
                    src = tar.extractfile(m)
                    while b := src.read(_CHUNK):
                        out.write(b)
                    _chown_fd(out.fileno(), m.uid, m.gid)
                    os.fchmod(out.fileno(), stat.S_IMODE(m.mode))
                os.utime(target, (m.mtime, m.mtime), follow_symlinks=False)
                counts["files"] += 1
                counts["bytes"] += m.size
    for old in dest.glob(".rgym-restored*.json"):
        if old.is_file() or old.is_symlink():
            old.unlink()
    marker = dest / MARKER
    marker.write_text(json.dumps(restored, separators=(",", ":")) + "\n")
    if top is not None:                               # the environment's own user can replace it
        _chown(marker, top.uid, top.gid)
        dirs.append((dest, top))
    else:
        st = os.stat(dest)
        _chown(marker, st.st_uid, st.st_gid)
    for d, m in sorted(dirs, key=lambda x: -len(x[0].parts)):     # deepest first, dest last
        _chown(d, m.uid, m.gid)
        os.chmod(d, stat.S_IMODE(m.mode))
        os.utime(d, (m.mtime, m.mtime), follow_symlinks=False)
    return counts


def _chown_fd(fd: int, uid: int, gid: int) -> None:
    try:
        os.fchown(fd, uid, gid)
    except PermissionError:
        if _owners_policy():
            raise


def _plan(plan: Mapping) -> None:
    """RestoreError when the plan is not a v1 plan of the right shape."""
    def bad(why: str):
        raise RestoreError(f"plan: {why}")
    if not isinstance(plan, Mapping) or plan.get("version") != VERSION:
        bad(f"version must be {VERSION}")
    if not isinstance(plan.get("manifest"), str):
        bad("manifest must be a path")
    if not isinstance(plan.get("stores"), list) or not all(isinstance(s, str) for s in plan["stores"]):
        bad("stores must be a list of paths")
    roots = plan.get("roots")
    if not isinstance(roots, Mapping) or not all(isinstance(k, str) and isinstance(v, str) for k, v in roots.items()):
        bad("roots must map root names to paths")
    envs = plan.get("envs", [])
    if not isinstance(envs, list) or not all(isinstance(e, Mapping) and all(isinstance(e.get(k), str)
                                                                             for k in ("name", "tar", "dest"))
                                             for e in envs):
        bad("envs must be a list of {name, tar, dest}")
    if envs and not isinstance(plan.get("restored"), Mapping):
        bad("restored must be an object when envs are given")
    for k in ("seed_marker", "index_out"):
        if plan.get(k) is not None and not isinstance(plan[k], str):
            bad(f"{k} must be a path or null")
    files = plan.get("files", [])
    if not isinstance(files, list) or not all(
            isinstance(f, Mapping) and isinstance(f.get("src"), str) and isinstance(f.get("dest"), str)
            and isinstance(f.get("mode", 0o600), int) and not isinstance(f.get("mode", 0o600), bool)
            for f in files):
        bad("files must be a list of {src, dest, mode?}")


def copy_file(src: str | Path, dest: str | Path, mode: int = 0o600) -> int:
    """Copy one regular file to a path that does not exist yet, with `mode`; returns its size. RestoreError
    when `src` is not a regular file or `dest` exists."""
    src, dest = Path(src), Path(dest)
    if not src.is_file() or src.is_symlink():
        raise RestoreError(f"file {src}: not a regular file")
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode & 0o7777)
    except FileExistsError:
        raise RestoreError(f"file {dest}: exists already") from None
    n = 0
    try:
        with open(src, "rb") as f:
            for chunk in iter(lambda: f.read(_CHUNK), b""):
                os.write(fd, chunk)
                n += len(chunk)
        os.fchmod(fd, mode & 0o7777)
        os.fsync(fd)
    finally:
        os.close(fd)
    return n


def run(plan: Mapping) -> dict:
    """Carry out a plan (see the module docstring). Returns the counts; raises RestoreError,
    SnapError or OSError on any failure."""
    _plan(plan)
    envs = plan.get("envs") or []
    for e in envs:
        _empty_dir(Path(e["dest"]), f"env {e['name']}")
    for name, d in plan["roots"].items():
        _empty_dir(Path(d), f"root {name}")
    out: dict = {"envs": {}}
    for e in envs:
        out["envs"][e["name"]] = extract_env(e["tar"], e["dest"], dict(plan["restored"]))
    index_out = Path(plan["index_out"]) if plan.get("index_out") else None
    if index_out is not None:
        index_out.parent.mkdir(parents=True, exist_ok=True)
    with volsnap.BlobStore([Path(s) for s in plan["stores"]]) as store:
        out["volumes"] = volsnap.restore(plan["manifest"], store, {k: Path(v) for k, v in plan["roots"].items()},
                                         index_out=index_out)
    out["files"] = sum(1 for f in plan.get("files") or [] if copy_file(f["src"], f["dest"], f.get("mode", 0o600)) >= 0)
    if plan.get("seed_marker"):
        marker = Path(plan["seed_marker"])
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
    return out
