"""The archive of the agent's volumes: a scan,
its blobs, a pack and a restore give the same manifest again; the stat cache, the store's lineage and the
refusals."""

import io
import json
import os

import pytest

from rgym import volsnap
from rgym.volsnap import BlobStore, SnapError, TreeScan, frame_header, parse_frames, read_source, restore

PIECE, FILE_MIN = 8, 32                       # small, so a 100-byte file is "large"
SAME = ("r", "p", "k", "m", "u", "g", "mt", "s", "h", "c", "l")


def build_tree(base):
    """Two roots holding every kind of entry the round trip must keep."""
    ws, home = base / "src" / "workspace", base / "src" / "home"
    (ws / "a" / "b").mkdir(parents=True)
    (ws / "empty").mkdir()
    (ws / "a-c").write_text("sibling sorted between a and a/\n")
    (ws / "a" / "b" / "deep.txt").write_text("deep\n")
    (ws / "big.bin").write_bytes(bytes(range(100)) * 2 + b"tail")      # 204 bytes: 26 pieces
    (ws / "empty.txt").write_bytes(b"")
    (ws / "odd").write_text("odd mode\n")
    os.chmod(ws / "odd", 0o4705)
    (ws / "link").symlink_to("a/b/deep.txt")
    (ws / "dangling").symlink_to("../nowhere")
    (ws / "hard1").write_text("hard\n")
    os.link(ws / "hard1", ws / "a" / "hard2")
    try:
        (ws / os.fsdecode(b"bad-\xff-name")).write_text("not utf-8\n")
    except OSError:                           # APFS refuses names that are not UTF-8
        pass
    (ws / "ro").mkdir()
    (ws / "ro" / "inside").write_text("x\n")
    os.chmod(ws / "ro", 0o555)                # restore must write into it before giving it this mode
    home.mkdir(parents=True)
    (home / ".config").mkdir()
    (home / ".config" / "cli.toml").write_text("model = 'x'\n")
    base_ns = 1_780_000_000_123_456_789
    for i, p in enumerate(sorted(_all(ws) + _all(home), key=lambda p: -len(p.parts))):
        os.utime(p, ns=(base_ns + i * 1_001, base_ns + i * 1_001), follow_symlinks=False)
    return {"workspace": ws, "home": home}


def _all(root):
    out = [root]
    for dirpath, dirnames, filenames in os.walk(root):
        out += [type(root)(dirpath) / n for n in dirnames + filenames]
    return out


def scan(roots, **kw):
    ts = TreeScan(roots, piece=PIECE, piece_file_min=FILE_MIN, **kw)
    return ts, [dict(e) for e in ts.entries()]


def write_manifest(path, roots, entries, ts):
    head = {"v": 1, "id": "ck-1", "t": 5, "roots": {k: str(v) for k, v in roots.items()}}
    body = [head, *entries, ts.end_line()]
    chunks = [(volsnap.dumps(x) + "\n").encode() for x in body]
    return volsnap.save_manifest(iter(chunks), path)


def fetch(ts, hashes):
    """The detector's blob stream for `hashes`, as bytes."""
    out = io.BytesIO()
    for h in hashes:
        src = ts.sources.get(h)
        out.write(frame_header(h, None if src is None else src[2]))
        if src is not None:
            for b in read_source(src):
                out.write(b)
    return out.getvalue()


def groups(entries):
    by = {}
    for e in entries:
        if "n" in e:
            by.setdefault(e["n"], set()).add((e["r"], e["p"]))
    return sorted(map(sorted, by.values()))


def test_round_trip_gives_the_same_manifest(tmp_path):
    roots = build_tree(tmp_path)
    ts, first = scan(roots)
    kinds = {e["p"]: e for e in first}
    assert kinds["."]["k"] == "d" and kinds["big.bin"]["c"] and len(kinds["big.bin"]["c"]) == 26
    assert kinds["dangling"]["k"] == "l" and kinds["dangling"]["l"] == "../nowhere"
    assert kinds["empty.txt"]["s"] == 0 and volsnap.blob_hashes(kinds["empty.txt"]) == []
    assert kinds["hard1"]["n"] == kinds["a/hard2"]["n"]
    assert kinds["odd"]["m"] == 0o4705 and kinds["ro"]["m"] == 0o555
    ws_paths = [e["p"] for e in first if e["r"] == "workspace"]
    assert ws_paths.index("a") < ws_paths.index("a-c") < ws_paths.index("a/b")      # byte order of the path
    assert ws_paths == ["."] + sorted(ws_paths[1:], key=os.fsencode)

    ck = tmp_path / "run" / "checkpoints"
    manifest = ck / "ck-1" / "volumes" / "manifest.jsonl.zst"
    head, end = write_manifest(manifest, roots, first, ts)
    assert head["id"] == "ck-1" and end["entries"] == len(first) and end["files"] == ts.stats["files"]
    assert [x for x in volsnap.read_manifest(manifest)][1:-1] == first

    store = BlobStore([ck])
    need = store.missing(manifest)
    assert need and len(need) == len(set(need))
    with store.open_writer(ck / "ck-1") as w:
        for h, content in parse_frames(io.BytesIO(fetch(ts, need))):
            w.add(h, content)
    assert store.missing(manifest) == [] and BlobStore([ck]).missing(manifest) == []

    dest = {"workspace": tmp_path / "dst" / "ws", "home": tmp_path / "dst" / "home"}
    for d in dest.values():
        d.mkdir(parents=True)
    index = tmp_path / "restored-index.jsonl"
    counts = restore(manifest, BlobStore([ck]), dest, index_out=index)
    assert counts["hardlinks"] == 1 and counts["symlinks"] == 2 and counts["skipped_err"] == 0

    ts2, second = scan(dest, cache=volsnap.load_index(index))
    assert [{k: e.get(k) for k in SAME} for e in second] == [{k: e.get(k) for k in SAME} for e in first]
    assert groups(second) == groups(first)
    assert ts2.stats["hashed_files"] == 0          # the restored index is a valid starting cache
    for d in dest.values():                        # let pytest clean up the read-only directory
        os.chmod(d / "ro", 0o755) if (d / "ro").exists() else None
    os.chmod(roots["workspace"] / "ro", 0o755)


