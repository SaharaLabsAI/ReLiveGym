"""Remotes: the places a published copy of a data artifact is fetched from.

A registry entry lists its `remotes` as URLs, tried in order. Two forms are read here:

    hf://datasets/<org>/<repo>@<commit>/<folder>   a Hugging Face dataset repository at one commit (40 hex
                                                   characters, never a branch); <folder> holds the artifact's
                                                   files, at any depth, and may be left out for the repository's
                                                   root. Read through the `huggingface_hub` package, 1.2 or later
    file:///absolute/path                          a folder on this machine

    open_remote(url)                    -> Remote   by the URL's scheme, with no network call; RemoteError
                                                    "no-handler" says why nothing here reads the URL
    rows(files)                         -> [Row]    manifest rows {"path", "size", "sha256"} as Row values

    remote.url                                      the URL as the registry writes it
    remote.label()                      -> str      for messages: "Hugging Face (<org>/<repo>@<commit7>)"
    remote.record()                     -> dict     {"url", "commit"}: where bytes came from, for a record
    remote.missing(rows)                -> [path] | None   the rows the remote does not hold at their manifest
                                                    size; None when it cannot tell without downloading
    remote.bundles(rows)                -> [Bundle]  the bundles that hold some of the rows (below), each with its
                                                    size and those rows; [] when every row is a file of its own
    remote.download(rows, staging, jobs=N) -> Path  fetch the rows; returns the folder under which each
                                                    row's path now lies. A second call resumes

A remote only brings bytes into the staging folder it is given. It hashes nothing and moves nothing into an
artifact's folder: the caller hashes each row where download() left it and moves exactly the rows' paths. Whatever
else a remote keeps under `staging` (the Hugging Face client's `.cache/huggingface/` with its unfinished files)
stays there and goes when the staging folder is removed, so no file of the client's own enters an artifact. Rows
are a manifest's, so dot-files and empty files are fetched like any other.

RemoteError carries a `kind`:
    "no-handler"   nothing here reads the URL (an unknown scheme, a branch in place of a commit, the client not
                   installed); raised by open_remote. Or nothing here reads the remote's bundles.json
    "auth"         the remote refuses access (a private or gated repository, no token or the wrong one)
    "not-found"    the remote has no such commit, or no such folder
    "network"      the remote cannot be reached, or (`answered`) it answered with an error of its own; `host`
                   names it
    "incomplete"   a download ended without every row in place; calling download() again resumes
    "faulty"       a bundle arrived at its full size twice, and is no readable .tar or lacks a file that
                   bundles.json says it holds; calling download() again does not help
missing() is the first request sent to a remote, so "auth", "not-found" and "network" show there before any file
of the artifact moves. download() never reports a row as "not at the remote": a row that is absent after it returns
is an incomplete download.

The Hugging Face remote:
- The package is optional (the `hf` extra: `pip install "rgym[hf] @ git+https://github.com/SaharaLabsAI/ReLiveGym"`)
  and is imported the first time an hf:// URL is opened, not before. Two variables are set in this process before
  that import, because the client reads both when it is imported: HF_HUB_DISABLE_PROGRESS_BARS=1, and
  HF_XET_CACHE=<data folder>/.staging/xet-<pid> unless the user set one, so that the client's chunk cache lies on
  the data folder's file system and not under the home folder.
  remove_chunk_cache() removes that folder; it also runs when the process exits.
- The revision is the URL's commit and nothing else. Files are asked for by their exact repository paths
  (`glob.escape`d, since the client matches patterns), at most PATTERNS_PER_CALL a call, into `<staging>/hf`,
  where they land at `<staging>/hf/<folder>/<path>`.
- **Bundles.** An artifact of many small files may be published as plain `.tar` files that each hold a part of
  them. `<folder>/bundles.json` then says which file is in which bundle, every path relative to <folder>:

      {"schema": "rgym/bundles/v1",
       "bundles": {"bundles/2026-05.tar": {"bytes": N, "sha256": "<hex>", "files": ["book/2026-05-01.parquet", ...]}}}

  A file in no bundle is a plain file beside them. missing() reads bundles.json when its listing shows one, and
  counts a file as held when its bundle is in the listing at the size bundles.json gives; a folder with no
  bundles.json costs no further request. download() brings one bundle at a time to `<staging>/hf/.cache/bundles/`,
  unpacks the rows asked for to where a plain file would land, and deletes the bundle. A caller that asks for a
  bundle's rows in several calls downloads it several times, so it asks for them in one (bundles()). Only a
  regular file whose name in the bundle is the path of a row asked for is unpacked, and of the tar only its bytes
  are used: no link, no mode, and no other path. The bundle's own sha256 is not checked, since the caller hashes
  every file. A row that an earlier call unpacked is not unpacked again. A bundle that does not give every row asked
  for is downloaded once more, and is then called faulty.
- A token is sent only when HF_TOKEN is set, in the shell or in `.env` of the current folder. It is read as every
  key variable is (src/rgym/driver/dotenv.py), so RGYM_UPSTREAM_HF_TOKEN, a token for rgym alone, is used in its
  place when that is set; token_var() names the one in use. Otherwise the client is called with `token=False`: a
  login stored on the machine for other tools is never used, so a fetch of public data is anonymous. The token is
  handed to the client and kept nowhere. The client sends it to the host it talks to: huggingface.co, or the host
  its own variable HF_ENDPOINT names.
- The client tries a listing again by itself when the host cannot be reached or answers 5xx: five more times, 20
  seconds or more in all, with a line of its own for each try. missing() reports the failure after that.
- The client can hide why a download failed: with files already in its folder and a failed listing it returns
  the folder with a warning, or raises an error whose cause is the real one. So download() looks through the
  chain of causes for a refusal of access, and after a normal return checks that every row is there.
- When the client's logger reports a full request quota (HTTP 429) one line is passed to `say`: the client waits
  for the quota's reset by itself.

The folder remote copies with `shutil.copyfile`, never a hard link: the data folder must not share inodes with a
folder rgym does not own. It resumes by size.
"""

