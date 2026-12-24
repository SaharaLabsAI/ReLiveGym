"""The differential probe lists the harness image's pin directories from the run's harness (its PIN_DIRS)."""

import subprocess
import sys

from rgym import harness as profiles
from rgym.driver import probe


def test_the_files_section_lists_the_profiles_pin_dirs(tmp_path):
    pin = tmp_path / "pins"
    pin.mkdir()
    (pin / "requirements.toml").write_text("")
    for dirs, listed in ((profiles.pin_dirs(None), False), ((str(pin),), True)):
        out = subprocess.run([sys.executable, "-c", probe.script_source(dirs), "files"], capture_output=True,
                             text=True, timeout=60)
        assert out.returncode == 0, out.stderr
        keys = {r["key"] for r in probe.parse_transcript(out.stdout) if r["sec"] == "files"}
        assert (str(pin) in keys and f"{pin}/requirements.toml" in keys) is listed
        assert "/run/vtime" in keys and "/etc/rgym" in keys
    assert profiles.pin_dirs("codex") == ("/etc/codex",)
