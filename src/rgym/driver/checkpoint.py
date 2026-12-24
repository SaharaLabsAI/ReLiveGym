"""Checkpoints.

    times(start, end, every, at)          -> iterator of scheduled times
    checkpoint_id(kind, sched)            -> ck-<YYYYMMDDTHHMMZ> | ck-manual-<…SSZ> | ck-pause-<…SSZ> | ck-final
    take(ep, sched, kind, late=False)     -> the checkpoint record, also on disk (`checkpoint.json`)
    checkout(run_dir, ckpt, root, dest)   -> a root's files at a checkpoint, rebuilt from the bundles
    restore_of(record)                    -> the record's `restore` object when the checkpoint can be restored
    load(run_dir, ckpt)                   -> one checkpoint's full record (`checkpoint.json`)

A checkpoint is the same procedure in both modes. In sim the caller holds
time at `sched` first (the runner's `wait_until`, or `take` itself for a
manual one); in real mode nothing is paused. A failed part is recorded and
the others go on: a checkpoint never stops the episode.

**A checkpoint is a restore point.** Besides what
grading reads, it holds what a fork starts from, under `restore` in its
record:

    volumes/manifest.jsonl.zst    every entry of the agent's three volumes at this instant (the detector's scan)
    volumes/blobs.pack, .idx.jsonl  the contents no earlier checkpoint of the episode or its lineage holds
    clock/state.json, segments.bin  the clock's time state and its table of real-to-virtual stamps
    gate/meters.json              the gate's spend counters at the ledger position
    gate/ca/ca.key, ca.crt        the gate's certificate authority: a fork keeps it, so the trust the agent's
                                  tools stored in its volumes (a browser's certificate store) stays valid
    procs.json                    the agent's processes alive at this instant (they are not saved)

In sim these are taken inside a *quiet* (Episode.quiet: the gate keeps back
new model calls and those under way finish, then the agent's container is
frozen), so the files are those a power cut at this instant would leave;
`restore.consistent` says so. In real mode nothing is frozen and the
checkpoint is marked inconsistent. A failed restore part goes to
`restore.errors` and leaves `ok` alone: `ok` still says that what grading
reads is whole, as before. A stack of an earlier build (its clock answers
404 to the new routes) gets `restore: null` and the procedure of before.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Iterator

from rgym.driver.clockclient import BLOBS_PER_CALL, ClockError

if TYPE_CHECKING:
    from rgym.driver.episode import Episode

__all__ = ["times", "checkpoint_id", "take", "checkout", "records", "END_MARGIN", "DETECTOR_JOURNAL",
           "CheckpointError", "restore_of", "load", "RESTORE_VERSION"]

END_MARGIN = timedelta(seconds=60)      # no scheduled checkpoint this close to the end: the final one covers it
DETECTOR_JOURNAL = "/var/lib/rgym/detector/journal"   # in the detector: <root>.git, lines.jsonl, commits.jsonl
REF_PREFIX = "refs/checkpoints/"        # written into the journal repositories, so a bundle has a ref to carry
HOLD = "ckpt"
RESTORE_VERSION = 1                     # of the `restore` object and the files it names
PROC_CMD_MAX = 300                      # procs.json keeps this much of a command line
GATE_CA_DIR = "/var/lib/rgym/ca"          # in the gate: ca.key, ca.crt (src/rgym/gate/ca.py)
CA_FILES = (("ca.crt", 0o644), ("ca.key", 0o600))
GIT_ENV = ("GIT_CONFIG_NOSYSTEM=1", "GIT_CONFIG_GLOBAL=/dev/null")


class CheckpointError(RuntimeError):
    pass


def _utc(t: datetime) -> datetime:
    return t.astimezone(timezone.utc)


def times(start: datetime, end: datetime | None, every: timedelta, at: str | None = None) -> Iterator[datetime]:
    """Scheduled checkpoint times: `anchor + k * every`, strictly after
    `start` and before `end - 60 s`. The anchor is `at` ("HH:MMZ") on the
    UTC day of `start`, or `start` itself. Endless when `end` is None."""
    start = _utc(start)
    if at is not None:
        hh, mm = int(at[0:2]), int(at[3:5])
        anchor = start.replace(hour=hh, minute=mm, second=0, microsecond=0)
    else:
        anchor = start
    if anchor > start:                  # an anchor later the same day: step back to the last one before start
        k = -((anchor - start) // every) - 1
    else:
        k = (start - anchor) // every
    t = anchor + k * every
    while t <= start:
        t += every
    while end is None or t < _utc(end) - END_MARGIN:
        yield t
        t += every


def checkpoint_id(kind: str, sched: datetime | None = None) -> str:
    if kind == "final":
        return "ck-final"
    if kind in ("manual", "pause"):
        return f"ck-{kind}-" + _utc(sched or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    return "ck-" + _utc(sched).strftime("%Y%m%dT%H%MZ")


def _iso(t: datetime) -> str:
    return _utc(t).strftime("%Y-%m-%dT%H:%M:%SZ")


def _iso_ns(ns: int) -> str:
    t = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=ns // 1000)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + f"{t.microsecond:06d}Z"


def records(run_dir: Path) -> list[dict]:
    """`checkpoints.jsonl`: one summary row per checkpoint, in order."""
    p = Path(run_dir) / "checkpoints.jsonl"
    if not p.is_file():
        return []
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]


def _last_commits(run_dir: Path) -> dict[str, str]:
    """Each root's commit at the latest checkpoint that recorded one: the base of the next bundle."""
    out: dict[str, str] = {}
    for r in records(run_dir):
        for root, j in (r.get("journal") or {}).items():
            if isinstance(j, dict) and j.get("commit"):
                out[root] = j["commit"]
    return out


