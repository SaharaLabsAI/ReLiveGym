"""The artifact registry (src/rgym/driver/registry.py): the shape and the keys each status requires, the lookup,
the merge of several files, the digest check and the layout rule, and the committed file against the committed
manifests."""

from pathlib import Path

import pytest
import yaml

from rgym.driver import artifacts, registry

ROOT = Path(__file__).resolve().parents[3]
DIGEST = "ab" * 32
ENTRY = {"name": "fam-world-thing-v1", "family": "fam", "digest": DIGEST, "bytes": 322, "files": 4,
         "audience": "agent", "licence": "check", "sources": [{"name": "src", "fetch": "2026-07-21"}], "note": "n"}
BUILD = {"recipe": "worlds/fam/thing/build/recipe.py", "source": "the public API of the source", "time": "a minute"}
PUBLIC = dict(ENTRY, status="public", licence="CC0 1.0", remotes=["file:///srv/copies/thing"])
BUILT = dict(ENTRY, status="build-only", build=BUILD)
LAYOUT = {"base": ["meta.json", "api/*"], "day_files": ["<stream>/<YYYYMMDD>.jsonl.zst"]}


def _write(tmp_path, entries, name="registry.yaml"):
    p = tmp_path / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(yaml.safe_dump(entries, sort_keys=False))
    return p


def test_shape_errors_name_the_entry_and_the_key(tmp_path):
    bad = [dict(ENTRY, digest="xyz"),
           dict(ENTRY, name="fam-six-v1", colour="red"),                # keys first: unknown and missing ones stop the entry
           {k: v for k, v in ENTRY.items() if k != "licence"} | {"name": "fam-two-v1"},
           dict(ENTRY, name="other-three-v1"),                        # family is not the name's first part
           dict(ENTRY, name="fam-four-v1", audience="viewer", sources="src"),
           "not a mapping",
           dict(ENTRY, name="fam-five-v1"), dict(ENTRY, name="fam-five-v1"),
           dict(ENTRY, name="fam-note-v1", note=0), dict(ENTRY, name="fam-src-v1", sources=[{"name": "a", "url": 5}]),
           dict(ENTRY, name="fam-old-v1", retired="2026-13-45"),
           dict(ENTRY, name="fam-hub-v1", status="public", licence="CC0", sources=[{"name": "a"}],
                remotes=["hf://datasets/org/repo@" + "a" * 40 + "/../../etc"])]
    with pytest.raises(registry.RegistryError) as err:
        registry.load(_write(tmp_path, bad))
    text = str(err.value)
    for needle in ("'fam-world-thing-v1': digest", "'fam-six-v1': unknown key 'colour'", "'fam-two-v1': licence: is required",
                   "'other-three-v1': family", "'fam-four-v1': audience", "'fam-four-v1': sources", "[5]: not a mapping",
                   "'fam-five-v1': name: is registered twice", "'fam-note-v1': note", "'fam-src-v1': sources",
                   "'fam-old-v1': retired", "'fam-hub-v1': remotes[0]: ../../etc"):
        assert needle in text, (needle, text)
    with pytest.raises(registry.RegistryError, match="list"):
        registry.load(_write(tmp_path, {"name": "x"}))
    with pytest.raises(registry.RegistryError, match="cannot read"):
        registry.load(tmp_path / "nowhere.yaml")
    assert registry.load(_write(tmp_path, [])) == {}


