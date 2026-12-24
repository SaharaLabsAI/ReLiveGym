"""Archived runs: the folders of a finished run directory folded into one solid zstd archive, and back.

For run directories nobody opens any more. A run is mostly JSON lines
that repeat themselves: CLI transcripts, the gate ledger, model bodies that each repeat the conversation before
them, and daily checkpoints that each hold every environment's whole state again (an environment whose state is an
append-only log, a requests.jsonl say, is stored once per day, each copy the previous one plus a day). One
zstd stream with a 2 GiB window (long-distance matching) stores each repeat as a reference to the copy before it,
which a per-file or per-part compressor with a small window cannot. ``archive`` turns a run directory into:

    <run>/<every top-level file>    as it was (episode.json, status.json, end.json, scores.jsonl, run.log, ...)
    <run>/archive.tar.zst           every top-level folder (artifacts/, checkpoints/, exec/, grades/, ...)
    <run>/archive.json              what the archive holds, what was left out and how restore makes it again
    <run>/ARCHIVED.md               a short note: why, and the restore command

Two things are not stored as found; restore makes them again, the same content:

- ``checkpoints/<ck>/journal/<root>.bundle``: each is the commits of one journal root since the checkpoint before
  (src/rgym/driver/checkpoint.py ``_export_journal``), and the journal repository
  ``artifacts/detector/journal/<root>.git`` holds every one of them under ``refs/checkpoints/<ck>``. A bundle is
  left out only when ``git bundle create <ref> ^<previous commit>`` on that repository gives the same header (refs
  and prerequisites, byte for byte) and the same object count; restore runs that command again. Any other
  bundle is stored.
- the journal repositories, mostly loose objects each compressed on its own, are stored after ``git repack -a -d``
  on a copy: the same refs and the same set of objects (both compared), ``tmp_obj_*`` files (object writes that
  never finished, not objects) dropped. A repository that git could leave, or one whose copy does not check, is
  stored as found.

The order is the safety argument (as src/rgym/recordpack.py's): the archive is written under a temporary name and synced,
then read back in a stream, each regular file's size and sha256 checked against what was read from its source; the
sources are walked again and must be unchanged; only then is it renamed, archive.json written, and the sources
removed, each checked once more just before it goes (recordpack's ``_delete``). Restore extracts with recordpack's
safe extractor, checks every file against the manifest stored as the archive's last member, makes the bundles
again and checks each, and only then removes the archive. One archive or restore of a run at a time, none while a
runner holds run.lock.

The format is a contract: another reader of an archived run (the episode
viewer) goes through ``state``, ``open_view`` and ``view`` here, never through its own tar or zstd code.

    archive(run_dir)        archive.json's content
    restore(run_dir)        archive.json's content (the archive is gone)
    report(root)            one line per archived run under root, and the totals
    state(run_dir)          "directory", "archived" or "incomplete"
    open_view(run_dir, dest, folders=)  a plain run directory at dest: the top-level files and those folders,
                            every file checked against the archive's manifest; the run directory is not touched
    view(run_dir, root=)    a context manager: a view in the view cache (shared by concurrent users), removed when
                            the last user leaves; views a crash left behind are removed on the next call

    python -m rgym.runarchive archive <run directory> ...
    python -m rgym.runarchive restore <run directory> ...
    python -m rgym.runarchive report <runs directory>
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator

import zstandard as zstd

from rgym import recordpack as rp

__all__ = ["VERSION", "ARCHIVE", "INDEX", "NOTE", "WINDOW_LOG", "VIEW_FOLDERS", "VIEW_OK", "VIEWS_ENV", "ArchiveError",
           "archive", "restore", "report", "state", "open_view", "view", "views_root", "main"]

VERSION = 1
ARCHIVE = "archive.tar.zst"
INDEX = "archive.json"
NOTE = "ARCHIVED.md"
MANIFEST = ".archive-manifest.jsonl"    # the archive's last member: {p, t: f|d|l, n, h | to}
STAGE = ".archive-stage"                # repacked journal copies and bundle checks, removed at the end
LEVEL = 3
WINDOW_LOG = 31                         # 2 GiB: a day's checkpoint (up to ~0.3 GB of one env's log) sits well inside
THREADS = min(8, os.cpu_count() or 1)
JOURNAL = "artifacts/detector/journal"
REF_PREFIX = "refs/checkpoints/"        # src/rgym/driver/checkpoint.py's
OURS = frozenset({ARCHIVE, INDEX, NOTE, STAGE, f".{ARCHIVE}.tmp", f".{INDEX}.tmp"})
VIEW_FOLDERS = ("artifacts", "exec")    # what the episode viewer reads below the run directory
VIEW_OK = ".view-ok"                    # a view's last file: {run, archive_sha256, archive_made, folders, made}
VIEW_LOCK = ".view-lock"                # in a view: each process using it holds a shared flock on it
VIEWS_ENV = "RGYM_ARCHIVE_VIEWS"          # the view cache, default ~/.cache/rgym/archive-views


class ArchiveError(Exception):
    pass


# ------------------------------------------------------------------ git: journal repositories and bundles


def _objects(repo: Path, home: str) -> str:
    out = rp._git(repo, home, "cat-file", "--batch-all-objects", "--batch-check=%(objectname) %(objecttype)")
    return "\n".join(sorted(out.splitlines()))


def _clone(src: Path, dest: Path) -> None:
    """A copy of a directory: a clone of every file on APFS (no bytes copied), else cp -a."""
    argv = ["cp", "-cR" if sys.platform == "darwin" else "-a", str(src), str(dest)]
    r = subprocess.run(argv, capture_output=True)
    if r.returncode:
        raise ArchiveError(f"{' '.join(argv)}: {r.stderr.decode('utf-8', 'replace').strip()[:200]}")


def _stage_repo(run: Path, rel: str, stage: Path, home: str) -> tuple[Path | None, dict]:
    """A repacked copy of the journal repository `rel` and what was done, or (None, why not)."""
    src = run / rel
    info: dict = {"path": rel, "bytes_before": rp._count(run, (rel,))["bytes"]}
    if why := rp._outside_reach(src):
        return None, {**info, "stored_as_found": f"it {why}"}
    dest = stage / rel
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        _clone(src, dest)
        garbage = [p for p in (dest / "objects").glob("*/tmp_obj_*") if p.is_file()]
        info["garbage_dropped"] = {"files": len(garbage), "bytes": sum(p.stat().st_size for p in garbage)}
        for p in garbage:
            p.unlink()
        refs, objects = rp._refs(src, home), _objects(src, home)
        rp._git(dest, home, "-c", "repack.writeBitmaps=false", "repack", "-a", "-d", "-q")
        rp._git(dest, home, "prune-packed", "-q")
        if rp._refs(dest, home) != refs:
            raise ArchiveError("refs differ after the repack")
        if _objects(dest, home) != objects:
            raise ArchiveError("the set of objects differs after the repack")
        rp._git(dest, home, "fsck", "--connectivity-only", "--no-progress")
    except (ArchiveError, rp.PackError, OSError, subprocess.TimeoutExpired) as e:
        shutil.rmtree(dest, ignore_errors=True)
        return None, {**info, "stored_as_found": str(e)}
    info["objects"] = len(objects.splitlines())
    info["bytes_after"] = sum(p.stat().st_size for p in dest.rglob("*") if p.is_file() and not p.is_symlink())
    return dest, info


def _bundle_sig(path: Path) -> tuple[str, int]:
    """(sha256 of the header, the pack's object count) of a git bundle."""
    with open(path, "rb") as f:
        head = b""
        while b"\n\n" not in head:
            b = f.read(1 << 16)
            if not b:
                raise ArchiveError(f"{path.name}: no bundle header")
            head += b
        header, _, rest = head.partition(b"\n\n")
        rest += f.read(max(0, 12 - len(rest)))
    if rest[:4] != b"PACK":
        raise ArchiveError(f"{path.name}: no pack after the header")
    return hashlib.sha256(header).hexdigest(), int.from_bytes(rest[8:12], "big")


def _bundle_plan(run: Path) -> list[dict]:
    """Every bundle checkpoints.jsonl names, with the command that made it: ref and the previous commit (the base,
    as checkpoint.py's _last_commits at the time)."""
    rows, prev = [], {}
    for r in _records(run):
        for root, j in sorted((r.get("journal") or {}).items()):
            if isinstance(j, dict) and j.get("bundle") and j.get("commit"):
                rows.append({"path": f"checkpoints/{r['id']}/{j['bundle']}", "root": root,
                             "ref": REF_PREFIX + r["id"], "commit": j["commit"], "base": prev.get(root)})
        for root, j in (r.get("journal") or {}).items():
            if isinstance(j, dict) and j.get("commit"):
                prev[root] = j["commit"]
    return rows


def _records(run: Path) -> list[dict]:
    """checkpoints.jsonl (src/rgym/driver/checkpoint.py records)."""
    p = run / "checkpoints.jsonl"
    if not p.is_file():
        return []
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]