from __future__ import annotations

import atexit
import glob
import json
import logging
import os
import re
import shutil
import socket
import ssl
import sys
import tarfile
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence
from urllib.parse import unquote, urlsplit

from rgym.driver import dotenv
from rgym.recipe import version as _rgym_version      # the installed rgym's version

__all__ = ["Row", "rows", "Bundle", "Remote", "RemoteError", "open_remote", "HubRemote", "FolderRemote",
           "remove_chunk_cache", "token_var", "KINDS", "TOKEN_VAR", "HUB_MIN", "NEEDS_HUB", "PATTERNS_PER_CALL",
           "QUOTA_LINE", "BUNDLES", "BUNDLES_SCHEMA"]

KINDS = ("no-handler", "auth", "not-found", "network", "incomplete", "faulty")
TOKEN_VAR = "HF_TOKEN"
HUB_MIN = (1, 2)                        # the first huggingface_hub that waits by itself when the request quota is full
NEEDS_HUB = ("fetching from Hugging Face needs the huggingface_hub package (1.2 or later): "
             "pip install \"huggingface_hub>=1.2\"")
HUB_HOST = "huggingface.co"
PATTERNS_PER_CALL = 1000                # exact paths handed to one snapshot_download call
BUNDLES = "bundles.json"                # in the artifact's folder: which file is in which bundle
BUNDLES_SCHEMA = "rgym/bundles/v1"
QUOTA_LINE = "Hugging Face's request quota is used up; the download goes on when it resets (within five minutes)"
QUOTA_EVERY_S = 60.0                    # the quota line is not repeated more often than this
RE_HUB = re.compile(r"^hf://datasets/(?P<repo>[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*)"
                    r"@(?P<revision>[^/\s]+)(?:/(?P<folder>\S*))?$")
_RE_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_RE_QUOTA = re.compile(r"HTTP Error 429|429 Client Error|Too Many Requests", re.IGNORECASE)


@dataclass(frozen=True)
class Row:
    """One manifest row: a file's path inside the artifact, its size and its sha256."""
    path: str
    size: int
    sha256: str


def rows(files: Iterable[Mapping[str, Any]]) -> list[Row]:
    """Manifest rows, as a manifest's `files` or a selection's `files` hold them, as Row values."""
    return [Row(f["path"], f["size"], f["sha256"]) for f in files]


@dataclass(frozen=True)
class Bundle:
    """One .tar of a remote: its path inside the artifact's folder, its size, and the rows asked for that it holds."""
    path: str
    size: int
    rows: Sequence[Row]


