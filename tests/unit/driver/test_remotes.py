"""Remotes (src/rgym/driver/remotes.py): the local folder, and the Hugging Face remote against a stand-in for the
`huggingface_hub` package (the `hub` fixture of conftest.py). No test here touches the network."""

import glob
import hashlib
import json
import logging
import os
import sys
import tarfile

import pytest

from rgym.driver import remotes
from rgym.driver.remotes import RemoteError, Row, open_remote

COMMIT = "0123456789abcdef0123456789abcdef01234567"
URL = f"hf://datasets/example-org/demo-data@{COMMIT}/market"


def _row(path: str, data: bytes) -> Row:
    return Row(path, len(data), hashlib.sha256(data).hexdigest())


def _files(folder) -> set[str]:
    return {p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()}


def test_a_local_folder_is_copied_into_staging_and_resumed_by_size(tmp_path, monkeypatch):
    # the client may be installed and imported by an earlier test: forget it here, so that the last line tells
    # whether this test imported it (the names come back afterwards)
    for name in [n for n in sys.modules if n.partition(".")[0] == "huggingface_hub"]:
        monkeypatch.delitem(sys.modules, name)
    source, staging = tmp_path / "published", tmp_path / "staging"
    content = {"meta.json": b"{}", ".managed.json": b"[1]", "locks/write.lock": b"",
               "book/20260501.jsonl.zst": b"x" * 64}
    for path, data in content.items():
        (source / path).parent.mkdir(parents=True, exist_ok=True)
        (source / path).write_bytes(data)
    rows = [_row(p, d) for p, d in sorted(content.items())]
    remote = open_remote(f"file://{source}")
    assert remote.record() == {"url": f"file://{source}", "commit": None} and str(source) in remote.label()
    # what the folder lacks: an absent file and a file of another size
    assert remote.missing(rows) == []
    assert remote.missing(rows + [Row("book/20260502.jsonl.zst", 3, "0" * 64), Row("meta.json", 7, "0" * 64)]) \
        == ["book/20260502.jsonl.zst", "meta.json"]
    # the rows land under the folder download() returns, dot-file and empty file included, as copies
    out = remote.download(rows, staging, jobs=2)
    assert out == staging / "files" and _files(out) == set(content)
    assert all((out / p).read_bytes() == d for p, d in content.items())
    assert all((out / p).stat().st_ino != (source / p).stat().st_ino for p in content)
    # a second call resumes by size: a file of the right size stays as it is, a short one is copied again
    (out / "meta.json").write_bytes(b"[]")
    (out / "book/20260501.jsonl.zst").write_bytes(b"x" * 10)
    assert remote.download(rows, staging, jobs=2) == out
    assert (out / "meta.json").read_bytes() == b"[]" and (out / "book/20260501.jsonl.zst").read_bytes() == b"x" * 64
    # a file that is gone from the folder ends the download as incomplete; a folder that is gone is not found
    (source / "meta.json").unlink()
    (out / "meta.json").unlink()
    with pytest.raises(RemoteError) as gone:
        remote.download(rows, staging, jobs=2)
    assert gone.value.kind == "incomplete"
    with pytest.raises(RemoteError) as nowhere:
        open_remote(f"file://{tmp_path}/nowhere").missing(rows)
    assert nowhere.value.kind == "not-found"
    # a scheme nothing here reads, and a branch in place of a commit, are refused when the URL is opened
    # and so is a folder that climbs out of the repository
    for url in ("ftp://host/folder", "https://host/folder", "hf://datasets/example-org/demo-data@main/market", "x",
                "hf://datasets/example-org/demo-data@" + "a" * 40 + "/market/../.."):
        with pytest.raises(RemoteError) as refused:
            open_remote(url)
        assert refused.value.kind == "no-handler"
    assert "huggingface_hub" not in sys.modules                     # nothing above needed the Hugging Face client


