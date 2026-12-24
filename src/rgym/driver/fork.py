"""`rgym fork`: a new episode that starts from a checkpoint of another.

    pick(run_dir, at)                     -> the full record of the checkpoint `at` names (an id, a time, or None)
    child_experiment(source, *, …)        -> Child: the fork checked and its run loaded, nothing made: what `rgym
                                             fork` lists the data of before it asks, fetches and builds
    fork(source, *, at, episode, end, …)  -> Episode: created, its volumes filled, its stack up and held at the
                                             checkpoint's time; `rgym resume <run>` (or `rgym fork` itself) starts it

An ended episode is sealed: its record is never changed. Going on from it (a fork from its final checkpoint) and
going back to an earlier checkpoint are this one operation. The new episode names its parent and the checkpoint
(`parent`, `lineage` in episode.json) and runs the parent's run config with overrides of its own.

What the new episode starts from, all of it taken from the checkpoint's folder (src/rgym/driver/checkpoint.py):

    the agent's three volumes     the manifest and the contents it names (`rgym.volsnap`), owners, modes and real
                                  modification times included; the seed marker, so boot seeds nothing
    each environment's /state     its snapshot tar, with a marker that makes the environment check what it got
    the clock                     its time state: the checkpoint's virtual time, held, and the table of stamps
    the gate                      the spend counters, as the first row of a new ledger; its certificate authority
    the detector                  the graded lines recorded so far, so none is recorded again

The volumes are filled before the stack starts, by one run of `python -m rgym.restore` in a container of the harness
image; the three services read their parts from the episode's restore directory (Episode.restore_dir).

For the agent this is a reboot at the checkpoint's time: its files and its schedule are back, its processes are not
(a firing under way, programs it left running, open sockets, /tmp, everything in memory). Nothing tells it. The
runner fires the run's restart wake once, when one is declared.

The new run's data. A fork is a run of its own: it is given the files its own window needs (the whole artifact,
or the base files and the days of the window: src/rgym/driver/rundata.py), and `rgym fork` lists what of them is
not on this machine and fetches it, as `rgym run` does. Two things are the parent's and never chosen again: an
entry the parent ran on as a local build is bound to that same build, by the build id in the parent's record, and
an entry the parent had as a registered copy never takes a local build. So no run sees one set of bytes before its
fork point and another after it. A fork whose end lies outside the window of the parent's build is refused, and so
is one whose parent's build is no longer on this machine.

Refused: a checkpoint that is not whole or was taken while the agent ran; real mode; an agent image
other than the parent's; data that is not on this host (fork() fetches nothing: `rgym fork` does, before it calls
it); an end that is not after the checkpoint,
or that lies outside the time range an environment's data covers (episode.check_spans, at the create); a restart
wake named for a parent whose schedule has no wakes.
A fork whose environment finds its restored state wrong is abandoned before any time passes: its stack and volumes
are removed and the run directory stays, marked `infra_failed`, with what was found.
"""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
import subprocess
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

from rgym import manifest, record, runfile
from rgym.driver import checkpoint as checkpoint_mod
from rgym.driver import compose as compose_mod
from rgym.driver.clockclient import ClockError
from rgym.driver.episode import Episode, EpisodeError, _wall_iso, check_spans, lead_time_state
from rgym.manifest import ManifestError

__all__ = ["ForkError", "ForkRefused", "Child", "pick", "child_experiment", "fork", "RESTORE_TIMEOUT_S"]

log = logging.getLogger("rgym.driver")

RESTORE_TIMEOUT_S = 3600.0          # the restore helper's one run: gigabytes of volumes at disk speed
AGENT_VOLUMES = {"workspace": "workspace", "home": "home", "cron": "cronspool"}    # journal root -> volume key
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


class ForkError(EpisodeError):
    """A fork that is refused, or abandoned before its episode ran."""


class ForkRefused(ForkError):
    """A fork whose input is wrong: a checkpoint that is not there, an end that is not after the checkpoint."""
    code = 2


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def pick(run_dir: str | Path, at: str | datetime | None = None) -> dict:
    """The checkpoint a fork starts from: the one `at` names by id; for a time, the latest at or before it; for
    None, the latest of all (the final one of an ended episode). ForkError when there is none."""
    run_dir = Path(run_dir)
    rows = checkpoint_mod.records(run_dir)
    if not rows:
        raise ForkError(f"{run_dir}: no checkpoints to fork from")
    ids = [r["id"] for r in rows]
    if at is None:
        ck = ids[-1]
    elif isinstance(at, str) and at in ids:
        ck = at
    else:
        try:
            when = at if isinstance(at, datetime) else manifest.parse_time(at)
        except ValueError:
            raise ForkRefused(f"no checkpoint {at!r} in {run_dir} (have: {', '.join(ids)}), and it is not a "
                              "time") from None
        before = [r["id"] for r in rows if manifest.parse_time(r["t_iso"]) <= when]
        if not before:
            raise ForkRefused(f"{run_dir}: no checkpoint at or before {manifest.format_time(when)} (the first is "
                              f"{rows[0]['id']} at {rows[0]['t_iso']})")
        ck = before[-1]
    try:
        return checkpoint_mod.load(run_dir, ck)
    except checkpoint_mod.CheckpointError as e:
        raise ForkError(str(e)) from None


