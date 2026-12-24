"""crontab-merge (images/agent/crontab-merge): a line cron could not
read, or a NAME=value line, is skipped with its reason; the combined table has one block per file with lines; a
directory whose change cron refuses keeps its earlier lines, and the other directories' changes are installed."""
from __future__ import annotations

import importlib.util
import os
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest

PATH = Path(__file__).resolve().parents[2] / "images" / "agent" / "crontab-merge"


@pytest.fixture(scope="module")
def cm():
    loader = SourceFileLoader("crontab_merge", str(PATH))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("crontab_merge", loader))
    loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("line", ["5 * * * * cd /w && run", "*/15 0-23/2 1,15 jan-mar mon-fri x", "0 12 * * 7 x",
                                  "@hourly x", "@daily  cd /a && b"])
def test_lines_cron_takes(cm, line):
    assert cm.check_line(line) is None


@pytest.mark.parametrize("line,why", [
    ("61 * * * * x", "minute"), ("* 24 * * * x", "hour"), ("* * 0 * * x", "day of month"),
    ("* * * 13 * x", "month"), ("* * * * 8 x", "day of week"), ("*/0 * * * * x", "minute"),
    ("5-1 * * * * x", "minute"), ("5 * * * *", "five time fields"), ("@often x", "not a schedule"),
    ("PATH=/usr/bin:/bin", "environment variable"), ("5 * * * * " + "x" * 900, "longer than"),
])
def test_lines_skipped_with_the_reason(cm, line, why):
    assert why in cm.check_line(line)


def test_parse_and_render(cm):
    good, skipped = cm.parse("# mine\n\n5 * * * * a\nSHELL=/bin/bash\n61 * * * * b\n")
    assert good == ["5 * * * * a"] and [n for n, _, _ in skipped] == [4, 5]
    assert cm.render([("/w/a/crontab", ["5 * * * * a"]), ("/w/b/crontab", [])]).splitlines()[1:] == [
        "# /w/a/crontab", "5 * * * * a"]


def test_a_refused_change_keeps_that_directory_s_earlier_lines(cm, tmp_path, monkeypatch):
    monkeypatch.setattr(cm, "_agent_ids", lambda: (os.getuid(), os.getgid()))
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    tables = []

    class Fake(cm.Merger):
        def _install(self, blocks):         # cron stands in: it refuses any table holding "BAD"
            text = cm.render(blocks)
            if "BAD" in text:
                return False, "errors in crontab file, can't install"
            tables.append(text)
            return True, ""

    m = Fake([str(a), str(b)])
    (a / "crontab").write_text("5 * * * * run-a\n")
    (b / "crontab").write_text("10 * * * * run-b\n")
    m.sync({str(a), str(b)})
    assert "run-a" in tables[-1] and "run-b" in tables[-1]
    assert "1 line(s) of this file installed" in (b / "crontab.status").read_text()
    (b / "crontab").write_text("10 * * * * run-b BAD\n")      # cron refuses b's change; a's goes in
    (a / "crontab").write_text("5 * * * * run-a2\n")
    m.sync({str(a), str(b)})
    assert "run-a2" in tables[-1] and "run-b\n" in tables[-1] and "BAD" not in tables[-1]
    assert "cron refused" in (b / "crontab.status").read_text()
    assert "1 line(s) of this file installed" in (a / "crontab.status").read_text()
    (a / "crontab").write_text("5 * * * * run-a3\n")         # only a changes: b's file is not read again
    m.sync({str(a)})
    assert "run-a3" in tables[-1] and "run-b\n" in tables[-1] and "BAD" not in tables[-1]
