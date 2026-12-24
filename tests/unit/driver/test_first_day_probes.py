"""The first-day probes, re-run against a real
episode stack so that a different host is caught early.

Opt-in (needs Docker, linux/arm64, and the images from `rgym build`):

    pytest -m docker tests/unit/driver/test_first_day_probes.py

One `real`-mode episode with cron enabled serves every probe (connect
timeouts and the cron minute are real time). RGYM_PROBE_AGENT_IMAGE selects
another agent image (default rgym-agent-base:dev).
"""

import json
import os
import subprocess
import threading
import time
import uuid

import pytest
import yaml

pytestmark = pytest.mark.docker

AGENT_IMAGE = os.environ.get("RGYM_PROBE_AGENT_IMAGE", "rgym-agent-base:dev")


@pytest.fixture(scope="module")
def ep(tmp_path_factory):
    from rgym.driver.episode import Episode
    from rgym.driver.images import CORE_IMAGE, image_exists
    for tag in (CORE_IMAGE, AGENT_IMAGE):
        if not image_exists(tag):
            pytest.fail(f"image {tag} is missing; build it first with `rgym build`")
    import shutil
    root = __import__("pathlib").Path(__file__).resolve().parents[3]
    smoke = tmp_path_factory.mktemp("tasks") / "probes" / "time-smoke"     # the probe, its model scripted to say ok
    shutil.copytree(root / "tasks" / "probes" / "time-smoke", smoke, ignore=shutil.ignore_patterns("__pycache__"))
    task = yaml.safe_load((smoke / "task.yaml").read_text())
    task["world"]["services"]["mockllm"]["files"] = {"scripts/say_ok.json": "/etc/rgym/script.json"}
    (smoke / "task.yaml").write_text(yaml.safe_dump(task, sort_keys=False))
    cfg = {**yaml.safe_load((smoke / "tests" / "configs" / "real.yaml").read_text()), "task_path": str(smoke)}
    cfg["agent"].update(image=AGENT_IMAGE, cron=True)
    episode = Episode.create(cfg, runs_dir=tmp_path_factory.mktemp("runs"),
                             overrides={"episode": f"probe0-{uuid.uuid4().hex[:8]}"})
    try:
        episode.up()
        yield episode
    finally:
        try:
            episode.collect()
        finally:
            episode.down(purge=True, force=True)


def _x(ep):
    return json.loads((ep.dir / "episode.json").read_text())["subnet_x"]


def _addresses(ep, service):
    cid = ep._compose.run("ps", "-q", service).stdout.decode().strip()
    out = subprocess.run(["docker", "inspect", "-f", "{{json .NetworkSettings.Networks}}", cid],
                         capture_output=True, text=True, check=True).stdout
    return {name.split("_", 1)[1]: net["IPAddress"] for name, net in json.loads(out).items()}


def test_clock_port_is_published_on_loopback(ep):
    port = ep._compose.run("port", "clock", "7000").stdout.decode().strip()
    assert port.startswith("127.0.0.1:")
    assert ep.clock.health() and ep.clock.state()["holds"] == ["boot"]


def test_static_gate_address_with_isolated_gateway(ep):
    x = _x(ep)
    gate = _addresses(ep, "gate")
    assert gate["agentnet"] == f"10.88.{x}.2" and gate["worldnet"] == f"10.89.{x}.2" and gate["egress"]
    # the two ordinary bridges carry subnets of the episode's X too, not one of Docker's default pools
    assert gate["egress"].startswith(f"10.90.{x}."), gate
    assert _addresses(ep, "clock")["ctl"].startswith(f"10.91.{x}."), _addresses(ep, "clock")
    # environments and services have static addresses from .16 in world order; the clock and the
    # detector draw from the ip_range (.48–.62)
    for i, service in enumerate(("echo", "web", "mockllm")):
        assert _addresses(ep, service)["worldnet"] == f"10.89.{x}.{16 + i}", service
    for service in ("clock", "detector"):
        last = int(_addresses(ep, service)["worldnet"].rsplit(".", 1)[1])
        assert 48 <= last <= 62, (service, last)
    assert _addresses(ep, "main") == {"agentnet": _addresses(ep, "main")["agentnet"]}     # agentnet only

    script = f"""
import errno, json, socket
def tcp(host, port):
    s = socket.socket(); s.settimeout(2)
    try:
        s.connect((host, port)); return "connected"
    except OSError as e:
        return errno.errorcode.get(e.errno, type(e).__name__)
    finally:
        s.close()
print(json.dumps({{
    "host": {{p: tcp("10.88.{x}.1", p) for p in (22, 53, 80, 2375)}},
    "gate": tcp("10.88.{x}.2", 443), "gate_world": tcp("10.89.{x}.2", 7001), "internet": tcp("1.1.1.1", 443)}}))
"""
    r = ep.exec(["python3", "-c", script], timeout_s=60)
    assert r.exit_code == 0, r.stderr
    seen = json.loads(r.stdout)
    assert all(v != "connected" for v in seen["host"].values()), seen     # nothing of the Docker host at .1
    assert seen["gate"] == "connected"
    assert seen["gate_world"] == "ENETUNREACH" and seen["internet"] == "ENETUNREACH", seen


