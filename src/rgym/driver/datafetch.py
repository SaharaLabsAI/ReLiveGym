"""Fetching a data artifact: the files of a published copy, from a remote into the data folder.

A registry entry lists the places a published copy can be fetched from (`remotes`, src/rgym/driver/remotes.py).
This module brings the files one caller wants of one artifact into `<data folder>/<name>-<digest12>/`: every file
of the artifact, or, for an artifact that holds one file per stream and day, the files of some days
(src/rgym/driver/selection.py). `rgym data fetch NAME` is command().

    want(name, days=None)        -> Want       a registered artifact by name: its entry, its manifest, the rows to
                                               have (every row, or the base files and the day files of `days`);
                                               it serves an artifact with no remote too
    folder(want, root)           -> Path       where the artifact's folder is under the data folder
    need(want, root)             -> [row]      the rows that are not in that folder at their manifest size
    present(path, size)          -> bool       a regular file of that size, and no link to one
    merged(wants)                -> [Want]     one Want for each artifact, with the rows of all that name it
    readable(entry)              -> (remotes, reasons)   the entry's remotes that code here reads; no network call
    choose(want, rows)           -> Remote     the first remote that holds every one of `rows`; no byte moves
    fetch(want, root=...)        -> Fetched    the steps below
    fetch_artifact(name, ...)    -> Fetched    want() and fetch()
    by_days(want, paths)         -> (days, others)   some files of the artifact as days by part, for a message;
                                               lacking_lines() and lacking_text() word files that are missing
    free_bytes(root)             -> int        the free space on the data folder's file system
    fetch_listed(wants, ...)     -> exit code  say the sizes, ask, fetch each: what a command does with its list
    command(name, ...)           -> exit code  `rgym data fetch NAME [--days FIRST LAST] [--manifest FILE] [--yes]
                                               [--jobs N]`
    task_command(task, ...)      -> exit code  `rgym data fetch --task TASK [--variant V] [--config NAME] [--truth]
                                               [--yes] [--jobs N]`: what one run of a task is given

**A remote is never trusted.**
- A file enters the artifact's folder only after its bytes, read where the remote left them, hashed to the sha256
  of its manifest row. The manifest is the committed one; nothing a remote says replaces a row of it.
- A path comes from the manifest only. Each is checked to be a plain relative path before anything is asked of a
  remote; what a remote's listing names is used only to tell which of those paths it lacks.
- Files arrive in a staging folder inside the data folder. A file that is a link, or lies outside the staging
  folder through a link above it, is refused. A file that is a hard link is replaced by a copy of its own before it
  is hashed: the data folder shares no inode with a file rgym does not own. Exactly the rows' paths are moved out
  of staging: whatever else a remote keeps there never enters an artifact.
- Two paths of a manifest that some file systems hold as one (they differ only in letter case, or in the Unicode
  form of a character) are refused before a remote is asked, on every machine: where the file system folds them,
  one file would answer for both names and one of the two would read the other's bytes. Should a file system fold
  names in a way that check does not foresee, the move finds it (a row that is not a file of its own once it is in
  the folder), and the folder is left without a stamp.
- Nothing is written through a link: an artifact's folder that is a link (`rgym debug data link` laid it) is
  left as it is, and so is a link found inside the folder.

**The steps of fetch()**, for one artifact and the rows to have:
1. Take the lock: `flock` on `<data folder>/.staging/<name>-<digest12>.lock`, with the process id written inside.
   The lock ends with the process, so a killed fetch leaves none behind. A second process waits, and says once
   what it waits for. With no row to bring and no staging folder of an earlier fetch there is nothing to lock
   for: fetch() returns at once and writes nothing, so a data folder that cannot be written to serves what it
   holds.
2. Finish a fetch that was killed between moving a batch in and writing the stamp (the journal, below).
3. The rows still needed: those that are not in the folder at their manifest size. None: done.
4. A folder that is a link is refused, with what it lacks; so is a manifest with two paths that are one name on
   some file systems.
5. The remote: the first of the entry's remotes that code here reads and that holds every needed row. One that
   cannot be reached, refuses access or lacks a file gives way to the next. With none, the error says what the
   first remote that could be asked said, and nothing was downloaded.
6. Free space on the data folder's file system: the bytes still to come, the largest bundle they come in (it is on
   the disk beside the files unpacked from it), and a tenth more. Files that lie whole in staging are not still to
   come; a part of a file is, since the Hugging Face client may start it again.
7. Download, in batches of at most BATCH rows, into `<data folder>/.staging/<name>-<digest12>/`. The rows that
   the remote keeps in one bundle (remotes.py, Bundles) are one batch, so a bundle is downloaded once and is gone
   before the next one comes. A download that stops is tried again after 5, 20 and 60 seconds, never after a
   refusal of access or for a bundle that is faulty.
8. Hash each file of the batch. A file whose bytes are not its row's is deleted and downloaded once more; wrong a
   second time, it is deleted and the fetch stops after this batch, naming it.
9. Write the batch's paths to the journal and flush it to disk, move each file to its path in the artifact's
   folder (a rename: staging is on the same file system), write the stamp over what the folder now holds, empty
   the journal.
10. Remove the staging folder when every row arrived. It stays otherwise, and the same call resumes: files in
    place are not fetched again, and what a remote had brought is taken up by its next download.

**The stamp** (src/rgym/driver/artifacts.py) says that every file now in the folder was hashed. It is rewritten
after each batch, so a fetch that stops keeps what it verified, and it lists the remote the files came from. It
is written only when it vouched for what the folder held before this fetch, or the folder held nothing: a folder
with files that no stamp vouches for gains hashed files and stays without a stamp until `rgym data verify` has
read all of it. A folder that holds a part of an artifact is never recorded as more than that: the stamp counts
the files that are there, and what a run needs of the folder is checked when the run starts.

**The journal**, `<staging>/hashed.txt`: a first line `{"url", "commit"}` (the remote) and then one path a line,
the batch that was hashed and is being moved. A process killed during the moves leaves hashed files in the folder
and a stamp that does not count them yet. The next fetch sees the journal: when the folder holds exactly what the
stamp counted and the journal's paths that are in it, it writes the stamp again, with no second hash. That is
step 2, and it comes before the fetch asks what is needed: a caller that finds nothing missing (need()) still
calls fetch(), which then only settles the journal and removes the staging folder. The journal is emptied when
that is settled, one way or the other; a fetch that is stopped while it settles it leaves the journal as it was.

**What is printed** goes to `say`, one line a call; a command prints each with `rgym: ` before it on stderr:

    fetching <name>: 462 files, 3.9 GB from Hugging Face (<org>/<repo>@<commit7>)
      1.2 GB of 3.9 GB · 148 of 462 files            every 10 s on a terminal, every minute otherwise
    fetched <name>: 462 files, 3.9 GB in 52 s; every file hashed

With bundles the first line ends `, in 3 bundles: 4.4 GB to download`, since a bundle can hold files that were not
asked for, and the progress line counts to that size.

A Hugging Face token (HF_TOKEN; remotes.token_var()) is handed to the client by the remote and to nothing
else. Nothing here writes it: not into the journal, the lock or the stamp. Should the text of a client's error
carry it, the token is cut out of every line before the line is said or raised.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import stat
import sys
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

from rgym.driver import artifacts, dotenv, remotes, selection, terminal
from rgym.driver import registry as registry_mod

__all__ = ["FetchError", "Want", "Fetched", "want", "folder", "need", "present", "merged", "readable", "choose",
           "fetch",
           "fetch_artifact", "by_days", "lacking_lines", "lacking_text", "size_text", "free_bytes", "fetch_listed",
           "command", "task_command",
           "STAGING", "JOURNAL", "BATCH", "JOBS", "RETRY_AFTER_S"]

STAGING = ".staging"                    # <data folder>/.staging/<name>-<digest12>/, and the lock beside it
JOURNAL = "hashed.txt"                  # in the staging folder: the batch that was hashed and is being moved
BATCH = remotes.PATTERNS_PER_CALL       # rows downloaded, hashed, moved and stamped together
JOBS = 8                                # files of one artifact downloaded, and hashed, at a time
RETRY_AFTER_S = (5, 20, 60)             # a download that stopped is tried again after these waits
SPACE_MARGIN = 0.10                     # free space asked for beyond the bytes to fetch
PROGRESS_EVERY_S = (10.0, 60.0)         # the progress line: on a terminal, otherwise
SHOWN = 5                               # paths one message lists
HIDDEN = "[HF_TOKEN]"                   # stands in a line for the token's value

Say = Callable[[str], None]
Row = Mapping[str, Any]                 # one manifest row: {"path", "size", "sha256"}


def _say(line: str) -> None:
    print(f"rgym: {line}", file=sys.stderr, flush=True)


def _scrub(text: str) -> str:
    """`text` without the Hugging Face token's value, should it hold it (a client's error may quote a request)."""
    token = dotenv.key(remotes.TOKEN_VAR)
    return text.replace(token, HIDDEN) if len(token) >= 6 else text


class FetchError(artifacts.ArtifactError):
    """Why nothing, or not everything, was fetched. `lines` is the message, one line an item; a line that starts
    with two spaces is a detail of the line above it. `code` is the command's exit code: 1 it could not be done,
    2 what was asked for is wrong. `kind` says which refusal it is:

        input          an unknown name, a bad day, a manifest that is not the registry's
        no-route       the entry names no remote
        no-handler     no code here reads any of the entry's remotes (for hf://: the client is not installed)
        auth           the remote refuses access
        not-found      the remote has no such commit or folder
        network        the remote cannot be reached; `host` names it
        not-published  the remote was asked and lacks files that are needed
        link           the artifact's folder is a link, and lacks files
        space          too little free space
        path           a path that would leave the artifact's folder
        wrong-bytes    a file's bytes were not its manifest row's, twice; or a bundle that holds files was faulty
        stopped        a download that still failed after it was tried again
        failed         anything else a remote did

    `artifact` names the artifact whose fetch failed, when the caller knows it (rundata.obtain sets it).
    """

    def __init__(self, *lines: str, kind: str = "failed", code: int = 1, host: str | None = None,
                 artifact: str | None = None):
        self.lines = [_scrub(line) for line in lines]
        super().__init__("\n".join(self.lines))
        self.kind, self.code, self.host, self.artifact = kind, code, host, artifact


@dataclass(frozen=True)
class Want:
    """What a caller wants of one artifact."""
    entry: Mapping[str, Any]                # its registry entry: name, digest, remotes, build, availability
    manifest: Mapping[str, Any]             # its manifest: every file is hashed against its row here
    rows: Sequence[Row]                     # the manifest rows to have, in path order
    # for messages: a day file's path -> (the part or the stream it belongs to, its day); a selection's `of_part`
    of_part: Mapping[str, tuple[str, date]] = field(default_factory=dict)
    asked: str = "asked for"                # completes "N of the M files ...": a run says "this run needs"

    @property
    def name(self) -> str:
        return self.entry["name"]

    @property
    def digest(self) -> str:
        return self.manifest["digest"]


@dataclass(frozen=True)
class Fetched:
    """What fetch() did."""
    name: str
    path: Path                              # the artifact's folder under the data folder
    files: int                              # fetched now; 0 when every row was there already
    bytes: int
    remote: Mapping[str, Any] | None        # {"url", "commit"} of the remote they came from
    seconds: float
    stamped: bool                           # the folder's stamp counts: every file in it was hashed


# ------------------------------------------------------------------ words

def size_text(n: int) -> str:
    """A number of bytes for a message: `3.9 GB`, `0.5 MB`, `12 bytes`."""
    for unit, factor in (("GB", 10**9), ("MB", 10**6), ("kB", 10**3)):
        if n >= factor / 10:
            return f"{n / factor:.1f} {unit}"
    return f"{n} bytes"


def _count(n: int) -> str:
    return f"{n} file{'' if n == 1 else 's'}"


def _seconds(s: float) -> str:
    return f"{s:.1f} s" if s < 10 else f"{s:.0f} s"


def _first_line(e: BaseException) -> str:
    text = str(e).strip()
    return text.splitlines()[0] if text else type(e).__name__


def by_days(w: Want, paths: Iterable[str]) -> tuple[list[tuple[str, str]], list[str]]:
    """The files `paths` of `w` as ([(parts, days)], other paths). The day files are grouped by the part (or the
    stream) `w.of_part` gives them, their days written as runs, `2026-06-02 → 2026-07-01`, several runs when days
    are absent between them; parts with the same days share an item, `book, trades`. The other paths are those
    that are no day file."""
    paths = list(paths)
    _, by_part, _ = selection.missing_by_part({"files": [{"path": p} for p in paths], "of_part": w.of_part}, set())
    grouped: dict[str, list[str]] = {}
    for part, runs in by_part.items():
        days = ", ".join(f"{a}" if a == b else f"{a} → {b}" for a, b in runs)
        grouped.setdefault(days, []).append(part)
    return [(", ".join(parts), days) for days, parts in grouped.items()], [p for p in paths if p not in w.of_part]


def lacking_lines(w: Want, paths: Iterable[str]) -> list[str]:
    """The files `paths` of `w` for the lines under a message such as "... are not published at ...:", each
    starting with two spaces: one line for each part with its days, then the first few files that are no day
    file."""
    dated, others = by_days(w, paths)
    width = max((len(label) for label, _ in dated), default=0)
    lines = [f"  {label:<{width}}   {days}" for label, days in dated]
    lines += [f"  {p}" for p in others[:SHOWN]]
    if len(others) > SHOWN:
        lines.append(f"  and {_count(len(others) - SHOWN)} more")
    return lines


def lacking_text(w: Want, paths: Iterable[str]) -> str:
    """The same in one line: `core 2026-05-05 → 2026-05-10; 2 other files (the first: meta.json)`."""
    dated, others = by_days(w, paths)
    said = [f"{label} {days}" for label, days in dated]
    if others:
        said.append(f"{len(others)} {'other ' if dated else ''}file{'' if len(others) == 1 else 's'} "
                    f"(the first: {others[0]})")
    return "; ".join(said)


def _other_route(entry: Mapping[str, Any], *, later: bool) -> list[str]:
    """What else the person can do when a fetch failed: build the artifact when its entry has a recipe; with
    none, and for a failure that may pass (`later`), that fetching is the one route."""
    name = entry["name"]
    if entry.get("build"):
        return [f"or build it from its source: rgym data build {name}"]
    return [f"{name} has no recipe: fetching is its only route; run `rgym data fetch {name}` again later"] \
        if later else []


# ----------------------------------------------------------------- a want

def _days(days: Sequence[Any]) -> tuple[date, date]:
    try:
        first, last = (d if isinstance(d, date) else date.fromisoformat(str(d)) for d in days)
    except ValueError:
        raise FetchError(f"--days: {' '.join(str(d) for d in days)!r} is not two days written YYYY-MM-DD",
                         kind="input", code=2) from None
    if first > last:
        raise FetchError(f"--days: the first day ({first}) lies after the last ({last})", kind="input", code=2)
    return first, last


def want(name: str, *, manifest: str | os.PathLike | None = None, registry: str | os.PathLike | None = None,
         beside: str | os.PathLike | None = None, days: Sequence[Any] | None = None) -> Want:
    """The registered artifact `name` as a Want: its entry (of the file `registry`, else of the merged registries;
    `beside` as in rgym.driver.registry.files), its manifest (the file `manifest`, else the committed one), and the
    rows to have. `days` (first, last; both included) takes the base files and the day files of every stream from
    the first day to the last, for an artifact whose entry has a layout; without it, every row. For an entry with
    a layout `of_part` gives each day file its stream. Whether the entry names a remote is not asked here: need()
    and by_days() serve any registered artifact, and a fetch refuses one with no remote when files are missing.
    FetchError: a name that is not registered (code 2) or is retired; a manifest that cannot be read or is not
    the registry's; `days` for an artifact with no layout, days that are not dates, or a range in which the
    artifact holds no day (code 2)."""
    try:
        entry = registry_mod.lookup(name, registry, beside=beside)
    except registry_mod.RegistryError as e:
        raise FetchError(str(e), kind="input", code=2) from None
    if entry.get("retired"):
        raise FetchError(f"{name} was retired on {entry['retired']}: its published copy may be gone; fetch the "
                         "artifact that replaced it", kind="no-route")
    try:
        entry, m = artifacts.registered(name, manifest, registry=registry, beside=beside)
    except artifacts.ArtifactError as e:
        raise FetchError(str(e), kind="input", code=2 if manifest is not None else 1) from None
    layout = entry.get("layout")
    if days is not None and not layout:
        raise FetchError(f"{name} is not kept by day: it is fetched whole, without --days", kind="input", code=2)
    if not layout:
        return Want(entry, m, list(m["files"]))
    base, by_stream, _ = selection.classify(m, layout)
    of_part = {row["path"]: (stream, day) for stream, by_day in by_stream.items()
               for day, rows in by_day.items() for row in rows}
    if days is None:
        return Want(entry, m, list(m["files"]), of_part)
    first, last = _days(days)
    picked = {path: at for path, at in of_part.items() if first <= at[1] <= last}
    if not picked:
        held = sorted({day for _, day in of_part.values()})
        raise FetchError(f"{name} holds no day from {first} to {last}"
                         + (f" (its days run from {held[0]} to {held[-1]})" if held else ""), kind="input", code=2)
    keep = {row["path"] for row in base} | set(picked)
    return Want(entry, m, [row for row in m["files"] if row["path"] in keep], picked)


def folder(w: Want, root: str | os.PathLike) -> Path:
    """The folder of `w`'s artifact under the data folder `root`: `<root>/<name>-<digest12>`."""
    return Path(root) / artifacts.dir_name(w.name, w.digest)