def test_the_hugging_face_remote_against_a_stand_in_client(tmp_path, monkeypatch, hub):
    # without the package the URL is refused with the line that installs it (None makes the import fail)
    sys.modules["huggingface_hub"] = None
    try:
        with pytest.raises(RemoteError) as absent:
            open_remote(URL)
    finally:
        del sys.modules["huggingface_hub"]
    assert absent.value.kind == "no-handler" and "huggingface_hub>=1.2" in str(absent.value)

    remote = open_remote(URL)
    client = hub()
    # both variables were set before the client was imported; the chunk cache lies in the data folder
    assert client.AT_IMPORT == {"HF_HUB_DISABLE_PROGRESS_BARS": "1",
                                "HF_XET_CACHE": str(tmp_path / "data" / ".staging" / f"xet-{os.getpid()}")}
    assert remote.label() == "Hugging Face (example-org/demo-data@0123456)"
    assert remote.record() == {"url": URL, "commit": COMMIT}

    content = {"meta.json": b"{}", ".managed.json": b"[1]", "book/2026[05].jsonl.zst": b"x" * 9, "empty.lock": b""}
    client.REPO.update({f"market/{p}": d for p, d in content.items()})
    # a file that the bracket would match as a pattern, and a file outside the folder: neither is asked for
    client.REPO.update({"market/book/20260.jsonl.zst": b"not asked for", "README.md": b"outside the folder"})
    rows = [_row(p, d) for p, d in sorted(content.items())]

    # the listing is of the folder at the commit, with no token; it tells an absent file and another size
    lacking = remote.missing(rows + [Row("book/20260502.jsonl.zst", 3, "0" * 64), Row("meta.json", 7, "0" * 64)])
    assert lacking == ["book/20260502.jsonl.zst", "meta.json"]
    assert client.CALLS[-1] == ("list_repo_tree", dict(repo_id="example-org/demo-data", path_in_repo="market",
                                                       recursive=True, revision=COMMIT, repo_type="dataset",
                                                       token=False))
    # the download: the commit as the revision, the staging folder, exact paths, still no token
    staging = tmp_path / "data" / ".staging" / "demo"
    out = remote.download(rows, staging, jobs=4)
    name, call = client.CALLS[-1]
    assert name == "snapshot_download" and call["revision"] == COMMIT and call["repo_type"] == "dataset"
    assert call["local_dir"] == str(staging / "hf") and call["token"] is False and call["max_workers"] == 4
    assert call["allow_patterns"] == [glob.escape(f"market/{r.path}") for r in rows]
    # the folder returned holds the rows and nothing else: the client's own files stay beside it in staging
    assert out == staging / "hf" / "market" and _files(out) == set(content)
    assert (staging / "hf" / ".cache" / "huggingface" / "tree.json").is_file()

    # a token is sent only when HF_TOKEN is set
    monkeypatch.setenv("HF_TOKEN", "tok-1")
    assert remote.missing(rows) == [] and client.CALLS[-1][1]["token"] == "tok-1"
    remote.download(rows, staging, jobs=1)
    assert client.CALLS[-1][1]["token"] == "tok-1"
    monkeypatch.delenv("HF_TOKEN")

    # a refusal of access comes from the listing; so do an unknown commit and an unreachable host
    errors = client.errors
    for raised, kind in ((errors.GatedRepoError("gated", 403), "auth"), (errors.HfHubHTTPError("no", 401), "auth"),
                         (errors.RevisionNotFoundError("no such revision", 404), "not-found"),
                         (ConnectionError("name resolution failed"), "network")):
        client.RAISE["list_repo_tree"] = raised
        with pytest.raises(RemoteError) as err:
            remote.missing(rows)
        assert err.value.kind == kind, raised
    assert err.value.host == "huggingface.co"
    client.RAISE["list_repo_tree"] = errors.EntryNotFoundError("no such folder at the commit")
    assert remote.missing(rows) == [r.path for r in rows]
    client.RAISE.clear()

    # a download that hides a refusal behind another error still reports the refusal
    try:
        raise errors.LocalEntryNotFoundError("nothing on disk") from errors.RepositoryNotFoundError("private", 404)
    except errors.LocalEntryNotFoundError as hidden:
        client.RAISE["snapshot_download"] = hidden
    with pytest.raises(RemoteError) as err:
        remote.download(rows, staging, jobs=4)
    assert err.value.kind == "auth"
    client.RAISE.clear()
    # a row that is absent after a normal return is an incomplete download, never "not at the remote"
    (out / "meta.json").unlink()
    client.LEFT_OUT.add("market/meta.json")
    with pytest.raises(RemoteError) as err:
        remote.download(rows, staging, jobs=4)
    assert err.value.kind == "incomplete"
    # the client's warning about a full request quota becomes one line for the user, not one a request
    said = []
    monkeypatch.setattr(remotes, "say", said.append)
    monkeypatch.setattr(remotes._quota_watch, "_last", None)
    for path in ("a", "b"):
        logging.getLogger("huggingface_hub.utils._http").warning(f"HTTP Error 429 thrown while requesting GET {path}")
    assert said == [remotes.QUOTA_LINE]
    # a client older than the one that waits on a full request quota is refused like an absent one
    client.__version__ = "1.1.9"
    with pytest.raises(RemoteError) as old:
        open_remote(URL)
    assert old.value.kind == "no-handler" and "huggingface_hub>=1.2" in str(old.value)