def _make_bundle(repo: Path, home: str, b: dict, dest: Path) -> tuple[str, int]:
    # no bitmaps: with them, pack-objects leaves out a few more objects the base has, and the count differs
    rp._git(repo, home, "-c", "pack.useBitmaps=false", "bundle", "create", str(dest), b["ref"],
            *([f"^{b['base']}"] if b["base"] else []))
    return _bundle_sig(dest)


def _droppable_bundles(run: Path, repos: dict[str, Path], stage: Path, home: str) -> list[dict]:
    """The bundles a repository makes again exactly (header and object count), each with what restore checks."""
    out = []
    check = stage / "bundle-check"
    for b in _bundle_plan(run):
        src, repo = run / b["path"], repos.get(b["root"])
        if repo is None or not rp._real_dir(run, str(Path(b["path"]).parent)) or not src.is_file() \
                or src.is_symlink():
            continue
        try:
            want = _bundle_sig(src)
            got = _make_bundle(repo, home, b, check)
        except (ArchiveError, rp.PackError, OSError, subprocess.TimeoutExpired):
            continue
        finally:
            check.unlink(missing_ok=True)
        if got == want:
            size, sha = rp._sha_file(src)
            out.append({**b, "bytes": size, "sha256": sha, "header_sha256": want[0], "objects": want[1]})
    return out


