"""The Hermes reader (src/rgym/harness/hermes_trace.py) on the viewer fixture tests/unit/viewer/fixtures/hermes_run (two recorded
probe runs of 2026-11-22): a one-shot CLI session, the Hermes cron fire it scheduled, a session resumed by
name, and (written into a copy) a post-turn review and an interrupted turn."""

import json
import shutil
import sqlite3
from collections import Counter
from contextlib import closing
from pathlib import Path

from rgym import harness as profiles
from rgym.harness import hermes_trace
from rgym.harness.hermes_trace import HOME, HermesReader
from rgym.viewer.reader import validate_item

FIX = Path(__file__).parents[1] / "viewer" / "fixtures" / "hermes_run" / "artifacts" / HOME
W1 = "local-ef1a663e045177ad6548fdc17e3bf5598ea05a14bfeeaf98fcf98bbe8fca0560"
CRON = "local-1809f51a240d604394fe55927fa2cd1c15735e139d0af58a8839921353d8d0c1"
W2 = "local-95093359dad2f6890aff0e129b8f4649aa4ca114620f3b666f118fcda877b3cb"


def _read_all(reader, home: Path) -> dict[str, list[dict]]:
    out = {}
    for ref in reader.sessions({HOME: home}):
        items, cursor = reader.read(ref, None)
        assert reader.read(ref, cursor) == ([], cursor)
        assert [p for it in items for p in validate_item(it)] == []
        assert [it["seq"] for it in items] == sorted({it["seq"] for it in items})
        out[ref.id] = items
    return out


def test_cli_session_items_in_order():
    assert profiles.reader("hermes") is profiles.get("hermes").READER
    items = _read_all(HermesReader(), FIX)
    assert set(items) == {W1, CRON, W2}
    w1 = items[W1]
    assert [it["kind"] for it in w1[:5]] == ["session", "context", "instruction", "turn_start", "prompt"]
    assert w1[0] | {"t": None} == {"seq": 0, "t": None, "kind": "session", "id": W1, "cli": "hermes",
                                   "source": "oneshot", "cwd": "/workspace/w1"}
    assert w1[1]["model"] == "gpt-5.6-luna" and "## AGENTS.md" in w1[2]["text"] and "path" not in w1[2]
    assert Counter(it["kind"] for it in w1) == {"session": 1, "context": 1, "instruction": 1, "turn_start": 1,
                                                "prompt": 1, "turn_end": 1, "model_call": 16, "command": 13,
                                                "tool_call": 2, "tool_output": 2, "reasoning": 4, "message": 1}
    cmd = next(it for it in w1 if it["kind"] == "command")
    assert cmd["seq"] == 3000 and cmd["argv"] == ["date -u"] and cmd["cwd"] == "/workspace/w1"
    assert cmd["status"] == "completed" and cmd["exit_code"] == 0 and cmd["output"].startswith("Sun Mar  1 00:00:06")
    assert w1[-3:] == [w1[-3] | {"kind": "message", "text": "ok", "phase": "final_answer"},
                       w1[-2] | {"kind": "model_call"}, w1[-1] | {"kind": "turn_end", "last_message": "ok"}]
    assert w1[-1]["turn_id"] == w1[3]["turn_id"] == "24e89c71fcc44553bfa275a49af3b5a3"


def test_cron_fire_source_and_workdir_and_the_resumed_session():
    reader = HermesReader()
    items = _read_all(reader, FIX)
    cron = items[CRON]
    assert cron[0]["source"] == "cron:d3348b89cf90" and cron[0]["cwd"] == "/workspace/w1"
    [fire] = [it for it in cron if it["kind"] == "other"]
    assert json.loads(fire["raw"]) == {"job_id": "d3348b89cf90", "execution_id": "3670c0692f1349099d0030882def67b8",
                                       "scheduled_instant": "2026-03-01T00:30:00+00:00"}
    assert [it["turn_id"] for it in cron if it["kind"] in ("turn_start", "turn_end")] == \
        ["cron:d3348b89cf90:3670c0692f1349099d0030882def67b8"] * 2
    w2 = items[W2]
    assert w2[0]["source"] == "oneshot" and w2[0]["cwd"] == "/workspace/w2"
    turns = [it for it in w2 if it["kind"] in ("turn_start", "prompt", "turn_end")]
    assert [it["kind"] for it in turns] == ["turn_start", "prompt", "turn_end"] * 2
    assert turns[4]["text"].startswith("What number did you reply with earlier")
    assert turns[2]["last_message"] == turns[5]["last_message"] == "6169"
    ref = next(r for r in reader.sessions({HOME: FIX}) if r.id == W2)
    assert len(reader.raw(ref, 0, 100)) == 1 + 6 and reader.session_of_request({"req_headers": []}) is None