APRIL, MAY = "bundles/2026-04.tar", "bundles/2026-05.tar"


def test_files_kept_in_bundles_are_found_and_unpacked_where_plain_files_land(tmp_path, hub, bundled):
    remote, client = open_remote(URL), hub()
    april = {"book/2026-04-30.parquet": b"a" * 5, "trades/2026-04-30.parquet": b"b" * 6}
    may = {"book/2026-05-01.parquet": b"c" * 7, "book/2026-05-02.parquet": b"d" * 8, "empty/2026-05-01.parquet": b""}
    plain = {"store.json": b"{}"}
    client.REPO.update({f"market/{p}": d for p, d in {**plain, **bundled({APRIL: april, MAY: may})}.items()})
    rows = [_row(p, d) for p, d in {**plain, **april, **may}.items()]
    # one listing and one more request, for bundles.json, both with no token; a file in no bundle is missing
    client.CALLS.clear()
    assert remote.missing(rows + [Row("book/2026-05-03.parquet", 1, "0" * 64)]) == ["book/2026-05-03.parquet"]
    asked = [(call, kw["token"]) for call, kw in client.CALLS if call != "HfApi"]
    assert asked == [("list_repo_tree", False), ("hf_hub_download", False)]
    # the rows asked for lie where plain files do, each bundle was downloaded once and is gone, and what a bundle
    # holds beyond the rows is left out
    staging, wanted = tmp_path / "data" / ".staging" / "demo", [r for r in rows if r.path != "book/2026-05-02.parquet"]
    assert [(b.path, len(b.rows)) for b in remote.bundles(wanted)] == [(APRIL, 2), (MAY, 2)]
    client.CALLS.clear()
    out = remote.download(wanted, staging, jobs=4)
    assert out == staging / "hf" / "market" and _files(out) == {r.path for r in wanted}
    assert all((out / r.path).read_bytes() == {**plain, **april, **may}[r.path] for r in wanted)
    assert [kw["allow_patterns"] for call, kw in client.CALLS if call == "snapshot_download"] == [["market/store.json"]]
    assert [(kw["filename"], kw["revision"], kw["token"]) for call, kw in client.CALLS if call == "hf_hub_download"] \
        == [(f"market/{APRIL}", COMMIT, False), (f"market/{MAY}", COMMIT, False)]
    assert not list(staging.rglob("*.tar"))
    # a second call resumes: only the bundle of a file that is not there at its size is downloaded again
    (out / "book/2026-05-01.parquet").write_bytes(b"c")
    client.CALLS.clear()
    assert remote.download(wanted, staging, jobs=4) == out
    assert [kw["filename"] for call, kw in client.CALLS if call == "hf_hub_download"] == [f"market/{MAY}"]
    assert (out / "book/2026-05-01.parquet").read_bytes() == b"c" * 7
    # the files of a bundle that the repository does not hold are missing
    del client.REPO[f"market/{APRIL}"]
    assert remote.missing(rows) == list(april)