def present(path: Path, size: int) -> bool:
    """`path` is a regular file of `size` bytes, and not a link to one."""
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_size == size


def need(w: Want, root: str | os.PathLike) -> list[Row]:
    """The rows of `w` that are not in its folder under `root` at their manifest size: what a fetch would bring.
    Nothing is hashed and no remote is asked."""
    dest = folder(w, root)
    return [row for row in w.rows if not present(dest / row["path"], row["size"])]


def _plain(path: Any) -> bool:
    """`path` is a relative POSIX path with no empty, `.` or `..` part: joined to a folder it stays inside it."""
    return (isinstance(path, str) and bool(path) and "\0" not in path and "\n" not in path
            and all(part not in ("", ".", "..") for part in path.split("/")))


def _check(w: Want) -> None:
    """FetchError unless `w` can be fetched as it stands: a registered name, a manifest whose digest recomputes
    and is the entry's, and rows that are the manifest's own, each with a path that stays inside a folder."""
    name = w.entry.get("name")
    if not (isinstance(name, str) and registry_mod.RE_NAME.fullmatch(name)):
        raise FetchError(f"{name!r} is not an artifact name", kind="input", code=2)
    problems = artifacts.manifest_problems(w.manifest)
    if not problems and w.manifest["digest"] != w.entry.get("digest"):
        problems = [f"the manifest's digest {w.manifest['digest'][:12]}… is not the registry's "
                    f"{str(w.entry.get('digest'))[:12]}…"]
    if problems:
        raise FetchError(f"{name}: " + "; ".join(problems), kind="input")
    listed = {row["path"]: row for row in w.manifest["files"]}
    for row in w.rows:
        if not _plain(row.get("path")):
            raise FetchError(f"{name}: the manifest lists {row.get('path')!r}, which is not a path inside the "
                             "artifact's folder; nothing was fetched", kind="path")
        mine = listed.get(row["path"])
        if mine is None or (mine["size"], mine["sha256"]) != (row.get("size"), row.get("sha256")):
            raise FetchError(f"{name}: {row['path']} is asked for with a size or a sha256 that is not the "
                             "manifest's; nothing was fetched", kind="input")