# ------------------------------------------------------------------ archive


def _folders(run: Path) -> list[str]:
    return sorted(e.name for e in os.scandir(run) if e.is_dir(follow_symlinks=False) and e.name not in OURS)


def _sources(run: Path, folders: list[str]) -> dict[str, os.stat_result]:
    return {rel: st for top in folders for rel, st in rp._walk(run, top)}


def _changed(run: Path, folders: list[str], sources: dict[str, os.stat_result]) -> str | None:
    now = _sources(run, folders)
    if diff := sorted(now.keys() ^ sources.keys()):
        return f"{diff[0]} appeared or went away"
    return next((f"{rel} changed" for rel, st in sources.items() if rp._key(now[rel]) != rp._key(st)), None)


def _compressor() -> zstd.ZstdCompressor:
    params = zstd.ZstdCompressionParameters.from_level(LEVEL, window_log=WINDOW_LOG, enable_ldm=True,
                                                       threads=THREADS)
    return zstd.ZstdCompressor(compression_params=params)


def _write(dest: Path, members: list[tuple[str, os.stat_result, Path]]) -> dict[str, tuple]:
    """The archive at `dest` (fsynced): `members` are (archive name, lstat, file to read), then the manifest.
    Returns what each member must read back as, as recordpack's _write_part."""
    expected: dict[str, tuple] = {}
    manifest: list[str] = []
    with open(dest, "wb") as fh:
        out = _compressor().stream_writer(fh, closefd=False)
        with tarfile.open(fileobj=out, mode="w|", format=tarfile.PAX_FORMAT) as tar:
            for rel, st, path in members:
                ti = _tarinfo(rel, st, path)
                if ti.isdir():
                    tar.addfile(ti)
                    expected[rel] = ("d",)
                    manifest.append(json.dumps({"p": rel, "t": "d"}))
                elif ti.issym():
                    tar.addfile(ti)
                    expected[rel] = ("l", ti.linkname)
                    manifest.append(json.dumps({"p": rel, "t": "l", "to": ti.linkname}))
                else:
                    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
                    with os.fdopen(fd, "rb") as src:
                        hr = rp._HashReader(src)
                        tar.addfile(ti, hr)
                        if src.read(1):
                            raise ArchiveError(f"{rel} grew while it was archived")
                    expected[rel] = ("f", ti.size, hr.sha.hexdigest())
                    manifest.append(json.dumps({"p": rel, "t": "f", "n": ti.size, "h": hr.sha.hexdigest()}))
            data = ("\n".join(manifest) + "\n").encode()
            ti = tarfile.TarInfo(MANIFEST)
            ti.size, ti.mode, ti.mtime = len(data), 0o644, int(time.time())
            tar.addfile(ti, _BytesReader(data))
            expected[MANIFEST] = ("f", len(data), hashlib.sha256(data).hexdigest())
        out.close()
        fh.flush()
        os.fsync(fh.fileno())
    return expected