def _check_parts(ck_dir: Path, rec: dict, restore: dict, environments: list[str]) -> None:
    """Every file the fork reads is there and is the one the checkpoint recorded."""
    v, c = restore.get("volumes") or {}, restore.get("clock") or {}
    need = [(ck_dir / str(v.get("manifest")), v.get("sha256")), (ck_dir / str(c.get("segments")), c.get("sha256")),
            (ck_dir / str(c.get("state")), None), (ck_dir / str(restore.get("meters")), None),
            *[(ck_dir / str(p), None) for p in (restore.get("ca") or {"missing": "gate/ca"}).values()]]
    for name in environments:
        info = (rec.get("envs") or {}).get(name)
        if not isinstance(info, dict) or "file" not in info:
            raise ForkError(f"checkpoint {rec['id']} has no snapshot of environment {name}")
        need.append((ck_dir / info["file"], info.get("sha256")))
    for path, sha in need:
        if not path.is_file():
            raise ForkError(f"checkpoint {rec['id']}: {path} is missing")
        if sha is not None and _sha256(path) != sha:
            raise ForkError(f"checkpoint {rec['id']}: {path} is not the file the checkpoint recorded (sha256)")


def _default_name(parent: str, runs_dir: Path) -> str:
    for n in range(1, 1000):
        name = f"{parent[:35]}-f{n}"
        if not (runs_dir / name).exists():
            return name
    raise ForkError(f"no free name for a fork of {parent}: give --name")


def _docker(*args: str, timeout: float = 120.0) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)


