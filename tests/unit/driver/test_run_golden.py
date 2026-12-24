"""Golden files of run configs: what a run of each config of a task in tests/render_golden.py's RUN_TASKS is built
from (the effective run.yaml, the gate file, the compose file, the resolved schedule and the agent's instruction),
rendered without Docker by that script's run_files and compared byte for byte. After a change that is meant to
alter one of them, render them again with
    .venv/bin/python tests/render_golden.py
and read the diff."""

import importlib.util
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def _render_golden():
    spec = importlib.util.spec_from_file_location("_render_golden", ROOT / "tests" / "render_golden.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_every_run_config_renders_as_its_golden_files(tmp_path, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))         # where run_files makes the task's copy
    mod = _render_golden()
    files = mod.run_files()
    committed = {p for p in mod.RUN_GOLDEN.rglob("*") if p.is_file()}
    again = "render them again with `python tests/render_golden.py` from the checkout's root and read the diff"
    assert sorted(p.relative_to(mod.RUN_GOLDEN).as_posix() for p in set(files) ^ committed) == [], again
    assert [p.relative_to(mod.RUN_GOLDEN).as_posix() for p, text in sorted(files.items())
            if p.read_text() != text] == [], again
    # nothing of the machine that rendered them: the paths of the task's copy and of the checkout have placeholders
    machine = (str(tmp_path), str(tmp_path.resolve()), str(ROOT))
    assert [p.name for p, text in files.items() if any(m in text for m in machine)] == []