def _tarinfo(name: str, st: os.stat_result, path: Path) -> tarfile.TarInfo:
    """recordpack's member header (mode and mtime kept, uid/gid 0), for a file read from `path`."""
    ti = tarfile.TarInfo(name)
    ti.mode, ti.mtime, ti.uid, ti.gid, ti.uname, ti.gname = stat.S_IMODE(st.st_mode), st.st_mtime, 0, 0, "", ""
    if stat.S_ISDIR(st.st_mode):
        ti.type = tarfile.DIRTYPE
    elif stat.S_ISLNK(st.st_mode):
        ti.type, ti.linkname = tarfile.SYMTYPE, os.readlink(path)
    else:
        ti.type, ti.size = tarfile.REGTYPE, st.st_size
    return ti


class _BytesReader:
    def __init__(self, data: bytes):
        self.data, self.pos = data, 0

    def read(self, size: int = -1) -> bytes:
        end = len(self.data) if size < 0 else self.pos + size
        b, self.pos = self.data[self.pos:end], min(end, len(self.data))
        return b


def _note(run: Path, idx: dict) -> str:
    ratio = idx["raw_bytes"] / max(1, idx["archive_bytes"])
    return f"""# Archived run

The folders of this run ({", ".join(idx["folders"])}) are in `{ARCHIVE}`: {idx["raw_bytes"] / 1e9:.2f} GB in
{idx["files"]} files, stored as {idx["archive_bytes"] / 1e9:.2f} GB ({ratio:.1f}x). The top-level files are as they
were. `{INDEX}` lists what was left out and how it is made again; the module rgym.runarchive explains the method.

Restore the run directory as it was (checks every file, makes the left-out checkpoint bundles again):

    {sys.executable} -m rgym.runarchive restore {run}

Look at it in the episode viewer without restoring (the run directory is not touched): `rgym watch {run}`.

Look inside without restoring: `zstd -dc --long={WINDOW_LOG} {ARCHIVE} | tar tv | less`.
"""


def archive(run_dir: Path | str) -> dict:
    run = Path(run_dir).resolve()
    if not (run / "episode.json").is_file():
        raise ArchiveError(f"{run}: not a run directory (no episode.json)")
    if (run / INDEX).exists():
        raise ArchiveError(f"{run}: already archived ({INDEX} is there)")
    with rp._locked(run), tempfile.TemporaryDirectory(prefix="rgym-archive-home-") as home:
        stage = run / STAGE
        shutil.rmtree(stage, ignore_errors=True)
        stage.mkdir()
        try:
            return _archive(run, stage, home)
        finally:
            shutil.rmtree(stage, ignore_errors=True)
            (run / f".{ARCHIVE}.tmp").unlink(missing_ok=True)


