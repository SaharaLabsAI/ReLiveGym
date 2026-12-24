"""Collect the licence files of what the Codex binaries are built from, for /usr/share/licenses/codex/third-party/.

    python3 licences.py OUT CARGO_HOME SYSROOT SOURCE [ADDED]

Run by the `licences` stage of codex.Dockerfile, offline, on the files of its `src` stage. It copies:
- crates/<name>-<version>/: every crate cargo fetched for the build (CARGO_HOME/registry/src/<registry>/), with
  the licence files found anywhere in its package, so the code a crate vendors (a C library, V8's sources) keeps
  its own licence beside the crate's;
- git/<repository>/<revision>/: every git checkout cargo made (CARGO_HOME/git/checkouts/), the same way;
- rust-std/: the licences of the Rust standard library, which every Rust binary links (SYSROOT/share/doc/rust/:
  COPYRIGHT-library.html and licenses/);
- codex-source/: the licence files inside the Codex source tree SOURCE, other than its own LICENSE and NOTICE at
  the root (those go one folder up): the code the tree vendors;
- from ADDED (images/agent/codex/licences-added/), the licence texts a crate's package leaves out, fetched from
  upstream at the crate's version and kept in rgym: ADDED/crates/<name>-<version>/ is copied into
  crates/<name>-<version>/ when the build fetched that crate, and the same for ADDED/git/<repository>/<revision>/.
  A file named MISSING there is not a licence text but a note of the texts still lacking: it is not copied, and
  its words go on the crate's line of INDEX and into OUT/MISSING.

The fetched crates are a superset of what the binaries link, since cargo also fetches build and test dependencies.
OUT/INDEX has one line per crate or checkout: its folder, the licence its Cargo.toml states, and its files, or that
its package carries none. A crate whose files all sit deeper in its package (the licence of a library it bundles)
has no licence of its own there, and its line says so first. OUT/MISSING, written only when some text is lacking,
has one line per crate or checkout with a MISSING note. Files are written 0644 and folders 0755, so a COPY of OUT
keeps them readable.
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import tomllib
from pathlib import Path

NAME = re.compile(r"(licen[cs]e|copying|copyright|notice|unlicense)([-._].*)?", re.I)
FOLDER = re.compile(r"licen[cs]es?", re.I)            # a folder of licence texts (REUSE's LICENSES/, for one)
CODE = {".rs", ".c", ".h", ".cc", ".cpp", ".hpp", ".py", ".js", ".mjs", ".ts", ".go", ".java", ".toml", ".json",
        ".yml", ".yaml", ".sh", ".gn", ".gni", ".bzl", ".bazel"}
SKIP = {".git", "target"}
NO_OWN = "NO LICENCE FILE OF ITS OWN"                  # INDEX: every file found lies deeper than the package root
GAP = "MISSING"                                       # ADDED: a note of the texts a crate's folder still lacks
STILL = "; still missing: "                           # INDEX: where a line gives that note


def licence_files(root: Path) -> list[Path]:
    """The licence files under root, relative to it: by name, or every text in a folder of licences."""
    found = []
    for here, dirs, files in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in SKIP)
        in_folder = Path(here) != root and FOLDER.fullmatch(Path(here).name) is not None
        for name in sorted(files):
            path = Path(here, name)
            if path.is_symlink() or not path.is_file() or path.suffix.lower() in CODE:
                continue
            if in_folder or NAME.fullmatch(name):
                found.append(path.relative_to(root))
    return found


def copy(src: Path, dest: Path) -> None:
    for parent in reversed(dest.parents):
        if not parent.exists():
            parent.mkdir()
            parent.chmod(0o755)
    shutil.copyfile(src, dest)
    dest.chmod(0o644)


def stated(package: Path) -> str:
    """The licence a package's Cargo.toml states: its `license` expression or its `license-file`."""
    try:
        meta = tomllib.loads((package / "Cargo.toml").read_text(encoding="utf-8")).get("package", {})
    except (OSError, ValueError):
        return "no Cargo.toml read"
    if isinstance(meta.get("license"), str):
        return meta["license"]
    if isinstance(meta.get("license-file"), str):
        return f"license-file {meta['license-file']}"
    return "not stated"


def at_root(rel: Path) -> bool:
    """Whether a licence file found in a package is the package's own: at its root, or in a folder of licences
    there (LICENSES/MIT.txt)."""
    return len(rel.parts) == 1 or FOLDER.fullmatch(rel.parts[0]) is not None


def added_files(added: Path | None) -> tuple[dict[str, list[Path]], dict[str, str]]:
    """The licence texts under ADDED for each crate or checkout folder (`crates/<name>-<version>`,
    `git/<repository>/<revision>`), relative to that folder, and each folder's MISSING note on one line."""
    found: dict[str, list[Path]] = {}
    notes: dict[str, str] = {}
    if added is None:
        return found, notes
    units = [*sorted((added / "crates").glob("*")), *sorted((added / "git").glob("*/*"))]
    for unit in units:
        if unit.is_dir():
            key = unit.relative_to(added).as_posix()
            found[key] = sorted(p.relative_to(unit) for p in unit.rglob("*")
                                if p.is_file() and not p.is_symlink() and p != unit / GAP)
            if (unit / GAP).is_file():
                notes[key] = " ".join((unit / GAP).read_text(encoding="utf-8").split())
    return found, notes


