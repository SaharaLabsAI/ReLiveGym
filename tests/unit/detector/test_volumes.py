"""The agent's volumes in the detector:
the scan and blob routes, the stat cache and its restore-directory start, a scan that leaves the event loop
free, the restore files' checks and the graded-lines base."""

import asyncio
import io
import json
import time

import pytest
from aiohttp.test_utils import TestClient, TestServer

from rgym import volsnap
from rgym.clock.page import PageWriter, initial_values
from rgym.detector.journal import Journal, JournalError, read_jsonl
from rgym.detector.scan import Detector, Scanner
from rgym.detector.service import RecorderConfig, check_restore, load_config, make_app, make_volumes

START_NS = 1_780_000_000 * 10**9


@pytest.fixture
def page(tmp_path):
    (tmp_path / "vtime").mkdir()
    w = PageWriter(tmp_path / "vtime", **initial_values("sim", start_ns=START_NS, short_wait_ns=10**8))
    yield str(tmp_path / "vtime" / "now")
    w.close()


def tree(tmp_path):
    ws = tmp_path / "ws"
    (ws / "sub").mkdir(parents=True)
    (ws / "sub" / "a.txt").write_text("alpha\n")
    (ws / "b.bin").write_bytes(b"\x00\x01" * 1000)
    return ws


def config(tmp_path, ws, restore=None):
    env = {"RGYM_DETECTOR_DIR": str(tmp_path / "det"), "RGYM_JOURNAL_ROOTS": json.dumps({"workspace": str(ws)}),
           "RGYM_RESTORE_DIR": str(restore or tmp_path / "no-restore")}
    return load_config(env)


async def scan(c, id_="ck-1"):
    r = await c.post("/volumes/scan", json={"id": id_})
    assert r.status == 200 and r.headers["Content-Type"].startswith("application/x-ndjson")
    return [json.loads(x) for x in (await r.read()).splitlines()]


async def test_scan_then_blobs(proc, tmp_path, page):
    ws = tree(tmp_path)
    cfg = config(tmp_path, ws)
    vols = make_volumes(cfg, None, page)
    async with TestClient(TestServer(make_app(Detector(Scanner(proc.root)), None, vols))) as c:
        r = await c.post("/volumes/blobs", json={"hashes": []})
        assert r.status == 409 and (await r.json())["error"] == "no_scan"
        for bad in ({"hashes": ["XYZ"]}, {"hashes": ["0" * 64] * 2001}, {}):
            assert (await c.post("/volumes/blobs", json=bad)).status == 400
        assert (await c.post("/volumes/scan", json={"id": "bad id"})).status == 400

        lines = await scan(c)
        head, entries, end = lines[0], lines[1:-1], lines[-1]
        assert head == {"v": 1, "id": "ck-1", "t": START_NS, "roots": {"workspace": str(ws)}}
        assert [e["p"] for e in entries] == [".", "b.bin", "sub", "sub/a.txt"]
        assert end["end"] and end["entries"] == 4 and end["files"] == 2 and end["hashed_files"] == 2
        files = {e["p"]: e for e in entries if e["k"] == "f"}
        want = [files["sub/a.txt"]["h"], "f" * 64, files["b.bin"]["h"]]
        r = await c.post("/volumes/blobs", json={"hashes": want})
        assert r.status == 200
        frames = list(volsnap.parse_frames(io.BytesIO(await r.read())))
        assert frames == [(want[0], b"alpha\n"), ("f" * 64, None), (want[2], b"\x00\x01" * 1000)]

        index = tmp_path / "det" / "volumes" / "index.jsonl"
        assert set(volsnap.load_index(index)) == {("workspace", "b.bin"), ("workspace", "sub/a.txt")}
        assert (await scan(c, "ck-2"))[-1]["hashed_files"] == 0      # the stat cache: nothing read again


async def test_the_restore_directory_index_is_the_starting_cache(proc, tmp_path, page):
    ws = tree(tmp_path)
    ts = volsnap.TreeScan({"workspace": ws})
    list(ts.entries())
    restore = tmp_path / "restore"
    volsnap.write_index(restore / "detector" / "index.jsonl", ts.index)
    vols = make_volumes(config(tmp_path, ws, restore), None, page)
    async with TestClient(TestServer(make_app(Detector(Scanner(proc.root)), None, vols))) as c:
        assert (await scan(c))[-1]["hashed_files"] == 0

    (restore / "detector" / "index.jsonl").write_text("not json\n")
    with pytest.raises(volsnap.SnapError):                          # present and unusable: exit 2 at start
        make_volumes(config(tmp_path / "other", ws, restore), None, page)
    (restore / "detector" / "lines.jsonl").write_text("{broken\n")
    with pytest.raises(JournalError):
        check_restore(config(tmp_path, ws, restore))
    assert make_volumes(RecorderConfig(), None, page) is None        # no roots: the routes answer 503


async def test_a_scan_leaves_the_event_loop_free(proc, tmp_path, page, monkeypatch):
    ws = tree(tmp_path)
    real = volsnap.hash_file

    def slow(path, **kw):
        time.sleep(0.3)
        return real(path, **kw)

    monkeypatch.setattr(volsnap, "hash_file", slow)
    proc.thread(10, comm="sleep")
    vols = make_volumes(config(tmp_path, ws), None, page)
    async with TestClient(TestServer(make_app(Detector(Scanner(proc.root)), None, vols))) as c:
        task = asyncio.create_task(scan(c))
        await asyncio.sleep(0.1)
        t0 = time.monotonic()
        r = await c.post("/scan", json={"scan_id": 1, "delta_ms": 1, "max_wait_ms": 5})
        assert r.status == 200 and time.monotonic() - t0 < 0.2 and not task.done()
        r = await c.post("/volumes/scan", json={"id": "ck-2"})
        assert r.status == 409 and (await r.json())["error"] == "busy"
        assert (await task)[-1]["hashed_files"] == 2


async def test_the_graded_lines_base_makes_a_parents_line_known(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    out = ws / "out.jsonl"
    out.write_text("one\ntwo\n")
    base = tmp_path / "restore" / "detector" / "lines.jsonl"
    base.parent.mkdir(parents=True)
    parent_rows = [{"t": START_NS - 50, "after": None, "file": str(out), "ev": "line", "n": 1, "line": "one"},
                   {"t": START_NS - 10, "after": START_NS - 50, "file": str(out), "ev": "line", "n": 2,
                    "line": "two"}]
    base.write_text("".join(json.dumps(r) + "\n" for r in parent_rows))
    j = Journal(tmp_path / "det", {"workspace": str(ws)}, [str(out)], max_file_bytes=1000, now=lambda: START_NS,
                base_lines=base)
    await j.start()
    rows = read_jsonl(tmp_path / "det" / "journal" / "lines.jsonl")
    assert rows == parent_rows                                      # unchanged, and nothing recorded again
    out.write_text("one\ntwo\nthree\n")
    new = await j.read_now()
    assert [(r["n"], r["line"], r["after"]) for r in new] == [(3, "three", START_NS)]
    j.close()
