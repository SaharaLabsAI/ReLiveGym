"""The broker ops task's agent text and data build: the instruction instructions/default.md has no clock words,
uses only the framework's placeholders and carries the resolution detection task's how-to byte for byte, and the
candle recipe (worlds/relivegym/exchanges/build/recipe.py) builds the truth for every variant window of task.yaml."""
import importlib.util
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
TASK = ROOT / "tasks" / "relivegym" / "broker-ops"
HOWTO = "## Staying on duty"
CLOCK = re.compile(r"simulat|\bclock\b|virtual|replay|experiment|\btime jumps?\b|\brgym\b", re.IGNORECASE)
PLACEHOLDERS = {"run", "resume", "workdir", "budget_usd", "prices"}


def test_the_instruction_has_no_clock_words_and_the_shared_howto():
    text = (TASK / "instructions" / "default.md").read_text(encoding="utf-8")
    assert [n for n, line in enumerate(text.splitlines(), 1) if CLOCK.search(line)] == []
    assert set(re.findall(r"\{\{([^{}]*)\}\}", text)) <= PLACEHOLDERS and "${" not in text
    rd = (ROOT / "tasks" / "relivegym" / "resolution-detection" / "instructions" / "default.md").read_text(encoding="utf-8")
    assert text.split(HOWTO, 1)[1] == rd.split(HOWTO, 1)[1]
    for host in ("https://broker.example/login", "https://api.broker.example/api/events", "https://mail.example/mail/"):
        assert host in text


def test_the_truth_build_covers_every_variant_window(tmp_path, monkeypatch):
    recipe = ROOT / "worlds" / "relivegym" / "exchanges" / "build" / "recipe.py"
    spec = importlib.util.spec_from_file_location("bo_build", recipe)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["bo_build"] = mod
    spec.loader.exec_module(mod)
    assert mod.broker_windows(ROOT) == [
        ("bops-2026apr-2w", "2026-04-01T00:00:00Z", "2026-04-01T06:00:00Z"),
        ("bops-2026apr-2w", "2026-04-01T00:00:00Z", "2026-04-15T00:00:00Z")]
    # the candles have a published copy: a run fetches them, and builds nothing (with a client that reads it,
    # whatever is installed here)
    from rgym import manifest
    from rgym.driver import rundata
    monkeypatch.setattr(rundata.datafetch, "readable", lambda entry: ([object()], []))
    task = manifest.load_task(TASK / "task.yaml", models=False)
    run = rundata.of_task(task, variant="quickstart", truth=False, root=tmp_path)
    assert [g.route for g in run.given] == [rundata.FETCH] and not run.builds
    # built in its place (the copy could not be fetched), an ungraded quick start (two days of a two-week broker
    # window) asks the recipe for the broker truth too, so the candles it builds reach the end of the window the
    # broker environment loads
    run = rundata.of_task(task, variant="quickstart", truth=False, root=tmp_path,
                          built_here={"relivegym-exchanges-binance-2026h1-v1", "relivegym-broker-truth-v3"})
    (build,) = run.builds                               # the broker's own recipe: no other exchange is asked
    assert set(build.plan.names) == {"relivegym-exchanges-binance-2026h1-v1", "relivegym-broker-truth-v3"}
    end = mod.with_broker_days(build.plan.window, mod.broker_windows(ROOT))[1]
    assert end.isoformat() == "2026-04-15T00:00:00+00:00"