# -------------------------------------------------------------- the remote

def _opened(entry: Mapping[str, Any]) -> Iterator[tuple[str, remotes.Remote | None, str]]:
    """Each remote of `entry`, in its order: (url, the remote, "") or (url, None, why no code here reads it)."""
    for url in entry.get("remotes") or []:
        try:
            yield url, remotes.open_remote(url), ""
        except remotes.RemoteError as e:
            yield url, None, str(e)


def readable(entry: Mapping[str, Any]) -> tuple[list[remotes.Remote], list[str]]:
    """The remotes of `entry` that code here reads, in the entry's order, and for every other one why it is not
    read (an unknown scheme; for hf://, the line that installs the client). No network call."""
    found = list(_opened(entry))
    return [remote for _, remote, _ in found if remote is not None], [why for _, remote, why in found if remote is None]


def _refused(w: Want, remote: remotes.Remote, e: remotes.RemoteError) -> FetchError:
    """What a remote's refusal is for the person: the remote's sentence, and what follows from the entry."""
    name, entry = w.name, w.entry
    if e.kind == "auth":
        sent = ""
        if isinstance(remote, remotes.HubRemote):       # say whether a token went with the request, never which
            sent = (f" The token in {remotes.token_var()} was sent, so its account may not read the repository."
                    if dotenv.key(remotes.TOKEN_VAR) else f" No token was sent: {remotes.TOKEN_VAR} is not set.")
        lines = [f"{name}: {e}{sent}"] + ([entry["availability"]] if entry.get("availability") else [])
        return FetchError(*lines, *_other_route(entry, later=False), kind="auth")
    if e.kind == "network":                             # a host that answered is no reason to look at the network
        when = "later" if e.answered else "when online"
        return FetchError(f"{e}: nothing was fetched; run the same command again {when}", kind="network",
                          host=e.host)
    return FetchError(f"{name}: {e}; nothing was fetched", *_other_route(entry, later=True),
                      kind="not-found" if e.kind == "not-found" else "failed")


