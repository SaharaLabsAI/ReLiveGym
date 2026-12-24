"""The image recipes rgym ships (images/, and the Dockerfiles of its tasks, environments and the time library's tests):
what a registry-backed build of a published image needs from them, read without Docker."""
import re
import subprocess
import sys
from pathlib import Path

import pytest

from rgym.driver import images

TREE = Path(__file__).resolve().parents[2]
SHIPPED = ("images", "tasks", "worlds", "envs", "examples", "shim")
AGENT = TREE / "images" / "agent" / "Dockerfile"
CODEX = TREE / "images" / "agent" / "codex.Dockerfile"
CORE = TREE / "images" / "core" / "Dockerfile"
COLLECTOR = TREE / "images" / "agent" / "codex" / "licences.py"
LICENCES_CHECK = TREE / "images" / "agent" / "codex" / "licences-check.sh"
SOURCE_LABEL = 'org.opencontainers.image.source="https://github.com/SaharaLabsAI/ReLiveGym"'
RE_ARG = re.compile(r"^ARG\s+(\w+)(?:=(\S+))?", re.M)
RE_FROM = re.compile(r"^FROM\s+(?:--platform=\S+\s+)?(\S+)(?:\s+AS\s+(\S+))?", re.M | re.I)
RE_REF = re.compile(r"\$\{(\w+)\}|\$(\w+)")


def _dockerfiles() -> list[Path]:
    return sorted(p for top in SHIPPED for p in (TREE / top).rglob("*")
                  if p.is_file() and (p.name == "Dockerfile" or p.name.endswith(".Dockerfile")))


def _defaults(text: str) -> dict[str, str | None]:
    """The build arguments a Dockerfile declares before its first FROM, which a FROM may use: name -> default."""
    return {m.group(1): m.group(2) for m in RE_ARG.finditer(text[:RE_FROM.search(text).start()])}


def _stages(path: Path) -> dict[str, str]:
    """Each named stage of a Dockerfile: its name -> its text from its FROM line to the next one."""
    text = path.read_text(encoding="utf-8")
    starts = [(m.start(), m.group(2)) for m in RE_FROM.finditer(text)]
    return {name: text[a:b] for (a, name), (b, _) in zip(starts, [*starts[1:], (len(text), None)]) if name}


def test_every_base_is_a_build_argument_pinned_by_digest_or_one_of_rgyms_own_images():
    """No FROM names an image by a floating tag or by a local tag a registry-backed build cannot resolve: it names an
    earlier stage, or a build argument whose default is a public image pinned by digest, one of rgym's own local tags
    (which a release replaces with the published name), or nothing (rgym passes the value)."""
    found = _dockerfiles()
    assert len(found) >= 10
    for path in found:
        text = path.read_text(encoding="utf-8")
        defaults = _defaults(text)
        stages: set[str] = set()
        for m in RE_FROM.finditer(text):
            ref, name = m.group(1), m.group(2)
            refs = [a or b for a, b in RE_REF.findall(ref)]
            if not refs:
                assert ref in stages, f"{path.relative_to(TREE)}: FROM {ref} names an image, not a build argument"
            elif ref not in (f"${{{refs[0]}}}", f"${refs[0]}"):
                assert all(defaults.get(r) is not None for r in refs)     # a stage chosen by an argument
            else:
                default = defaults.get(refs[0], "missing")
                assert default != "missing", f"{path.relative_to(TREE)}: {refs[0]} is not declared before the first FROM"
                assert (default is None or default.startswith("rgym-")
                        or re.fullmatch(r"[a-z0-9./:_-]+@sha256:[0-9a-f]{64}", default)), (path, default)
            if name:
                stages.add(name)


