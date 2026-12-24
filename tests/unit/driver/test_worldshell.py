"""The window of a shell on a world (src/rgym/driver/worldshell.py): the end it is given, a start past the data, and
a world whose data is fetched by day. On the example garden and on a made-up environment registered under tmp_path.
No Docker, no network."""

from datetime import timedelta
from pathlib import Path

import pytest
import yaml

from rgym import manifest
from rgym.driver import artifacts, registry, worldshell
from rgym.driver.episode import SpanError

GARDEN = Path(__file__).resolve().parents[3] / "examples" / "garden" / "envs" / "garden"
T = manifest.parse_time


def _world(tmp_path, envs: dict) -> Path:
    (tmp_path / "world.yaml").write_text(yaml.safe_dump({"schema": "rgym/world/v1",
                                                         "environments": {**envs, "web": {"use": "web"}}}))
    return tmp_path / "world.yaml"


def test_the_end_given_is_counted_from_the_start_and_cut_at_the_span_end(tmp_path):
    world = _world(tmp_path, {"garden": {"use": str(GARDEN), "span": {"start": "2026-05-01T00:00:00Z",
                                                                      "end": "2026-06-01T00:00:00Z"}}})
    shell = worldshell.open_world(str(world), end="+1d")
    assert (shell.start, shell.end) == (T("2026-05-01T00:00:00Z"), T("2026-05-02T00:00:00Z"))
    assert shell.config["window"]["end"] == "2026-05-02T00:00:00Z"
    assert worldshell.open_world(str(world), end="2026-07-01T00:00:00Z").end == T("2026-06-01T00:00:00Z")
    with pytest.raises(ValueError, match="later than the start"):
        worldshell.open_world(str(world), at=T("2026-05-10T00:00:00Z"), end="2026-05-09T00:00:00Z")


def test_a_start_at_or_after_the_end_of_the_data_is_refused_by_its_span(tmp_path):
    world = _world(tmp_path, {"garden": {"use": str(GARDEN), "span": {"start": "2026-05-01T00:00:00Z",
                                                                      "end": "2026-06-01T00:00:00Z"}}})
    for at in ("2026-06-01T00:00:00Z", "2026-07-01T00:00:00Z"):
        with pytest.raises(SpanError, match="outside the data of environment garden"):
            worldshell.open_world(str(world), at=T(at))


def test_a_world_fetched_by_day_needs_an_end(tmp_path, monkeypatch):
    # a made-up artifact of a base file and day files, registered with a layout, that the environment fetches by day
    tree = tmp_path / "bytes"
    for p in ("meta.json", "book/20260501.jsonl", "book/20260502.jsonl"):
        (tree / p).parent.mkdir(parents=True, exist_ok=True)
        (tree / p).write_text(p)
    m = artifacts.pack(tree)
    content = tmp_path / "content"
    (content / "datasets").mkdir(parents=True)
    artifacts.write_manifest(content / f"fam-days-v1{registry.MANIFEST_SUFFIX}", m)
    (content / "datasets" / "registry.yaml").write_text(yaml.safe_dump([{
        "name": "fam-days-v1", "digest": m["digest"], "bytes": m["bytes"], "files": m["count"],
        "audience": "agent", "licence": "made-up rows", "status": "public", "sources": [{"name": "made up"}],
        "availability": "Built here.", "remotes": ["file:///srv/nowhere"], "layout": {"base": ["meta.json"], "day_files": ["<stream>/<YYYYMMDD>.jsonl"]}}]))
    monkeypatch.setattr(registry, "DEFAULT", content / "datasets" / "registry.yaml")
    env = tmp_path / "envs" / "market"
    env.mkdir(parents=True)
    artifacts.write_manifest(env / "world.rgym-artifact.json", m)
    spec = {"schema": "rgym/env/v1", "name": "market", "hosts": ["market.example"], "modes": {"sim": "replay"},
            "span": {"start": "2026-05-01T00:00:00Z", "end": "2026-05-03T00:00:00Z"},
            "data": [{"name": "world", "mount": "/data/world", "manifest": "world.rgym-artifact.json",
                      "artifact": "fam-days-v1"}]}
    (env / "env.yaml").write_text(yaml.safe_dump({**spec, "fetch": {"world": {
        "core": {"streams": ["book"], "from": "start day", "to": "end day"}}}}))
    world = _world(tmp_path, {"market": {"use": "./envs/market"}})
    with pytest.raises(worldshell.NeedsEnd) as refused:
        worldshell.open_world(str(world))
    assert f"world {world} fetches market.world by day" in str(refused.value)
    shell = worldshell.open_world(str(world), end="+1d")
    assert shell.end - shell.start == timedelta(days=1)
    # the same entry with no fetch block is given whole, and the shell runs to the end of the span
    (env / "env.yaml").write_text(yaml.safe_dump(spec))
    assert worldshell.open_world(str(world)).end == T("2026-05-03T00:00:00Z")