def test_a_bundle_writes_only_the_files_asked_for_and_a_broken_one_is_said(tmp_path, hub, bundled):
    remote, client = open_remote(URL), hub()
    files = {"book/2026-05-01.parquet": b"c" * 7, "../out.parquet": b"x", str(tmp_path / "abs.parquet"): b"x"}
    link = tarfile.TarInfo("book")                          # a link in the place of the folder of a file asked for
    link.type, link.linkname = tarfile.SYMTYPE, str(tmp_path / "elsewhere")
    (tmp_path / "elsewhere").mkdir()
    client.REPO.update({f"market/{p}": d for p, d in bundled({MAY: files}, link).items()})
    row, staging = _row("book/2026-05-01.parquet", b"c" * 7), tmp_path / "staging"
    assert remote.missing([row]) == []
    out = remote.download([row], staging)
    assert _files(out) == {row.path} and not (out / "book").is_symlink()
    assert not list((tmp_path / "elsewhere").iterdir()) and not list(tmp_path.rglob("out.parquet"))
    assert not (tmp_path / "abs.parquet").exists()

    def refused(kind, call):
        client.CALLS.clear()
        with pytest.raises(RemoteError) as err:
            call()
        assert err.value.kind == kind and not list(staging.rglob("*.tar"))
        return str(err.value), sum(kw.get("filename") == f"market/{MAY}" for _, kw in client.CALLS)

    def publish(tar, schema="rgym/bundles/v1", **keys):
        index = {"schema": schema, "bundles": {MAY: {"bytes": len(tar), "files": [row.path], **keys}}}
        client.REPO.update({f"market/{MAY}": tar, "market/bundles.json": json.dumps(index).encode()})

    # a bundle that arrives whole and does not give the file is downloaded once more, then called faulty: the file
    # is only a link in it, it is no .tar, or a member's negative size sends tarfile back to the same member for ever
    (out / row.path).unlink()
    link.name = row.path
    first, back = tarfile.TarInfo("first"), tarfile.TarInfo("back")
    back.size = -512
    for tar, why in ((bundled({MAY: {}}, link)[MAY], row.path), (b"not a tar" * 100, "not a readable .tar"),
                     (first.tobuf() + back.tobuf(tarfile.GNU_FORMAT) + bytes(1024), "")):
        publish(tar)
        remote.missing([row])
        said, downloads = refused("faulty", lambda: remote.download([row], staging))
        assert MAY in said and why in said and downloads == 2
    # one that arrives short is an incomplete download, which the caller tries again
    client.REPO[f"market/{MAY}"] = tar[:-1]
    assert refused("incomplete", lambda: remote.download([row], staging))[1] == 1
    # a host that fails on bundles.json, an index of a later form, and a size that is none
    client.RAISE["hf_hub_download"] = client.errors.HfHubHTTPError("500 Server Error", 500)
    refused("network", lambda: remote.missing([row]))
    client.RAISE.clear()
    publish(tar, schema="rgym/bundles/v2")
    assert "rgym/bundles/v2" in refused("no-handler", lambda: remote.missing([row]))[0]
    for size in (-1, float(len(tar)), None):
        publish(tar, bytes=size)
        assert MAY in refused("no-handler", lambda: remote.missing([row]))[0]
