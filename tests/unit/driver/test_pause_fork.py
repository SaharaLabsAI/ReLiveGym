"""Pausing, continuing and forking in the driver, against a fake clock and a fake `docker compose`.

The fake clock serves the agent's volumes from a real directory tree with the scan the detector runs
(`rgym.volsnap.TreeScan`), so a checkpoint here is a real manifest and a real pack, and the fork test restores them
with the restore helper's own function.
"""

import hashlib
import io
import json
import os
import shutil
import subprocess
from datetime import datetime, timedelta, timezone

import pytest
import yaml

from rgym import manifest, volsnap
from rgym.driver import checkpoint as ck
from rgym.driver import compose as compose_mod
from rgym.driver import episode as episode_mod
from rgym.driver import fork as fork_mod
from rgym.driver import images
from rgym.driver.clockclient import ClockError
from rgym.driver import cli
from rgym.driver.episode import PAUSE_HOLD, BadOverride, Episode, EpisodeError

T0_NS = 1_775_034_000_000_000_000                # 2026-04-01T09:00:00Z, the smoke run's window start
SEGMENTS = b"\x07" * 64


def _iso(ns):
    return (datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=ns // 1000)).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ")


class Clock:
    """The clock's control API as the driver uses it, with the gate's park and the detector's volumes behind it."""

    def __init__(self, roots=None):
        self.calls, self.holds, self.t_ns, self.ended = [], ["boot"], T0_NS + 3600 * 10**9, False
        self.park = {"on": False, "parked": 0, "upstream": 0}
        self.upstream_polls = 0                  # gate_stats answers that still show a model call with the provider
        self.env_hold_polls = 0                  # state answers that still show an environment's hold
        self.restorable = True
        self.restored = False                    # started from a time state
        self.start_iso = None                    # the clock's own start (None: a fake that does not say)
        self.env_state = "ok"                    # what each environment reports of its restored state
        self.roots, self.cache, self.sources = roots or {}, {}, {}
        self.reads = 0

    # -- the clock's own
    def state(self):
        holds = list(self.holds)
        if self.env_hold_polls > 0:
            self.env_hold_polls -= 1
            holds.append("env-echo")
        return {"ended": self.ended, "holds": holds, "v_realtime_ns": self.t_ns, "v_realtime_iso": _iso(self.t_ns),
                "log_seq": 5, "restored": self.restored, "start_iso": self.start_iso}

    def call(self, method, path, body=None, *, timeout_s=None):
        """`/wait_until` with a kept deadline: reached, with its hold, once nothing else holds time."""
        self.calls.append((path, body.get("hold")))
        if path == "/wait_until" and not self.holds:
            whole, frac = body["realtime_iso"].rstrip("Z").split(".")        # nine fraction digits
            t = datetime.strptime(whole, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
            self.t_ns = int(t.timestamp()) * 10**9 + int(frac.ljust(9, "0"))
            self.holds.append(body["hold"])
            return {"reached": True}
        return {"reached": False, "dropped": True}

    def hold(self, name):
        self.calls.append(("hold", name))
        if name not in self.holds:
            self.holds.append(name)

    def release(self, name):
        self.calls.append(("release", name))
        if name in self.holds:
            self.holds.remove(name)

    def supports_restore(self):
        return self.restorable

    def time_state(self):
        return {"version": 1, "mode": "sim", "v_realtime_ns": self.t_ns, "v_realtime_iso": _iso(self.t_ns),
                "holds": list(self.holds), "ended": self.ended, "nsegments": len(SEGMENTS) // 32,
                "segments_bytes": len(SEGMENTS), "segments_sha256": hashlib.sha256(SEGMENTS).hexdigest()}

    def window_end(self, end):
        self.calls.append(("window_end", end))
        if end <= datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=self.t_ns // 1000):
            raise ClockError("not after now", status=409, code="not_after_now")
        self.ended = False
        if "window_end" in self.holds:
            self.holds.remove("window_end")

    def download(self, path, dest):
        data = SEGMENTS if path == "/time_state/segments" else b"tar-of-" + path.encode()
        dest.write_bytes(data)
        return hashlib.sha256(data).hexdigest(), len(data)

    # -- the gate
    def gate_park(self, on):
        self.calls.append(("park", on))
        self.park["on"] = on
        return dict(self.park)

    def gate_stats(self):
        if self.upstream_polls > 0:
            self.upstream_polls -= 1
            return {"park": {**self.park, "upstream": 1}, "inflight": 1, "world_inflight": 0}
        return {"park": dict(self.park), "inflight": self.park["parked"], "world_inflight": 0}

    def gate_flush(self):
        return {"seq": 9}

    def gate_meters(self):
        return {"seq": 9, "meters": {"routes": {"openai": {"calls": 4, "usd": 1.25}}}}

    # -- the detector
    def journal_commit(self, reason, id):
        return {"roots": {}}

    def ps(self, threads=False):
        return [{"pid": 1, "ppid": 0, "uid": 0, "comm": "docker-init", "cmdline": ["/sbin/docker-init"]},
                {"pid": 40, "ppid": 1, "uid": 1000, "comm": "listener", "cmdline": ["python", "listener.py"]}]

    def volumes_scan(self, id, dest):
        def hasher(*a, **kw):
            self.reads += 1
            return volsnap.hash_file(*a, **kw)
        scan = volsnap.TreeScan(self.roots, cache=self.cache, hasher=hasher)
        lines = [volsnap.dumps({"v": 1, "id": id, "t": self.t_ns, "roots": {n: str(p) for n, p in self.roots.items()}})]
        lines += [volsnap.dumps(e) for e in scan.entries()]
        lines.append(volsnap.dumps(scan.end_line()))
        _, end = volsnap.save_manifest([("\n".join(lines) + "\n").encode()], dest)
        self.sources, self.cache = scan.sources, {(r["r"], r["p"]): r for r in scan.index}
        return {**end, "manifest_sha256": hashlib.sha256(dest.read_bytes()).hexdigest(),
                "manifest_bytes": dest.stat().st_size}

    def volumes_blobs(self, hashes):
        out = b""
        for h in hashes:
            src = self.sources.get(h)
            data = b"".join(volsnap.read_source(src)) if src else None
            out += volsnap.frame_header(h, None if data is None else len(data)) + (data or b"")
        return type("Conn", (), {"close": lambda self: None})(), io.BytesIO(out)

    def env_health(self, name):
        if self.env_state == "none":             # an environment that found no restored state
            return {"ok": True, "env": name, "restored": None}
        return {"ok": True, "env": name, "restored": {"state": self.env_state, "detail": "no check"}}


class Compose:
    def __init__(self):
        self.runs, self.fail, self.key_envs = [], set(), ()

    def argv(self, *args):
        return ["true"]

    def env(self, for_up=False):
        return dict(os.environ)

    def run(self, *args, **kw):
        self.runs.append(args)
        if args[0] == "port":
            return subprocess.CompletedProcess(args, 0, b"127.0.0.1:41234\n", b"")
        if args[:4] == ("exec", "-T", "gate", "cat"):        # the gate's certificate authority
            return subprocess.CompletedProcess(args, 0, b"PEM " + args[4].rsplit("/", 1)[1].encode(), b"")
        return subprocess.CompletedProcess(args, 1 if args[0] in self.fail else 0, b"", b"refused")

    def ps(self):
        return [{"Service": s, "State": "running"} for s in ("clock", "gate", "main", "detector")]


@pytest.fixture(autouse=True)
def no_viewer(monkeypatch):
    from rgym.driver import viewer
    monkeypatch.setattr(viewer, "stop", lambda project, **kw: None)
    monkeypatch.setattr(episode_mod, "QUIET_POLL_S", 0.0)


@pytest.fixture
def tree(tmp_path):
    """The agent's three volumes as plain folders."""
    roots = {n: tmp_path / "vol" / n for n in ("workspace", "home", "cron")}
    for p in roots.values():
        p.mkdir(parents=True)
    (roots["workspace"] / "notes.md").write_text("first\n")
    (roots["workspace"] / "data").mkdir()
    (roots["workspace"] / "data" / "big.bin").write_bytes(b"x" * 5000)
    (roots["home"] / ".profile").write_text("export A=1\n")
    (roots["cron"] / "agent").write_text("0 * * * * run\n")
    os.utime(roots["workspace"] / "notes.md", ns=(1_700_000_000_123_456_789, 1_700_000_000_123_456_789))
    return roots


@pytest.fixture
def ep(smoke, tmp_path, monkeypatch, tree):
    monkeypatch.setattr(compose_mod, "docker_subnets", lambda: [])
    cfg = smoke("sim")
    cfg["checkpoints"] = {"every": "1h"}
    e = smoke.create(cfg, tmp_path / "runs")
    e._clock, e._compose, e._status = Clock(tree), Compose(), "up"
    e._clock.holds.remove("boot")
    return e


# ------------------------------------------------------------------ the run's load

def test_at_end_the_restart_wake_and_the_overrides_of_a_run(smoke, load):
    cfg = smoke("sim")
    assert load(cfg).clock.at_end == "end" and load(cfg).session.restart_wake is None
    cfg["clock"]["at_end"] = "pause"
    assert load(cfg).clock.at_end == "pause"
    assert load(cfg, overrides={"at_end": "end"}).clock.at_end == "end"
    later = "2026-05-01T00:00:00Z"
    assert load(cfg, overrides={"clock_end": later}).clock.end == manifest.parse_time(later)   # also in sim
    with pytest.raises(manifest.ManifestError, match="at_end"):
        load({**cfg, "clock": {**cfg["clock"], "at_end": "stop"}})
    with pytest.raises(manifest.ManifestError, match="restart_wake"):       # the smoke run declares no schedule
        load(cfg, overrides={"restart_wake": "setup"})
    got = load(cfg, overrides={"budgets": {"mock": {"budget_usd": 77}}})
    assert got.budgets["mock"]["budget_usd"] == 77 and got.world.routes[0].llm.budget_usd == 77


# ------------------------------------------------------------------ quiet, pause, continue

def test_quiet_parks_drains_freezes_and_unquiet_reverses(ep):
    clock, comp = ep._clock, ep._compose
    clock.upstream_polls, clock.env_hold_polls = 2, 3
    info = ep.quiet()
    assert info["drained"] and info["frozen"] and info["settled"]
    assert clock.calls[0] == ("park", True) and comp.runs == [("pause", "main")]
    assert clock.upstream_polls == 0 and clock.env_hold_polls == 0          # it waited both out before the freeze
    ep.unquiet()
    assert comp.runs[-1] == ("unpause", "main") and clock.calls[-1] == ("park", False)

    comp.fail.add("pause")                       # a freeze that fails is undone: nothing stays parked
    clock.calls.clear()
    with pytest.raises(EpisodeError, match="pause main"):
        ep.quiet()
    assert clock.calls[-1] == ("park", False)


def test_a_drain_that_never_ends_goes_on_undrained(ep):
    ep._clock.upstream_polls = 10**6
    info = ep.quiet(drain_timeout_s=0.0)
    assert not info["drained"] and info["frozen"] and info["undrained"]["upstream"] == 1


def test_pause_then_continue(ep):
    clock, comp = ep._clock, ep._compose
    rec = ep.pause(by="xj")
    assert PAUSE_HOLD in clock.holds and ("pause", "main") in comp.runs
    assert rec["checkpoint"].startswith("ck-pause-") and rec["restorable"] and rec["by"] == "xj"
    saved = json.loads((ep.dir / "pause.json").read_text())
    assert saved["checkpoint"] == rec["checkpoint"] and saved["quiet"]["frozen"]
    # the checkpoint found the episode quiet: it neither froze it again nor let it go
    assert comp.runs.count(("pause", "main")) == 1 and ("unpause", "main") not in comp.runs
    full = ck.load(ep.dir, rec["checkpoint"])
    assert full["restore"]["quiet"] == {"paused": True} and full["restore"]["consistent"]
    with pytest.raises(EpisodeError, match="paused already"):
        ep.pause()
    ep._set_status("down")          # its containers brought down while paused: both commands give the resume hint
    for call in (ep.pause, ep.cont):
        with pytest.raises(EpisodeError, match=f"`rgym resume {ep.name}` starts them again"):
            call()
    ep._set_status("up")

    out = ep.cont(by="xj")
    assert out["continued"] and out["paused_wall_s"] is not None and PAUSE_HOLD not in clock.holds
    assert comp.runs[-1] == ("unpause", "main") and clock.calls[-2:] == [("park", False), ("release", PAUSE_HOLD)]
    assert not (ep.dir / "pause.json").exists()
    rows = [json.loads(x) for x in (ep.dir / "pauses.jsonl").read_text().splitlines()]
    assert rows[0]["checkpoint"] == rec["checkpoint"] and rows[0]["continued_by"] == "xj"
    events = [json.loads(x)["ev"] for x in (ep.dir / "infra.jsonl").read_text().splitlines()]
    assert events[-3:] == ["checkpoint", "pause", "continue"]
    with pytest.raises(EpisodeError, match="not paused"):
        ep.cont()


def test_a_failed_pause_leaves_no_hold(ep):
    ep._compose.fail.add("pause")
    with pytest.raises(EpisodeError):
        ep.pause()
    assert PAUSE_HOLD not in ep._clock.holds and not (ep.dir / "pause.json").exists()
    ep._compose.fail.clear()
    ep._clock.restorable = False                 # a stack built before pausing existed
    with pytest.raises(EpisodeError, match="before pausing existed"):
        ep.pause()
    assert PAUSE_HOLD not in ep._clock.holds


def test_continue_moves_the_window_end(ep):
    clock = ep._clock
    old = ep.experiment.clock.end
    clock.t_ns = manifest_ns(old) + 5 * 10**9    # the clock holds at the stated end plus its slack
    clock.ended = True
    clock.holds.append("window_end")
    ep.pause(at_end=True, checkpoint=False)
    with pytest.raises(EpisodeError, match="--end"):         # paused at its end: it cannot just go on
        ep.cont()
    with pytest.raises(EpisodeError, match="not after"):
        ep.cont(end=old)
    new = old + timedelta(days=2)
    out = ep.cont(end=new)
    assert out["continued"] and out["moved_end"]["to_iso"] == manifest.format_time(new)
    assert clock.holds == [] and not clock.ended
    assert json.loads((ep.dir / "episode.json").read_text())["overrides"]["clock_end"] == manifest.format_time(new)
    assert f"RGYM_END: {manifest.format_time(new)}" in (ep.dir / "docker-compose.yaml").read_text().replace('"', "")
    assert Episode.open(ep.dir).experiment.clock.end == new          # a later resume starts the clock with it


def manifest_ns(t):
    return int((t - datetime(1970, 1, 1, tzinfo=timezone.utc)).total_seconds()) * 10**9


def test_another_process_s_overrides_are_never_written_back(ep):
    """`rgym continue --end` in one process, a runner in another: the runner's later write keeps the new end."""
    runner_side = Episode.open(ep.dir)
    runner_side._clock, runner_side._compose = ep._clock, ep._compose
    new = ep.experiment.clock.end + timedelta(days=1)
    ep._clock.t_ns = T0_NS
    ep.move_end(new)
    assert runner_side.reload_overrides() and runner_side.experiment.clock.end == new
    stale = Episode.open(ep.dir)
    stale.overrides.pop("clock_end")             # as an object opened before the move would hold them
    stale._set_status("down")
    assert json.loads((ep.dir / "episode.json").read_text())["overrides"]["clock_end"] == manifest.format_time(new)


# ------------------------------------------------------------------ checkpoints that can be restored

def test_a_checkpoint_holds_the_volumes_once_and_restores_them(ep, tree, tmp_path):
    clock = ep._clock
    r1 = ep.checkpoint(None, "manual")
    v1 = r1["restore"]["volumes"]
    assert r1["ok"] and r1["restore"]["ok"] and r1["restore"]["consistent"]
    assert r1["restore"]["quiet"]["frozen"] and ep._compose.runs[-1] == ("unpause", "main")
    assert v1["new_blobs"] == 4 and v1["files"] == 4 and v1["torn"] == 0
    d1 = ep.dir / "checkpoints" / r1["id"]
    assert json.loads((d1 / "procs.json").read_text()) == [
        {"pid": 40, "ppid": 1, "comm": "listener", "cmdline": "python listener.py"}]
    assert json.loads((d1 / "gate" / "meters.json").read_text())["seq"] == 9
    assert (d1 / "gate" / "ca" / "ca.key").read_bytes() == b"PEM ca.key"
    assert (d1 / "gate" / "ca" / "ca.key").stat().st_mode & 0o777 == 0o600
    assert (d1 / "clock" / "segments.bin").read_bytes() == SEGMENTS

    (tree["workspace"] / "notes.md").write_text("first\nsecond\n")          # one file changes, one appears
    (tree["workspace"] / "new.txt").write_text("n\n")
    clock.t_ns += 60 * 10**9
    clock.reads = 0
    r2 = ep.checkpoint(None, "manual")
    assert r2["restore"]["volumes"]["new_blobs"] == 2 and clock.reads == 2   # unchanged files: not read, not stored
    assert (ep.dir / "checkpoints" / r2["id"] / "volumes" / "blobs.pack").stat().st_size < 200

    dest = {n: tmp_path / "out" / n for n in tree}                           # the first checkpoint, as it was then
    for p in dest.values():
        p.mkdir(parents=True)
    with volsnap.BlobStore(ep.blob_dirs()) as store:
        volsnap.restore(d1 / r1["restore"]["volumes"]["manifest"], store, dest, owners=False)
    assert (dest["workspace"] / "notes.md").read_text() == "first\n" and not (dest["workspace"] / "new.txt").exists()
    assert (dest["workspace"] / "notes.md").stat().st_mtime_ns == 1_700_000_000_123_456_789
    assert (dest["workspace"] / "data" / "big.bin").read_bytes() == b"x" * 5000

    rows = [json.loads(x) for x in (ep.dir / "checkpoints.jsonl").read_text().splitlines()]
    assert [r["restore"] for r in rows] == [{"ok": True, "consistent": True}] * 2
    assert ck.restore_of(ck.load(ep.dir, r1["id"]))["version"] == 1


def test_a_stack_of_an_earlier_build_checkpoints_as_before(ep):
    ep._clock.restorable = False
    rec = ep.checkpoint(None, "manual")
    assert rec["ok"] and rec["restore"] is None and ep._compose.runs == []
    assert not (ep.dir / "checkpoints" / rec["id"] / "gate").exists()
    with pytest.raises(ck.CheckpointError, match="nothing to restore"):
        ck.restore_of(rec)


def test_a_content_that_changed_under_the_read_is_left_out(ep, tree):
    clock = ep._clock
    real = clock.volumes_blobs

    def torn(hashes):
        conn, resp = real(hashes)
        data = bytearray(resp.read())
        data[-1] ^= 1                            # the last content's last byte
        return conn, io.BytesIO(bytes(data))
    clock.volumes_blobs = torn
    rec = ep.checkpoint(None, "manual")
    r = rec["restore"]
    assert rec["ok"] and not r["ok"] and not r["consistent"] and r["volumes"]["torn"] == 1
    with pytest.raises(ck.CheckpointError, match="not whole"):
        ck.restore_of(rec)


# ------------------------------------------------------------------ down, resume, the restart run

def test_down_saves_the_clock_state_and_a_sim_resume_needs_it(ep, monkeypatch):
    monkeypatch.setattr(Episode, "_check_pins", lambda self: None)      # the pins are Docker's, not this test's
    t = ep._clock.t_ns                           # 10:00:00.000: on a minute, where cron has a slot to run
    ep.down()
    d = ep.restore_dir / "clock"
    saved = json.loads((d / "state.json").read_text())
    # the clock will come back just before the minute and land on the saved time, so cron runs that minute's slot
    assert saved["land_ns"] == t and saved["v_realtime_ns"] == t - 100_000_000
    assert (d / "segments.bin").read_bytes() == SEGMENTS and ("hold", "down") in ep._clock.calls
    back = Clock()
    back.t_ns, back.restored = saved["v_realtime_ns"], True
    monkeypatch.setattr(episode_mod, "ClockClient", lambda url: back)
    again = Episode.open(ep.dir)
    again._compose = Compose()
    again.resume()
    assert back.t_ns == t and back.holds == ["boot"]                      # landed, and held again
    assert [c for c in back.calls if c[0] in ("release", "hold")] == [("release", "boot"), ("hold", "boot"),
                                                                       ("release", "land")]
    assert not (d / "state.json").exists() and (d / "used.state.json").exists()      # used once
    assert json.loads((ep.dir / "restart.json").read_text())["state"] == "pending"
    again._status = "down"
    with pytest.raises(EpisodeError, match="rgym fork"):       # stopped without `rgym down`: no state to start from
        Episode.open(ep.dir).resume()


def test_the_restart_run_fires_the_declared_wake_once(ep, monkeypatch):
    ep._write_json("restart.json", {"state": "pending", "reason": "resume"})
    assert ep.restart_run()["state"] == "none"               # the smoke run declares no restart wake
    assert ep.restart_run() is None                          # never repeated

    prof = type("P", (), {"render_firing": staticmethod(lambda *a, **kw: "line"),
                          "wake_limit_s": staticmethod(lambda w: 60), "CRONTAB_HEADER": ""})()
    exp = type("E", (), {})()
    exp.agent = type("A", (), {"profile": "codex"})()
    exp.session = manifest.Session(policy="cron", wakes=(manifest.Wake(id="setup", limit_s=60),),
                                   restart_wake="setup")
    ep._exp = exp
    monkeypatch.setattr(episode_mod.profiles, "get", lambda name: prof)
    started = []
    monkeypatch.setattr(Episode, "_start_first_run", lambda self, header, workdir, run: started.append(run["wake"])
                        or run.update(state="started", pid=7))
    ep._write_json("restart.json", {"state": "pending", "reason": "fork"})
    rec = ep.restart_run()
    assert started == ["setup"] and rec["state"] == "started" and rec["wake"] == "setup" and rec["pid"] == 7
    assert ep.restart_run() is None


# ------------------------------------------------------------------ fork

@pytest.fixture
def fork_stack(tmp_path, monkeypatch):
    """A fork's Docker side, faked: the restore helper's run is carried out on plain folders (under
    tmp_path/restored), the new run's stack comes up on them with a clock started from the restored time state,
    and each new run's compose is the fake. Returns (the docker calls, what the fakes saw: `child`, `plan`, `dest`,
    `state_at_start`); `env_state` and `lose` set there make the next stack come up wrong."""
    docker, restored = [], {}

    def fake_docker(*args, timeout=120.0):
        docker.append(args)
        if args[0] == "run":                     # the restore helper: its plan, run here on plain folders
            plan = json.loads((restored["child"] / "restore" / "plan.json").read_text())
            restored["plan"] = plan
            src = {f"/src/{i}": d for i, d in enumerate(fork_mod_dirs())}
            dest = {n: tmp_path / "restored" / n for n in plan["roots"]}
            for p in dest.values():
                p.mkdir(parents=True)
            with volsnap.BlobStore([src[s] for s in plan["stores"]]) as store:
                counts = volsnap.restore(str(src["/src/0"]) + plan["manifest"][len("/src/0"):], store, dest,
                                         owners=False)
            restored["dest"] = dest
            return subprocess.CompletedProcess(args, 0, json.dumps({"volumes": counts}).encode(), b"")
        return subprocess.CompletedProcess(args, 0, b"", b"")

    def fork_mod_dirs():
        return Episode.open(restored["child"]).blob_dirs()[1:]

    def fake_up(self, timeout_s=180):
        restored["state_at_start"] = json.loads((self.restore_dir / "clock" / "state.json").read_text())
        self._clock, self._status = Clock(restored["dest"]), "up"       # its detector sees the restored volumes
        self._clock.t_ns = restored["state_at_start"]["v_realtime_ns"]       # the clock started from the state
        self._clock.restored = True
        self._clock.env_state = restored.get("env_state", "ok")
        for path in restored.get("lose", ()):                                # a stack that came up on other volumes
            (restored["dest"]["workspace"] / path).unlink()

    real_create = Episode.create.__func__

    def create(cls, *a, **kw):
        child = real_create(cls, *a, **kw)
        child._compose = Compose()
        restored["child"] = child.dir
        return child
    by_tag = episode_mod._image_id               # conftest's: an id per tag; an id names itself, as Docker's does
    monkeypatch.setattr(episode_mod, "_image_id", lambda t: t if t.startswith("sha256:") else by_tag(t))
    monkeypatch.setattr(images, "image_exists", lambda tag: True)     # the images `rgym fork` takes by their tags
    monkeypatch.setattr(fork_mod, "_docker", fake_docker)
    monkeypatch.setattr(Episode, "up", fake_up)
    monkeypatch.setattr(Episode, "create", classmethod(create))
    return docker, restored


def test_fork_starts_a_new_episode_from_a_checkpoint(ep, tree, tmp_path, monkeypatch, fork_stack):
    runs = ep.dir.parent
    first = ep.checkpoint(None, "manual")
    ep._clock.t_ns += 1800 * 10**9
    (tree["workspace"] / "notes.md").write_text("later\n")
    second = ep.checkpoint(None, "manual")
    t1 = manifest.parse_time(first["t_iso"])
    assert fork_mod.pick(ep.dir)["id"] == second["id"]                       # the latest by default
    assert fork_mod.pick(ep.dir, first["id"])["id"] == first["id"]
    assert fork_mod.pick(ep.dir, t1 + timedelta(minutes=5))["id"] == first["id"]     # the latest at or before
    with pytest.raises(fork_mod.ForkError, match="at or before"):
        fork_mod.pick(ep.dir, t1 - timedelta(minutes=5))
    with pytest.raises(fork_mod.ForkError, match="--end"):                   # an end that is not after it
        fork_mod.fork(ep.dir, at=first["id"], end=t1, runs_dir=runs)

    docker, restored = fork_stack
    new_end = t1 + timedelta(days=3)
    child = fork_mod.fork(ep.dir, at=first["id"], episode="smoke-fork", end=new_end, runs_dir=runs,
                          budgets={"mock": {"budget_usd": 9}})
    meta = json.loads((child.dir / "episode.json").read_text())
    assert meta["parent"]["episode"] == ep.name and meta["parent"]["checkpoint"] == first["id"]
    assert meta["parent"]["lost_processes"] == ["listener"] and meta["lineage"] == [meta["parent"]]
    assert meta["overrides"]["clock_end"] == manifest.format_time(new_end)
    assert child.experiment.clock.start == ep.experiment.clock.start         # the window's start stays the root's
    assert child.experiment.world.routes[0].llm.budget_usd == 9 and (child.dir / "run.yaml").is_file()
    # the checkpoint is on a minute: the clock starts just before it and lands on it (cron then runs that slot)
    assert restored["state_at_start"]["land_ns"] == first["t"]
    assert restored["state_at_start"]["v_realtime_ns"] == first["t"] - 100_000_000
    assert child.clock.t_ns == first["t"] and child.clock.holds == ["boot"]
    assert not (child.restore_dir / "clock" / "state.json").exists()         # and that state is used once
    carry = json.loads((child.restore_dir / "gate" / "carry.json").read_text())
    assert carry["parent"] == {"episode": ep.name, "checkpoint": first["id"], "t_ns": first["t"]}
    assert carry["meters"] == {"routes": {"openai": {"calls": 4, "usd": 1.25}}}
    plan = restored["plan"]
    assert plan["roots"] == {"workspace": "/vol/workspace", "home": "/vol/home", "cron": "/vol/cronspool"}
    assert [e["name"] for e in plan["envs"]] == child.environments and plan["restored"]["checkpoint"] == first["id"]
    created = [a[-1] for a in docker if a[:2] == ("volume", "create")]
    assert {f"{child.project}_{k}" for k in ("workspace", "home", "cronspool", "seedstate", "cakey")} <= set(created)
    assert [(f["dest"], f["mode"]) for f in plan["files"]] == [("/vol/cakey/ca.crt", 0o644), ("/vol/cakey/ca.key", 0o600)]
    assert (restored["dest"]["workspace"] / "notes.md").read_text() == "first\n"     # the files as of that checkpoint
    assert json.loads((child.dir / "first_run.json").read_text())["state"] == "inherited"
    assert json.loads((child.dir / "restart.json").read_text()) == {
        "state": "pending", "reason": "fork", "wall_iso": json.loads((child.dir / "restart.json").read_text())["wall_iso"]}
    assert child.blob_dirs() == [child.dir / "checkpoints", ep.dir / "checkpoints"]

    row = [json.loads(x) for x in (child.dir / "infra.jsonl").read_text().splitlines() if '"ev": "fork"' in x][0]
    assert row["restored"]["verified"]["differ"] == 0 and row["restored"]["verified"]["entries"] >= 3
    assert not (child.dir / "fork_verify.manifest.jsonl.zst").exists()

    # a stack that comes up without the restored state is refused, and nothing of it is left running:
    # an environment that found no restored state; a file of the checkpoint that is not in the new stack
    for name, how, why in (("smoke-fork-2", {"env_state": "none"}, "found no restored state"),
                           ("smoke-fork-3", {"lose": ["notes.md"]}, r"1 of \d+ entries differ, first workspace:notes.md")):
        restored.update({"env_state": "ok", "lose": (), **how})
        shutil.rmtree(tmp_path / "restored")
        with pytest.raises(fork_mod.ForkError, match=why):
            fork_mod.fork(ep.dir, at=first["id"], episode=name, end=new_end, runs_dir=runs)
        failed = json.loads((runs / name / "fork_failed.json").read_text())
        assert "ForkError" in failed["error"] and json.loads((runs / name / "episode.json").read_text())["status"] == "infra_failed"

    # the child's own first checkpoint stores nothing its parent already holds
    child._clock.holds = []
    child._clock.t_ns += 7 * 10**9               # off the minute: a manual checkpoint's own second
    rec = child.checkpoint(None, "manual")
    assert rec["restore"]["ok"] and rec["restore"]["volumes"]["new_blobs"] == 0


def test_fork_refuses_what_cannot_be_restored(ep, monkeypatch):
    runs = ep.dir.parent
    with pytest.raises(fork_mod.ForkError, match="no checkpoints"):
        fork_mod.fork(ep.dir, runs_dir=runs)
    ep._clock.restorable = False
    old = ep.checkpoint(None, "manual")
    with pytest.raises(fork_mod.ForkError, match="nothing to restore"):
        fork_mod.fork(ep.dir, at=old["id"], runs_dir=runs)
    ep._clock.restorable = True
    ep._clock.t_ns += 60 * 10**9
    good = ep.checkpoint(None, "manual")
    (ep.dir / "checkpoints" / good["id"] / "clock" / "segments.bin").write_bytes(b"changed")
    with pytest.raises(fork_mod.ForkError, match="not the file the checkpoint recorded"):
        fork_mod.fork(ep.dir, at=good["id"], end=manifest.parse_time(good["t_iso"]) + timedelta(hours=1),
                      runs_dir=runs)
    monkeypatch.setattr(ep, "mode", "real")
    meta = json.loads((ep.dir / "episode.json").read_text())
    (ep.dir / "episode.json").write_text(json.dumps({**meta, "mode": "real"}))
    with pytest.raises(fork_mod.ForkError, match="real-mode"):
        fork_mod.fork(ep.dir, runs_dir=runs)


def test_the_clock_leads_only_when_the_minute_s_cron_slot_is_still_owed(ep):
    """A clock started again in the first second of a minute comes back just before it, so that cron runs that
    minute's slot. Not when the stopped stack had itself booted inside that minute: its cron had skipped the slot."""
    m = T0_NS + 3600 * 10**9                                       # 10:00:00.000, a minute
    base = {"mode": "sim", "v_realtime_ns": m + 400_000_000}
    led = episode_mod.lead_time_state(base)                        # nothing said about the boot: owed
    assert (led["v_realtime_ns"], led["land_ns"]) == (m - 100_000_000, m + 400_000_000)
    assert episode_mod.lead_time_state({**base, "boot_ns": m - 100_000_000})["land_ns"] == m + 400_000_000
    for same in ({**base, "boot_ns": m}, {**base, "boot_ns": m + 1},             # booted in this very minute
                 {**base, "v_realtime_ns": m + 2 * 10**9}, {**base, "mode": "real"}):
        assert episode_mod.lead_time_state(same) == same
    # a run says when its stack booted: the window's start, or the time a restarted clock came back at
    assert ep.boot_ns() == T0_NS
    ep._clock.restored, ep._clock.start_iso = True, _iso(m - 100_000_000)
    assert ep.boot_ns() == m - 100_000_000
    ck.take(ep, None, "manual")
    saved = json.loads(next((ep.dir / "checkpoints").glob("*/clock/state.json")).read_text())
    assert saved["boot_ns"] == m - 100_000_000 and saved["v_realtime_ns"] == ep._clock.t_ns


# ------------------------------------------------------------------ the commands, on a run of a task

def _codex_ep(smoke, tmp_path, tree, monkeypatch, mode="sim"):
    """A Codex run of the smoke task with wakes (a first run, an hourly wake), checkpoints every hour and a
    restart wake, its stack faked as `ep`'s; a command that opens the run again talks to the same fakes."""
    cfg = smoke.codex(mode)
    cfg["checkpoints"] = {"every": "1h"}
    cfg["agent"].update(cron=True, schedule={"first_run": "setup", "restart_wake": "setup", "wakes": [
        {"id": "setup", "limit": "1h", "message": None}, {"id": "tick", "cron": "0 * * * *", "message": None}]})
    e = smoke.create(cfg, tmp_path / "runs")
    clock, comp = Clock(tree), Compose()
    clock.holds.remove("boot")
    e._clock, e._compose, e._status = clock, comp, "up"
    monkeypatch.setattr(Episode, "clock", property(lambda self: self._clock or clock))
    monkeypatch.setattr(episode_mod, "Compose", lambda *a, **kw: comp)
    return e


def _cli(runs, *argv):
    return cli.main(["--runs-dir", str(runs), *argv])


def test_a_change_the_run_would_not_load_with_is_refused_and_nothing_is_written(smoke, tmp_path, monkeypatch, tree,
                                                                                capsys):
    """`rgym continue --at-end pause` on a run with no window end, and `rgym resume --wake` with a wake the
    schedule does not declare: each would leave an override that no later command could load the run with."""
    monkeypatch.setattr(compose_mod, "docker_subnets", lambda: [])
    e = _codex_ep(smoke, tmp_path, tree, monkeypatch, mode="real")              # a real run with no end
    before = json.loads((e.dir / "episode.json").read_text())["overrides"]
    assert _cli(e.dir.parent, "continue", e.name, "--at-end", "pause") == 2
    assert "--at-end pause does not go with this run" in capsys.readouterr().err
    monkeypatch.setattr(Episode, "_check_pins", lambda self: None)
    monkeypatch.setattr(Episode, "_start", lambda self, timeout_s, fresh: pytest.fail("refused before the start"))
    with pytest.raises(BadOverride, match="'nosuch' is not a declared wake"):
        Episode.open(e.dir).resume(wake="nosuch")
    assert json.loads((e.dir / "episode.json").read_text())["overrides"] == before
    assert Episode.open(e.dir).experiment.session.restart_wake == "setup"          # the run still loads
    # with a window end the same pause is taken, and kept for every later load
    assert _cli(e.dir.parent, "continue", e.name, "--end", "2036-01-01T00:00:00Z", "--at-end", "pause") == 0
    x = Episode.open(e.dir).experiment
    assert (x.clock.at_end, manifest.format_time(x.clock.end)) == ("pause", "2036-01-01T00:00:00Z")


def test_the_commands_pause_at_a_set_time_and_continue_to_pause_at_the_end(smoke, tmp_path, monkeypatch, tree,
                                                                           capsys):
    """`rgym pause --at` leaves a request for the runner that follows the run, and refuses when none does;
    `rgym continue --at-end pause` with no runner continues the paused run and keeps the setting for every later
    load."""
    import fcntl
    from rgym.driver.run import PAUSE_REQUEST
    monkeypatch.setattr(compose_mod, "docker_subnets", lambda: [])
    e = _codex_ep(smoke, tmp_path, tree, monkeypatch)
    runs, at = e.dir.parent, "2026-04-01T10:30:00Z"
    assert _cli(runs, "pause", e.name, "--at", at) == 1
    assert "no runner follows" in capsys.readouterr().err and not (e.dir / PAUSE_REQUEST).exists()
    lock = e.dir / "run.lock"                   # a runner holds the run's lock, with its pid in it
    lock.write_text(f"{os.getpid()}\n")
    fd = os.open(lock, os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        assert _cli(runs, "pause", e.name, "--at", at, "--by", "t") == 0
        said = json.loads(capsys.readouterr().out)
        assert (said["requested"], said["runner_pid"], said["at_iso"]) == (True, os.getpid(), "2026-04-01T10:30:00Z")
        assert json.loads((e.dir / PAUSE_REQUEST).read_text())["at_iso"] == said["at_iso"]
    finally:
        os.close(fd)
    (e.dir / PAUSE_REQUEST).unlink()
    rec = e.pause(by="t")
    assert rec["checkpoint"] and PAUSE_HOLD in e._clock.holds
    assert _cli(runs, "continue", e.name, "--at-end", "pause", "--by", "t") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["continued"] and PAUSE_HOLD not in e._clock.holds
    again = Episode.open(e.dir)
    assert again.overrides["at_end"] == "pause" and again.experiment.clock.at_end == "pause"


def test_the_command_line_forks_a_run_of_a_task_with_settings_of_its_own(smoke, tmp_path, monkeypatch, tree,
                                                                        fork_stack, capsys):
    """`rgym fork` from a checkpoint, with a name, an end, at_end, budgets and a restart wake of its own: the new
    run loads with each of them from its own record, its run.yaml has them, and its schedule fires the given
    wake at its restart. A wake the schedule does not declare, and --wake on a run with no wakes, are refused
    before anything is made."""
    monkeypatch.setattr(compose_mod, "docker_subnets", lambda: [])
    e = _codex_ep(smoke, tmp_path, tree, monkeypatch)
    runs = e.dir.parent
    first = e.checkpoint(None, "manual")
    t1 = manifest.parse_time(first["t_iso"])
    assert _cli(runs, "fork", e.name, "--at", first["id"], "--name", "kid", "--wake", "nosuch", "--hold") == 2
    assert "'nosuch' is not a declared wake" in capsys.readouterr().err and not (runs / "kid").exists()
    code = _cli(runs, "fork", e.name, "--at", first["id"], "--name", "kid", "--end", "+2h", "--at-end", "pause",
                "--budgets", '{"mock": {"budget_usd": 9}}', "--wake", "tick", "--hold")
    assert code == 0, capsys.readouterr().err
    assert capsys.readouterr().out.split() == ["kid"]
    child = Episode.open(runs / "kid")
    x = child.experiment
    assert (x.clock.end, x.clock.at_end, x.session.restart_wake) == (t1 + timedelta(hours=2), "pause", "tick")
    assert x.world.routes[0].llm.budget_usd == 9 and x.clock.start == e.experiment.clock.start
    kept = yaml.safe_load((child.dir / "run.yaml").read_text())
    assert kept["budgets"]["mock"]["budget_usd"] == 9 and kept["agent"]["schedule"]["restart_wake"] == "tick"
    assert child.parent["checkpoint"] == first["id"] and child.overrides["restart_wake"] == "tick"
    assert [x.wake for x in manifest.resolve_schedule(x).restart] == ["tick"]
    # the user's own program has no wakes: --wake is the flag that does not go with it
    plain = smoke("sim")
    plain.update(name="plain", checkpoints={"every": "1h"})
    p = smoke.create(plain, runs)
    p._status = "up"
    ck = p.checkpoint(None, "manual")
    assert _cli(runs, "fork", "plain", "--at", ck["id"], "--wake", "x", "--hold") == 2
    assert "has no wakes" in capsys.readouterr().err


def test_a_fork_says_its_keys_takes_its_limits_and_refuses_wrong_input_with_exit_code_2(smoke, tmp_path, monkeypatch,
                                                                                         tree, fork_stack, capsys):
    """`rgym fork` prints the keys its gate adds, as `rgym run` does; its --limits are in the new run.yaml; a name
    in use is refused before any data is listed, and a checkpoint that is not there, an end before the checkpoint
    and budgets for a provider the run lacks are input errors (exit 2), the last one named after the fork."""
    from rgym.driver import needs
    monkeypatch.setattr(compose_mod, "docker_subnets", lambda: [])
    e = _codex_ep(smoke, tmp_path, tree, monkeypatch)
    runs = e.dir.parent
    first = e.checkpoint(None, "manual")
    listed = []
    real_prepare = needs.prepare
    monkeypatch.setattr(needs, "prepare", lambda *a, **kw: (listed.append(1), real_prepare(*a, **kw))[1])
    monkeypatch.setattr(needs, "key_lines", lambda exp: ["the gate adds these keys: MADE_UP_KEY"])
    assert _cli(runs, "fork", e.name, "--at", first["id"], "--name", e.name, "--hold") == 2
    assert "a run's name is used once" in capsys.readouterr().err and not listed
    assert _cli(runs, "fork", e.name, "--at", "nosuch", "--hold") == 2
    assert "no checkpoint 'nosuch'" in capsys.readouterr().err
    assert _cli(runs, "fork", e.name, "--at", first["id"], "--end", "2026-04-01T09:00:00Z", "--hold") == 2
    assert "give --end, a time after the checkpoint" in capsys.readouterr().err
    assert _cli(runs, "fork", e.name, "--at", first["id"], "--budgets", '{"anthropic": {"budget_usd": 5}}',
                "--hold") == 2
    err = capsys.readouterr().err
    assert f"the fork of {e.name} with --budgets does not load" in err and "run.yaml" not in err
    assert _cli(runs, "fork", e.name, "--at", first["id"], "--name", "kid", "--limits", "cpus=2", "--hold") == 0
    assert "the gate adds these keys: MADE_UP_KEY" in capsys.readouterr().err
    assert yaml.safe_load((runs / "kid" / "run.yaml").read_text())["limits"]["cpus"] == 2.0
    assert Episode.open(runs / "kid").experiment.limits["cpus"] == 2.0


def test_resume_wake_on_a_held_fork_and_pause_and_continue_on_stopped_containers(smoke, tmp_path, monkeypatch, tree,
                                                                                 fork_stack, capsys):
    """`rgym resume --wake` on a fork made with --hold (its containers run, its restart run is owed) changes the wake
    that restart run fires; once that run is done the flag is refused, as an undeclared wake is. A pause at a time
    after the window end is refused, and so are a pause and a continue of a run whose containers are stopped."""
    from rgym.driver.run import Runner
    monkeypatch.setattr(compose_mod, "docker_subnets", lambda: [])
    e = _codex_ep(smoke, tmp_path, tree, monkeypatch)
    runs = e.dir.parent
    first = e.checkpoint(None, "manual")
    assert _cli(runs, "fork", e.name, "--at", first["id"], "--name", "kid", "--hold") == 0
    Episode.open(runs / "kid")._set_status("up")    # as a real start records it (the fake's start does not)
    with pytest.raises(BadOverride, match="'nosuch' is not a declared wake"):
        Runner.start("kid", runs_dir=runs, wake="nosuch")
    r = Runner.start("kid", runs_dir=runs, wake="tick")
    os.close(r._lock_fd)
    kid = Episode.open(runs / "kid")
    assert kid.overrides["restart_wake"] == "tick" and r.exp.session.restart_wake == "tick"
    kid._write_json(episode_mod.RESTART_FILE, {"state": "done"})
    with pytest.raises(BadOverride, match="restart run is done"):
        Runner.start("kid", runs_dir=runs, wake="setup")
    capsys.readouterr()
    assert _cli(runs, "pause", e.name, "--at", "2026-05-01T00:00:00Z") == 2
    assert "lies after the window end" in capsys.readouterr().err
    e._set_status("down")
    for argv in (("pause", e.name), ("continue", e.name, "--end", "+1h")):
        assert _cli(runs, *argv) == 1
        assert f"`rgym resume {e.name}` starts them again" in capsys.readouterr().err


def test_a_fork_from_a_pause_at_the_window_end_counts_its_end_from_the_window_end(smoke, tmp_path, monkeypatch, tree,
                                                                                  fork_stack, capsys):
    """A pause at the window end stands a few seconds past it (the clock's slack); `--end +1h` of a fork from that
    pause's checkpoint is an hour after the window end, to the second, as `rgym continue --end +1h` is."""
    monkeypatch.setattr(compose_mod, "docker_subnets", lambda: [])
    e = _codex_ep(smoke, tmp_path, tree, monkeypatch)
    end = e.experiment.clock.end
    e._clock.t_ns = int((end - datetime(1970, 1, 1, tzinfo=timezone.utc)).total_seconds() + 5) * 10**9
    rec = e.pause(by="t", at_end=True)
    assert _cli(e.dir.parent, "fork", e.name, "--at", rec["checkpoint"], "--name", "kid", "--end", "+1h",
                "--hold") == 0, capsys.readouterr().err
    assert Episode.open(e.dir.parent / "kid").experiment.clock.end == end + timedelta(hours=1)