def _archive(run: Path, stage: Path, home: str) -> dict:
    t0 = time.monotonic()
    folders = _folders(run)
    if not folders:
        raise ArchiveError(f"{run}: no folders to archive")
    sources = _sources(run, folders)
    # the journal repositories: a repacked copy each where that checks
    repos, staged, repo_notes = {}, {}, []
    if rp._real_dir(run, JOURNAL):
        for e in sorted(os.scandir(run / JOURNAL), key=lambda e: e.name):
            if e.name.endswith(".git") and e.is_dir(follow_symlinks=False):
                rel = f"{JOURNAL}/{e.name}"
                copy, info = _stage_repo(run, rel, stage, home)
                repo_notes.append(info)
                repos[e.name[:-4]] = copy or (run / rel)
                if copy is not None:
                    staged[rel] = copy
    dropped = _droppable_bundles(run, repos, stage, home)
    drop = {b["path"] for b in dropped}
    # the members: the sources in path order, a staged repository in place of its original
    members: list[tuple[str, os.stat_result, Path]] = []
    skipped: list[str] = []
    for rel in sorted(sources):
        st = sources[rel]
        if rel in drop or any(rel == s or rel.startswith(s + "/") for s in staged):
            continue
        if not (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode)):
            skipped.append(rel)
            continue
        members.append((rel, st, run / rel))
    for rel, copy in staged.items():
        for sub, st in rp._walk(copy.parent, copy.name):
            members.append((rel.rpartition("/")[0] + "/" + sub, st, copy.parent / sub))
    members.sort(key=lambda m: m[0])
    tmp = run / f".{ARCHIVE}.tmp"
    expected = _write(tmp, members)
    size, sha = rp._verify_part(tmp, expected, window_log=WINDOW_LOG)
    if why := _changed(run, folders, sources):
        raise ArchiveError(f"{run.name}: {why} while it was archived; nothing removed")
    os.replace(tmp, run / ARCHIVE)
    rp._fsync_dir(run)
    raw = sum(st.st_size for st in sources.values() if stat.S_ISREG(st.st_mode))
    idx = {"version": VERSION, "made": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "run": run.name, "folders": folders, "archive": ARCHIVE, "archive_bytes": size, "archive_sha256": sha,
           "zstd": {"level": LEVEL, "window_log": WINDOW_LOG, "long_distance_matching": True},
           "raw_bytes": raw, "files": sum(1 for st in sources.values() if stat.S_ISREG(st.st_mode)),
           "members": len(expected), "repositories": repo_notes, "bundles_left_out": dropped,
           "bundles_left_out_bytes": sum(b["bytes"] for b in dropped), "special_files_dropped": skipped,
           "seconds": round(time.monotonic() - t0, 1)}
    rp._write_json(run / INDEX, idx)
    (run / NOTE).write_text(_note(run, idx), encoding="utf-8")
    kept = rp._delete(run, sources)
    if kept:
        idx["kept_because_changed"] = kept
        rp._write_json(run / INDEX, idx)
    return idx


# ------------------------------------------------------------------ restore


def _check_restored(run: Path, manifest: Path, keep: Callable[[str], bool] | None = None) -> None:
    """Every manifest entry (those `keep` accepts) is on disk under `run` as the manifest says."""
    for line in manifest.read_text(encoding="utf-8").splitlines():
        m = json.loads(line)
        if keep is not None and not keep(m["p"]):
            continue
        p = run / m["p"]
        st = os.lstat(p)
        if m["t"] == "d":
            ok = stat.S_ISDIR(st.st_mode)
        elif m["t"] == "l":
            ok = stat.S_ISLNK(st.st_mode) and os.readlink(p) == m["to"]
        else:
            ok = stat.S_ISREG(st.st_mode) and st.st_size == m["n"] and rp._sha_file(p)[1] == m["h"]
        if not ok:
            raise ArchiveError(f"{m['p']}: restored file does not match the manifest")


def restore(run_dir: Path | str) -> dict:
    run = Path(run_dir).resolve()
    idx_path = run / INDEX
    if not idx_path.is_file():
        raise ArchiveError(f"{run}: not archived (no {INDEX})")
    idx = json.loads(idx_path.read_text(encoding="utf-8"))
    with rp._locked(run), tempfile.TemporaryDirectory(prefix="rgym-archive-home-") as home:
        size, sha = rp._sha_file(run / ARCHIVE)
        if (size, sha) != (idx["archive_bytes"], idx["archive_sha256"]):
            raise ArchiveError(f"{run.name}: {ARCHIVE} is not the one {INDEX} names (size or sha256)")
        rp.extract(run / ARCHIVE, run, links=True, window_log=idx["zstd"]["window_log"])
        _check_restored(run, run / MANIFEST)
        for b in idx["bundles_left_out"]:
            dest = run / b["path"]
            tmp = dest.with_name(f".{dest.name}.tmp")
            repo = run / JOURNAL / f"{b['root']}.git"
            if _make_bundle(repo, home, b, tmp) != (b["header_sha256"], b["objects"]):
                tmp.unlink(missing_ok=True)
                raise ArchiveError(f"{b['path']}: the bundle made again differs from the one left out")
            os.replace(tmp, dest)
        (run / MANIFEST).unlink()
        for name in (ARCHIVE, INDEX, NOTE):
            (run / name).unlink(missing_ok=True)
        rp._fsync_dir(run)
    return idx