class RemoteError(Exception):
    """A remote that cannot serve: `kind` is one of KINDS (the module docstring), `host` the host that could not
    be reached for "network"; `answered` says that the host was reached and answered with an error of its own, so
    the network is not what to look at. The message is a sentence without the artifact's name."""

    def __init__(self, kind: str, message: str, *, host: str | None = None, answered: bool = False):
        if kind not in KINDS:
            raise ValueError(f"remote error kind {kind!r}: one of {', '.join(KINDS)}")
        super().__init__(message)
        self.kind = kind
        self.host = host
        self.answered = answered


class Remote(Protocol):
    """What a fetch needs of a remote (the module docstring says what each call promises)."""
    url: str

    def label(self) -> str: ...

    def record(self) -> dict[str, Any]: ...

    def missing(self, rows: Sequence[Row]) -> list[str] | None: ...

    def bundles(self, rows: Sequence[Row]) -> list[Bundle]: ...

    def download(self, rows: Sequence[Row], staging: Path, *, jobs: int) -> Path: ...


def say(line: str) -> None:
    """Where a line for the user goes while a download runs: stderr, as the driver's other progress lines. A
    caller that draws its own progress may replace it."""
    print(f"rgym:   {line}", file=sys.stderr, flush=True)


def _present(path: Path, size: int) -> bool:
    return path.is_file() and path.stat().st_size == size


def _first_line(e: BaseException) -> str:
    text = str(e).strip()
    return text.splitlines()[0] if text else type(e).__name__


def _chain(e: BaseException) -> Iterable[BaseException]:
    """An exception and the exceptions it was raised from or while handling, outermost first."""
    seen: set[int] = set()
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        yield e
        e = e.__cause__ or e.__context__


# ------------------------------------------------------------------------------------------------ a local folder

class FolderRemote:
    """`file:///absolute/path`: a copy of the artifact's files in a folder of this machine."""

    def __init__(self, url: str):
        parts = urlsplit(url)
        if parts.scheme != "file" or parts.netloc not in ("", "localhost") or not parts.path.startswith("/"):
            raise RemoteError("no-handler", f"{url}: a local folder is written file:///absolute/path")
        self.url = url
        self.root = Path(unquote(parts.path))

    def label(self) -> str:
        return f"the folder {self.root}"

    def record(self) -> dict[str, Any]:
        return {"url": self.url, "commit": None}

    def missing(self, rows: Sequence[Row]) -> list[str]:
        if not self.root.is_dir():
            raise RemoteError("not-found", f"{self.root}: no such folder")
        return [r.path for r in rows if not _present(self.root / r.path, r.size)]

    def bundles(self, rows: Sequence[Row]) -> list[Bundle]:
        return []                                           # a folder holds each file as it is

    def download(self, rows: Sequence[Row], staging: Path, *, jobs: int = 1) -> Path:
        out = Path(staging) / "files"

        def copy(row: Row) -> None:
            target = out / row.path
            if _present(target, row.size):                  # resumed: the file arrived in an earlier call
                return
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(self.root / row.path, target)   # a copy of the bytes; never a hard link

        out.mkdir(parents=True, exist_ok=True)
        try:
            with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
                list(pool.map(copy, rows))
        except OSError as e:
            raise RemoteError("incomplete", f"copying from {self.root} stopped: {_first_line(e)}") from e
        return out


# -------------------------------------------------------------------------------------------------- Hugging Face

_chunk_cache: Path | None = None        # the HF_XET_CACHE folder this process chose, to remove at the end
_quota_watch: logging.Handler | None = None


def _version_tuple(text: str) -> tuple[int, int]:
    m = re.match(r"^(\d+)\.(\d+)", text or "")
    return (int(m[1]), int(m[2])) if m else (0, 0)


def remove_chunk_cache() -> None:
    """Remove the chunk cache the Hugging Face client kept for this process, when this module chose its place.
    A caller runs it when its fetches are over; it also runs at exit."""
    if _chunk_cache is not None:
        shutil.rmtree(_chunk_cache, ignore_errors=True)