def test_the_keys_each_status_requires(tmp_path):
    """One table of entries that break a status rule, each with the key its error names; then the forms that load."""
    table = [(dict(PUBLIC, remotes=[]), "remotes"),                                     # public: a remote,
             (dict(PUBLIC, licence="check"), "licence"),                               # a real licence,
             (dict(PUBLIC, sources=[]), "sources"),                                    # and a source
             (dict(PUBLIC, status="gated"), "availability"),                           # gated: also the sentence
             (dict(PUBLIC, remotes=["hf://datasets/org/repo@main/folder"]), "remotes[0]"),     # a branch, not a commit
             (dict(PUBLIC, remotes=["https://host/path?token=1"]), "remotes[0]"),
             (dict(BUILT, remotes=["file:///srv/copies/thing"]), "remotes"),            # build-only: nothing hosted,
             (dict(ENTRY, status="build-only"), "build"),                              # and the recipe
             (dict(BUILT, build=dict(BUILD, recipe="../recipe.py")), "build.recipe"),
             (dict(BUILT, build=dict(BUILD, needs=["lower case"])), "build.needs"),
             (dict(BUILT, build={k: v for k, v in BUILD.items() if k != "time"}), "build.time"),
             (dict(ENTRY, remotes=["file:///srv/copies/thing"]), "remotes"),            # no status: no route at all
             (dict(ENTRY, build=BUILD), "build"),
             (dict(ENTRY, status="open"), "status"),
             (dict(ENTRY, layout={"base": ["meta.json"]}), "layout"),                  # both keys, or no layout
             (dict(ENTRY, s3="s3://bucket/prefix/"), "unknown key 's3'")]
    bad = [dict(entry, name=f"fam-bad{i}-v1") for i, (entry, _) in enumerate(table)]
    with pytest.raises(registry.RegistryError) as err:
        registry.load(_write(tmp_path, bad))
    for i, (_, key) in enumerate(table):
        assert f"'fam-bad{i}-v1': {key}" in str(err.value), (i, key, str(err.value))
    commit = "0123456789abcdef0123456789abcdef01234567"
    good = [ENTRY,                                                                      # no status: no route, valid
            dict(BUILT, name="fam-built-v1", build=dict(BUILD, window=True, needs=["SEC_USER_AGENT"])),
            dict(PUBLIC, name="fam-public-v1", build=BUILD,
                 remotes=[f"hf://datasets/org/repo@{commit}/thing/abababababab", "https://host/copies/thing",
                          "s3://bucket/prefix"]),                                       # another scheme loads
            dict(PUBLIC, name="fam-gated-v1", status="gated", availability="Accept the terms on the data set's page.")]
    reg = registry.load(_write(tmp_path, good))
    assert [reg[n]["status"] for n in reg] == [None, "build-only", "public", "gated"]
    assert reg["fam-built-v1"]["build"] == dict(BUILD, size="", window=True, needs=["SEC_USER_AGENT"], checked="")
    assert reg["fam-public-v1"]["layout"] is None and len(reg["fam-public-v1"]["remotes"]) == 3
    assert registry.load(_write(tmp_path, [dict(e) for e in reg.values()])) == reg     # what load gives loads again


def test_lookup_by_name_and_the_defaults(tmp_path):
    minimal = {k: ENTRY[k] for k in registry.REQUIRED} | {"name": "fam-min-v1"}
    p = _write(tmp_path, [ENTRY, minimal])
    reg = registry.load(p)
    assert set(reg) == {"fam-world-thing-v1", "fam-min-v1"}
    assert registry.lookup("fam-world-thing-v1", p)["sources"] == ENTRY["sources"]
    m = registry.lookup("fam-min-v1", p)
    assert set(m) == set(registry.KEYS) and (m.file, m.root) == (p, tmp_path)           # family is not kept
    assert (m["status"], m["sources"], m["remotes"], m["build"], m["layout"], m["availability"], m["note"],
            m["retired"]) == (None, [], [], None, None, None, "", None)
    with pytest.raises(registry.RegistryError, match="fam-none-v9"):
        registry.lookup("fam-none-v9", p)
    assert registry.family_of("relivegym-newswire-ccnews-v3") == "relivegym"


def test_check_compares_the_manifest_with_the_entry():
    manifest = {"version": 1, "files": [], "bytes": 322, "count": 4, "digest": DIGEST, "note": ""}
    assert registry.check(ENTRY, manifest) == []
    problems = registry.check(ENTRY, dict(manifest, digest="cd" * 32, count=5))
    assert len(problems) == 2 and problems[0].startswith("digest") and problems[1].startswith("files")
    # who mounts it: an environment's data entry may not name a grader's truth, nor a grader's truth entry its data
    assert registry.check(ENTRY, manifest, audience="agent") == []
    assert [p.split(":")[0] for p in registry.check(ENTRY, manifest, audience="grader")] == ["audience"]