def collect(out: Path, cargo_home: Path, sysroot: Path, source: Path, added: Path | None = None) -> list[str]:
    """Copy the licence files into out and return the lines of INDEX."""
    units: dict[str, Path] = {}
    for registry in sorted((cargo_home / "registry" / "src").glob("*")):
        for crate in sorted(p for p in registry.iterdir() if p.is_dir()):
            units.setdefault(f"crates/{crate.name}", crate)          # the same crate in two registries: once
    for repository in sorted((cargo_home / "git" / "checkouts").glob("*")):
        for revision in sorted(p for p in repository.iterdir() if p.is_dir()):
            units[f"git/{repository.name}/{revision.name}"] = revision
    if not any(key.startswith("crates/") for key in units):
        raise SystemExit(f"licences: no crate under {cargo_home}/registry/src: was `cargo fetch` run?")
    extra, notes = added_files(added)
    for key in sorted(set(extra) - set(units)):
        print(f"licences: the added texts for {key} are for a crate or checkout this build did not fetch: not copied")
    lines = []
    for key, root in units.items():
        files = licence_files(root)
        for rel in files:
            copy(root / rel, out / key / rel)
        for rel in extra.get(key, []):
            copy(added / key / rel, out / key / rel)
        listed = " ".join(map(str, files)) if files else "no licence file in the package"
        if files and not any(map(at_root, [*files, *extra.get(key, [])])):
            listed = f"{NO_OWN}; deeper: {listed}"
        if extra.get(key):
            listed += f"; added by rgym: {' '.join(map(str, extra[key]))}"
        if key in notes:
            listed += f"{STILL}{notes[key]}"
        lines.append(f"{key}\t{stated(root) if key.startswith('crates/') else '-'}\t{listed}")
    docs = sysroot / "share" / "doc" / "rust"
    std = [p.relative_to(docs) for p in [docs / "COPYRIGHT-library.html", *sorted((docs / "licenses").glob("*"))]
           if p.is_file()]
    for rel in std:
        copy(docs / rel, out / "rust-std" / rel)
    lines.append(f"rust-std\t-\t{' '.join(map(str, std)) if std else 'no licence file in the toolchain'}")
    own = {Path("LICENSE"), Path("NOTICE")}
    vendored = [rel for rel in licence_files(source) if rel not in own]
    for rel in vendored:
        copy(source / rel, out / "codex-source" / rel)
    lines.append(f"codex-source\t-\t{' '.join(map(str, vendored)) if vendored else 'none'}")
    return lines


def main(argv: list[str]) -> int:
    if len(argv) not in (4, 5):
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    out, cargo_home, sysroot, source = map(Path, argv[:4])
    out.mkdir(parents=True, exist_ok=True)
    lines = collect(out, cargo_home, sysroot, source, Path(argv[4]) if len(argv) == 5 else None)
    header = ["# The licence files of what the Codex binaries are built from: every crate cargo fetched for the build",
              "# (a superset of what the binaries link), each git checkout, the Rust standard library, and the code",
              "# the Codex source tree vendors. Columns: folder, the licence its Cargo.toml states, its files.",
              f"# {NO_OWN}: the files found all lie deeper in the package (a bundled library's), none at its root.",
              "# added by rgym: texts the package leaves out, fetched from upstream at its version",
              "# (images/agent/codex/licences-added/ in rgym's repository).",
              f"# {STILL.strip('; ')} licence texts this folder does not hold yet; MISSING lists them as well."]
    index = out / "INDEX"
    index.write_text("\n".join(header + lines) + "\n", encoding="utf-8")
    index.chmod(0o644)
    gaps = [f"{line.split(chr(9), 1)[0]}: {line.split(STILL, 1)[1]}" for line in lines if STILL in line]
    if gaps:
        (out / GAP).write_text("\n".join(gaps) + "\n", encoding="utf-8")
        (out / GAP).chmod(0o644)
    out.chmod(0o755)
    bare = sum(1 for line in lines if "\tno licence file in the package" in line)
    deeper = [line.split("\t", 1)[0] for line in lines if f"\t{NO_OWN};" in line]
    print(f"licences: {len(lines) - 2} crates and checkouts ({bare} with no licence file in the package, "
          f"{len(deeper)} with none of their own{': ' + ' '.join(deeper) if deeper else ''}, "
          f"{len(gaps)} with texts still missing{': ' + ' '.join(g.split(':', 1)[0] for g in gaps) if gaps else ''}), "
          f"rust-std: {'yes' if 'no licence file in the toolchain' not in lines[-2] else 'MISSING'}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