def _before_hub_import() -> None:
    """The two variables the client reads when it is imported (the module docstring)."""
    global _chunk_cache
    os.environ["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"
    if not os.environ.get("HF_XET_CACHE"):
        from rgym.driver import artifacts       # only here: the module needs no more than dotenv until then
        _chunk_cache = artifacts.data_root() / ".staging" / f"xet-{os.getpid()}"
        os.environ["HF_XET_CACHE"] = str(_chunk_cache)
        atexit.register(remove_chunk_cache)


class _QuotaWatch(logging.Handler):
    """Turns the client's warning about an HTTP 429 into one line for the user, at most every QUOTA_EVERY_S."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self._last: float | None = None

    def emit(self, record: logging.LogRecord) -> None:
        try:
            hit = _RE_QUOTA.search(record.getMessage())
        except Exception:               # a log record that cannot be formatted says nothing about the quota
            return
        now = time.monotonic()
        if hit and (self._last is None or now - self._last >= QUOTA_EVERY_S):
            self._last = now
            say(QUOTA_LINE)


def _hub() -> Any:
    """The `huggingface_hub` module, imported on first use. RemoteError "no-handler" with the install line when
    it is not installed or older than HUB_MIN."""
    global _quota_watch
    _before_hub_import()
    try:
        import huggingface_hub
        import huggingface_hub.errors   # noqa: F401  (the error classes are read as huggingface_hub.errors)
    except ImportError:
        raise RemoteError("no-handler", NEEDS_HUB) from None
    if _version_tuple(getattr(huggingface_hub, "__version__", "")) < HUB_MIN:
        raise RemoteError("no-handler", NEEDS_HUB)
    if _quota_watch is None:
        _quota_watch = _QuotaWatch()
        logging.getLogger("huggingface_hub").addHandler(_quota_watch)
    return huggingface_hub


def _token() -> str | bool:
    """HF_TOKEN from the shell, then from `.env` in the current folder (token_var() says which variable it is read
    from); False (send none, and do not look for a stored login) when it is set in neither."""
    return dotenv.key(TOKEN_VAR) or False


def _unpack(tar: Path, wanted: set[str], out: Path) -> str:
    """Write the regular files of `tar` whose names are in `wanted` under `out`, and take them out of `wanted`.
    Returns "", or why some are left. An OSError (a full disk) is raised."""
    try:
        with tarfile.open(tar, "r:") as archive:
            for member in archive:
                if member.size < 0:                         # tarfile would step back and read it for ever
                    raise tarfile.ReadError("a member has a negative size")
                if member.name not in wanted or not member.isreg() or member.issparse():
                    continue
                target = out / member.name
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.extractfile(member) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst, 1 << 20)
                wanted.remove(member.name)
                if not wanted:
                    return ""
    except OSError:
        raise
    except Exception as e:                                  # a damaged header raises more than tarfile's own errors
        return f"it is not a readable .tar ({_first_line(e)})"
    return f"it lacks {len(wanted)} of the files that {BUNDLES} says it holds (the first: {min(wanted)})"


def token_var() -> str:
    """The variable _token() takes the token from: RGYM_UPSTREAM_HF_TOKEN when that is set, in the shell or in
    `.env`, else HF_TOKEN. For a message; the value is never part of one."""
    own = dotenv.OVERRIDE + TOKEN_VAR
    return own if dotenv.key(own) else TOKEN_VAR


class HubRemote:
    """`hf://datasets/<org>/<repo>@<commit>/<folder>`: a Hugging Face dataset repository at one commit."""

    def __init__(self, url: str):
        m = RE_HUB.fullmatch(url)
        if not m:
            raise RemoteError("no-handler", f"{url}: a Hugging Face remote is written "
                                            "hf://datasets/<org>/<repo>@<commit>/<folder>")
        if not _RE_COMMIT.fullmatch(m["revision"]):
            raise RemoteError("no-handler", f"{url}: name a commit (40 hex characters), not a branch")
        self.url = url
        self.repo = m["repo"]
        self.commit = m["revision"]
        self.folder = (m["folder"] or "").strip("/")
        if self.folder and any(part in ("", ".", "..") for part in self.folder.split("/")):
            raise RemoteError("no-handler", f"{url}: the folder must be a path inside the repository, with no "
                                            "empty, . or .. part")
        # a file's path -> the path and the size of the bundle that holds it; None until missing() has asked
        self._bundled: dict[str, tuple[str, int]] | None = None
        _hub()                                              # refuses here when the client is not usable

    def label(self) -> str:
        return f"Hugging Face ({self.repo}@{self.commit[:7]})"

    def record(self) -> dict[str, Any]:
        return {"url": self.url, "commit": self.commit}

    def _repo_path(self, path: str) -> str:
        return f"{self.folder}/{path}" if self.folder else path

    def _host(self) -> str:
        """The host the client talks to: its endpoint (HF_ENDPOINT moves it), else the public one."""
        try:
            from huggingface_hub import constants
            endpoint = constants.ENDPOINT
        except (ImportError, AttributeError):
            endpoint = ""
        return urlsplit(endpoint or "").hostname or HUB_HOST

    def _error(self, hub: Any, e: BaseException) -> RemoteError | None:
        """The RemoteError a failure of the client stands for, looking through its causes; None when it is none
        of a refusal of access, a commit that does not exist, or a host that cannot be reached."""
        errors = hub.errors
        chain = list(_chain(e))
        for x in chain:
            status = getattr(getattr(x, "response", None), "status_code", None)
            if isinstance(x, (errors.GatedRepoError, errors.RepositoryNotFoundError)) or (
                    isinstance(x, errors.HfHubHTTPError) and status in (401, 403)):
                return RemoteError("auth", f"Hugging Face refuses access to {self.repo} (private or gated). Set "
                                           f"{TOKEN_VAR} to a token of an account that may read it; a login stored "
                                           "by hf auth login is not used.")
        for x in chain:
            if isinstance(x, errors.RevisionNotFoundError):
                return RemoteError("not-found", f"{self.repo} on Hugging Face has no commit {self.commit}")
        for x in chain:
            names = {c.__name__ for c in type(x).__mro__}
            if isinstance(x, (ConnectionError, TimeoutError, socket.gaierror, ssl.SSLError)) \
                    or names & {"RequestError", "TransportError"}:
                host = self._host()
                return RemoteError("network", f"cannot reach {host} (no network?)", host=host)
        return None

    def missing(self, rows: Sequence[Row]) -> list[str]:
        hub = _hub()
        token = _token()
        api = hub.HfApi(library_name="rgym", library_version=_rgym_version(), token=token)
        try:
            listed = {f.path: f.size
                      for f in api.list_repo_tree(self.repo, path_in_repo=self.folder or None, recursive=True,
                                                  revision=self.commit, repo_type="dataset", token=token)
                      if getattr(f, "size", None) is not None}      # a folder of the tree has no size
        except Exception as e:
            error = self._error(hub, e)
            if error is None and isinstance(e, hub.errors.EntryNotFoundError):
                listed = {}                                         # the commit has no such folder: it holds no row
            elif error is None and isinstance(e, hub.errors.HfHubHTTPError):
                host = self._host()                                 # the Hub answered, with an error of its own
                raise RemoteError("network", f"{host} answered with an error ({_first_line(e)})", host=host,
                                  answered=True) from e
            elif error is None:
                raise
            else:
                raise error from e
        self._bundled = self._read_bundles(hub, token, listed) if self._repo_path(BUNDLES) in listed else {}
        return [r.path for r in rows
                if r.path not in self._bundled and listed.get(self._repo_path(r.path)) != r.size]

    def _read_bundles(self, hub: Any, token: str | bool, listed: Mapping[str, int]) -> dict[str, tuple[str, int]]:
        """bundles.json as {a file's path: (its bundle's path, the bundle's size)}, for the bundles that are in the
        listing at that size and whose path stays inside the folder."""
        path = self._repo_path(BUNDLES)
        try:
            with tempfile.TemporaryDirectory(prefix="rgym-") as folder:
                text = Path(self._one_file(hub, path, folder, token)).read_bytes()
        except Exception as e:
            host = self._host()
            raise (self._error(hub, e) or RemoteError("network", f"{host} did not give {path} ({_first_line(e)})",
                                                      host=host, answered=True)) from e
        try:
            index = json.loads(text)
            if index["schema"] != BUNDLES_SCHEMA:
                raise ValueError(f"its schema is {index['schema']!r}")
            held: dict[str, tuple[str, int]] = {}
            for name, b in index["bundles"].items():
                size = b["bytes"]
                if type(size) is not int or size < 0:
                    raise ValueError(f"{name} has {size!r} bytes")
                if listed.get(self._repo_path(name)) == size and not {"", ".", ".."} & set(name.split("/")):
                    held.update(dict.fromkeys(b["files"], (name, size)))
            return held
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            raise RemoteError("no-handler", f"this version of rgym does not read {path} of {self.label()} "
                                            f"({type(e).__name__}: {_first_line(e)})") from e

    def _one_file(self, hub: Any, path: str, local: str | Path, token: str | bool) -> str:
        """Download one file of the repository, by its repository path, to `<local>/<path>`."""
        return hub.hf_hub_download(self.repo, path, repo_type="dataset", revision=self.commit, local_dir=str(local),
                                   token=token, library_name="rgym", library_version=_rgym_version())

    def bundles(self, rows: Sequence[Row]) -> list[Bundle]:
        if self._bundled is None:
            self.missing(())
        held: dict[tuple[str, int], list[Row]] = {}
        for r in rows:
            if r.path in self._bundled:
                held.setdefault(self._bundled[r.path], []).append(r)
        return [Bundle(path, size, of) for (path, size), of in sorted(held.items())]

    def _unbundle(self, hub: Any, bundle: Bundle, local: Path, out: Path, token: str | bool) -> None:
        """Download a bundle, unpack its rows under `out`, and delete it (the module docstring, Bundles)."""
        folder = local / ".cache" / "bundles"               # not under `out`; .cache: a remote's own files
        tar = folder / self._repo_path(bundle.path)
        wanted = {r.path for r in bundle.rows if not _present(out / r.path, r.size)}
        tries, why = 0, ""
        while wanted:
            if tries == 2:
                raise RemoteError("faulty", f"the published {bundle.path} at {self.label()} is faulty: {why}")
            tries += 1
            try:
                self._one_file(hub, self._repo_path(bundle.path), folder, token)
                size = tar.stat().st_size
                if size != bundle.size:
                    tar.unlink()                            # not kept: the next call downloads it again
                    raise OSError(f"{bundle.path} arrived with {size} of its {bundle.size} bytes")
                why = _unpack(tar, wanted, out)
            except Exception as e:
                raise (self._error(hub, e) or RemoteError("incomplete", _first_line(e))) from e
            tar.unlink(missing_ok=True)
        tar.unlink(missing_ok=True)                         # one that an earlier call left, its rows unpacked

    def download(self, rows: Sequence[Row], staging: Path, *, jobs: int = 8) -> Path:
        hub = _hub()
        local = Path(staging) / "hf"
        local.mkdir(parents=True, exist_ok=True)
        out = local / self.folder if self.folder else local
        token = _token()
        bundles = self.bundles(rows)
        packed = {r.path for b in bundles for r in b.rows}
        patterns = [glob.escape(self._repo_path(r.path)) for r in rows if r.path not in packed]
        for i in range(0, len(patterns), PATTERNS_PER_CALL):
            try:
                hub.snapshot_download(self.repo, repo_type="dataset", revision=self.commit, local_dir=str(local),
                                      allow_patterns=patterns[i:i + PATTERNS_PER_CALL], max_workers=max(1, jobs),
                                      token=token, library_name="rgym", library_version=_rgym_version())
            except Exception as e:
                raise (self._error(hub, e) or RemoteError("incomplete", _first_line(e))) from e
        for bundle in bundles:
            self._unbundle(hub, bundle, local, out, token)
        absent = [r.path for r in rows if not (out / r.path).is_file()]
        if absent:
            raise RemoteError("incomplete", f"{len(absent)} of {len(rows)} files did not arrive "
                                            f"(the first: {absent[0]})")
        return out


# ---------------------------------------------------------------------------------------------------- by scheme

_OPENERS: dict[str, Callable[[str], Remote]] = {"hf": HubRemote, "file": FolderRemote}


def open_remote(url: str) -> Remote:
    """The remote a registry URL names, by its scheme. No network call is made. RemoteError "no-handler" when no
    code here reads the scheme, when the URL does not have its scheme's form, or when an hf:// URL is opened
    without a usable `huggingface_hub`."""
    scheme, sep, _ = url.partition("://")
    opener = _OPENERS.get(scheme) if sep else None
    if opener is None:
        known = ", ".join(f"{s}://" for s in _OPENERS)
        raise RemoteError("no-handler", f"no handler for {scheme}:// (this version of rgym reads {known})" if sep
                          else f"{url!r}: not a remote URL (this version of rgym reads {known})")
    return opener(url)