def _prepare(child: Episode, parent: Episode, rec: dict, restore: dict) -> dict:
    """Fill the child's restore directory and its volumes from the parent's checkpoint; returns the restore
    helper's counts."""
    ck_dir = parent.dir / "checkpoints" / rec["id"]
    ref = {"episode": parent.name, "checkpoint": rec["id"], "t_ns": rec["t"]}
    rd = child.restore_dir
    for sub in ("clock", "gate", "detector"):
        (rd / sub).mkdir(parents=True, exist_ok=True)
    c = restore["clock"]
    # the clock comes back a moment before the checkpoint and lands on it after the boot (episode.RESTART_LEAD_NS)
    shutil.copyfile(ck_dir / c["segments"], rd / "clock" / "segments.bin")
    (rd / "clock" / "state.json").write_text(
        json.dumps(lead_time_state(json.loads((ck_dir / c["state"]).read_text())), indent=2) + "\n")
    meters = json.loads((ck_dir / restore["meters"]).read_text())
    (rd / "gate" / "carry.json").write_text(json.dumps(
        {"version": 1, "parent": ref, "meters": meters.get("meters", meters)}, indent=2) + "\n")
    lines = ck_dir / "journal" / "lines.jsonl"
    if lines.is_file():
        shutil.copyfile(lines, rd / "detector" / "lines.jsonl")

    stores = child.blob_dirs()[1:]                      # the lineage's folders, the parent's first
    if not stores or stores[0].resolve() != (parent.dir / "checkpoints").resolve():
        raise ForkError(f"{parent.dir / 'checkpoints'} is not readable as a blob store")
    mounts: list[str] = []
    for i, d in enumerate(stores):
        mounts += ["-v", f"{d.resolve()}:/src/{i}:ro"]
    plan: dict = {"version": 1, "manifest": f"/src/0/{rec['id']}/{restore['volumes']['manifest']}",
                  "stores": [f"/src/{i}" for i in range(len(stores))], "roots": {}, "envs": [],
                  "seed_marker": "/vol/seedstate/done", "index_out": "/restore/detector/index.jsonl",
                  "restored": ref}
    # (compose volume key, where the helper sees it)
    volumes: list[tuple[str, str]] = [("seedstate", "/vol/seedstate"), ("cakey", "/vol/cakey")]
    ca = restore["ca"]
    plan["files"] = [{"src": f"/src/0/{rec['id']}/{ca['crt']}", "dest": "/vol/cakey/ca.crt", "mode": 0o644},
                     {"src": f"/src/0/{rec['id']}/{ca['key']}", "dest": "/vol/cakey/ca.key", "mode": 0o600}]
    for root, key in AGENT_VOLUMES.items():
        plan["roots"][root] = f"/vol/{key}"
        volumes.append((key, f"/vol/{key}"))
    for name in child.environments:
        plan["envs"].append({"name": name, "tar": f"/src/0/{rec['id']}/{rec['envs'][name]['file']}",
                             "dest": f"/vol/env/{name}"})
        volumes.append((f"{name}state", f"/vol/env/{name}"))
    for key, target in volumes:
        # made here, with the labels Compose gives its own, so `up` takes them as the project's and fills nothing
        vol = record.volume_name(child.project, key)
        r = _docker("volume", "create", "--label", f"com.docker.compose.project={child.project}",
                    "--label", f"com.docker.compose.volume={key}", vol)
        if r.returncode != 0:
            raise ForkError(f"docker volume create {vol}: {r.stderr.decode('utf-8', 'replace').strip()}")
        mounts += ["-v", f"{vol}:{target}"]
    (rd / "plan.json").write_text(json.dumps(plan, indent=2) + "\n")
    image = child._pinned[compose_mod.CORE_IMAGE]["pin"]
    try:
        r = _docker("run", "--rm", "--network", "none", "--user", "0:0", *mounts,
                    "-v", f"{rd.resolve()}:/restore", image, "python", "-m", "rgym.restore", "/restore/plan.json",
                    timeout=RESTORE_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        raise ForkError(f"the restore helper did not finish within {RESTORE_TIMEOUT_S:.0f} s") from None
    out, err = r.stdout.decode("utf-8", "replace").strip(), r.stderr.decode("utf-8", "replace").strip()
    (child.dir / "restore.log").write_text(f"exit {r.returncode}\n--- stdout\n{out}\n--- stderr\n{err}\n")
    if r.returncode != 0:
        raise ForkError("the restore helper failed: " + (err.splitlines()[-1] if err else f"exit {r.returncode}")
                        + f" (full output: {child.dir / 'restore.log'})")
    try:
        counts = json.loads(out.splitlines()[-1]) if out else {}
    except ValueError:
        counts = {}
    return counts if isinstance(counts, dict) else {}


def compare_manifests(want: Path, got: Path) -> dict:
    """The entries of manifest `want` (a checkpoint's) that manifest `got` (a scan of the new stack) does not
    hold as they are: missing, of another kind, a file of another size or content, a link to another target.
    Times, modes and owners are the restore helper's to get right and are not compared here: the agent's
    container has booted, and boot may touch a directory. Returns {entries, differ, extra, first}."""
    from rgym import volsnap

    def entries(path: Path) -> dict:
        return {(e["r"], e["p"]): e for e in volsnap.read_manifest(path) if "p" in e and "r" in e}
    have = entries(got)
    differ: list[str] = []
    n = 0
    for key, e in entries(want).items():
        if e.get("k") == "o" or "err" in e:              # never stored, so never restored
            continue
        n += 1
        g = have.get(key)
        if g is None:
            differ.append(f"{key[0]}:{key[1]} (missing)")
        elif g.get("k") != e.get("k"):
            differ.append(f"{key[0]}:{key[1]} (kind {g.get('k')}, was {e.get('k')})")
        elif e["k"] == "f" and (g.get("s"), g.get("h"), g.get("c")) != (e.get("s"), e.get("h"), e.get("c")):
            differ.append(f"{key[0]}:{key[1]} (content)")
        elif e["k"] == "l" and g.get("l") != e.get("l"):
            differ.append(f"{key[0]}:{key[1]} (link target)")
    return {"entries": n, "differ": len(differ), "extra": max(0, len(have) - n), "first": differ[:5]}


def verify_volumes(child: Episode, manifest: Path) -> dict:
    """The new stack's own detector scans the agent's volumes, and the scan is compared with the checkpoint's
    manifest (`compare_manifests`). The restore helper filled the volumes before the stack started; this says the
    stack that came up really runs on them. The scan reads no file again: the helper left the detector its index."""
    scan = child.dir / "fork_verify.manifest.jsonl.zst"
    try:
        child.clock.volumes_scan("fork-verify", scan)
    except ClockError as e:
        raise ForkError(f"the new stack's files could not be checked against the checkpoint: {e}") from None
    out = compare_manifests(manifest, scan)
    if not out["differ"]:
        scan.unlink(missing_ok=True)                     # kept beside fork_failed.json when it differs
    return out


@dataclass(frozen=True)
class Child:
    """A fork that is checked and not made yet (child_experiment)."""
    parent: Episode
    rec: dict                           # the checkpoint's full record
    restore: dict                       # what the checkpoint holds to start from (checkpoint.restore_of)
    source: Path                        # the parent's own declaration: its run.yaml as recorded
    overrides: dict                     # the parent's overrides with the fork's own laid over them
    ref: dict                           # {episode, checkpoint, t, t_iso, dir, lost_processes}: `parent` of the new run
    image_ids: dict                     # the agent image's tag -> the id the parent pinned
    experiment: Any                     # the new run as it will be loaded: its window, its data entries


def child_experiment(source: str | Path, *, at: str | datetime | None = None, episode: str | None = None,
                     end: datetime | None = None, at_end: str | None = None, budgets: Mapping | None = None,
                     limits: Mapping | str | None = None, wake: str | None = None,
                     runs_dir: Path = Path("runs")) -> Child:
    """Everything of a fork that makes nothing and needs no data: the parent opened, the checkpoint picked and
    its parts checked, the new end checked against the checkpoint and the environments' spans, the new run's
    name and overrides, and the new run loaded as the create will load it. The arguments are fork()'s. `rgym
    fork` makes the list of the new run's data from the result (needs.prepare, with the parent's data record as
    `bind`) and then hands it to fork(). See the module docstring for what is refused."""
    runs_dir = Path(runs_dir)
    parent = Episode.open(source, runs_dir=runs_dir)
    if parent.mode != "sim":
        raise ForkError(f"{parent.name} is a real-mode run: a fork restores the world as of the checkpoint, "
                        "which no environment can do for the real world yet")
    rec = pick(parent.dir, at)
    try:
        restore = checkpoint_mod.restore_of(rec)
    except checkpoint_mod.CheckpointError as e:
        raise ForkError(str(e)) from None
    try:
        pexp = parent.experiment
    except ManifestError as e:
        raise ForkError(f"{parent.name}: its run config no longer loads: {'; '.join(e.errors)}") from None
    if wake is not None:
        parent.check_wake()
    environments = [e.name for e in pexp.world.environments]
    _check_parts(parent.dir / "checkpoints" / rec["id"], rec, restore, environments)
    t = _EPOCH + timedelta(microseconds=int(rec["t"]) // 1000)
    new_end = end if end is not None else pexp.clock.end
    if new_end is None or new_end <= t:
        raise ForkRefused(f"checkpoint {rec['id']} is at {rec['t_iso']} and the window end is "
                          f"{'none' if new_end is None else manifest.format_time(new_end)}: give --end, a time after "
                          "the checkpoint")
    check_spans(pexp, end=new_end)          # the new window against what the environments' data covers
    name = episode or _default_name(parent.name, runs_dir)
    ov = {k: v for k, v in parent.overrides.items() if k not in ("episode", "clock_end")}
    ov.update(episode=name, clock_end=manifest.format_time(new_end))
    for key, value in (("at_end", at_end), ("budgets", dict(budgets) if budgets else None), ("limits", limits),
                       ("restart_wake", wake)):
        if value is not None:
            ov[key] = value
    pin = parent._pinned.get(pexp.agent.image) or {}
    image_ids = {pexp.agent.image: pin["id"]} if pin.get("id") else {}
    try:
        lost = json.loads((parent.dir / "checkpoints" / rec["id"] / "procs.json").read_text())
    except (OSError, ValueError):
        lost = []
    ref = {"episode": parent.name, "checkpoint": rec["id"], "t": rec["t"], "t_iso": rec["t_iso"],
           "dir": str(parent.dir.resolve()),
           "lost_processes": [str(p.get("comm")) for p in lost if isinstance(p, dict)]}
    # the parent's own declaration: its run.yaml as recorded, with the providers it wrote
    declared = parent.dir / runfile.RUN_FILE
    try:
        exp = manifest.load_run(declared, recorded=True, overrides=ov, keys_required=False)
    except ManifestError as e:          # the parent's run loaded above: what does not load is the fork's own change
        given = [flag for flag, value in (("--end", end), ("--at-end", at_end), ("--budgets", budgets),
                                          ("--limits", limits), ("--wake", wake)) if value is not None]
        whose = f"the fork of {parent.name}" + (f" with {', '.join(given)}" if given else "")
        raise ManifestError([manifest.Problem(str(p), whose) for p in e.errors]) from None
    return Child(parent, rec, restore, declared, ov, ref, image_ids, exp)


def fork(source: str | Path, *, at: str | datetime | None = None, episode: str | None = None,
         end: datetime | None = None, at_end: str | None = None, budgets: Mapping | None = None,
         limits: Mapping | str | None = None, wake: str | None = None,
         runs_dir: Path = Path("runs"), timeout_s: float = 180.0, child: Child | None = None,
         data_consent: bool = False) -> Episode:
    """Start a new episode from a checkpoint of `source` (an episode id under `runs_dir`, or a run directory).
    Returns it with its stack up and virtual time held (`boot`) at the checkpoint's time: the runner's attach
    (`rgym resume <run>`) fires the restart wake and lets time go. See the module docstring for what is refused.

    `end` is the new window end (required when the parent's has been reached); `at_end`, `budgets` (in a run
    config's form, laid over the parent's key by key), `limits` and `wake` (the restart wake; "" for none) replace
    the parent's; everything else is the parent's run.yaml with the parent's overrides. `child` is what
    child_experiment() gave for the same arguments, when the caller has called it (to list the new run's data
    first); `data_consent` is recorded with the new run (Episode.data_consent). The new run is bound to its
    parent's local builds (Episode.create's `data_bind`)."""
    c = child if child is not None else child_experiment(source, at=at, episode=episode, end=end, at_end=at_end,
                                                         budgets=budgets, limits=limits, wake=wake,
                                                         runs_dir=runs_dir)
    parent, rec, restore, ref = c.parent, c.rec, c.restore, c.ref
    child = Episode.create(c.source, runs_dir=Path(runs_dir), overrides=c.overrides, parent=ref,
                           lineage=[*parent.lineage, ref], image_ids=c.image_ids, recorded=True,
                           data_bind=parent.data, data_consent=data_consent)
    child.infra("create", episode=child.name, overrides=child.overrides, parent=ref)
    started = False
    try:
        counts = _prepare(child, parent, rec, restore)
        child.up(timeout_s=timeout_s)
        started = True
        child._consume_clock_state()
        st = child.clock.state()
        if st.get("restored") is not True or "boot" not in st.get("holds", []):
            raise ForkError(f"the clock did not start from the checkpoint's time state: it is at "
                            f"{st.get('v_realtime_iso')} with holds {st.get('holds')}")
        checks = child.wait_restored()
        # every environment got a snapshot and its marker (_prepare), so each must report its check: `none` says
        # the environment found no restored state, which means its volume is not the one that was filled
        bad = {n: r for n, r in checks.items() if r.get("state") != "ok"}
        if bad:
            raise ForkError("the restored state does not hold: " + "; ".join(
                f"{n}: {r.get('state')}: " + str(r.get("detail") or ("the environment found no restored state"
                                                                     if r.get("state") == "none" else None))
                for n, r in bad.items()))
        verified = verify_volumes(child, parent.dir / "checkpoints" / rec["id"] / restore["volumes"]["manifest"])
        if verified["differ"]:
            raise ForkError(f"the agent's files in the new stack are not the checkpoint's: {verified['differ']} of "
                            f"{verified['entries']} entries differ, first " + ", ".join(verified["first"]))
        counts = {**counts, "verified": {k: verified[k] for k in ("entries", "differ", "extra")}}
        child._land()
        st = child.clock.state()
        if int(st["v_realtime_ns"]) != int(rec["t"]) or "boot" not in st.get("holds", []):
            raise ForkError(f"the clock is not at the checkpoint's time: it is at {st.get('v_realtime_iso')} with "
                            f"holds {st.get('holds')}, the checkpoint at {rec['t_iso']}")
        child._write_json("first_run.json", {"state": "inherited", "parent": {k: ref[k] for k in
                                                                              ("episode", "checkpoint", "t_iso")},
                                             "wall_iso": _wall_iso()})
        child._after_restart("fork")
        child.infra("fork", parent=parent.name, checkpoint=rec["id"], t_iso=rec["t_iso"], restored=counts,
                    environments=checks, lost_processes=len(ref["lost_processes"]))
    except BaseException as e:
        (child.dir / "fork_failed.json").write_text(json.dumps(
            {"wall_iso": _wall_iso(), "parent": ref, "error": f"{type(e).__name__}: {e}"}, indent=2) + "\n")
        try:
            if started:
                child.collect()
        except Exception as ce:         # noqa: BLE001 -- the failure in progress is the one to report
            log.warning("%s: collecting after a failed fork: %s", child.name, ce)
        try:
            child.down(purge=True, force=True)
        except Exception as de:         # noqa: BLE001
            log.warning("%s: removing the stack of a failed fork: %s", child.name, de)
        child._set_status("infra_failed")
        raise
    return child
