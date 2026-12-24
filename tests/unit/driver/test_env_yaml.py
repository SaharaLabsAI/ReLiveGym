"""env.yaml (schema rgym/env/v1): what the loader reads and refuses, the spec it hands the environment, a data
entry's manifest default, and a world entry's span and data. Small tmp_path folders; no Docker."""

from pathlib import Path

import yaml

from rgym import manifest
from rgym.driver import artifacts, registry
from rgym.env.signatures import _KEYS as SIGNATURE_KEYS

KEY_LIST = Path(__file__).resolve().parent / "fixtures" / "schema_keys.yaml"
BASE = {"schema": "rgym/env/v1", "name": "desk", "modes": {"sim": "replay"}}


def _env(tmp_path, **keys):
    d = tmp_path / "envs" / "desk"
    d.mkdir(parents=True, exist_ok=True)
    (d / "env.yaml").write_text(yaml.safe_dump({**BASE, **keys}, sort_keys=False))
    return d


def _spec(d):
    """(spec, {place: problem}) of the env.yaml in folder `d`, read as a file of its own."""
    e = manifest._Errors(d / "env.yaml")
    spec = manifest._env_spec(yaml.safe_load((d / "env.yaml").read_text()), "", d, "nginx", e)
    return spec, {p.split(":")[0]: str(p) for p in e.items}


def _manifest(d, name):
    tree = d.parent / f"{name}-bytes"
    tree.mkdir()
    (tree / "a.txt").write_text("bytes\n")
    m = artifacts.pack(tree)
    (d / "artifacts").mkdir(exist_ok=True)
    artifacts.write_manifest(d / "artifacts" / f"{name}.rgym-artifact.json", m)
    return m


def test_the_key_tables_are_the_key_list_s():
    keys = yaml.safe_load(KEY_LIST.read_text())
    env, task = keys["rgym/env/v1"], keys["rgym/task/v1"]
    assert list(manifest.ENV_KEYS) == env["top"] and list(manifest.ENV_MODES_KEYS) == env["modes"]
    assert list(manifest.SPAN_KEYS) == env["span"] == task["world.environments.<name>.span"]
    assert list(manifest.ENV_WRITES_KEYS) == env["writes"] and list(SIGNATURE_KEYS) == env["writes.signatures[]"]
    assert list(manifest.CREDENTIAL_KEYS) == env["credentials[]"] and list(manifest.DATA_KEYS) == env["data[]"]
    assert list(manifest.FEED_KEYS) == env["feeds[]"] and list(manifest.SIDECAR_KEYS) == env["sidecars[]"]
    assert list(manifest.SIDECAR_MOUNT_KEYS) == env["sidecars[].mounts[]"]
    assert list(manifest.FETCH_PART_KEYS) == env["fetch.<name>.<name>"]
    assert list(manifest.WORLD_ENV_KEYS) == task["world.environments.<name>"]
    assert list(manifest.WORLD_DATA_KEYS) == task["world.environments.<name>.data[]"]
    assert list(manifest.LABELS) == list(keys["labels"])


def test_an_env_yaml_gives_the_spec_under_its_own_key_names(tmp_path):
    d = _env(tmp_path)
    (d / "local.rgym-artifact.json").write_text("{}")
    (d / "desk_env.py").write_text("")
    d = _env(tmp_path, summary="A desk.", hosts=["desk.example"], labels=["archive", "simulated"],
             span={"start": "2026-03-01T00:00:00Z", "end": "2026-04-01T00:00:00+00:00"}, entry="desk_env:Desk",
             feeds=[{"path": "/ws", "summary": "fills"}], model=None,
             data=[{"name": "local", "mount": "/data/local", "manifest": "local.rgym-artifact.json", "optional": True}])
    spec, problems = _spec(d)
    assert problems == {}
    assert (spec["summary"], spec["hosts"], spec["entry"]) == ("A desk.", ["desk.example"], "desk_env:Desk")
    assert spec["modes"] == {"sim": "replay", "real": None} and spec["labels"] == ["archive", "simulated"]
    assert spec["span"] == {"start": "2026-03-01T00:00:00Z", "end": "2026-04-01T00:00:00Z"}
    assert spec["feeds"] == [{"path": "/ws", "summary": "fills"}] and "model" not in spec
    assert spec["data"] == [{"name": "local", "mount": "/data/local", "manifest": "local.rgym-artifact.json",
                             "optional": True}]
    bare, _ = _spec(_env(tmp_path / "bare"))
    assert (bare["entry"], bare["feeds"], bare["labels"]) == ("rgym.env.passthrough", [], []) and "span" not in bare