def _not_published(w: Want, remote: remotes.Remote, lacking: Sequence[str]) -> FetchError:
    lines = [f"{w.name}: {len(lacking)} of the {_count(len(w.rows))} {w.asked} "
             f"{'is' if len(lacking) == 1 else 'are'} not published at {remote.label()}:", *lacking_lines(w, lacking)]
    if w.entry.get("availability"):
        lines.append(w.entry["availability"])
    return FetchError(*lines, "nothing was fetched", *_other_route(w.entry, later=False), kind="not-published")


def choose(w: Want, rows: Sequence[Row] | None = None, *, say: Say = _say) -> remotes.Remote:
    """The remote `rows` of `w` are fetched from (default: every row of `w`): the first of the entry's remotes
    that code here reads and that holds every one of them, or cannot tell without downloading. Each remote is asked
    once which of the rows it lacks; no file of the artifact is downloaded. A remote that no code reads, that
    cannot be reached, that refuses access or that lacks a file gives way to the next, with one line to `say`; of
    several remotes the last has its line too.
    FetchError when none serves: what the first remote that could be asked said; when none could be asked, why."""
    name = w.name
    urls = list(w.entry.get("remotes") or [])
    if not urls:
        raise FetchError(artifacts.fix_hint(w.entry), kind="no-route")
    _refuse_one_name(w)
    asked = remotes.rows(w.rows if rows is None else rows)
    paths = {row.path for row in asked}
    first: FetchError | None = None
    unread: list[str] = []
    for i, (_, remote, why) in enumerate(_opened(w.entry)):
        if remote is None:
            unread.append(why)
            brief = why
        else:
            try:
                listed = remote.missing(asked)
            except remotes.RemoteError as e:
                failure, brief = _refused(w, remote, e), str(e)
            except Exception as e:                      # a client's own failure is the remote's, not a crash
                brief = f"{remote.label()} could not be asked ({_first_line(e)})"
                failure = FetchError(f"{name}: {brief}; nothing was fetched", *_other_route(w.entry, later=True))
            else:
                lacking = [] if listed is None else sorted(paths & set(listed))     # only paths that were asked
                if not lacking:
                    return remote
                failure = _not_published(w, remote, lacking)
                brief = f"{remote.label()} lacks {len(lacking)} of the {_count(len(paths))}"
            first = first or failure
        if i + 1 < len(urls):
            say(_scrub(f"{name}: {brief}; trying the next remote"))
        elif len(urls) > 1:             # every remote has had its line, the last one too, before the error
            say(_scrub(f"{name}: {brief}; that was the last of its {len(urls)} remotes"))
    if first is not None:
        raise first
    raise FetchError(*(f"{name}: {why}" for why in dict.fromkeys(unread)), "nothing was fetched",
                     *_other_route(w.entry, later=False), kind="no-handler")


# ------------------------------------------------------------ before bytes

def _refuse_no_route(w: Want, root: str | os.PathLike, manifest: str | os.PathLike | None = None) -> None:
    """An artifact with no published copy cannot be fetched: the refusal says what works in its place (`manifest`:
    the manifest file the caller was given, named in that hint). With every file there, nothing is refused."""
    if not w.entry.get("remotes") and need(w, root):
        raise FetchError(artifacts.fix_hint(w.entry, manifest=manifest), kind="no-route")


def _refuse_link(w: Want, dest: Path, lacking: Sequence[Row]) -> None:
    """A folder that is a link is someone else's: rgym adds nothing to it."""
    if dest.is_symlink():
        raise FetchError(f"{dest} is a link to {os.path.realpath(dest)}, which rgym does not change; it lacks "
                         f"{lacking_text(w, [row['path'] for row in lacking])}. Add the files there, or remove "
                         f"the link (rgym debug data unlink {w.name}) and fetch", kind="link")
    if dest.exists() and not dest.is_dir():
        raise FetchError(f"{dest} is in the way: it is not a folder", kind="path")


def _folded(part: str) -> str:
    """One name of a path as a file system reads it that does not tell letter case, or a composed character from
    its decomposed form, apart (the default on macOS and on Windows): two names with the same value here may be
    one name there. It is Unicode's caseless match of canonically equal text."""
    return unicodedata.normalize("NFD", unicodedata.normalize("NFD", part).casefold())


def _refuse_one_name(w: Want) -> None:
    """Two paths of the manifest that cannot both be in one folder on every file system: two names, of a file or
    of a folder on the way to one, that differ only in letter case or in the Unicode form of a character, or one
    name that is a file and a folder. Where the file system folds such names one file answers for both, and a
    path would read another path's bytes under a stamp that counts, so the artifact is refused on every machine.
    The whole manifest is read, not the rows asked for: a file that is in the folder already can be the other
    one."""
    seen: dict[tuple[str, ...], tuple[str, bool, str]] = {}     # folded path -> (as written, a file, its row's path)
    for row in w.manifest["files"]:
        parts = row["path"].split("/")
        folded = tuple(_folded(part) for part in parts)
        for i in range(1, len(parts) + 1):
            here = ("/".join(parts[:i]), i == len(parts))
            first = seen.setdefault(folded[:i], (*here, row["path"]))
            if first[:2] != here:
                why = "one name for a file and for a folder" if first[0] == here[0] else \
                    ("names that differ only in letter case or in the Unicode form of a character are one name on "
                     "the default file systems of macOS and Windows")
                raise FetchError(f"{w.name}: the manifest lists {first[2]} and {row['path']}, which cannot both "
                                 f"be in one folder on every file system ({why}); nothing was fetched", kind="path")


def _held(staging: Path) -> tuple[int, int]:
    """(files, bytes) of what lies under the staging folder now. The bytes count every file but the journal, an
    unfinished download included; the files leave out what a remote keeps for itself: anything under a `.cache`
    folder, and names that mark an unfinished file."""
    files = size = 0
    for dirpath, _, names in os.walk(staging):
        own = ".cache" in Path(dirpath).relative_to(staging).parts
        for name in names:
            if dirpath == str(staging) and name == JOURNAL:
                continue
            try:
                st = os.lstat(os.path.join(dirpath, name))
            except OSError:                             # moved on since the folder was listed
                continue
            if stat.S_ISREG(st.st_mode):
                size += st.st_size
                files += not own and not name.endswith((".incomplete", ".part", ".lock"))
    return files, size


def free_bytes(root: str | os.PathLike) -> int:
    """The free space on the file system of the data folder `root`, which need not exist yet."""
    at = Path(root)
    while not at.exists() and at != at.parent:
        at = at.parent
    return shutil.disk_usage(at).free


def _whole_in(staging: Path, lacking: Sequence[Row]) -> int:
    """The bytes of the rows `lacking` that lie whole in staging, wherever a remote put them: the next download
    takes them up."""
    size_of = {row["path"]: row["size"] for row in lacking}
    found: dict[str, int] = {}
    for dirpath, _, names in os.walk(staging):
        above = Path(dirpath).relative_to(staging).parts
        if ".cache" in above:                           # a remote's own files
            continue
        for name in names:
            for i in range(len(above) + 1):
                path = "/".join((*above[i:], name))
                if path in size_of and present(Path(dirpath) / name, size_of[path]):
                    found[path] = size_of[path]
                    break
    return sum(found.values())