def test_a_name_that_is_not_utf8_survives_the_manifest():
    name = os.fsdecode(b"bad-\xff-name")
    line = volsnap.dumps({"p": name})
    assert line.isascii() and os.fsencode(json.loads(line)["p"]) == b"bad-\xff-name"


def test_the_stat_cache_skips_unchanged_files(tmp_path):
    root = tmp_path / "w"
    (root / "d").mkdir(parents=True)
    for i in range(3):
        (root / "d" / f"f{i}").write_text(f"content {i}\n")
    reads = []

    def counting(path, **kw):
        reads.append(path)
        return volsnap.hash_file(path, **kw)

    ts, _ = scan({"w": root}, hasher=counting)
    assert len(reads) == 3 and ts.stats["hashed_files"] == 3
    cache = {(r["r"], r["p"]): r for r in ts.index}
    reads.clear()
    ts2, entries = scan({"w": root}, cache=cache, hasher=counting)
    assert reads == [] and ts2.stats["hashed_files"] == 0
    assert set(ts2.sources) == set(ts.sources)     # an unread file still has a source for its blob
    (root / "d" / "f1").write_text("changed\n")
    ts3, _ = scan({"w": root}, cache={(r["r"], r["p"]): r for r in ts2.index}, hasher=counting)
    assert [os.path.basename(p) for p in reads] == [b"f1"]


def test_store_lineage_missing_and_a_wrong_hash(tmp_path):
    parent, child = tmp_path / "parent" / "checkpoints", tmp_path / "child" / "checkpoints"
    blobs = {volsnap.hashlib.sha256(x).hexdigest(): x for x in (b"one", b"two", b"three")}
    h1, h2, h3 = blobs
    with BlobStore([parent]).open_writer(parent / "ck-a") as w:
        w.add(h1, b"one")
        with pytest.raises(SnapError):
            w.add(h2, b"not two")
    store = BlobStore([child, parent])
    assert store.has(h1) and store.read(h1) == b"one" and not store.has(h2)
    with store.open_writer(child / "ck-b") as w:
        w.add(h1, b"one")                          # held by the parent: nothing written
        w.add(h2, b"two")
    assert [json.loads(x)["h"] for x in (child / "ck-b" / "volumes" / "blobs.idx.jsonl").read_text().splitlines()] \
        == [h2]
    with store.open_writer(child / "ck-c"):        # nothing added: nothing left behind
        pass
    assert not (child / "ck-c").exists()
    manifest = tmp_path / "m.jsonl"
    rows = [{"v": 1}] + [{"r": "w", "p": f"f{i}", "k": "f", "s": len(x), "h": h, "m": 0o644, "u": 0, "g": 0,
                          "mt": 0} for i, (h, x) in enumerate(blobs.items())] + [{"end": True}]
    manifest.write_text("".join(json.dumps(r) + "\n" for r in rows))
    assert BlobStore([child, parent]).missing(manifest) == [h3]
    assert BlobStore([child]).missing(manifest) == [h1, h3]

    dest = tmp_path / "dest"
    dest.mkdir()
    with pytest.raises(SnapError):                 # a missing blob: nothing is written
        restore(manifest, BlobStore([child, parent]), {"w": dest})
    assert os.listdir(dest) == []
    (dest / "x").write_text("")
    with pytest.raises(SnapError):                 # a destination that is not empty
        restore(manifest, BlobStore([child, parent]), {"w": dest})


@pytest.mark.parametrize("bad", ["../escape", "/abs", "a/../b", "a//b"])
def test_restore_refuses_a_path_that_leaves_its_root(tmp_path, bad):
    manifest = tmp_path / "m.jsonl"
    rows = [{"v": 1}, {"r": "w", "p": bad, "k": "d", "m": 0o755, "u": 0, "g": 0, "mt": 0}, {"end": True}]
    manifest.write_text("".join(json.dumps(r) + "\n" for r in rows))
    dest = tmp_path / "dest"
    dest.mkdir()
    with pytest.raises(SnapError):
        restore(manifest, BlobStore([]), {"w": dest})
    assert os.listdir(dest) == []