# One directory as the agent sees it: `open` for an entry that is not root's or that someone else may write,
# `added` if the agent can put a file there, then `file` for each file and `writable` if the agent can write it.
ROOT_OWNED = ("find {d} -xdev \\( ! -user root -o \\( ! -type l -perm /022 \\) \\) -printf 'open %p\\n'; "
              "touch {d}/probe 2>/dev/null && echo 'added {d}/probe'; "
              "for f in $(find {d} -xdev -type f); do echo \"file $f\"; [ -w \"$f\" ] && echo \"writable $f\"; done")


def _pin_dirs(image):
    """The pin directories of the harness an agent image was built for (its `rgym.harness` label); none for the
    base image, which carries no harness."""
    from rgym import harness
    out = subprocess.run(["docker", "image", "inspect", "-f", "{{json .Config.Labels}}", image],
                         capture_output=True, text=True, check=True).stdout
    return harness.pin_dirs((json.loads(out) or {}).get("rgym.harness"))


def test_inline_configs_and_vtime_mount_in_main(ep):
    # The inline config of this run is the cron switch: root's, read-only, and commands run as the agent. A
    # harness's configuration is not an inline config: it is seeded into the agent's home, which the agent owns.
    # What stays root's is what the harness's image pins in its pin directories (/etc/codex in the Codex image:
    # requirements.toml and PINCHECK); the base image has none, RGYM_PROBE_AGENT_IMAGE names an image that has.
    r = ep.exec("stat -c '%n %U %a' /etc/rgym/cron-enabled; id -u", timeout_s=60)
    assert r.stdout.split("\n")[:2] == ["/etc/rgym/cron-enabled root 444", "1000"]
    for d in ("/etc/rgym", *_pin_dirs(AGENT_IMAGE)):
        lines = ep.exec(ROOT_OWNED.format(d=d), timeout_s=60).stdout.splitlines()
        assert lines and all(x.startswith("file ") for x in lines), (d, lines)
    script = """
import mmap, os, socket
fd = os.open("/run/vtime/now", os.O_RDONLY)
page = mmap.mmap(fd, 128, mmap.MAP_SHARED, mmap.PROT_READ)
print("mapped", len(page))
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); s.settimeout(2)
s.connect("/run/vtime/sock"); print("connected")
try:
    os.open("/run/vtime/now", os.O_RDWR); print("writable")
except OSError as e:
    print("refused", type(e).__name__)
"""
    r = ep.exec(["python3", "-c", script], timeout_s=60)
    lines = r.stdout.splitlines()
    assert lines[:2] == ["mapped 128", "connected"], (r.stdout, r.stderr)
    assert lines[2] in ("refused PermissionError", "refused OSError")       # EACCES or EROFS


