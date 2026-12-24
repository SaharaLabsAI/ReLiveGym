"""`rgym watch`'s container.

The live viewer runs outside the compose project: its own container, on the default bridge network, with
the run directory and the episode's record volumes mounted read-only, so watching changes nothing the agent
can observe or the record holds. This module builds its argv and
finds, checks and removes such containers; `rgym watch` (cli.py) runs it.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

from rgym import record
from rgym.driver.images import CORE_IMAGE

__all__ = ["LABEL", "PORT_IN", "container_name", "existing_volumes", "argv", "containers", "stop", "has_viewer"]

LABEL = "rgym.viewer"         # label value: the compose project
PORT_IN = 7070              # the viewer's port inside its container
RUN_IN = "/rec/run"         # the run directory, inside the container
VOL_IN = "/rec/vol"         # the mount root of the volumes: /rec/vol/<key>

# `python -m rgym.viewer` and its page are in the image
_CHECK = ("import importlib.resources as r, importlib.util as u, rgym.viewer.server; "
          "assert u.find_spec('rgym.viewer.__main__'); "
          "assert r.files('rgym.viewer').joinpath('static/index.html').is_file()")


def container_name(project: str) -> str:
    return f"rgym-viewer-{project}"


def existing_volumes(project: str, *, run=subprocess.run) -> list[str]:
    """The keys of record.VIEWER_VOLUMES whose Docker volume exists (watching never creates one)."""
    keys = []
    for key in record.VIEWER_VOLUMES:
        try:
            r = run(["docker", "volume", "inspect", "--format", "{{.Name}}", record.volume_name(project, key)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except FileNotFoundError:           # no docker CLI: no volumes on this host
            return []
        if r.returncode == 0:
            keys.append(key)
    return keys


def argv(project: str, run_dir: Path, port: int, volumes: list[str], image: str = CORE_IMAGE, *,
         follow: bool = True) -> list[str]:
    """The viewer's `docker run` argv for the given existing volume keys."""
    bad = sorted(set(volumes) - set(record.VIEWER_VOLUMES))
    if bad:                                 # vtime, trust, cakey, seedstate, an environment's state: never mounted
        raise ValueError(f"the viewer never mounts {bad}; only {list(record.VIEWER_VOLUMES)}")
    src = Path(run_dir).resolve()
    if "," in str(src):                     # --mount is comma-separated
        raise ValueError(f"run directory path contains a comma: {src}")
    cmd = ["docker", "run", "--rm", "--init", "--name", container_name(project), "--label", f"{LABEL}={project}",
           "--read-only", "--tmpfs", "/tmp", "--cap-drop", "ALL", "--cap-add", "DAC_READ_SEARCH",
           "--security-opt", "no-new-privileges", "--cpus", "1", "--memory", "1g",
           "--network", "bridge", "-p", f"127.0.0.1:{int(port)}:{PORT_IN}",
           "-e", "HOME=/tmp", "-e", "GIT_OPTIONAL_LOCKS=0",
           "--mount", f"type=bind,src={src},dst={RUN_IN},readonly"]
    for key in (k for k in record.VIEWER_VOLUMES if k in volumes):
        cmd += ["--mount", f"type=volume,src={record.volume_name(project, key)},dst={VOL_IN}/{key},"
                           "readonly,volume-nocopy=true"]
    cmd += [image, "python", "-m", "rgym.viewer", "serve", "--run", RUN_IN, "--volumes", VOL_IN,
            "--bind", "0.0.0.0", "--port", str(PORT_IN)]
    return cmd + ([] if follow else ["--no-follow"])


def containers(project: str, *, run=subprocess.run) -> list[str]:
    """Ids of the containers labelled `rgym.viewer=<project>`, running or not."""
    try:
        r = run(["docker", "ps", "-aq", "--filter", f"label={LABEL}={project}"], capture_output=True, text=True)
    except FileNotFoundError:
        return []
    return r.stdout.split() if r.returncode == 0 else []


def stop(project: str, *, run=subprocess.run) -> None:
    """Remove the containers labelled `rgym.viewer=<project>` (`docker rm -f`); nothing to do is not an error."""
    ids = containers(project, run=run)
    if ids:                                 # one already being removed (--rm) is not an error either
        run(["docker", "rm", "-f", *ids], capture_output=True, text=True)


def has_viewer(image: str = CORE_IMAGE, *, run=subprocess.run) -> bool:
    """True when `python -m rgym.viewer` exists in `image` (never pulled: a missing image is False)."""
    try:
        r = run(["docker", "run", "--rm", "--pull", "never", "--network", "none", image, "python", "-c", _CHECK],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except FileNotFoundError:
        return False
    return r.returncode == 0
