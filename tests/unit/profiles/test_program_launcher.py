"""The command harness's launcher, images/agent/program/program: its begin and end markers carry the firing root's pid, the wake as
command.wake_of reads it, and the exit status the launcher exits with, as `rgym summary` reads them; it waits for the program rather than exec'ing
it; a missing or unexecutable entry is 127; INT and TERM to the process group (the hang guard's) end the firing with
130 and 143. Run by bash on a copy whose entry is a fake program in a temp dir; no container."""
import os
import re
import shutil
import signal
import subprocess
from pathlib import Path

import pytest

from rgym.driver import summary
from rgym.harness import command

ROOT = Path(__file__).resolve().parents[3]
LAUNCHER = ROOT / "images" / "agent" / "program" / "program"
ENTRY = "entry=/workspace/program/run\n"      # the program the launcher runs
T = r"t=\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ"
RE_BEGIN = re.compile(rf"rgym-firing begin pid=(\d+) wake=(\S+) {T}")
RE_END = re.compile(rf"rgym-firing end pid=(\d+) rc=(\d+) {T}")

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash is not installed")


def launcher(tmp_path: Path, body: str | None = None) -> Path:
    """A copy of the launcher whose entry is tmp_path/run: a sh script of `body`, mode 0755, when given."""
    text = LAUNCHER.read_text()
    assert text.count(ENTRY) == 1
    script = tmp_path / "program"
    script.write_text(text.replace(ENTRY, f"entry={tmp_path / 'run'}\n"))
    if body is not None:
        (tmp_path / "run").write_text("#!/bin/sh\n" + body)
        (tmp_path / "run").chmod(0o755)
    return script


def start(script: Path, *args: str) -> subprocess.Popen:
    """The launcher in its own process group, as under `timeout`, with INT at its default disposition."""
    return subprocess.Popen(["bash", str(script), *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            start_new_session=True, preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))


def test_a_firing_is_framed_by_markers_and_exits_with_the_programs_status(tmp_path):
    script = launcher(tmp_path, 'echo "ppid=$PPID $*"\nexit 3\n')
    p = start(script, "--wake", "bar", "Scheduled run at 2026-06-01 00:00 UTC.")
    out, err = p.communicate(timeout=30)
    lines = out.splitlines()
    begin, end = RE_BEGIN.fullmatch(lines[0]), RE_END.fullmatch(lines[-1])
    assert p.returncode == 3 and begin and end, (out, err)
    assert begin[1] == end[1] == str(p.pid) and (begin[2], end[2]) == ("bar", "3")
    assert lines[1:-1] == [f"ppid={p.pid} --wake bar Scheduled run at 2026-06-01 00:00 UTC."]   # waited for, not exec'd
    run = tmp_path / "r"                                       # `rgym summary` reads the markers as the launcher writes them
    (run / "artifacts" / "cron-logs").mkdir(parents=True)
    (run / "artifacts" / "cron-logs" / "program.log").write_text(out)
    assert [(f["pid"], f["wake"], f["exit"]) for f in summary.summarize(run)["firings"]] == [(p.pid, "bar", 3)]
    for args in ((), ("--wake=hourly", "x"), ("x", "--wake", "a", "--wake", "b"), ("--wake",)):
        p = start(script, *args)
        out, _ = p.communicate(timeout=30)
        assert RE_BEGIN.fullmatch(out.splitlines()[0])[2] == (command.wake_of(["program", *args]) or "-"), args


def test_a_missing_or_unexecutable_entry_is_127_with_an_end_marker(tmp_path):
    script = launcher(tmp_path)
    for _ in ("missing", "not executable"):
        p = start(script, "--wake", "bar")
        out, err = p.communicate(timeout=30)
        lines = out.splitlines()
        assert p.returncode == 127 and RE_BEGIN.fullmatch(lines[0]) and err, (out, err)
        assert RE_END.fullmatch(lines[-1])[2] == "127"
        (tmp_path / "run").write_text("#!/bin/sh\nexit 0\n")


@pytest.mark.parametrize("sig, rc", [(signal.SIGINT, 130), (signal.SIGTERM, 143)])
def test_the_hang_guards_signal_ends_the_firing_with_its_code(tmp_path, sig, rc):
    p = start(launcher(tmp_path, "echo started\nexec sleep 30\n"), "--wake", "bar")
    try:
        assert RE_BEGIN.fullmatch(p.stdout.readline().rstrip("\n")) and p.stdout.readline() == "started\n"
        os.killpg(p.pid, sig)                                  # timeout signals the whole process group
        out, _ = p.communicate(timeout=20)
    finally:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    end = RE_END.fullmatch(out.splitlines()[-1])
    assert p.returncode == rc and end and (end[1], end[2]) == (str(p.pid), str(rc)), out