def test_registries_merge_in_order_and_a_name_has_one_digest(tmp_path, monkeypatch):
    """The current folder's registry, then the one found walking up from the content's folder, then rgym's own: the
    first file gives a name's whole entry, two digests under one name are an error that names both files, and an
    entry's manifest and recipe are found under the folder that holds its datasets/."""
    project, clone = tmp_path / "project", tmp_path / "clone"
    mirror = dict(PUBLIC, name="fam-shared-v1")                                        # the project adds a remote
    here = _write(project, [mirror], "datasets/registry.yaml")
    beside = _write(clone, [dict(ENTRY, name="fam-shared-v1"), dict(BUILT, name="fam-clone-v1")], "datasets/registry.yaml")
    own = _write(tmp_path, [dict(ENTRY, name="fam-shared-v1"), dict(ENTRY, name="fam-own-v1")], "own/registry.yaml")
    monkeypatch.setattr(registry, "DEFAULT", own)
    monkeypatch.chdir(project)
    env = clone / "tasks" / "t" / "envs" / "x"
    env.mkdir(parents=True)
    assert [p for _, p in registry.files(beside=env)] == [here, beside, own]
    assert [p for _, p in registry.files()] == [here, own]
    reg = registry.merged(beside=env)
    assert set(reg) == {"fam-shared-v1", "fam-clone-v1", "fam-own-v1"}
    assert reg["fam-shared-v1"].file == here and reg["fam-shared-v1"]["remotes"] == mirror["remotes"]
    assert (reg["fam-clone-v1"].root, reg["fam-own-v1"].root) == (clone, own.parent)
    assert registry.lookup("fam-clone-v1", beside=env)["status"] == "build-only"
    with pytest.raises(registry.RegistryError, match="fam-clone-v1") as err:           # not looked for from elsewhere
        registry.lookup("fam-clone-v1")
    assert str(here) in str(err.value) and str(own) in str(err.value) and str(beside) not in str(err.value)
    # the manifest: the first <name>.rgym-artifact.json under the content root with the entry's digest
    stale = {"version": 1, "files": [], "bytes": 0, "count": 0, "digest": artifacts.digest_of([]), "note": ""}
    artifacts.write_manifest(clone / "fam-clone-v1.rgym-artifact.json", stale)
    with pytest.raises(registry.RegistryError, match="fam-clone-v1.rgym-artifact.json"):
        registry.manifest_path(reg["fam-clone-v1"])
    (env / "fam-clone-v1.rgym-artifact.json").write_text('{"digest": "%s"}' % DIGEST)
    assert registry.manifest_path(reg["fam-clone-v1"]) == env / "fam-clone-v1.rgym-artifact.json"
    # the recipe: build.recipe under the content root, and it must be there
    with pytest.raises(registry.RegistryError, match="recipe"):
        registry.recipe_path(reg["fam-clone-v1"])
    recipe = clone / BUILD["recipe"]
    recipe.parent.mkdir(parents=True)
    recipe.write_text("")
    assert registry.recipe_path(reg["fam-clone-v1"]) == recipe
    with pytest.raises(registry.RegistryError, match="no recipe"):
        registry.recipe_path(reg["fam-own-v1"])
    # another digest under a name another file holds
    _write(clone, [dict(ENTRY, name="fam-shared-v1", digest="cd" * 32)], "datasets/registry.yaml")
    with pytest.raises(registry.RegistryError, match="fam-shared-v1") as err:
        registry.merged(beside=env)
    assert str(here) in str(err.value) and str(beside) in str(err.value)
    assert set(registry.merged()) == {"fam-shared-v1", "fam-own-v1"}                    # the clone is not read from here


def test_an_entry_repeated_to_add_a_remote_still_finds_its_manifest(tmp_path, monkeypatch):
    """A project's own registry repeats a known entry to add a remote: its file gives the whole entry, and the
    committed manifest, of which the project has no copy, is found under the folder of the registry that also holds
    the name."""
    project, clone = tmp_path / "project", tmp_path / "clone"
    here = _write(project, [dict(PUBLIC, name="fam-shared-v1")], "datasets/registry.yaml")
    monkeypatch.setattr(registry, "DEFAULT", _write(clone, [dict(ENTRY, name="fam-shared-v1")], "datasets/registry.yaml"))
    monkeypatch.chdir(project)
    entry = registry.lookup("fam-shared-v1")
    assert (entry.file, entry["remotes"], entry.root, entry.roots) == (here, PUBLIC["remotes"], project, [project, clone])
    with pytest.raises(registry.RegistryError) as err:                                 # both folders were searched
        registry.manifest_path(entry)
    assert str(project) in str(err.value) and str(clone) in str(err.value)
    manifest = {"version": 1, "files": [], "bytes": 322, "count": 4, "digest": DIGEST, "note": ""}
    committed = clone / "worlds" / "fam" / "thing" / "artifacts" / "fam-shared-v1.rgym-artifact.json"
    committed.parent.mkdir(parents=True)
    artifacts.write_manifest(committed, manifest)
    assert registry.manifest_path(entry) == committed
    with pytest.raises(registry.RegistryError):                                        # the project's file read by itself
        registry.manifest_path(registry.load(here)["fam-shared-v1"])
    # a copy that carries the recipe finds it under the later root; a copy may not change the audience
    _write(project, [dict(PUBLIC, name="fam-shared-v1", build=BUILD)], "datasets/registry.yaml")
    recipe = clone / BUILD["recipe"]
    recipe.parent.mkdir(parents=True, exist_ok=True)
    recipe.write_text("")
    assert registry.recipe_path(registry.lookup("fam-shared-v1")) == recipe
    _write(project, [dict(PUBLIC, name="fam-shared-v1", audience="grader")], "datasets/registry.yaml")
    with pytest.raises(registry.RegistryError, match="different audience") as err:
        registry.lookup("fam-shared-v1")
    assert str(here) in str(err.value) and str(clone) in str(err.value)


