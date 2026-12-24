"""One build step on top of pyproject.toml: the wheel carries rgym's own content (the tasks, the environments, the
image recipes, the time library's source, the data registry), so that rgym installed from its git repository runs
outside a checkout. What is copied, and how the installed package finds it, is in src/rgym/roots.py. An editable
install reads the source tree instead, and copies nothing."""

import importlib.util
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py

TREE = Path(__file__).resolve().parent


def _roots():
    """src/rgym/roots.py, loaded from its file: the package and its dependencies are not installed during a build."""
    spec = importlib.util.spec_from_file_location("rgym_roots_for_build", TREE / "src" / "rgym" / "roots.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class BuildPyWithContent(build_py):
    def run(self):
        super().run()
        if not self.editable_mode:
            roots = _roots()
            roots.copy_shipped(TREE, Path(self.build_lib) / "rgym" / roots.SHIPPED_DIR)


setup(cmdclass={"build_py": BuildPyWithContent})