def _refuse_space(w: Want, lacking: Sequence[Row], root: Path, staging: Path, bundle: int = 0) -> None:
    """Too little free space on the data folder's file system: the bytes still to come and SPACE_MARGIN more, for
    what a remote keeps beside the files while it downloads. `bundle` is the size of the largest bundle they come
    in, known once the remote was asked: one is on the disk at a time."""
    size = sum(row["size"] for row in lacking)
    wanted = int((size - _whole_in(staging, lacking) + bundle) * (1 + SPACE_MARGIN))
    free = free_bytes(root)
    if wanted > free:
        beside = f" (with {size_text(bundle)} for a bundle while it is unpacked)" if bundle else ""
        raise FetchError(f"{w.name}: {size_text(size)} to fetch into {root} needs {size_text(wanted)} of free "
                         f"space there{beside}, and {size_text(free)} is free: make room, or point "
                         f"{artifacts.ROOT_VAR} at a larger disk", kind="space")


@contextmanager
def _locked(staging: Path, name: str, say: Say) -> Iterator[None]:
    """Hold the artifact's lock: one process at a time fetches into one folder. A second one waits here."""
    staging.parent.mkdir(parents=True, exist_ok=True)
    with open(staging.parent / (staging.name + ".lock"), "a+") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            f.seek(0)
            holder = f.read().strip()
            say(f"{name}: another rgym process{f' (pid {holder})' if holder.isdigit() else ''} is fetching it; "
                "waiting for it to end")
            fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        f.truncate()
        f.write(f"{os.getpid()}\n")
        f.flush()
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


# ------------------------------------------------------------- the journal

def _journal(staging: Path, source: Mapping[str, Any], paths: Sequence[str]) -> None:
    with open(staging / JOURNAL, "w", encoding="utf-8") as f:
        f.write(json.dumps(source, sort_keys=True) + "\n" + "".join(f"{p}\n" for p in paths))
        f.flush()
        os.fsync(f.fileno())


def _journal_clear(staging: Path) -> None:
    try:
        with open(staging / JOURNAL, "w"):
            pass
    except OSError:
        pass


def _finish_stopped(w: Want, dest: Path, staging: Path, say: Say) -> None:
    """Close the gap a killed fetch left (the module docstring, the journal): files it had hashed and moved in,
    and a stamp that does not count them. The stamp is written again when the folder holds exactly what the stamp
    counted and the journal's files that are in the folder; anything else leaves the folder without a stamp that
    counts. The journal is emptied once that is settled, either way. It is not emptied when this is stopped
    before it is settled (Ctrl-C, a disk that is full): the next fetch then finds the journal and settles it."""
    try:
        text = (staging / JOURNAL).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return
    _record_stopped(w, dest, text, say)
    _journal_clear(staging)


def _record_stopped(w: Want, dest: Path, text: str, say: Say) -> None:
    """Write the stamp again from the journal's `text`, when the folder is what _finish_stopped asks for."""
    lines = text.split("\n")[:-1]                       # a last line with no newline was cut off: it is dropped
    if len(lines) < 2 or dest.is_symlink() or not dest.is_dir():
        return
    try:
        source = json.loads(lines[0])
    except ValueError:
        return
    if not (isinstance(source, dict) and isinstance(source.get("url"), str)):
        return
    listed = {row["path"]: row for row in w.manifest["files"]}
    arrived = [listed[p] for p in dict.fromkeys(lines[1:]) if p in listed and present(dest / p, listed[p]["size"])]
    stamp = artifacts.read_stamp(dest, w.digest)
    if not arrived or (stamp is not None and stamp["files"] is None):
        return
    before = (stamp["files"], stamp["bytes"]) if stamp is not None else (0, 0)
    size = sum(row["size"] for row in arrived)
    if artifacts.counts(dest) != (before[0] + len(arrived), before[1] + size):
        return
    artifacts.write_stamp(dest, w.digest, fetched={"url": source["url"], "commit": source.get("commit"),
                                                   "files": len(arrived), "bytes": size})
    say(f"{w.name}: an earlier fetch was stopped after it had hashed and moved in {_count(len(arrived))}; "
        "they are recorded now")


def _vouched(dest: Path, digest: str) -> bool:
    """Whether every file now in the artifact's folder was hashed against the manifest: the folder holds no file,
    or its stamp counts. Only then may a fetch write the stamp after it adds files."""
    if not dest.exists() or artifacts.counts(dest) == (0, 0):
        artifacts.clear_stamp(dest)                     # whatever a stamp said of files that are gone
        return True
    return artifacts.is_verified(dest, digest, whole=False)


def _unvouched(name: str, dest: Path) -> str:
    """The line a fetch says when it adds files to a folder that _vouched() does not answer for."""
    return (f"{name}: {dest} holds files that no stamp vouches for; what is fetched now is hashed, and the folder "
            f"gets its stamp back when `rgym data verify {name}` has read all of it")


# ------------------------------------------------ download, hash and move

def _sha256(path: Path) -> str:
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _wait(seconds: float) -> None:
    time.sleep(seconds)


def _within(path: Path, real_folder: str) -> bool:
    """`path`, with every link on the way followed, lies inside the folder whose real path is `real_folder`."""
    return Path(os.path.realpath(path)).is_relative_to(real_folder)


def _why_not(path: Path, row: Row, real_staging: str) -> str | None:
    """Why the file a remote left at `path` is not the manifest's `row`; None: it is, bytes hashed."""
    try:
        st = os.lstat(path)
    except OSError:
        return "did not arrive"
    if not stat.S_ISREG(st.st_mode):
        return "arrived as a link or a folder, not as a file"
    if not _within(path.parent, real_staging):
        return "arrived outside the staging folder"
    if st.st_size != row["size"]:
        return f"has {st.st_size} bytes where the manifest says {row['size']}"
    if st.st_nlink > 1:                                 # a hard link: the same file as one outside the staging folder
        _unshare(path)
    return None if _sha256(path) == row["sha256"] else "does not have the manifest's sha256"


def _unshare(path: Path) -> None:
    """Put a copy of its own in the place of the hard link at `path`, a file in the staging folder. The copy is
    what is hashed and moved in: a file of the data folder never shares its bytes with a file rgym does not own,
    which a later write to that file would change under the stamp."""
    own = path.with_name(path.name + ".rgym-own")
    shutil.copyfile(path, own)
    os.replace(own, path)


def _judged(rows: Sequence[Row], out: Path, real_staging: str, jobs: int) -> dict[str, str]:
    """path -> why its file under `out` is not its row's, for the rows that are not; `jobs` files are hashed at a
    time."""
    def one(row: Row) -> tuple[str, str | None]:
        return row["path"], _why_not(out / row["path"], row, real_staging)

    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        try:
            found = list(pool.map(one, rows))
        except BaseException:
            pool.shutdown(wait=False, cancel_futures=True)
            raise
    return {path: why for path, why in found if why}


def _discard(path: Path, real_staging: str) -> None:
    """Delete what a remote left at `path`, a path under the staging folder. Where a link stands on the way to it,
    the link goes in its place: the link itself, never what it points to."""
    here = Path(real_staging)
    for part in path.relative_to(real_staging).parts:
        here = here / part
        if here.is_symlink():
            here.unlink(missing_ok=True)
            return
    try:
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
    except FileNotFoundError:
        pass


