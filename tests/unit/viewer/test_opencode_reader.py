"""The OpenCode reader on the captures in fixtures/opencode/
(OpenCode 2.0.32): `collected/` is a finished store, `live/` a snapshot taken while the `watch` firing's shell
command ran. And the index's optional `stamp` hook, which the reader exists for."""

import hashlib
from collections import Counter
from pathlib import Path

from rgym.harness.opencode_trace import DATA, OpenCodeReader
from rgym.viewer.index import Index
from rgym.viewer.reader import SessionRef, validate_item
from rgym.viewer.source import Layout

FIX = Path(__file__).parent / "fixtures" / "opencode"
COLLECTED, LIVE = {DATA: FIX / "collected"}, {DATA: FIX / "live"}
MAIN, CHILD = "ses_eacfed2a4ffeTduNIsvbwsM2Jn", "ses_eacfeb824ffearBBGRFprxNnwS"
WATCH = "ses_eacfea1a3ffeZH1CUS9DBP9Vej"
TURN = {"session": 1, "turn_start": 1, "prompt": 1, "context": 1, "turn_end": 1, "reasoning": 1}
KINDS = {MAIN: TURN | {"file_change": 2, "command": 1, "tool_call": 1, "tool_output": 1, "message": 1, "model_call": 5},
         CHILD: TURN | {"command": 1, "message": 1, "model_call": 2},
         WATCH: TURN | {"other": 1, "command": 1, "message": 1, "model_call": 2}}


def _items(reader, roots):
    out = {}
    for ref in reader.sessions(roots):
        items, cursor = reader.read(ref, None)
        assert reader.read(ref, cursor) == ([], cursor) and isinstance(cursor, int)
        out[ref.id] = items
    return out


def _state(d: Path):
    return {f.name: (f.stat().st_mtime_ns, hashlib.sha256(f.read_bytes()).hexdigest()) for f in d.iterdir()}


def test_sessions_kinds_and_the_sub_agent_parent():
    r = OpenCodeReader()
    refs = r.sessions(COLLECTED)
    assert [ref.id for ref in refs] == [MAIN, CHILD, WATCH]
    assert [ref.parent for ref in refs] == [None, MAIN, None]
    assert refs[0].start == 1792393948601 * 10**6 and refs[0].location.startswith("sqlite:")
    sessions = _items(r, COLLECTED)
    for sid, items in sessions.items():
        assert Counter(i["kind"] for i in items) == KINDS[sid]
        assert [p for i in items for p in validate_item(i)] == []
        assert [i["seq"] for i in items] == sorted({i["seq"] for i in items})
        assert items[0]["kind"] == "session" and items[0]["cli"] == "opencode" and items[0]["cli_version"] == "2.0.32"
    assert sessions[CHILD][0]["parent"] == MAIN
    [ctx] = [i for i in sessions[MAIN] if i["kind"] == "context"]
    [end] = [i for i in sessions[MAIN] if i["kind"] == "turn_end"]
    assert ctx["model"] == "openai/gpt-5.6-luna" and end["last_message"] == "DONE" and "aborted" not in end
    assert r.raw(refs[0], 0, 2)[0].startswith('{"id": "' + MAIN) and len(r.raw(refs[0], 0, 100)) == 1 + 7


def test_shell_patch_and_usage_mapping():
    items = _items(OpenCodeReader(), COLLECTED)[MAIN]
    [cmd] = [i for i in items if i["kind"] == "command"]
    assert cmd["argv"] == ["ls /nonexistent-dir"] and cmd["cwd"] == "/workspace"
    assert cmd["exit_code"] == 2 and cmd["status"] == "failed" and "No such file or directory" in cmd["output"]
    changes = [[(c["path"], c["op"]) for c in i["changes"]] for i in items if i["kind"] == "file_change"]
    assert changes == [[("/workspace/notes/a.md", "add")], [("/workspace/notes/a.md", "update")]]
    calls = [i for i in items if i["kind"] == "tool_call"]
    assert [c["name"] for c in calls] == ["subagent"]
    first = next(i for i in items if i["kind"] == "model_call")       # tokens: input 3, cache read 0, write 4404
    assert first["usage"] == {"input": 3 + 0 + 4404, "cached": 0, "cache_write": 4404, "output": 40, "reasoning": 38}


def test_live_snapshot_shows_the_running_shell_and_leaves_the_store_alone():
    before = _state(FIX / "live")
    r = OpenCodeReader()
    refs = {ref.id: ref for ref in r.sessions(LIVE)}
    assert set(refs) == {MAIN, CHILD, WATCH}                # the watch session is in the WAL only
    items, cursor = r.read(refs[WATCH], None)
    assert [i["kind"] for i in items] == ["session", "other", "turn_start", "prompt", "context"]
    assert cursor == 8 and r.read(refs[WATCH], cursor) == ([], 8)     # its assistant row is still streaming
    [running] = r.running(refs[WATCH], LIVE)
    assert running["kind"] == "command" and running["status"] == "running" and running["seq"] == -1
    assert running["argv"] == ["sleep 15; echo slept"] and running["call_id"].startswith("call_")
    assert validate_item(running) == [] and r.running(refs[MAIN], LIVE) == []
    done = OpenCodeReader()
    [watch] = [ref for ref in done.sessions(COLLECTED) if ref.id == WATCH]
    assert done.read(watch, None)[0][:5] == items and r.stamp(refs[WATCH]) != done.stamp(watch)
    assert _state(FIX / "live") == before                   # never opened in place: no -shm write, no checkpoint


def test_session_of_request_from_the_opencode_header():
    r = OpenCodeReader()
    row = {"req_headers": [["Host", "openrouter.ai"], ["x-opencode-parent-session-id", MAIN],
                           ["X-Opencode-Session-Id", CHILD], ["x-session-affinity", MAIN]], "llm": {}}
    assert r.session_of_request(row) == CHILD
    assert r.session_of_request({"req_headers": [["session-id", MAIN]]}) is None


class _Store:
    """A reader over no files: one session whose stamp the test sets."""

    def __init__(self):
        self.stamp_value, self.reads = (1,), 0

    def sessions(self, roots):
        return [SessionRef(id="s1", start=1, location="sqlite:/nowhere#s1")]

    def read(self, ref, cursor):
        self.reads += 1
        return [], cursor if cursor is not None else 0

    def running(self, ref, roots):
        return []

    def raw(self, ref, start, limit):
        return []

    def session_of_request(self, row):
        return None

    def stamp(self, ref):
        return self.stamp_value


def test_the_index_reads_a_session_again_when_its_stamp_changes(tmp_path):
    store = _Store()
    idx = Index(Layout(tmp_path, None, "codex"), store, follow=True)
    idx.merge(idx.read(harness=False))
    first = store.reads
    idx.merge(idx.read(harness=False))
    assert first > 0 and store.reads == first               # same stamp: not read again
    store.stamp_value = (2,)
    idx.merge(idx.read(harness=False))
    assert store.reads > first