def test_a_harness_image_starts_from_the_agent_base_image_rgym_build_makes():
    """Every harness target starts from RGYM_AGENT_BASE, whose default is the base as `rgym build` tags it; so
    `rgym build --only agent-<harness>` asks for that image first, and a full build makes it first."""
    assert _defaults(AGENT.read_text(encoding="utf-8"))["RGYM_AGENT_BASE"] == images.AGENT_BASE_IMAGE
    stages = _stages(AGENT)
    for name in images.cli_names():
        build = images.cli_build(name)
        assert stages[build.target].startswith(f"FROM ${{RGYM_AGENT_BASE}} AS {build.target}")
        assert build.needs[-1] == images.AGENT_BASE_IMAGE
    with pytest.raises(images.BuildError, match=re.escape(images.AGENT_BASE_IMAGE)):
        images.build(only=["agent-opencode"], root=TREE, run=lambda *a, **k: None, exists=lambda tag: False)
    assert [b.key for b in images.plan(["opencode"])] == ["core", "agent-base", "agent-opencode"]


def test_published_images_carry_licences_and_the_claude_code_image_refuses_a_publishing_build():
    stages = _stages(AGENT)
    for name in ("base", "codex", "opencode", "hermes"):
        assert "/usr/share/licenses/" in stages[name], name
    own = re.compile(r"^COPY .*\bLICENSE NOTICE /usr/share/licenses/rgym/$", re.M)      # rgym's own, by path
    assert own.search(stages["base"]) and own.search(CORE.read_text("utf-8"))
    final = _stages(CODEX)["final"]
    assert re.search(r"^COPY .*--from=src /src/codex/LICENSE /src/codex/NOTICE /usr/share/licenses/codex/$", final,
                     re.M)
    assert re.search(r"^COPY --from=licences /licences/ /usr/share/licenses/codex/third-party/$", final, re.M)
    # the label that links a published package to the repository, on each image a release builds from a public base
    assert SOURCE_LABEL in stages["base"] and SOURCE_LABEL in final and SOURCE_LABEL in CORE.read_text("utf-8")
    claude = stages["claude-code"]
    assert "LABEL rgym.publish=never" in claude
    guard = claude.index('if [ "${RGYM_PUBLISH:-0}" = 1 ]')
    assert guard < claude.index("curl ")                                # before the binary is downloaded


def test_the_codex_licence_collector_copies_every_licence_file_of_each_crate_and_lists_a_crate_without(tmp_path):
    """images/agent/codex/licences.py on a made-up cargo home, toolchain and Codex tree: a crate's licence files are
    copied wherever they sit in its package (a vendored library's too), a crate with none is listed as such, a git
    checkout and the standard library are covered, and the tree's own LICENSE and NOTICE, .git and target are not."""
    def put(rel: str, text: str = "text\n") -> None:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    reg = "home/registry/src/index.crates.io-0"
    put(f"{reg}/zz-1.0.0/Cargo.toml", '[package]\nname = "zz"\nlicense = "MIT OR Apache-2.0"\n')
    for rel in ("LICENSE-MIT", "vendor/zlib/LICENSE", "src/license.rs", "src/lib.rs"):
        put(f"{reg}/zz-1.0.0/{rel}")
    put(f"{reg}/bare-0.1.0/Cargo.toml", '[package]\nname = "bare"\nlicense = "MIT"\n')
    put("home/git/checkouts/dep-0a1b/1234567/COPYING")
    for rel in ("COPYRIGHT-library.html", "licenses/MIT.txt"):
        put(f"sysroot/share/doc/rust/{rel}")
    for rel in ("LICENSE", "NOTICE", "third_party/voice/licenses/zlib.txt", ".git/LICENSE", "codex-rs/target/LICENSE"):
        put(f"src/{rel}")
    out = tmp_path / "out"
    subprocess.run([sys.executable, str(COLLECTOR), str(out), *(str(tmp_path / d) for d in ("home", "sysroot", "src"))],
                   check=True, capture_output=True)
    assert sorted(str(p.relative_to(out)) for p in out.rglob("*") if p.is_file()) == [
        "INDEX", "codex-source/third_party/voice/licenses/zlib.txt", "crates/zz-1.0.0/LICENSE-MIT",
        "crates/zz-1.0.0/vendor/zlib/LICENSE", "git/dep-0a1b/1234567/COPYING", "rust-std/COPYRIGHT-library.html",
        "rust-std/licenses/MIT.txt"]
    index = dict(line.split("\t", 1) for line in (out / "INDEX").read_text("utf-8").splitlines() if line[:1] != "#")
    assert index["crates/bare-0.1.0"] == "MIT\tno licence file in the package"
    assert index["crates/zz-1.0.0"] == "MIT OR Apache-2.0\tLICENSE-MIT vendor/zlib/LICENSE"
    assert all(p.stat().st_mode & 0o777 == (0o755 if p.is_dir() else 0o644) for p in [out, *out.rglob("*")])


