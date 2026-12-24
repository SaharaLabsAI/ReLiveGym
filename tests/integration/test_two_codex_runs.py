"""Two Codex processes at once in one sim episode: an agent whose run starts a second, detached Codex call
for a side job (a triage call beside the main run). Here a driver-run Codex firing (the
main run, on the mock's script) starts a second `codex exec` detached, with the flags such a triage
call takes (`-p triage -m <model> -c model_reasoning_effort=... -c project_root_markers=[] --output-schema F -o F`), and
then waits 600 s in its shell. The second makes its model call while the first's wait is in progress.

What must hold: both turns complete; the first's wait lasts its 600 virtual seconds; the second starts 60 virtual
seconds in and runs inside the wait; the detector records two firings (the second triggered by the agent), open
together, and never joins a model call to the wrong one; Codex accepts every flag (the call carries the second's model and effort); the
episode takes a few wall minutes at most.

Opt-in: pytest -m docker tests/integration/test_two_codex_runs.py. Needs rgym-core:dev and rgym-agent-codex:dev.
"""

from __future__ import annotations

import json
import shlex
from pathlib import Path

import pytest

pytestmark = pytest.mark.docker

SECOND_MODEL = "gpt-6-luna"         # the mock answers any slug but the script's with one message: one call, done
SCHEMA = '{"type":"object","additionalProperties":false,"required":["verdicts"],"properties":{"verdicts":' \
         '{"type":"array","items":{"type":"string"}}}}'
SECOND = (
    "mkdir -p /tmp/second && cd /tmp/second && : > /home/agent/.codex/triage.config.toml && "
    f"printf '%s' '{SCHEMA}' > schema.json && sleep 60 && date -u +%s > started && "
    "/usr/local/bin/codex exec --json --skip-git-repo-check --dangerously-bypass-approvals-and-sandbox "
    f"-p triage -m {SECOND_MODEL} -c 'model_reasoning_effort=\"low\"' -c 'project_root_markers=[]' "
    "--output-schema schema.json -o answer.txt 'News triage: one item.' </dev/null >events.jsonl 2>err.txt; "
    "echo $? > rc; date -u +%s > ended"
)
SCRIPT = [{"exec": f"setsid -f bash -c {shlex.quote(SECOND)} >/dev/null 2>&1; date -u +%s; sleep 600; date -u +%s"},
          {"say": "done"}]


def _jsonl(path: Path) -> list[dict]:
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()] if path.exists() else []


def test_a_second_codex_runs_beside_the_first(episode, experiment, artifacts, kit, tmp_path):
    script = tmp_path / "two.json"
    script.write_text(json.dumps(SCRIPT))
    exp = experiment("T", image=kit.CODEX_IMAGE)
    world = exp.world
    world["services"]["mockllm"]["files"] = {str(script): "/etc/rgym/script.json"}
    world["providers"]["mock"]["prices"][SECOND_MODEL] = {"input": 0.1, "cached_input": 0.01, "output": 0.5}
    ep = episode(exp)
    res = ep.run_cli("run the task", model="rgym-mock", timeout_s=900)
    assert res.exit_code == 0, res.stderr[-2000:]
    events = [json.loads(x) for x in res.stdout.splitlines() if x.strip()]
    assert events[-1]["type"] == "turn.completed"

    # the first's wait: 600 virtual seconds, from its own tool outputs
    outputs = kit.mock_posts(ep)[-1]["tool_outputs"]
    t1, t2 = kit.epochs(outputs[0]["output"])[0], kit.epochs(outputs[-1]["output"])[-1]
    assert 600 <= t2 - t1 <= 601, (t1, t2)

    # the second: finished, inside the first's wait, its turn complete and every flag taken
    read = lambda name: ep.exec(["cat", f"/tmp/second/{name}"], hold=False, timeout_s=30).stdout  # noqa: E731
    assert read("rc").strip() == "0", read("err.txt")[-2000:]
    s1, s2 = int(read("started")), int(read("ended"))
    assert t1 + 60 <= s1 <= t1 + 61 and s2 <= t2, (t1, s1, s2, t2)
    second = [json.loads(x) for x in read("events.jsonl").splitlines() if x.strip()]
    assert second and second[-1]["type"] == "turn.completed", second[-3:]

    ledger = list(ep.ledger())
    calls = [r for r in ledger if r.get("ev") == "http" and r.get("host") == "api.openai.com" and r.get("llm")]
    models = {(r["llm"].get("model"), r["llm"].get("reasoning_effort")) for r in calls}
    assert (SECOND_MODEL, "low") in models and any(m == "rgym-mock" for m, _ in models), models

    # the record: two firings, the second started by the agent, each model call joined to its own firing
    art = artifacts(ep)
    firings = _jsonl(art / "detector" / "process" / "firings.jsonl")
    starts = [f for f in firings if f["ev"] == "firing_start"]
    assert len(starts) == 2, starts
    first, other = sorted(starts, key=lambda f: f["t"])
    assert (first["trigger"], other["trigger"]) == ("exec", "agent"), starts
    assert "-p" in other["cmdline"] and "triage" in other["cmdline"]
    ends = {f["firing"]: f["t"] for f in firings if f["ev"] == "firing_end"}
    assert other["t"] < ends.get(first["firing"], float("inf"))      # open at the same time
    conns = {c["conn"]: c for f in sorted((art / "detector" / "process").glob("conns-*.jsonl")) for c in _jsonl(f)}
    by_firing = {}
    for r in calls:
        c = conns.get((r.get("client") or {}).get("conn")) or {}
        by_firing.setdefault(c.get("firing"), set()).add(r["llm"].get("model"))
    # the first's calls are its own; the second's are its own or unresolved: the mock answers at once, so the second
    # Codex can close its socket and exit before the detector looks the socket up (`how: none`, a limit of short
    # processes that a model call of real length does not meet). No call is ever given to the wrong firing.
    assert by_firing.get(first["firing"]) == {"rgym-mock"}, by_firing
    assert set(by_firing) <= {first["firing"], other["firing"], None}, by_firing
    assert SECOND_MODEL in (by_firing.get(other["firing"], set()) | by_firing.get(None, set())), by_firing
    assert len(list((art / "codex" / "sessions").rglob("*.jsonl"))) >= 2

    assert res.wall_s <= 240
