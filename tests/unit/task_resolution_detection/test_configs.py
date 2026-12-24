"""The task package as the loaders see it: the task loads with its four variants and the shared worlds, every
shipped config loads for create and the two Codex configs render their seed byte for byte (golden/seeds/,
rendered by tests/render_golden.py), the copies the board carries (store.py, the polymarket manifest) are the
world's bytes, and the truth is registered."""
import json
from pathlib import Path

import pytest
import yaml

from rgym import manifest
from rgym.driver import artifacts, registry
from rgym.harness import codex

ROOT = Path(__file__).resolve().parents[3]
TASK = ROOT / "tasks" / "relivegym" / "resolution-detection"
GOLDEN = Path(__file__).resolve().parent / "golden" / "seeds"
KEYS = {"OPENAI_API_KEY": "sk-1", "ANTHROPIC_API_KEY": "sk-ant-1", "OPENROUTER_API_KEY": "sk-or-1"}
WINDOWS = {"e1": ("2026-03-01T00:00:00Z", "2026-04-15T00:00:00Z"), "e2": ("2026-04-10T00:00:00Z", "2026-05-25T00:00:00Z"),
           "e3": ("2026-05-16T00:00:00Z", "2026-06-30T00:00:00Z")}
CONFIGS = ["quickstart", "codex", "claude-code", "hermes", "opencode", "tests/timeprobe"]


def _load(name: str, variant: str | None = None):
    f = (TASK / "tests" / "configs" / f"{name[len('tests/'):]}.yaml" if name.startswith("tests/")
         else manifest.task_config(TASK, name))
    return manifest.load_run(f, {"variant": variant} if variant else None, env=KEYS, for_create=True)


def test_the_task_its_variants_and_the_copied_bytes():
    task = manifest.load_task(TASK)
    assert task.public_name == "relivegym/resolution-detection" and list(task.variants) == ["quickstart", "e1", "e2", "e3"]
    assert task.default_variant == "quickstart"
    x = _load("codex")
    envs = {e.name: e for e in x.world.environments}
    assert set(envs) == {"newswire", "questions", "usage", "packages", "code", "web"}
    wire, board = envs["newswire"], envs["questions"]
    assert wire.dir == (ROOT / "worlds" / "relivegym" / "newswire").resolve() and wire.image == "rgym-world-relivegym-newswire:dev"
    assert board.dir == (TASK / "envs" / "questions").resolve() and board.dockerfile is None
    assert board.data[0]["artifact"] == "relivegym-polymarket-2026h1-v3" and board.data[0]["mount"] == "/data/polymarket"
    assert manifest.data_var("questions", "polymarket") == "RGYM_DATA_QUESTIONS_POLYMARKET"
    assert x.world.agent.instruction == TASK / "instructions" / "default.md"
    # the board's copies of the world's reader and manifest: byte for byte (a container mounts only its directory)
    world = ROOT / "worlds" / "relivegym" / "polymarket"
    assert (TASK / "envs/questions/store.py").read_bytes() == (world / "store.py").read_bytes()
    assert (TASK / "envs/questions/relivegym-polymarket-2026h1-v3.rgym-artifact.json").read_bytes() == \
        (world / "artifacts/relivegym-polymarket-2026h1-v3.rgym-artifact.json").read_bytes()
    # the rosters: sixty ids each, the spec's windows, no question on two rosters
    seen: set[str] = set()
    for v, (start, end) in WINDOWS.items():
        r = json.loads((TASK / "envs/questions/rosters" / f"{v}.json").read_text())
        assert r["roster"] == v and r["window"] == {"start": start, "end": end} and len(r["question_ids"]) == 60
        assert len(set(r["question_ids"])) == 60 and not seen & set(r["question_ids"])
        seen |= set(r["question_ids"])
    # the truth: grader.yaml names a registered artifact whose manifest, beside it, is the registry's
    (entry,) = yaml.safe_load((TASK / "grader" / "grader.yaml").read_text())["data"]
    assert entry == {"name": "questions", "artifact": "relivegym-resolution-truth-v2"}
    (truth,) = task.truth
    m = artifacts.read_manifest(TASK / "grader" / truth["manifest"])
    assert registry.check(registry.lookup(entry["artifact"]), m) == [] and m["count"] == 2
    assert [f["path"] for f in m["files"]] == ["README.txt", "questions.jsonl"]


@pytest.mark.parametrize("name,variant", [(c, None) for c in CONFIGS] + [("codex", "e2"), ("codex", "e3")])
def test_every_config_loads_and_seeds_as_before(name, variant):
    x = _load(name, variant)
    roster = x.world.variant.replace("quickstart", "e1")
    assert x.mode == "sim" and x.world.task == "relivegym.resolution-detection"
    board = next(e for e in x.world.environments if e.name == "questions")
    assert board.spec["config"] == {"roster": roster}                                   # the variant sets the roster
    start, end = WINDOWS[roster]
    assert manifest.format_time(x.clock.start) == start
    assert manifest.format_time(x.clock.end) == ("2026-03-03T00:00:00Z" if x.world.variant == "quickstart" else end)
    if x.agent.profile == "command":                        # the time probe: no model, no wake
        assert name == "tests/timeprobe" and x.session.wakes == () and x.agent.cron and x.agent.model is None
        return
    budget = 3 if name == "quickstart" else 20
    assert [(r["budget_usd"], r["budget_usd_per_day"]) for r in x.budgets.values()] == [(budget, budget)]
    assert x.agent.reasoning_effort == "medium"
    [start_wake] = x.session.wakes
    assert (start_wake.id, start_wake.cadence) == ("start", None)
    assert x.session.first_wake() is start_wake and set(x.wake_messages) == {"start"}
    if x.agent.profile != "codex" or variant:
        return
    files = codex.render_home_files(x.agent, x.world.agent.tools, x.session)
    golden = f"relivegym.resolution-detection__{name}"
    assert files[0] == (".codex/config.toml", (GOLDEN / f"{golden}.config.toml").read_text())
    assert files[1:] == [(".codex/start.config.toml", "")]
    assert codex.render_crontab(x.session) == (GOLDEN / f"{golden}.crontab").read_text()