def _download(remote: remotes.Remote, rows: Sequence[Row], staging: Path, jobs: int, say: Say,
              real_staging: str) -> Path:
    """One download call, tried again after RETRY_AFTER_S while it stops for a reason that may pass. Returns the
    folder the rows now lie under, with every link in its own path followed; it must be inside the staging
    folder."""
    waits = list(RETRY_AFTER_S)
    while True:
        try:
            out = Path(remote.download(remotes.rows(rows), staging, jobs=max(1, jobs)))
            break
        except remotes.RemoteError as e:
            if e.kind not in ("incomplete", "network") or not waits:
                raise
            wait = waits.pop(0)
            say(f"  the download stopped ({_first_line(e)}); trying again in {wait} s")
            _wait(wait)
    out = Path(os.path.realpath(out))
    if not out.is_relative_to(real_staging):
        raise remotes.RemoteError("incomplete", f"{remote.label()} left its files outside the staging folder")
    return out


def _place(dest: Path, rel: str, made: set[Path]) -> Path:
    """Where the row `rel` goes in the artifact's folder, with the folders above it made. A link among them is
    refused: nothing is written through one."""
    here = dest
    for part in PurePosixPath(rel).parts[:-1]:
        here = here / part
        if here in made:
            continue
        if here.is_symlink():
            raise FetchError(f"{here} is a link: an artifact's folder holds no link, and rgym does not write "
                             "through one; remove it and fetch again", kind="path")
        here.mkdir(exist_ok=True)
        made.add(here)
    return dest / rel


def _arrived(rows: Sequence[Row], at: Mapping[str, Path], dest: Path) -> tuple[list[Row], list[Row]]:
    """Of the rows a batch was moving from staging (`at`: where each lay) into the folder `dest`: (those that are
    in place, those that are lost). A row is in place when it is gone from staging and is a file of its own in the
    folder, at its size. It is lost when it is gone from staging and its path in the folder gives something else:
    another row's file, on a file system that holds two names as one. A row still in staging, or in neither place,
    is not counted. The folder is asked, not the loop that moved the files, so that a Ctrl-C between a move and
    its count cannot miscount."""
    moved, lost, seen = [], [], set()
    for row in rows:
        if os.path.lexists(at[row["path"]]):
            continue
        try:
            st = os.lstat(dest / row["path"])
        except OSError:
            continue
        file = (st.st_dev, st.st_ino)
        if stat.S_ISREG(st.st_mode) and st.st_size == row["size"] and file not in seen:
            seen.add(file)
            moved.append(row)
        else:
            lost.append(row)
    return moved, lost


def _batches(todo: Sequence[Row], bundles: Sequence[remotes.Bundle]) -> list[tuple[list[Row], int]]:
    """The rows `todo` in the batches they are fetched in, each with the bytes its download moves: the rows that
    are files of their own, at most BATCH at a time, then the rows of each bundle together."""
    of = {row["path"]: row for row in todo}
    packed = [([of.pop(r.path) for r in b.rows], b.size) for b in bundles]
    single = list(of.values())
    cut = [single[i:i + BATCH] for i in range(0, len(single), BATCH)]
    return [(rows, sum(row["size"] for row in rows)) for rows in cut] + packed


class _Progress:
    """The progress line, said from a thread of its own while a fetch downloads and hashes: the files moved in so
    far and the bytes of the batches they came in, plus what lies in staging, of the totals to fetch. Staging
    counts for no more than the size of the batch under way: while a bundle is unpacked its files lie there twice.
    The bytes never go back, as they would when an unpacked bundle is deleted."""

    def __init__(self, say: Say, staging: Path, files: int, size: int):
        self._say, self._staging, self._total = say, staging, (files, size)
        self._done = (0, 0, 0)              # files, bytes, and the size of the batch under way
        self._end = threading.Event()
        self._every = PROGRESS_EVERY_S[0 if sys.stderr.isatty() else 1]
        self._thread = threading.Thread(target=self._run, name="rgym-fetch-progress", daemon=True)

    def batch(self, size: int) -> None:
        self._done = (*self._done[:2], size)

    def moved(self, files: int) -> None:
        self._done = (self._done[0] + files, self._done[1] + self._done[2], 0)

    def _run(self) -> None:
        far = 0
        while not self._end.wait(self._every):
            (files, size, batch), (staged, held) = self._done, _held(self._staging)
            far = max(far, size + min(held, batch))
            self._say(f"  {size_text(far)} of {size_text(self._total[1])} · "
                      f"{min(files + staged, self._total[0])} of {_count(self._total[0])}")

    def __enter__(self) -> "_Progress":
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._end.set()
        self._thread.join()


