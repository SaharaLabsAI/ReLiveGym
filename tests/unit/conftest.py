"""What every unit test starts from."""

import pytest

from rgym import manifest, roots


@pytest.fixture(autouse=True)
def nothing_said_yet():
    """Each test starts as a command of its own: a load's warning is printed once per command
    (rgym.manifest.unsaid), so one that an earlier test printed is printed again."""
    manifest.forget_said()


@pytest.fixture(autouse=True)
def no_installed_packages(monkeypatch):
    """No content package is installed, whatever the environment running the tests holds: a content package
    installed beside rgym would add its names and its data registry to every lookup. The tests about packages
    make their own (the `site` fixture of driver/test_discovery.py)."""
    monkeypatch.setattr(roots, "_entry_points", lambda: [])
    roots.forget_packages()
    yield
    roots.forget_packages()