def test_exec_process_has_no_parent_and_bash_replaces_itself(ep):
    seen = []

    def watch(stop):
        while not stop.is_set():
            seen.append(ep.clock.ps())
            time.sleep(0.2)

    def names(snapshots, base):
        return {(p["ppid"] == 0, p["pid"]) for ps in snapshots for p in ps
                if p["cmdline"] and p["cmdline"][0].rsplit("/", 1)[-1] == base}

    # the driver's form: bash stays (ppid 0) with sleep as its child
    stop = threading.Event()
    t = threading.Thread(target=watch, args=(stop,))
    t.start()
    r = ep.exec("sleep 2", timeout_s=60)
    stop.set(); t.join()
    bash = {pid for top, pid in names(seen, "bash") if top}
    assert r.pid in bash
    sleeps = [p for ps in seen for p in ps if p["cmdline"][:2] == ["sleep", "2"]]
    assert sleeps and all(p["ppid"] == r.pid for p in sleeps)

    # plain `bash -c 'sleep 2'`: bash replaces itself, only `sleep` shows, with no parent
    seen.clear()
    stop = threading.Event()
    t = threading.Thread(target=watch, args=(stop,))
    t.start()
    subprocess.run(ep._compose.argv("exec", "-T", "-u", "agent", "main", "bash", "-c", "sleep 2"),
                   env=ep._compose.env(), capture_output=True, timeout=60)
    stop.set(); t.join()
    sleeps = [p for ps in seen for p in ps if p["cmdline"][:2] == ["sleep", "2"]]
    assert sleeps and all(p["ppid"] == 0 and p["uid"] == 1000 for p in sleeps)
    assert not [p for ps in seen for p in ps if p["cmdline"][:3] == ["bash", "-c", "sleep 2"]]


def test_detector_sees_the_agent_pid_namespace(ep):
    script = """
import json, time
def read(p):
    with open(p) as f:
        return f.read()
a = read("/proc/1/schedstat")
time.sleep(2.5)                                 # docker-init wakes once per second
print(json.dumps({
    "init": read("/proc/1/cmdline").split("\\0")[0],
    "schedstat_fields": len(a.split()),
    "schedstat_moves": read("/proc/1/schedstat") != a,
    "tcp": read("/proc/1/net/tcp").splitlines()[0].split()[0],
    "syscall": read("/proc/1/task/1/syscall").split()[0],
    "wchan": read("/proc/1/task/1/wchan"),
    "cgroup_init": read("/proc/1/cgroup").strip(), "cgroup_self": read("/proc/self/cgroup").strip()}))
"""
    r = ep._compose.run("exec", "-T", "detector", "python", "-c", script, timeout=60)
    assert r.returncode == 0, r.stderr.decode()
    seen = json.loads(r.stdout)
    assert seen["init"].endswith("docker-init")
    assert seen["schedstat_fields"] == 3 and seen["schedstat_moves"] and seen["tcp"] == "sl"
    assert seen["syscall"].lstrip("-").isdigit() or seen["syscall"] == "running"
    assert seen["cgroup_self"] == "0::/" and seen["cgroup_init"] != seen["cgroup_self"]
    # the detector's own view: counters from schedstat, and the agent's processes listed
    r = ep._compose.run("exec", "-T", "detector", "python", "-m", "rgym.ctl", "GET", "http://127.0.0.1:7002/health")
    assert json.loads(r.stdout)["counters"] == "schedstat"
    assert any(p["cmdline"][:1] == ["/usr/sbin/cron"] for p in ep.clock.ps())


def test_cron_runs_root_and_user_jobs_under_pam(ep):
    r = ep.exec("stat -c '%A %G' /usr/bin/crontab; "
                "echo '* * * * * date -u +\\%s >> /workspace/cron.user; env > /workspace/cron.env' | crontab -",
                timeout_s=60)
    assert r.exit_code == 0 and r.stdout.split()[:2] == ["-rwxr-sr-x", "crontab"], (r.stdout, r.stderr)
    r = ep.exec("echo '* * * * * root date -u +\\%s >> /tmp/cron.root' > /etc/cron.d/probe", user="root", timeout_s=60)
    assert r.exit_code == 0, r.stderr
    r = ep.exec("for i in $(seq 75); do [ -s /workspace/cron.user ] && [ -s /tmp/cron.root ] && break; sleep 1; done; "
                "cat /workspace/cron.user /tmp/cron.root; grep -c CAINFO /workspace/cron.env", timeout_s=120)
    lines = r.stdout.split()
    assert len(lines) >= 3 and all(x.isdigit() for x in lines), (r.stdout, r.stderr)
    assert int(lines[-1]) >= 2              # /etc/environment reaches cron jobs (pam_env)