# ------------------------------------------------------------------ readers


def state(run_dir: Path | str) -> str:
    """"archived": archive.json is readable and the archive has the size it names; "incomplete": an archive is
    there without that (an archive under way, or a broken one); "directory": neither."""
    run = Path(run_dir)
    if (run / INDEX).is_file():
        try:
            idx = json.loads((run / INDEX).read_text(encoding="utf-8"))
            ok = isinstance(idx, dict) and (run / ARCHIVE).stat().st_size == idx.get("archive_bytes")
        except (OSError, ValueError):
            ok = False
        return "archived" if ok else "incomplete"
    if any(os.path.lexists(run / n) for n in (ARCHIVE, f".{ARCHIVE}.tmp")):
        return "incomplete"
    return "directory"


def _index(run: Path) -> dict:
    if (st := state(run)) != "archived":
        raise ArchiveError(f"{run}: not an archived run ({st})")
    idx = json.loads((run / INDEX).read_text(encoding="utf-8"))
    if idx.get("version") != VERSION:
        raise ArchiveError(f"{run.name}: archive version {idx.get('version')!r}; this reader knows {VERSION}")
    return idx


@contextlib.contextmanager
def _shared(run: Path) -> Iterator[None]:
    """A reader's shared flock on the run directory: never at the same time as archive or restore (exclusive)."""
    fd = os.open(run, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ArchiveError(f"{run.name}: an archive or restore of this run is under way") from None
        yield
    finally:
        os.close(fd)


def _remove(path: Path) -> None:
    """rmtree that also removes what an extract left without owner write permission (a directory's mode is set
    to u+rwx before it is listed)."""
    if not os.path.lexists(path):
        return
    if os.path.isdir(path) and not os.path.islink(path):
        os.chmod(path, stat.S_IRWXU)
        for dirpath, dirnames, _ in os.walk(path):
            for d in dirnames:
                p = os.path.join(dirpath, d)
                if not os.path.islink(p):
                    os.chmod(p, stat.S_IRWXU)
        shutil.rmtree(path)
    else:
        os.unlink(path)


def open_view(run_dir: Path | str, dest: Path | str, folders: tuple[str, ...] = VIEW_FOLDERS) -> dict:
    """Write a view of an archived run at `dest` (which must not exist): a copy of every top-level file and the
    archive's `folders`, each file checked against the manifest. VIEW_OK, written last, says it is whole. On any
    failure `dest` is removed. Returns VIEW_OK's content."""
    run, dest = Path(run_dir).resolve(), Path(dest)
    idx = _index(run)
    if os.path.lexists(dest):
        raise ArchiveError(f"{dest}: already exists")
    want = tuple(f for f in folders if f in idx["folders"])

    def keep(name: str) -> bool:
        return any(name == f or name.startswith(f + "/") for f in want)

    with _shared(run):
        size, sha = rp._sha_file(run / ARCHIVE)
        if (size, sha) != (idx["archive_bytes"], idx["archive_sha256"]):
            raise ArchiveError(f"{run.name}: {ARCHIVE} is not the one {INDEX} names (size or sha256)")
        try:
            rp.extract(run / ARCHIVE, dest, links=True, window_log=idx["zstd"]["window_log"],
                       only=lambda name: name == MANIFEST or keep(name))
            _check_restored(dest, dest / MANIFEST, keep)
            (dest / MANIFEST).unlink()
            for e in os.scandir(run):
                if e.is_file(follow_symlinks=False) and e.name not in OURS and e.name != "run.lock":
                    shutil.copy2(e.path, dest / e.name, follow_symlinks=False)
            info = {"run": str(run), "archive_sha256": sha, "archive_made": idx.get("made"), "folders": list(want),
                    "made": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
            rp._write_json(dest / VIEW_OK, info)
        except BaseException as e:
            _remove(dest)
            if isinstance(e, rp.PackError):
                raise ArchiveError(f"{run.name}: {e}") from None
            raise
    return info


def views_root() -> Path:
    return Path(os.environ.get(VIEWS_ENV) or Path.home() / ".cache" / "rgym" / "archive-views")


@contextlib.contextmanager
def _root_lock(root: Path) -> Iterator[None]:
    fd = os.open(root / ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _drop_if_unused(d: Path) -> bool:
    """Remove the view `d` when no process holds its lock (or it never became whole). Under the root lock."""
    if not (d / VIEW_OK).is_file():
        _remove(d)
        return True
    fd = os.open(d / VIEW_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        _remove(d)
        return True
    finally:
        os.close(fd)


@contextlib.contextmanager
def view(run_dir: Path | str, root: Path | str | None = None,
         folders: tuple[str, ...] = VIEW_FOLDERS) -> Iterator[Path]:
    """A view of an archived run in the view cache `root` (views_root() by default), named after the run and the
    archive's sha256. Concurrent users share one view; the last to leave removes it. Unused views (a crashed
    viewer's) are removed first."""
    run = Path(run_dir).resolve()
    idx = _index(run)
    root = Path(root) if root is not None else views_root()
    root.mkdir(parents=True, exist_ok=True)
    dest = root / f"{run.name}-{idx['archive_sha256'][:12]}"
    with _root_lock(root):
        for e in sorted(os.scandir(root), key=lambda e: e.name):
            if e.is_dir(follow_symlinks=False) and not e.name.startswith("."):
                _drop_if_unused(Path(e.path))
        try:
            ok = json.loads((dest / VIEW_OK).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            ok = None
        if not (isinstance(ok, dict) and ok.get("archive_sha256") == idx["archive_sha256"]
                and ok.get("folders") == [f for f in folders if f in idx["folders"]]):
            _remove(dest)
            open_view(run, dest, folders)
        fd = os.open(dest / VIEW_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_SH)
    try:
        yield dest
    finally:
        os.close(fd)
        with _root_lock(root):
            _drop_if_unused(dest)


# ------------------------------------------------------------------ report and command line


def _line(idx: dict) -> str:
    return (f"{idx['raw_bytes'] / 1e9:7.2f} GB -> {idx['archive_bytes'] / 1e9:6.2f} GB "
            f"({idx['raw_bytes'] / max(1, idx['archive_bytes']):5.1f}x), "
            f"{len(idx['bundles_left_out'])} bundles left out, {idx['seconds']:.0f} s")


def report(root: Path | str) -> str:
    rows, raw, arc = [], 0, 0
    for d in sorted(Path(root).iterdir()):
        p = d / INDEX
        if p.is_file():
            idx = json.loads(p.read_text(encoding="utf-8"))
            rows.append(f"{d.name}: {_line(idx)}")
            raw, arc = raw + idx["raw_bytes"], arc + idx["archive_bytes"]
    rows.append(f"{len(rows)} archived runs: {raw / 1e9:.1f} GB -> {arc / 1e9:.1f} GB ({raw / max(1, arc):.1f}x)")
    return "\n".join(rows)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m rgym.runarchive", description=__doc__.split("\n")[0])
    ap.add_argument("verb", choices=("archive", "restore", "report"))
    ap.add_argument("paths", nargs="+")
    a = ap.parse_args(argv)
    if a.verb == "report":
        print(report(a.paths[0]))
        return 0
    bad = 0
    for p in a.paths:
        try:
            idx = (archive if a.verb == "archive" else restore)(p)
            print(f"{Path(p).name}: {'archived' if a.verb == 'archive' else 'restored'}, {_line(idx)}", flush=True)
        except (ArchiveError, rp.PackError, OSError, subprocess.SubprocessError, ValueError) as e:
            print(f"{Path(p).name}: {a.verb} failed: {e}", file=sys.stderr, flush=True)
            bad += 1
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
