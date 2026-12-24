"""The detector's records over HTTP: the
configuration, the routes and their answer shapes, and the off states."""

import asyncio
import json

from aiohttp.test_utils import TestClient, TestServer

from rgym.clock.page import PageWriter, initial_values
from rgym.detector.scan import Detector, Scanner
from rgym.detector.service import Recorder, load_config, make_app

START_NS = 1_780_000_000 * 10**9


async def until(c, pred, timeout_s=5.0):
    """GET /health until ``pred(body)``."""
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout_s
    while True:
        body = await (await c.get("/health")).json()
        if pred(body) or loop.time() > end:
            return body
        await asyncio.sleep(0.02)


def test_configuration_and_its_off_reasons():
    cfg = load_config({})
    assert cfg.dir == "/var/lib/rgym/detector" and cfg.sample_s == 1 and cfg.max_file_bytes == 10 * 2**20
    assert cfg.journal_off == "RGYM_JOURNAL_ROOTS is unset" and cfg.sampler_off is None
    cfg = load_config({"RGYM_JOURNAL_ROOTS": '{"workspace": "/workspace"}', "RGYM_GRADED": '["/workspace/a"]',
                       "RGYM_FIRING_ROOT": "codex", "RGYM_JOURNAL_MAX_FILE_MB": "0.5", "RGYM_SAMPLE_S": "2"})
    assert cfg.journal_off is None and cfg.roots == {"workspace": "/workspace"} and cfg.graded == ["/workspace/a"]
    assert (cfg.firing_root, cfg.max_file_bytes, cfg.sample_s) == ("codex", 2**19, 2.0)
    assert load_config({"RGYM_JOURNAL_ROOTS": '["/workspace"]'}).journal_off.startswith("RGYM_JOURNAL_ROOTS")
    assert load_config({"RGYM_JOURNAL_ROOTS": '{"w": "/w"}', "RGYM_GRADED": "x"}).journal_off.startswith("RGYM_GRADED")
    assert load_config({"RGYM_SAMPLE_S": "0"}).sampler_off


async def test_records_off_leave_quiescence_as_it_was(proc, tmp_path):
    proc.thread(10, comm="sleep")
    (tmp_path / "det").write_text("a file where the directory should be")
    env = {"RGYM_DETECTOR_DIR": str(tmp_path / "det"), "RGYM_JOURNAL_ROOTS": '{"w": "/w"}'}
    rec = Recorder(load_config(env), proc_root=proc.root, page_path=str(tmp_path / "now"))
    async with TestClient(TestServer(make_app(Detector(Scanner(proc.root)), rec))) as c:
        body = await until(c, lambda b: b["journal"]["detail"] != "starting")
        assert body["ok"] and not body["journal"]["ok"] and body["journal"]["detail"].startswith("off: ")
        assert body["sampler"]["detail"].startswith("off: ")
        r = await c.post("/scan", json={"scan_id": 1, "delta_ms": 1, "max_wait_ms": 20})
        assert (await r.json())["quiescent"]
        r = await c.post("/journal/commit", json={"reason": "checkpoint", "id": "ck-final"})
        assert r.status == 503 and (await r.json())["error"] == "journal_off"
        r = await c.post("/conn", json={"conns": [{"conn": "c-1", "port": 1, "gate_port": 443, "t": 5}]})
        assert r.status == 202
        assert (await (await c.get("/health")).json())["conn_notices"]["dropped"] == 1


async def test_routes_and_answer_shapes(proc, tmp_path):
    proc.thread(10, comm="codex", ppid=0, pgid=10, sid=10)
    proc.fd(10, 5, "socket:[9001]")
    proc.net("tcp", [(40000, 443, 9001, 1)])
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "out.jsonl").write_text("a\n")
    (tmp_path / "vtime").mkdir()
    writer = PageWriter(tmp_path / "vtime", **initial_values("sim", start_ns=START_NS, short_wait_ns=10**8))
    env = {"RGYM_DETECTOR_DIR": str(tmp_path / "det"), "RGYM_JOURNAL_ROOTS": json.dumps({"workspace": str(ws)}),
           "RGYM_GRADED": json.dumps([str(ws / "out.jsonl")]), "RGYM_FIRING_ROOT": "codex", "RGYM_SAMPLE_S": "0.05"}
    (tmp_path / "det").mkdir()
    rec = Recorder(load_config(env), proc_root=proc.root, page_path=str(tmp_path / "vtime" / "now"))
    try:
        async with TestClient(TestServer(make_app(Detector(Scanner(proc.root)), rec))) as c:
            body = await until(c, lambda b: b["journal"]["ok"] and b["sampler"]["ok"] and b["sampler"]["last_t"])
            assert body["journal"] == {"ok": True, "detail": None, "last_commit_t": START_NS}
            assert body["sampler"] == {"ok": True, "detail": None, "last_t": START_NS, "procs": 1}
            assert body["conn_notices"] == {"resolved": 0, "unresolved": 0, "dropped": 0}

            r = await c.post("/journal/commit", json={"reason": "checkpoint", "id": "ck-20260101T0000Z"})
            out = await r.json()
            assert r.status == 200 and set(out) == {"t", "roots"} and out["t"] == START_NS
            assert set(out["roots"]["workspace"]) == {"commit", "changed"} and not out["roots"]["workspace"]["changed"]
            for bad in ({"reason": "check point"}, {"reason": "checkpoint", "id": 7}, {"id": "x"}):
                assert (await c.post("/journal/commit", json=bad)).status == 400
            status = await (await c.get("/journal/status")).json()
            assert status == {"roots": {"workspace": {"commit": out["roots"]["workspace"]["commit"], "t": START_NS}},
                              "graded": {str(ws / "out.jsonl"): {"lines": 1, "last_t": START_NS}}, "pending": []}

            r = await c.post("/conn", json={"conns": [{"conn": "c-1", "port": 40000, "gate_port": 443,
                                                       "t": START_NS}]})
            assert r.status == 202
            assert (await c.post("/conn", json={"conns": [{"conn": "c-2", "port": "x"}]})).status == 400
            body = await until(c, lambda b: b["conn_notices"]["resolved"] == 1)
            assert body["conn_notices"] == {"resolved": 1, "unresolved": 0, "dropped": 0}

            procs = (await (await c.get("/ps")).json())["procs"]
            assert [(p["pid"], p["pgid"], p["sid"]) for p in procs] == [(10, 10, 10)]
    finally:
        writer.close()
    conns = (tmp_path / "det" / "process").glob("conns-*.jsonl")
    rows = [json.loads(line) for f in conns for line in f.read_text().splitlines()]
    assert [(r["conn"], r["pid"], r["how"]) for r in rows] == [("c-1", 10, "live")]