def fetch(w: Want, *, root: str | os.PathLike | None = None, jobs: int = JOBS, say: Say = _say,
          remote: remotes.Remote | None = None) -> Fetched:
    """Bring the rows of `w` that this machine lacks into the artifact's folder under the data folder `root`
    (default: artifacts.data_root()), by the steps of the module docstring. `remote`: the remote choose() gave for
    these rows, when the caller has asked already; else it is chosen here. `jobs` files are downloaded and hashed
    at a time.
    FetchError says why nothing, or not everything, was fetched; what was hashed and moved in before it stays,
    with its stamp, and the same call goes on from there. A KeyboardInterrupt passes through with the same
    promise."""
    root = artifacts.data_root() if root is None else Path(root)
    _check(w)

    def tell(line: str) -> None:
        say(_scrub(line))

    name, digest, dest = w.name, w.digest, folder(w, root)
    staging = root / STAGING / dest.name
    started = time.monotonic()
    if not staging.exists() and not need(w, root):      # nothing to bring, nothing of a stopped fetch to settle
        return Fetched(name, dest, 0, 0, None, 0.0, artifacts.is_verified(dest, digest, whole=False))
    with _locked(staging, name, tell):
        _finish_stopped(w, dest, staging, tell)
        todo = need(w, root)
        if not todo:
            shutil.rmtree(staging, ignore_errors=True)
            return Fetched(name, dest, 0, 0, None, 0.0, artifacts.is_verified(dest, digest, whole=False))
        _refuse_link(w, dest, todo)
        _refuse_one_name(w)
        chosen = remote if remote is not None else choose(w, todo, say=tell)
        bundles = chosen.bundles(remotes.rows(todo))
        _refuse_space(w, todo, root, staging, max((b.size for b in bundles), default=0))
        batches = _batches(todo, bundles)
        files, size, coming = len(todo), sum(row["size"] for row in todo), sum(n for _, n in batches)
        tell(f"fetching {name}: {_count(files)}, {size_text(size)} from {chosen.label()}"
             + (f", in {len(bundles)} bundle{'' if len(bundles) == 1 else 's'}: {size_text(coming)} to download"
                if bundles else ""))
        staging.mkdir(parents=True, exist_ok=True)
        real_staging = os.path.realpath(staging)
        source = {**chosen.record()}
        vouched = _vouched(dest, digest)
        if not vouched:
            artifacts.clear_stamp(dest)
            tell(_unvouched(name, dest))
        made: set[Path] = set()
        got = got_bytes = 0

        def in_place() -> str:
            return f"{len(w.rows) - files + got} of {_count(len(w.rows))} are in place"

        with _Progress(tell, staging, files, coming) as progress:
            for batch, arriving in batches:
                progress.batch(arriving)
                try:
                    out = _download(chosen, batch, staging, jobs, tell, real_staging)
                    at = {row["path"]: out / row["path"] for row in batch}      # where each row's file lies
                    wrong = _judged(batch, out, real_staging, jobs)
                    if wrong:                           # deleted, and fetched once more
                        again = [row for row in batch if row["path"] in wrong]
                        for row in again:
                            _discard(at[row["path"]], real_staging)
                        once_more = _download(chosen, again, staging, jobs, tell, real_staging)
                        at.update({row["path"]: once_more / row["path"] for row in again})
                        wrong = _judged(again, once_more, real_staging, jobs)
                        for path in wrong:
                            _discard(at[path], real_staging)
                except remotes.RemoteError as e:
                    if e.kind == "auth":
                        raise _refused(w, chosen, e) from None
                    if e.kind == "faulty":
                        raise FetchError(f"{name}: {e}; {in_place()}; running the same command again does not help "
                                         "until it is published again", *_other_route(w.entry, later=False),
                                         kind="wrong-bytes") from None
                    raise FetchError(f"{name}: the download stopped ({_first_line(e)}); {in_place()}; run the "
                                     "same command again to resume", *_other_route(w.entry, later=False),
                                     kind="stopped") from None
                good = [row for row in batch if row["path"] not in wrong]
                if good:                                # the folder is made for the first file that enters it
                    dest.mkdir(parents=True, exist_ok=True)
                if good and vouched:
                    _journal(staging, source, [row["path"] for row in good])
                gone: OSError | None = None
                try:
                    for row in good:
                        os.replace(at[row["path"]], _place(dest, row["path"], made))
                except FileNotFoundError as e:          # a file that was hashed a moment ago is not there to move
                    gone = e
                finally:                                # what was moved is stamped, whatever stopped the rest
                    moved, lost = _arrived(good, at, dest)
                    moved_bytes = sum(row["size"] for row in moved)
                    got, got_bytes = got + len(moved), got_bytes + moved_bytes
                    progress.moved(len(moved))
                    if lost:                            # a name gives another's file: nothing vouches for the folder
                        artifacts.clear_stamp(dest)
                    elif moved and vouched:
                        artifacts.write_stamp(dest, digest, fetched={"url": source.get("url"),
                                                                     "commit": source.get("commit"),
                                                                     "files": len(moved), "bytes": moved_bytes})
                    if vouched:
                        _journal_clear(staging)
                    vouched = vouched and not lost
                if lost:
                    raise FetchError(f"{name}: {lost[0]['path']} was hashed and moved in, and is not a file of its "
                                     f"own in {dest}: this file system holds two names of the artifact as one, so "
                                     "the folder cannot hold the artifact; it is left without a stamp", kind="path")
                if gone is not None:
                    raise FetchError(f"{name}: a hashed file could not be moved in ({_first_line(gone)}); "
                                     f"{in_place()}; run the same command again to resume")
                if wrong:
                    path, why = next(iter(sorted(wrong.items())))
                    more = [f"the same holds for {_count(len(wrong) - 1)} more of this download"] \
                        if len(wrong) > 1 else []
                    raise FetchError(f"{name}: {path} from {chosen.label()} {why} (twice): the published copy "
                                     "differs from the registry; nothing of it was kept", *more, in_place(),
                                     *_other_route(w.entry, later=False), kind="wrong-bytes")
        shutil.rmtree(staging, ignore_errors=True)
        took = time.monotonic() - started
        tell(f"fetched {name}: {_count(got)}, {size_text(got_bytes)} in {_seconds(took)}; every file hashed")
        return Fetched(name, dest, got, got_bytes, source, took, vouched)


def fetch_artifact(name: str, *, root: str | os.PathLike | None = None, manifest: str | os.PathLike | None = None,
                   registry: str | os.PathLike | None = None, beside: str | os.PathLike | None = None,
                   days: Sequence[Any] | None = None, jobs: int = JOBS, say: Say = _say) -> Fetched:
    """The registered artifact `name` into the data folder: want() and fetch(), with their arguments."""
    w = want(name, manifest=manifest, registry=registry, beside=beside, days=days)
    _refuse_no_route(w, artifacts.data_root() if root is None else root, manifest)
    return fetch(w, root=root, jobs=jobs, say=say)


# ------------------------------------------------------------------ command

def _fail(e: FetchError) -> int:
    for line in e.lines:
        if line.startswith("  "):
            print(line, file=sys.stderr, flush=True)
        else:
            _say(line)
    return e.code


def _stopped() -> int:
    _say("stopped; run the same command again to resume")
    return 130


def _there(w: Want, got: Fetched) -> str:
    """The line for an artifact of which nothing is missing; it says so when no stamp answers for the files."""
    line = (f"{w.name}: nothing to fetch: the {_count(len(w.rows))} {w.asked} "
            f"{'is' if len(w.rows) == 1 else 'are'} on this machine")
    if not got.stamped and not got.path.is_symlink():   # a linked folder never has a stamp
        line += f"; no stamp says they were hashed: `rgym data verify {w.name}` reads them and stamps the folder"
    return line


def fetch_listed(wants: Sequence[Want], *, yes: bool = False, jobs: int = JOBS,
                 root: str | os.PathLike | None = None) -> int:
    """What a command does once it knows what to fetch: say how much there is to download and where it goes, ask
    unless `yes`, fetch each Want in turn, and print each artifact's folder. With nothing missing nothing is asked;
    fetch() still runs for each Want, to finish a fetch that was stopped before its last stamp. Returns the exit
    code: 0 when the files were fetched or were there already; 1 when they could not be had; 2 when the question
    cannot be asked (input is not a terminal); 130 on Ctrl-C, at any point."""
    try:
        return _listed(wants, yes, jobs, artifacts.data_root() if root is None else Path(root))
    except KeyboardInterrupt:
        return _stopped()
    finally:
        remotes.remove_chunk_cache()


def _listed(wants: Sequence[Want], yes: bool, jobs: int, root: Path) -> int:
    try:
        todo = [(w, need(w, root)) for w in wants]
        for w, rows in todo:
            if rows:
                _refuse_no_route(w, root)
                _refuse_link(w, folder(w, root), rows)
                _refuse_space(w, rows, root, root / STAGING / folder(w, root).name)
    except FetchError as e:
        return _fail(e)
    missing = any(rows for _, rows in todo)
    lines = [f"{w.name}: {_count(len(rows))}, {size_text(sum(row['size'] for row in rows))}"
             for w, rows in todo if rows]
    where = f"to download into {root} ({size_text(free_bytes(root))} free)"
    if len(lines) == 1:
        _say(f"{lines[0]} {where}")
    elif missing:
        for line in lines:
            _say(line)
        _say(f"{size_text(sum(row['size'] for _, rows in todo for row in rows))} {where}")
    try:
        if missing and not yes:
            answer = terminal.ask("fetch it now?")
            if answer is None:
                _say("fetching asks first, and this is not a terminal: run again with --yes")
                return 2
            if not answer:
                _say("nothing was fetched")
                return 1
        for w, _ in todo:
            got = fetch(w, root=root, jobs=jobs)
            if not missing:
                _say(_there(w, got))
            print(got.path)
    except FetchError as e:
        return _fail(e)
    except (artifacts.ArtifactError, OSError) as e:
        _say(f"{e}; what was fetched before it stays")
        return 1
    return 0


