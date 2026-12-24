"""Fixtures for the viewer tests: a finished record laid out as the live viewer sees the volumes."""

import shutil
from pathlib import Path

import pytest

from rgym import record


def lay_out_volumes(run: Path, vol: Path, profile: str | None) -> None:
    """Copy each stream of `run/artifacts` to where record.resolve puts it under `vol`."""
    for s in record.streams(profile):
        src = run / "artifacts" / s.artifact
        dst = record.resolve(s, run, vol)
        if src.is_dir():
            shutil.copytree(src, dst)
        elif src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)


@pytest.fixture
def lay_out():
    return lay_out_volumes