def test_what_an_env_yaml_may_not_say(tmp_path):
    d = _env(tmp_path, modes={"real": "pass-through"}, model={"provider": "openai"}, labels=["archived"],
             span={"start": "2026-03-01", "end": "2026-02-01T00:00:00Z"}, entry="desk env",
             feeds=[{"path": "/ws"}, {"path": "/ws"}], writes={"policy": "record"},
             data=[{"name": "x", "mount": "/data/x"}])
    _, problems = _spec(d)
    assert set(problems) == {"modes.sim", "model", "labels", "span.start", "entry", "feeds[1].path", "writes.policy",
                             "data[0].artifact"}
    assert "not supported" in problems["model"] and "set it to null" in problems["model"]
    assert "with an offset" in problems["span.start"] and "record is not built" in problems["writes.policy"]
    _, problems = _spec(_env(tmp_path, span={"start": None, "end": "2026-04-01T00:00:00Z"},
                             config={"rate": float("nan")}))           # YAML's .nan is no JSON value
    assert problems == {"span.start": "span.start: is required (the first instant the data covers)",
                        "config": "config: must be a mapping of JSON values"}
    # a copied folder whose `entry` was renamed and its module not: said at the load, not once the container runs
    pond = _env(tmp_path / "pond", entry="pond_env:Pond")
    (pond / "garden_env.py").write_text("")
    _, problems = _spec(pond)
    assert list(problems) == ["entry"] and "pond_env.py is not in" in problems["entry"]
    (pond / "pond_env").mkdir()                                                   # a package of that name will do
    assert _spec(pond)[1] == {}
    (d / "env.yaml").write_text("name: desk\nclaims: [desk.example]\n")           # no schema line: that alone
    _, problems = _spec(d)
    assert list(problems) == ["schema"] and "rgym/env/v1" in problems["schema"]


def test_a_data_entry_s_manifest_defaults_to_its_artifact_s(tmp_path, monkeypatch):
    d = _env(tmp_path, data=[{"name": "index", "mount": "/data/index", "artifact": "fam-desk-v1"}])
    m = _manifest(d, "fam-desk-v1")
    reg = tmp_path / "registry.yaml"
    reg.write_text(yaml.safe_dump([{"name": "fam-desk-v1", "family": registry.family_of("fam-desk-v1"),
                                    "digest": m["digest"], "bytes": m["bytes"], "files": m["count"],
                                    "audience": "agent", "licence": "check"}]))
    monkeypatch.setattr(registry, "DEFAULT", reg)
    spec, problems = _spec(d)
    assert problems == {} and spec["data"] == [{"name": "index", "mount": "/data/index", "artifact": "fam-desk-v1",
                                                "manifest": "artifacts/fam-desk-v1.rgym-artifact.json"}]
    assert artifacts.declared_in(d / "env.yaml")[0].manifest == (d / "artifacts/fam-desk-v1.rgym-artifact.json").resolve()
    (d / "artifacts" / "fam-desk-v1.rgym-artifact.json").unlink()
    spec, problems = _spec(d)
    assert spec["data"] == [] and "does not exist (read against" in problems["data[0].artifact"]


def test_a_world_entry_that_replaces_data_states_its_span(tmp_path):
    d = _env(tmp_path, hosts=["desk.example"], span={"start": "2026-03-01T00:00:00Z"},
             data=[{"name": "book", "mount": "/data/book", "manifest": "old.rgym-artifact.json", "optional": True}])
    for name in ("old", "new"):
        (d / f"{name}.rgym-artifact.json").write_text("{}")
    task = tmp_path / "task.yaml"

    def entry(**keys):
        e = manifest._Errors(task)
        got = manifest._world_env("desk", {"use": str(d), **keys}, tmp_path, "nginx", e)
        return got, {p.split(":")[0]: str(p) for p in e.items}
    new = [{"name": "book", "mount": "/data/book", "manifest": "new.rgym-artifact.json"}]
    _, problems = entry(data=new)
    assert list(problems) == ["world.environments.desk"] and "span is required" in problems["world.environments.desk"]
    got, problems = entry(data=new, span={"start": "2026-05-01T00:00:00Z", "end": "2026-06-01T00:00:00Z"})
    assert problems == {} and got.spec["span"] == {"start": "2026-05-01T00:00:00Z", "end": "2026-06-01T00:00:00Z"}
    assert got.spec["data"] == [{**new[0], "optional": True}]          # optional stays the environment's
    _, problems = entry(data=[{**new[0], "optional": False}], span={"start": "2026-05-01T00:00:00Z"})
    assert "unknown key optional" in problems["world.environments.desk.data[0]"]