def command(name: str, *, days: Sequence[str] | None = None, manifest: str | os.PathLike | None = None,
            yes: bool = False, jobs: int | None = None) -> int:
    """`rgym data fetch NAME [--days FIRST LAST] [--manifest FILE] [--yes] [--jobs N]`: the artifact NAME, whole
    or by days, through fetch_listed(). Exit 0 when the files were fetched or were there already; 1 when they
    could not be had (no remote, no manifest found for the name, files a remote lacks, access refused, wrong
    bytes, the network); 2 for an unknown name, `--days` on an artifact that is not kept by day, a bad day, a
    `--manifest` file that cannot be read or is not the registry's, `--jobs` below 1, or input that is not a
    terminal without `--yes`; 130 on Ctrl-C.

    This form of the command names one artifact, so its list of Wants has one item. The form that starts from
    a task (task_command) builds its own list and hands it to fetch_listed()."""
    jobs = JOBS if jobs is None else jobs
    if jobs < 1:
        _say("--jobs: a number of files to fetch at a time, 1 or more")
        return 2
    try:
        wants = [want(name, manifest=manifest, days=days)]
        _refuse_no_route(wants[0], artifacts.data_root(), manifest)
    except FetchError as e:
        return _fail(e)
    except KeyboardInterrupt:
        return _stopped()
    return fetch_listed(wants, yes=yes, jobs=jobs)


def merged(wants: Sequence[Want]) -> list[Want]:
    """`wants` with one Want for each artifact: two entries of a run that name one artifact (two environments
    that mount it) are fetched as one, the rows of both."""
    out: dict[str, Want] = {}
    for w in wants:
        first = out.get(w.name)
        if first is None:
            out[w.name] = w
            continue
        rows = {row["path"]: row for row in (*first.rows, *w.rows)}
        out[w.name] = Want(first.entry, first.manifest, [rows[path] for path in sorted(rows)],
                           {**first.of_part, **w.of_part}, first.asked)
    return list(out.values())


def task_command(task: str, *, variant: str | None = None, config: str | None = None, truth: bool = False,
                 yes: bool = False, jobs: int | None = None) -> int:
    """`rgym data fetch --task TASK [--variant V] [--config NAME] [--truth] [--yes] [--jobs N]`: what one run of
    the task is given (src/rgym/driver/rundata.py), entry by entry: the whole artifact, or the base files and the
    days of the run's window for an entry that is fetched by day; with `truth`, the grader's truth too. The run
    is the one `rgym run TASK [--variant V] [--config NAME]` makes: without `config`, the task's default config
    when it has one, else the task's own entries.

    One line for each entry says what the run is given of it and where that stands. Then every entry whose
    artifact has a published copy is fetched through fetch_listed(), which says the sizes and asks. Nothing is
    built: an entry that only a recipe gives is named with what builds it (the run itself, before it starts, or
    `rgym data build`). Exit 0 when everything the run is given is on this machine afterwards (a local build
    counts); 1 when an entry is still lacking (no published copy, a folder of one's own that lacks files, a
    folder that holds what is not the artifact's), or when a fetch failed; 2 when the run cannot be given an
    entry (the artifact holds no day of its window), `--jobs` is below 1, or the question cannot be asked; 130 on
    Ctrl-C. A task that does not load, a variant it does not have and a config it does not ship raise
    rgym.manifest.ManifestError, which the command line reports with exit code 2."""
    from rgym import manifest           # the manifest imports this module
    from rgym.driver import rundata
    jobs = JOBS if jobs is None else jobs
    if jobs < 1:
        _say("--jobs: a number of files to fetch at a time, 1 or more")
        return 2
    root = artifacts.data_root()
    run = rundata.of_task(rundata.load(task), variant=variant, config=config, truth=truth, root=root)
    start, end = run.window
    name = run.task.public_name
    said = (f"a run of {name}, variant {run.variant} ({manifest.format_time(start) if start else 'no start'} → "
            f"{manifest.format_time(end) if end else 'no end'})"
            + (f", config {run.config}" if run.config is not None else ""))
    if not run.given:
        _say(f"{said}, is given no data" + ("" if truth or not any(t.get("artifact") for t in run.task.truth)
                                             else "; its grader's truth is fetched with --truth"))
        return 0

    def hosted(g) -> bool:              # a fetch can bring the registered copy into the data folder
        return bool(g.entry is not None and g.entry.get("remotes") and g.selection is not None
                    and g.row["resolved"] not in ("override", "link") and g.route != rundata.BROKEN)

    rows = []
    for g in run.given:
        d = g.declared
        if g.problem is not None:
            where = f"cannot be given: {g.problem}"
        elif g.route == rundata.HERE:
            where = "on this machine"
        elif g.route in (rundata.FETCH, rundata.WITH, rundata.LOCAL) and hosted(g) and (
                g.why is None or g.route != rundata.FETCH):
            lacking = need(rundata.want_of(g), root)
            where = f"{_count(len(lacking))}, {size_text(sum(row['size'] for row in lacking))} to fetch" + (
                "; a local build of it is on this machine" if g.route == rundata.LOCAL else "")
        elif g.route == rundata.LOCAL:
            where = "a local build of it is on this machine"
        elif g.why is not None:         # an own folder, not available, broken, a recipe that cannot run: the reason
            where = ("not available: " if g.route == rundata.UNAVAILABLE else "not fetched: ") + str(g.why)
        else:                           # only a recipe gives it
            where = ("not fetched: it has no published copy; a run builds it before it starts, and "
                     f"`{rundata.build_command(g, run)}` builds it now")
        size = "-" if g.selection is None else f"{_count(g.selection['count'])}, {size_text(g.selection['bytes'])}"
        rows.append([g.label, d.artifact or "(no registered artifact)", rundata.given_text(g), size,
                     where.replace("\n", " ")])
    widths = [max(len(row[i]) for row in rows) for i in range(4)]
    _say(f"{said}, is given:")
    for row in rows:
        print("  " + "   ".join([*(c.ljust(w) for c, w in zip(row, widths)), row[4]]), file=sys.stderr, flush=True)
    if run.left_out:
        _say(f"config {run.config} leaves out {', '.join(run.left_out)}: not fetched")
    if not truth and any(t.get("artifact") for t in run.task.truth):
        _say("the grader's truth is not fetched: add --truth for it")
    if any(g.problem is not None for g in run.given):
        _say("nothing was fetched: a run with this window cannot be given the data above")
        return 2
    # What a fetch can bring into the data folder: the published copy of an entry that is not served from a
    # folder of the person's own. An entry whose files are all here is handed over too, so that a fetch that was
    # stopped before its last stamp is finished.
    wants = merged([rundata.want_of(g) for g in run.given if hosted(g)])
    code = fetch_listed(wants, yes=yes, jobs=jobs, root=root) if wants else 0
    unmet = [g for g in run.given if not rundata.ready(g) and not hosted(g)]
    if unmet and code == 0:
        _say(f"{len(unmet)} of the {len(run.given)} data entries of this run "
             f"{'is' if len(unmet) == 1 else 'are'} not on this machine, and a fetch does not bring "
             f"{'it' if len(unmet) == 1 else 'them'}: {', '.join(g.label for g in unmet)} (above)")
        return 1
    return code
