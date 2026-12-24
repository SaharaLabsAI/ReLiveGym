"""Hourly packs of the gate's stored bodies, made when an episode is collected.

The gate stores every request and response body it keeps as ``<ledger>/bodies/<sha256>``, the raw bytes named
by their sha256 (src/rgym/gate/ledger.py BodySink). Model calls are nearly all of it, and each request repeats the
conversation before it, so a body compresses little on its own and a lot next to its neighbours (measured on
one news-trading run: 2.0 GB of bodies, model requests 2.6x apart and 28x in one stream, responses 7.7x and
14x). ``pack`` turns the raw files into, in the same ``bodies/`` directory:

- ``pack-<YYYYMMDDHH>[.<n>].zst``: one zstd frame (long-distance matching, a 128 MiB window) of the bodies the
  ledger hour names first (``req_sha256``, ``resp_sha256``), back to back in the order the rows name them. The
  hour is the rotated file's (``ledger-<YYYYMMDDHH>[.<n>].jsonl``); for the current ``ledger.jsonl`` it is the
  row's page time. A body no row names goes to ``pack-other[.<n>].zst``. A pack holds at most
  PACK_MAX_RAW bytes of bodies, so reading one never decompresses more than that; the next is ``.<n>``.
- ``packs.jsonl``: one row per body, ``{sha256, pack, offset, length}``, offset and length in the raw bytes.

Every pack is read back and each body's sha256 checked before its raw files are removed; a raw file whose body
is already packed is removed too, so packing again (a second collect) only adds packs. ``read`` serves a body
from its raw file or from its pack, so readers never ask which. ``unpack`` restores the raw files.

    python -m rgym.bodypack [--unpack] <run directory or ledger directory> ...
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import threading
from pathlib import Path

import zstandard as zstd

INDEX = "packs.jsonl"
LEVEL = 3
WINDOW_LOG = 27                   # 128 MiB, as `zstd --long=27`
PACK_MAX_RAW = 128 * 1024 * 1024  # raw bytes per pack: the most a read decompresses
CHUNK = 1 << 20
_SHA = re.compile(r"^[0-9a-f]{64}$")
_NAMED = re.compile(rb'"(?:req|resp)_sha256":\s*"([0-9a-f]{64})"')
_LEDGER = re.compile(r"^ledger-(\d{10})(?:\.\d+)?\.jsonl$")
_CURRENT = "ledger.jsonl"
_PAGE_HOUR = re.compile(rb'"v_realtime_iso":\s*"(\d{4})-(\d\d)-(\d\d)T(\d\d)')


def _bodies(path: Path | str) -> Path:
    """The bodies directory of a run directory, an artifacts or ledger directory, or itself."""
    p = Path(path)
    for cand in (p / "artifacts" / "ledger" / "bodies", p / "ledger" / "bodies", p / "bodies", p):
        if cand.is_dir() and (cand.name == "bodies"):
            return cand
    raise FileNotFoundError(f"{path}: no ledger bodies directory")


def load_index(bodies: Path) -> dict[str, dict]:
    out: dict[str, dict] = {}
    try:
        with open(bodies / INDEX, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue                    # a line cut by a crash: its pack was never committed
                if isinstance(r, dict) and _SHA.match(str(r.get("sha256", ""))):
                    out[r["sha256"]] = r
    except FileNotFoundError:
        pass
    return out


def _order(ledger: Path, raw: set[str]) -> list[tuple[str, list[str]]]:
    """[(hour, [sha, ...]), ...]: each raw body under the first ledger hour that names it, in row order."""
    hours: dict[str, list[str]] = {}
    seen: set[str] = set()
    files = sorted(f for f in ledger.iterdir() if _LEDGER.match(f.name))    # rotated hours, in order
    if (ledger / _CURRENT).is_file():
        files.append(ledger / _CURRENT)                                     # the last hour
    for f in files:
        m = _LEDGER.match(f.name)
        with open(f, "rb") as fh:
            for line in fh:
                named = _NAMED.findall(line)
                if not named:
                    continue
                if m:
                    hour = m.group(1)
                else:
                    h = _PAGE_HOUR.search(line)
                    hour = b"".join(h.groups()).decode() if h else "other"
                for s in named:
                    sha = s.decode()
                    if sha in raw and sha not in seen:
                        seen.add(sha)
                        hours.setdefault(hour, []).append(sha)
    rest = sorted(raw - seen)
    out = [(h, v) for h, v in hours.items() if h != "other"]
    if rest or "other" in hours:
        out.append(("other", hours.get("other", []) + rest))
    return out


def _pack_name(bodies: Path, hour: str, taken: set[str]) -> str:
    n = 0
    while True:
        name = f"pack-{hour}.zst" if n == 0 else f"pack-{hour}.{n}.zst"
        if name not in taken and not (bodies / name).exists():
            taken.add(name)
            return name
        n += 1


def _compressor() -> zstd.ZstdCompressor:
    params = zstd.ZstdCompressionParameters.from_level(LEVEL, window_log=WINDOW_LOG, enable_ldm=True)
    return zstd.ZstdCompressor(compression_params=params)


def _decompressor() -> zstd.ZstdDecompressor:
    return zstd.ZstdDecompressor(max_window_size=1 << WINDOW_LOG)


def _write_pack(bodies: Path, name: str, shas: list[str]) -> list[dict]:
    """Write one pack (via a temp file), read it back, check every body; return its index rows."""
    tmp = bodies / f".{name}.tmp"
    rows, off = [], 0
    with open(tmp, "wb") as fh:
        with _compressor().stream_writer(fh, closefd=False) as w:
            for sha in shas:
                data = (bodies / sha).read_bytes()
                w.write(data)
                rows.append({"sha256": sha, "pack": name, "offset": off, "length": len(data)})
                off += len(data)
        fh.flush()
        os.fsync(fh.fileno())
    with open(tmp, "rb") as fh, _decompressor().stream_reader(fh) as r:
        for row in rows:
            h, left = hashlib.sha256(), row["length"]
            while left:
                b = r.read(min(CHUNK, left))
                if not b:
                    break
                h.update(b)
                left -= len(b)
            if left or h.hexdigest() != row["sha256"]:
                tmp.unlink()
                raise OSError(f"{name}: body {row['sha256']} did not read back; nothing removed")
    os.replace(tmp, bodies / name)
    return rows


def pack(path: Path | str) -> dict:
    """Pack the raw bodies of a ledger (see the module doc). Returns {bodies, raw_bytes, packed_bytes, packs,
    removed_duplicates}. Raises OSError (with no raw file removed) when a pack does not read back."""
    bodies = _bodies(path)
    ledger = bodies.parent
    index = load_index(bodies)
    raw: dict[str, int] = {}
    dupes = 0
    with os.scandir(bodies) as it:
        for e in it:
            if _SHA.match(e.name) and e.is_file(follow_symlinks=False):
                size = e.stat().st_size
                if e.name in index and index[e.name]["length"] == size:
                    os.unlink(e.path)                 # packed by an earlier collect
                    dupes += 1
                else:
                    raw[e.name] = size
    stats = {"bodies": len(raw), "raw_bytes": sum(raw.values()), "packed_bytes": 0, "packs": 0,
             "removed_duplicates": dupes}
    if not raw:
        return stats
    taken: set[str] = set()
    for hour, shas in _order(ledger, set(raw)):
        group, size = [], 0
        for sha in shas + [None]:                     # None closes the last group
            if sha is not None and (not group or size + raw[sha] <= PACK_MAX_RAW):
                group.append(sha)
                size += raw[sha]
                continue
            name = _pack_name(bodies, hour, taken)
            rows = _write_pack(bodies, name, group)
            with open(bodies / INDEX, "a", encoding="utf-8") as f:
                f.write("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows))
                f.flush()
                os.fsync(f.fileno())
            for r in rows:
                os.unlink(bodies / r["sha256"])
            stats["packs"] += 1
            stats["packed_bytes"] += (bodies / name).stat().st_size
            if sha is None:
                break
            group, size = [sha], raw[sha]
    return stats


_cache: dict[Path, tuple[float, dict[str, dict]]] = {}
_cache_lock = threading.Lock()


def _index_for(bodies: Path) -> dict[str, dict]:
    try:
        mtime = (bodies / INDEX).stat().st_mtime
    except FileNotFoundError:
        return {}
    with _cache_lock:
        hit = _cache.get(bodies)
        if hit is None or hit[0] != mtime:
            hit = (mtime, load_index(bodies))
            _cache[bodies] = hit
        return hit[1]


def read_packed(bodies: Path, sha: str, limit: int) -> tuple[bytes, int]:
    """(at most `limit` bytes, the body's length) of a packed body; FileNotFoundError when it is not packed."""
    row = _index_for(Path(bodies)).get(sha)
    if row is None or "/" in row["pack"] or not row["pack"].startswith("pack-"):
        raise FileNotFoundError(f"body {sha} is not stored")
    with open(Path(bodies) / row["pack"], "rb") as fh, _decompressor().stream_reader(fh) as r:
        left = row["offset"]
        while left:
            b = r.read(min(CHUNK, left))
            if not b:
                raise OSError(f"{row['pack']}: ends before body {sha}")
            left -= len(b)
        want, out = min(limit, row["length"]), []
        while want:
            b = r.read(min(CHUNK, want))
            if not b:
                break
            out.append(b)
            want -= len(b)
    return b"".join(out), row["length"]


def read(bodies: Path | str, sha: str, limit: int) -> tuple[bytes, int]:
    """A body by sha256, from its raw file or its pack: (at most `limit` bytes, length)."""
    p = Path(bodies) / sha
    try:
        with open(p, "rb") as f:
            return f.read(limit), os.fstat(f.fileno()).st_size
    except FileNotFoundError:
        return read_packed(Path(bodies), sha, limit)


def unpack(path: Path | str) -> int:
    """Restore every packed body as its raw file, then remove the packs and the index. Returns the bodies
    written."""
    bodies = _bodies(path)
    index = load_index(bodies)
    by_pack: dict[str, list[dict]] = {}
    for r in index.values():
        by_pack.setdefault(r["pack"], []).append(r)
    n = 0
    for name, rows in by_pack.items():
        rows.sort(key=lambda r: r["offset"])
        with open(bodies / name, "rb") as fh, _decompressor().stream_reader(fh) as rd:
            pos = 0
            for r in rows:
                while pos < r["offset"]:
                    pos += len(rd.read(min(CHUNK, r["offset"] - pos)))
                data = rd.read(r["length"])
                pos += len(data)
                if hashlib.sha256(data).hexdigest() != r["sha256"]:
                    raise OSError(f"{name}: body {r['sha256']} did not read back; nothing removed")
                tmp = bodies / f".{r['sha256']}.tmp"
                tmp.write_bytes(data)
                os.replace(tmp, bodies / r["sha256"])
                n += 1
    for name in by_pack:
        (bodies / name).unlink()
    (bodies / INDEX).unlink(missing_ok=True)
    return n


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m rgym.bodypack", description=__doc__.split("\n\n")[0])
    ap.add_argument("--unpack", action="store_true", help="restore the raw body files instead")
    ap.add_argument("paths", nargs="+", help="run directories, or their artifacts/ledger directories")
    a = ap.parse_args(argv)
    rc = 0
    for p in a.paths:
        try:
            if a.unpack:
                print(f"{p}: {unpack(p)} bodies restored")
            else:
                s = pack(p)
                ratio = f"{s['raw_bytes'] / s['packed_bytes']:.1f}x" if s["packed_bytes"] else "-"
                print(f"{p}: {s['bodies']} bodies, {s['raw_bytes'] / 1e6:.1f} MB -> "
                      f"{s['packed_bytes'] / 1e6:.1f} MB in {s['packs']} packs ({ratio}); "
                      f"{s['removed_duplicates']} already packed")
        except (OSError, ValueError) as e:
            print(f"{p}: {e}", file=sys.stderr)
            rc = 1
    return rc


if __name__ == "__main__":
    sys.exit(main())