def _with_review(tmp_path: Path) -> Path:
    """A copy of the fixture home with a post-turn review after the cron fire (its usage row, a curator ledger entry,
    an agent.log line) and w2's second turn interrupted before its reply."""
    home = tmp_path / "home"
    shutil.copytree(FIX, home)
    with closing(sqlite3.connect(home / hermes_trace.DB)) as con, con:
        con.execute("INSERT INTO session_model_usage (session_id, model, billing_provider, task, api_call_count, "
                    "input_tokens, output_tokens, cache_read_tokens, reasoning_tokens, estimated_cost_usd, first_seen, "
                    "last_seen) VALUES (?, 'gpt-5.6-luna', 'openai-api', 'background_review', 3, 9000, 400, 8000, 120, "
                    "0.004, 1772325005.18, 1772325005.19)", (CRON,))
        con.execute("DELETE FROM messages WHERE id = (SELECT MAX(id) FROM messages WHERE session_id = ?)", (W2,))
        con.execute("UPDATE session_admissions SET outcome = 'interrupted' WHERE seq = (SELECT MAX(seq) FROM "
                    "session_admissions WHERE target_session_id = ?)", (W2,))
    entries = [{"id": "a1", "ts": "2026-03-01T00:30:05.185000+00:00", "actor": "curator", "action": "create",
                "skill": "twelve-commands", "evidence": {"session_id": CRON}, "before": [],
                "after": [{"path": "SKILL.md", "sha256": "0" * 64}]},
               {"id": "a2", "ts": "2026-03-01T00:30:04.000000+00:00", "actor": "agent", "action": "patch",
                "skill": "other", "evidence": {"session_id": CRON}, "before": [], "after": []}]
    (home / "skills").mkdir()
    (home / hermes_trace.LEDGER).write_text("".join(json.dumps(e) + "\n" for e in entries))
    (home / "logs").mkdir()
    (home / hermes_trace.AGENT_LOG).write_text(
        f"2026-03-01 00:30:05,180 INFO [{CRON}] agent.turn_context: conversation turn: session={CRON} "
        "model=gpt-5.6-luna provider=openai-api platform=cron history=26 msg='Review the conversation above' "
        "origin=background_review\n"
        f"2026-03-01 00:30:05,176 INFO [{CRON}] agent.conversation_loop: Turn ended: session={CRON}\n")
    return home


def test_a_review_follows_its_fire_with_usage_ledger_and_log(tmp_path):
    home = _with_review(tmp_path)
    cron = _read_all(HermesReader(), home)[CRON]
    end = next(i for i, it in enumerate(cron) if it["kind"] == "turn_end")
    review = cron[end + 1]
    assert review["kind"] == "other" and review["type"] == "background_review" and review["seq"] == 58 * 1000 + 980
    raw = json.loads(review["raw"])
    assert raw["api_calls"] == 3 and raw["usage"]["output"] == 400 and raw["first_seen"] == "2026-03-01T00:30:05.180Z"
    assert [e["skill"] for e in raw["skills"]] == ["twelve-commands"] and raw["skills"][0]["paths"] == ["SKILL.md"]
    assert len(raw["log"]) == 1 and "origin=background_review" in raw["log"][0]
    with closing(sqlite3.connect(home / hermes_trace.DB)) as con, con:     # not shown while the fire runs on
        con.execute("UPDATE sessions SET ended_at = NULL WHERE id = ?", (CRON,))
    assert not any(it["kind"] == "other" and it["type"] == "background_review"
                   for it in _read_all(HermesReader(), home)[CRON])


def test_step_reads_equal_one_read(tmp_path, monkeypatch):
    home = _with_review(tmp_path)
    whole = _read_all(HermesReader(), home)
    w2_end = [it for it in whole[W2] if it["kind"] == "turn_end"][-1]
    assert w2_end["aborted"] is True and w2_end["last_message"] == "interrupted" and w2_end["seq"] % 1000 == 900
    monkeypatch.setattr(hermes_trace, "ROWS_MAX", 1)
    reader = HermesReader()
    for ref in reader.sessions({HOME: home}):
        got, cursor = [], None
        while True:
            items, nxt = reader.read(ref, cursor)
            got += items
            if nxt == cursor:
                break
            cursor = nxt
        assert got == whole[ref.id]