def test_the_layout_rule_names_a_stray_file(tmp_path):
    """Every manifest path is a base file or a day file of the entry's layout, never both and never neither; and
    what an entry with a layout must say."""
    def manifest(paths):
        files = [{"path": p, "size": 1, "sha256": "0" * 64} for p in sorted(paths)]
        return {"version": 1, "files": files, "bytes": len(files), "count": len(files),
                "digest": artifacts.digest_of(files), "note": ""}
    paths = ["meta.json", "api/a/b.json", "book/20260412.jsonl.zst", "book/20260413.jsonl.zst", "trades/20260412.jsonl.zst"]
    good, bad = manifest(paths), manifest(paths + ["trades/.20260412.jsonl.zst.123.unchecked", "book/20260230.jsonl.zst"])

    def entry(m, layout=LAYOUT):
        return dict(ENTRY, digest=m["digest"], bytes=m["bytes"], files=m["count"], layout=layout)
    assert registry.check(entry(good), good) == []
    problems = registry.check(entry(bad), bad)
    assert len(problems) == 2 and all(p.startswith("layout: fam-world-thing-v1") for p in problems)
    assert any("trades/.20260412.jsonl.zst.123.unchecked" in p for p in problems)      # neither
    assert any("book/20260230.jsonl.zst" in p for p in problems)                       # February has no 30th
    assert any("both" in p for p in registry.check(entry(good, dict(LAYOUT, base=["meta.json", "book/*"])), good))
    assert registry.base_files(entry(good), good) == {"api/a/b.json", "meta.json"}
    assert registry.base_files(ENTRY, good) is None                                    # no layout: whole or wrong
    # the file: a template needs its stream and its day, and a public entry with a layout says which days it has
    with pytest.raises(registry.RegistryError) as err:
        registry.load(_write(tmp_path, [dict(ENTRY, layout=dict(LAYOUT, day_files=["<stream>/day.json"])),
                                        dict(PUBLIC, name="fam-days-v1", layout=LAYOUT)]))
    assert "'fam-world-thing-v1': layout.day_files" in str(err.value)
    assert "'fam-days-v1': availability" in str(err.value)
    reg = registry.load(_write(tmp_path, [dict(PUBLIC, layout=LAYOUT, availability="Every day is published.")]))
    assert reg["fam-world-thing-v1"]["layout"] == LAYOUT


def test_the_committed_registry_matches_the_committed_manifests(monkeypatch):
    """Every entry a checked-out env.yaml or grader cites registers the digest of the manifest next to it, and every
    entry's manifest is found under the checkout by its name."""
    reg = registry.load()
    found = artifacts.declared([ROOT])
    cited = [d for d in found.entries if d.artifact is not None]
    assert found.refused == []
    assert cited, "no env.yaml under worlds/ or tasks/ cites a registry artifact"
    for d in cited:
        assert d.artifact in reg, d
        assert registry.check(reg[d.artifact], artifacts.read_manifest(d.manifest)) == []
        if d.manifest.is_relative_to(ROOT / "worlds"):     # worlds/<family>/<name>/artifacts/<file>; a task's
            assert registry.family_of(d.artifact) == d.manifest.parents[2].name     # truth or world copy sits elsewhere
    for name, entry in reg.items():
        assert registry.check(entry, artifacts.read_manifest(registry.manifest_path(entry))) == [], name


def test_every_recipe_the_committed_registry_names_is_in_the_tree():
    """An entry with a `build` names a script under the folder that holds datasets/, and the script is there."""
    built = {name: entry for name, entry in registry.load().items() if entry["build"]}
    assert built, "no entry of datasets/registry.yaml names a recipe"
    for name, entry in built.items():
        assert registry.recipe_path(entry) == ROOT / entry["build"]["recipe"], name


def test_a_retired_entry_fails_every_check(tmp_path):
    old = dict(ENTRY, name="fam-world-old-v1")
    with pytest.raises(registry.RegistryError, match="'fam-e-v1': retired"):
        registry.load(_write(tmp_path, [dict(ENTRY, name="fam-e-v1", retired="last week")]))
    p = tmp_path / "ok.yaml"
    p.write_text(yaml.safe_dump([ENTRY, old], sort_keys=False) + "  retired: 2026-10-28\n")   # a YAML date
    reg = registry.load(p)
    assert reg["fam-world-thing-v1"]["retired"] is None and reg["fam-world-old-v1"]["retired"] == "2026-10-28"
    manifest = {"version": 1, "files": [], "bytes": 322, "count": 4, "digest": DIGEST, "note": ""}
    assert registry.check(reg["fam-world-thing-v1"], manifest) == []
    problems = registry.check(reg["fam-world-old-v1"], manifest)         # the right bytes, but retired: still refused
    assert len(problems) == 1 and problems[0].startswith("retired: fam-world-old-v1 was retired on 2026-10-28")
    assert registry.lookup("fam-world-old-v1", p)["retired"] == "2026-10-28"   # history: still looked up