def _detector_git(ep: "Episode", root: str, *args: str) -> list[str]:
    """The command that runs git on a root's journal in the detector. Its callers give it stdin=DEVNULL:
    `docker compose exec` forwards its own stdin even with -T, and a terminal inherited by a run in a background
    process group would stop the whole run (SIGTTIN) at its first checkpoint."""
    return ep._compose.argv("exec", "-T", *[a for kv in GIT_ENV for a in ("-e", kv)], "detector",
                            "git", "-c", "safe.directory=*", f"--git-dir={DETECTOR_JOURNAL}/{root}.git", *args)


def _export_journal(ep: "Episode", d: Path, ck_id: str, commits: dict, prev: dict, errors: list) -> dict:
    """Step 6 of `_take`: one bundle per root whose commit changed since the last checkpoint, then the
    two small journal files whole."""
    out: dict[str, dict] = {}
    jd = d / "journal"
    jd.mkdir(parents=True, exist_ok=True)
    for root, c in sorted(commits.items()):
        commit = c.get("commit") if isinstance(c, dict) else None
        rec = {"commit": commit, "changed": commit is not None and commit != prev.get(root), "bundle": None}
        out[root] = rec
        if not rec["changed"]:
            continue
        ref = REF_PREFIX + ck_id
        try:
            r = subprocess.run(_detector_git(ep, root, "update-ref", ref, commit), stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60, env=ep._compose.env())
            if r.returncode != 0:
                raise CheckpointError(r.stderr.decode("utf-8", "replace").strip())
            bundle = jd / f"{root}.bundle"
            args = ["bundle", "create", "-", ref] + ([f"^{prev[root]}"] if prev.get(root) else [])
            with open(bundle, "wb") as f:
                r = subprocess.run(_detector_git(ep, root, *args), stdin=subprocess.DEVNULL, stdout=f,
                                   stderr=subprocess.PIPE, timeout=1800, env=ep._compose.env())
            if r.returncode != 0:
                bundle.unlink(missing_ok=True)
                raise CheckpointError(r.stderr.decode("utf-8", "replace").strip())
            rec["bundle"] = f"journal/{root}.bundle"
        except (CheckpointError, OSError, subprocess.TimeoutExpired) as e:
            errors.append(f"journal {root}: {e}")
    for name in ("lines.jsonl", "commits.jsonl"):
        try:
            data = ep._harness_cat("detector", f"{DETECTOR_JOURNAL}/{name}")
            (jd / name).write_bytes(data)
        except Exception as e:          # an absent file (no graded files yet) is not an error
            if "No such file" not in str(e):
                errors.append(f"journal {name}: {e}")
    return out