def test_a_crate_with_only_a_bundled_librarys_licence_is_flagged_until_its_own_text_is_added(tmp_path):
    """A crate whose licence files all lie deeper in its package (a library it bundles) is flagged in INDEX; the
    texts in the added folder go into its folder and lift the flag; added texts for a crate the build did not fetch
    are not copied; a MISSING note goes on the crate's line and into MISSING, not into its folder. The codex target's
    check finds that output complete, and the output of a build image made before the texts were added lacking."""
    def put(rel: str, text: str = "text\n") -> None:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text, encoding="utf-8")
    reg = "home/registry/src/index.crates.io-0"
    for crate in ("deep-1.0.0", "fixed-2.0.0"):
        put(f"{reg}/{crate}/Cargo.toml", '[package]\nname = "x"\nlicense = "MIT"\n')
        put(f"{reg}/{crate}/third_party/lib/debian/copyright")
    put("sysroot/share/doc/rust/COPYRIGHT-library.html")
    put("src/LICENSE")
    for rel in ("crates/fixed-2.0.0/LICENSE", "crates/fixed-2.0.0/v8/LICENSE", "crates/gone-0.1.0/LICENSE"):
        put(f"added/{rel}")
    put("added/crates/fixed-2.0.0/MISSING", "the texts of\nthird_party/lib\n")
    out = tmp_path / "out"
    done = subprocess.run([sys.executable, str(COLLECTOR), str(out),
                           *(str(tmp_path / d) for d in ("home", "sysroot", "src", "added"))],
                          check=True, capture_output=True, text=True)
    index = dict(line.split("\t", 1) for line in (out / "INDEX").read_text("utf-8").splitlines() if line[:1] != "#")
    assert index["crates/deep-1.0.0"].startswith("MIT\tNO LICENCE FILE OF ITS OWN")
    assert "OF ITS OWN" not in index["crates/fixed-2.0.0"] and "v8/LICENSE" in index["crates/fixed-2.0.0"]
    assert (out / "crates/fixed-2.0.0/v8/LICENSE").is_file() and not (out / "crates/gone-0.1.0").exists()
    assert "1 with none of their own: crates/deep-1.0.0" in done.stdout and "gone-0.1.0" in done.stdout
    assert index["crates/fixed-2.0.0"].endswith("; still missing: the texts of third_party/lib")
    assert (out / "MISSING").read_text("utf-8") == "crates/fixed-2.0.0: the texts of third_party/lib\n"
    assert not (out / "crates/fixed-2.0.0/MISSING").exists()
    assert "licences-check.sh" in _stages(AGENT)["codex"]
    check = ["sh", str(LICENCES_CHECK), str(tmp_path / "added"), str(out)]
    assert subprocess.run(check, capture_output=True, text=True).returncode == 0
    for rel in ("crates/fixed-2.0.0/v8/LICENSE", "MISSING"):          # as a build image made before them has it
        (out / rel).unlink()
    stale = subprocess.run(check, capture_output=True, text=True)
    assert stale.returncode == 1
    assert stale.stdout.split() == ["crates/fixed-2.0.0/MISSING", "crates/fixed-2.0.0/v8/LICENSE"]
