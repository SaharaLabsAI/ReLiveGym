"""The record layout: where each stream of an episode's record lives
while it runs (a volume) and after it ends (`runs/<ep>/artifacts/`). `collect` and the viewer both use it.

    HARNESS                         the five streams every episode has, whatever the agent framework
    streams(profile)                HARNESS, then the profile's RECORD_PATHS (owner: the profile's name)
    volume_of(path, service)        (volume key, sub-path) of a container path, from compose's mount table
    resolve(stream, run, vol_root)  the stream's path in the artifacts layout (vol_root None) or the volumes one
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from rgym import harness as profiles
from rgym.driver.compose import CLOCK_DIR, DETECTOR_DIR, LEDGER_DIR, VOLUME_MOUNTS

__all__ = ["Stream", "VIEWER_VOLUMES", "HARNESS", "AGENT_CRONTAB", "volume_name", "volume_of", "streams",
           "resolve"]


@dataclass(frozen=True)
class Stream:
    name: str               # harness: "workspace", "crontab", ...; profile: its artifact path
    artifact: str           # path under runs/<ep>/artifacts/
    service: str            # compose service that collect copies from
    path: str               # path inside that service
    volume: str | None      # compose volume key holding `path`; None: on no volume
    sub: str                # path of `path` inside the volume ("." for its root)
    optional: bool
    owner: str              # "harness" or the profile's NAME
    is_file: bool = False   # the stream is one file (the crontab), not a directory


# The volumes the live viewer mounts, read-only, so watching changes nothing in the episode. Never vtime, trust,
# cakey, seedstate or an environment's state volume.
VIEWER_VOLUMES: tuple[str, ...] = ("workspace", "home", "cronspool", "detector", "ledger", "clockstate")
AGENT_CRONTAB = "/var/spool/cron/crontabs/agent"   # the agent image's cron (Debian): the crontab as the agent left it


def volume_name(project: str, key: str) -> str:
    """The Docker name of a compose volume: `<project>_<key>`."""
    return f"{project}_{key}"


def volume_of(container_path: str, service: str = "main") -> tuple[str | None, str]:
    """(volume key, path inside it) of `container_path` in `service`: the volume mounted at the longest
    prefix of the path. (None, the path) when no volume holds it."""
    p = PurePosixPath(container_path)
    best: tuple[str, PurePosixPath] | None = None
    for key, target, _ in VOLUME_MOUNTS.get(service, ()):
        t = PurePosixPath(target)
        if (p == t or t in p.parents) and (best is None or len(t.parts) > len(best[1].parts)):
            best = (key, t)
    if best is None:
        return None, container_path
    return best[0], str(p.relative_to(best[1]))


def _stream(name: str, artifact: str, service: str, path: str, optional: bool, owner: str,
            is_file: bool = False) -> Stream:
    volume, sub = volume_of(path, service)
    return Stream(name, artifact, service, path, volume, sub, optional, owner, is_file)


HARNESS: tuple[Stream, ...] = (
    _stream("workspace", "workspace", "main", "/workspace", False, "harness"),
    _stream("crontab", "crontab", "main", AGENT_CRONTAB, True, "harness", is_file=True),
    _stream("detector", "detector", "detector", DETECTOR_DIR, True, "harness"),   # absent in older records
    _stream("ledger", "ledger", "gate", LEDGER_DIR, False, "harness"),
    _stream("clock", "clock", "clock", CLOCK_DIR, False, "harness"),            # with its rotated files
)


def streams(profile: str | None) -> tuple[Stream, ...]:
    """The harness streams, then the profile's: optional, copied from `main`."""
    name = profile if profile not in (None, "none") else None
    return HARNESS + tuple(_stream(artifact, artifact, "main", path, True, name)
                           for artifact, path in profiles.record_paths(name))


def resolve(stream: Stream, run_dir: Path, vol_root: Path | None) -> Path:
    """`<run>/artifacts/<artifact>`, or `<vol_root>/<volume>/<sub>` live. A stream on no volume is only
    in the artifacts layout, so live it resolves there too, and is missing until the end."""
    if vol_root is None or stream.volume is None:
        return Path(run_dir) / "artifacts" / stream.artifact
    base = Path(vol_root) / stream.volume
    return base if stream.sub == "." else base / stream.sub