def lock(run_dir: Path) -> int:
    """The episode's lock on its stops: a checkpoint, a pause and a continue never interleave (an exclusive
    flock on `checkpoints/.lock`, across driver processes). Returns the descriptor; closing it unlocks."""
    (Path(run_dir) / "checkpoints").mkdir(exist_ok=True)
    fd = os.open(Path(run_dir) / "checkpoints" / ".lock", os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
    except BaseException:
        os.close(fd)
        raise
    return fd


def take(ep: "Episode", sched: datetime | None, kind: str = "scheduled", *, late: bool = False,
         hold_held: bool = False, locked: bool = False) -> dict:
    """Take one checkpoint. `kind` is scheduled | manual | pause | final; `sched` is the
    scheduled time (None for manual and pause: now). In sim, `hold_held`
    says the caller already holds time at `sched` (the runner's
    `wait_until`, a pause); otherwise `take` holds now and releases when
    done. `locked`: the caller holds the episode's stop lock (a pause takes
    its checkpoint inside its own). Returns the record written to
    `checkpoint.json`."""
    run_dir = Path(ep.dir)
    if locked:
        return _take(ep, run_dir, sched, kind, late, hold_held)
    lock_fd = lock(run_dir)
    try:
        return _take(ep, run_dir, sched, kind, late, hold_held)
    finally:
        os.close(lock_fd)


def _unique_dir(run_dir: Path, ck_id: str) -> str:
    """A manual or pause checkpoint's id is its second; two in one second of virtual time (time stands still
    in a hold) get -2, -3, … so the earlier one, whose blobs later checkpoints may use, is never replaced."""
    n, out = 1, ck_id
    while (run_dir / "checkpoints" / out / "checkpoint.json").exists():
        n += 1
        out = f"{ck_id}-{n}"
    return out


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _take_volumes(ep: "Episode", d: Path, ck_id: str, sim_quiet: bool, errors: list) -> dict | None:
    """The agent's volumes: the detector's scan as the manifest, then the contents the store
    lacks, packed. A content whose bytes do not hash to its name (a file written during the read: real mode
    only) is left out and listed; the checkpoint is then not consistent."""
    from rgym import volsnap
    vd = d / "volumes"
    vd.mkdir()
    manifest = vd / "manifest.jsonl.zst"
    try:
        end = ep.clock.volumes_scan(ck_id, manifest)
    except ClockError as e:
        errors.append(f"volumes scan: {e}")
        return None
    out = {"manifest": "volumes/manifest.jsonl.zst", "sha256": end.get("manifest_sha256"),
           "manifest_bytes": end.get("manifest_bytes"),
           **{k: end.get(k) for k in ("entries", "files", "bytes", "hashed_files", "hashed_bytes", "dur_ms")}}
    try:
        store = volsnap.BlobStore(ep.blob_dirs())
        missing = store.missing(manifest)
    except (volsnap.SnapError, OSError, ValueError) as e:
        errors.append(f"volumes store: {e}")
        return out
    new_blobs = new_bytes = 0
    torn: list[str] = []
    absent: list[str] = []
    try:
        with store.open_writer(d) as w:
            for i in range(0, len(missing), BLOBS_PER_CALL):
                conn, resp = ep.clock.volumes_blobs(missing[i:i + BLOBS_PER_CALL])
                try:
                    for h, content in volsnap.parse_frames(resp):
                        if content is None:
                            absent.append(h)
                            continue
                        if hashlib.sha256(content).hexdigest() != h:    # written during the read (real mode)
                            torn.append(h)
                            continue
                        w.add(h, content)
                        new_blobs += 1
                        new_bytes += len(content)
                finally:
                    conn.close()
    except (ClockError, volsnap.SnapError, OSError, ValueError) as e:
        errors.append(f"volumes blobs: {e}")
    finally:
        store.close()
    if absent:
        errors.append(f"volumes blobs: the detector had no source for {len(absent)} content(s)")
    if torn:
        (vd / "torn.json").write_text(json.dumps(torn) + "\n")
        if sim_quiet:                   # frozen files cannot change: this is a defect, not a race
            errors.append(f"volumes blobs: {len(torn)} content(s) did not match their hash")
    out.update(new_blobs=new_blobs, new_bytes=new_bytes, torn=len(torn), absent=len(absent),
               wanted=len(missing))
    return out


def _take_clock(ep: "Episode", d: Path, errors: list) -> dict | None:
    """The clock's time state and its table, consistent with each other: one retry."""
    cd = d / "clock"
    cd.mkdir()
    for attempt in (0, 1):
        try:
            ts = ep.clock.time_state()
            sha, n = ep.clock.download("/time_state/segments", cd / "segments.bin")
        except ClockError as e:
            errors.append(f"clock time state: {e}")
            return None
        if n == ts.get("segments_bytes") and sha == ts.get("segments_sha256"):
            boot = ep.boot_ns()         # when this stack's cron started: a fork needs it (episode.lead_time_state)
            if boot is not None:
                ts = {**ts, "boot_ns": boot}
            (cd / "state.json").write_text(json.dumps(ts, indent=2) + "\n")
            return {"state": "clock/state.json", "segments": "clock/segments.bin", "sha256": sha,
                    "nsegments": ts.get("nsegments"), "v_realtime_ns": ts.get("v_realtime_ns")}
    errors.append("clock time state: the table changed between its two reads, twice")
    return None


def _take_procs(ep: "Episode", d: Path, errors: list) -> dict | None:
    """The agent's processes at this instant, for information: a fork does not bring them back."""
    from rgym.driver.episode import _uid_of
    try:
        procs = ep.clock.ps()
    except ClockError as e:
        errors.append(f"procs: {e}")
        return None
    uid = _uid_of("agent")
    rows = []
    for p in procs:
        if uid is not None and p.get("uid") != uid:
            continue
        cmd = p.get("cmdline")
        cmd = " ".join(map(str, cmd)) if isinstance(cmd, (list, tuple)) else str(cmd or "")
        rows.append({"pid": p.get("pid"), "ppid": p.get("ppid"), "comm": p.get("comm"),
                     "cmdline": cmd[:PROC_CMD_MAX]})
    (d / "procs.json").write_text(json.dumps(rows, indent=2) + "\n")
    return {"file": "procs.json", "agent": len(rows)}


def _take_ca(ep: "Episode", d: Path, errors: list) -> dict | None:
    """The gate's certificate authority (module docstring). It is the episode's own throwaway authority: only
    this episode's agent container trusts it, and nothing outside the episode is signed with it."""
    cd = d / "gate" / "ca"
    cd.mkdir(parents=True, exist_ok=True)
    out = {}
    for name, mode in CA_FILES:
        try:
            data = ep._harness_cat("gate", f"{GATE_CA_DIR}/{name}")
            if not data.strip():
                raise OSError("empty")
        except Exception as e:          # noqa: BLE001 -- EpisodeError, OSError, a timeout: recorded, never raised
            errors.append(f"gate ca {name}: {e}")
            return None
        f = cd / name
        fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        try:
            os.write(fd, data)
            os.fchmod(fd, mode)
        finally:
            os.close(fd)
        out[name.rsplit(".", 1)[1]] = f"gate/ca/{name}"
    return out


def _take_restore(ep: "Episode", d: Path, ck_id: str, quiet: dict | None, frozen: bool) -> dict:
    """The restore parts of one checkpoint, taken while the episode is quiet (sim) or as it runs (real)."""
    errors: list[str] = []
    out: dict = {"version": RESTORE_VERSION, "quiet": quiet}
    try:
        m = ep.clock.gate_meters()
        (d / "gate").mkdir()
        (d / "gate" / "meters.json").write_text(json.dumps(m, indent=2) + "\n")
        out["meters"] = "gate/meters.json"
    except (ClockError, OSError) as e:
        errors.append(f"gate meters: {e}")
        out["meters"] = None
    out["ca"] = _take_ca(ep, d, errors)
    out["volumes"] = _take_volumes(ep, d, ck_id, frozen, errors)
    out["clock"] = _take_clock(ep, d, errors)
    out["procs"] = _take_procs(ep, d, errors)
    v = out["volumes"] or {}
    out["consistent"] = bool(frozen and ep.mode == "sim" and not v.get("torn") and not v.get("absent"))
    out["errors"] = errors
    out["ok"] = not errors and all(out[k] is not None for k in ("volumes", "clock", "meters", "ca"))
    return out


def _take(ep: "Episode", run_dir: Path, sched: datetime | None, kind: str, late: bool, hold_held: bool) -> dict:
    t0 = time.monotonic()
    clock = ep.clock
    errors: list[str] = []
    held = ep.mode == "sim"             # 2: the caller holds time already (`ckpt`, or a pause), or we hold it now
    if held and not hold_held:
        clock.hold(HOLD)

    def release() -> None:
        if held and (not hold_held or kind != "pause"):   # a pause keeps its own hold; `ckpt` is ours to drop
            try:
                clock.release(HOLD)     # 7
            except ClockError as e:
                errors.append(f"release: {e}")
    try:
        st = clock.state()
        restorable = clock.supports_restore()       # False: a stack of an earlier build (module docstring)
    except ClockError as e:
        release()
        raise CheckpointError(f"clock: {e}") from e
    t_ns = st["v_realtime_ns"]
    if sched is None:
        sched = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=t_ns // 1000)
    ck_id = checkpoint_id(kind, sched)
    if kind in ("manual", "pause"):
        ck_id = _unique_dir(run_dir, ck_id)
    d = run_dir / "checkpoints" / ck_id
    if d.exists():                      # an interrupted attempt: start it again
        shutil.rmtree(d)
    d.mkdir(parents=True)
    rec: dict = {"id": ck_id, "kind": kind, "sched_iso": _iso(sched), "late": late, "t": t_ns,
                 "t_iso": _iso_ns(t_ns), "wall_iso": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                 "mode": ep.mode, "clock_log_seq": st.get("log_seq"), "envs": {}, "journal": {}, "restore": None}
    # The quiet (sim): a paused episode is quiet already and stays so afterwards. A quiet that
    # fails leaves the checkpoint to go on without it, marked not consistent.
    quiet: dict | None = None
    own_quiet = False
    frozen = False
    if restorable and ep.mode == "sim":
        if ep.pause_record() is not None:
            quiet, frozen = {"paused": True}, True
        else:
            try:
                quiet = ep.quiet()
                own_quiet, frozen = True, bool(quiet.get("frozen"))
            except Exception as e:      # noqa: BLE001 -- Episode.quiet has undone its own steps
                quiet = {"error": str(e)}
    try:
        # 3. positions
        try:
            rec["ledger_seq"] = clock.gate_flush().get("seq")
        except ClockError as e:
            rec["ledger_seq"] = None
            errors.append(f"gate_flush: {e}")
        # 4. journal commit
        commits: dict = {}
        try:
            commits = (clock.journal_commit("checkpoint", ck_id) or {}).get("roots") or {}
        except ClockError as e:
            errors.append(f"journal_commit: {e}")
        # 5. environment snapshots, in world order
        envs: dict[str, dict] = {}
        (d / "state").mkdir()
        for name in ep.environments:
            f = d / "state" / f"{name}.tar"
            try:
                sha, n = clock.download(f"/env/{name}/snapshot", f)
                envs[name] = {"file": f"state/{name}.tar", "sha256": sha, "bytes": n}
            except ClockError as e:
                envs[name] = {"error": str(e)}
                errors.append(f"snapshot {name}: {e}")
        rec["envs"] = envs
        # 5b. what a fork starts from: the agent's volumes, the clock's time state, the spend counters
        if restorable:
            try:
                rec["restore"] = _take_restore(ep, d, ck_id, quiet, frozen)
            except Exception as e:      # noqa: BLE001 -- a restore part never fails what grading reads
                rec["restore"] = {"version": RESTORE_VERSION, "quiet": quiet, "ok": False, "consistent": False,
                                  "errors": [f"{type(e).__name__}: {e}"]}
        if own_quiet:
            try:
                rec["restore"]["quiet"] = {**(quiet or {}), **ep.unquiet()}
            except Exception as e:      # noqa: BLE001 -- a frozen agent must never be left behind silently
                errors.append(f"unquiet: {e}")
            own_quiet = False
        # 6. journal export
        rec["journal"] = _export_journal(ep, d, ck_id, commits, _last_commits(run_dir), errors) if commits else {}
    finally:
        if own_quiet:
            try:
                ep.unquiet()
            except Exception as e:      # noqa: BLE001
                errors.append(f"unquiet: {e}")
        release()
    rec.update(ok=not errors, errors=errors, dur_s=round(time.monotonic() - t0, 3))
    tmp = d / "checkpoint.json.tmp"
    tmp.write_text(json.dumps(rec, indent=2) + "\n")
    os.replace(tmp, d / "checkpoint.json")
    r = rec["restore"]
    with open(run_dir / "checkpoints.jsonl", "a") as f:
        f.write(json.dumps({**{k: rec[k] for k in ("id", "kind", "sched_iso", "late", "t_iso", "wall_iso", "ok",
                                                   "errors", "journal", "ledger_seq", "clock_log_seq")},
                            "restore": None if r is None else {"ok": r.get("ok"),
                                                               "consistent": r.get("consistent")}}) + "\n")
    return rec


def load(run_dir: str | Path, ckpt: str) -> dict:
    """One checkpoint's full record. CheckpointError when it is missing or unreadable."""
    p = Path(run_dir) / "checkpoints" / ckpt / "checkpoint.json"
    try:
        rec = json.loads(p.read_text())
    except (OSError, ValueError) as e:
        raise CheckpointError(f"{p}: {e}") from None
    if not isinstance(rec, dict):
        raise CheckpointError(f"{p}: not a checkpoint record")
    return rec


def restore_of(rec: dict) -> dict:
    """The `restore` object of a checkpoint a fork may start from; CheckpointError says why it may not: a
    checkpoint of an earlier build, one whose restore parts failed, or one taken while the agent ran."""
    r = rec.get("restore")
    ck = rec.get("id")
    if not isinstance(r, dict):
        raise CheckpointError(f"checkpoint {ck} holds nothing to restore from (taken before this was built, or by "
                              "a stack of an earlier build)")
    if r.get("version") != RESTORE_VERSION:
        raise CheckpointError(f"checkpoint {ck}: restore version {r.get('version')!r}, this build reads "
                              f"{RESTORE_VERSION}")
    if not r.get("ok"):
        raise CheckpointError(f"checkpoint {ck}: its restore parts are not whole: "
                              + "; ".join(r.get("errors") or ["unknown"]))
    if not r.get("consistent"):
        raise CheckpointError(f"checkpoint {ck} was taken while the agent's container ran (not consistent)")
    bad = [name for name, info in (rec.get("envs") or {}).items() if not isinstance(info, dict) or "file" not in info]
    if bad:
        raise CheckpointError(f"checkpoint {ck}: no snapshot of environment(s) {', '.join(bad)}")
    return r


def checkout(run_dir: str | Path, ckpt: str, root: str, dest: str | Path) -> str:
    """Rebuild `root`'s files at checkpoint `ckpt` into `dest` (a new
    directory) from the bundles of every checkpoint up to it, with the
    host's git. Returns the commit. Files over the journal's size limit are
    absent; `commits.jsonl` lists them."""
    run_dir, dest = Path(run_dir), Path(dest)
    rows = records(run_dir)
    ids = [r["id"] for r in rows]
    if ckpt not in ids:
        raise CheckpointError(f"no checkpoint {ckpt!r} in {run_dir} (have: {', '.join(ids) or 'none'})")
    upto = rows[:ids.index(ckpt) + 1]
    commit = next((r["journal"][root]["commit"] for r in reversed(upto)
                   if (r.get("journal") or {}).get(root, {}).get("commit")), None)
    if commit is None:
        raise CheckpointError(f"checkpoint {ckpt} has no commit of root {root!r}")
    if dest.exists() and any(dest.iterdir()):
        raise CheckpointError(f"{dest} exists and is not empty")
    dest.mkdir(parents=True, exist_ok=True)
    git = ["git", "-c", "advice.detachedHead=false", "-C", str(dest)]
    subprocess.run(git + ["init", "-q"], check=True)
    for r in upto:
        b = run_dir / "checkpoints" / r["id"] / "journal" / f"{root}.bundle"
        if b.is_file():
            res = subprocess.run(git + ["fetch", "-q", str(b.resolve()), f"{REF_PREFIX}*:{REF_PREFIX}*"],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            if res.returncode != 0:
                raise CheckpointError(f"{b}: {res.stderr.decode('utf-8', 'replace').strip()}")
    res = subprocess.run(git + ["checkout", "-q", commit], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if res.returncode != 0:
        raise CheckpointError(f"checkout {commit}: {res.stderr.decode('utf-8', 'replace').strip()}")
    return commit
