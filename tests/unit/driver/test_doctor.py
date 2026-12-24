"""`rgym doctor` against a stand-in `docker` command on PATH: a small script that answers from a JSON file what the
real command would print, and logs every call. No Docker is asked."""

import json
import os
import sys
from importlib import metadata

import pytest

from rgym import roots
from rgym.driver import cli, doctor, dotenv, registry

STAND_IN = r'''
import json, os, sys
a = sys.argv[1:]
s = json.load(open(os.environ["STAND_IN_DOCKER"]))
open(os.environ["STAND_IN_DOCKER"] + ".log", "a").write(json.dumps(a) + "\n")
def out(text, code=0, err=""):
    sys.stdout.write(text + "\n" if text else ""); sys.stderr.write(err + "\n" if err else ""); sys.exit(code)
if a[:1] == ["version"]:
    out(s["engine"]) if s.get("engine") else out("", 1, s.get("engine_err") or "Cannot connect to the Docker daemon at unix:///var/run/docker.sock. Is the docker daemon running?")
if a[:2] == ["context", "inspect"]:
    out("default\tunix:///var/run/docker.sock")
if a[:2] == ["buildx", "version"]:
    out("github.com/docker/buildx v0.39.1 abc") if s.get("buildx", True) else out("", 1, "docker: 'buildx' is not a docker command.\nSee 'docker --help'")
if a[:2] == ["compose", "version"]:
    out(s["compose"]) if s.get("compose") else out("", 1, "docker: 'compose' is not a docker command.\nSee 'docker --help'")
if a[:1] == ["info"]:
    out(json.dumps({"Architecture": s.get("arch", "aarch64"), "MemTotal": s.get("mem", 16e9),
                    "DockerRootDir": "/var/lib/docker", "OperatingSystem": "Docker Desktop"}))
if a[:2] == ["image", "inspect"]:
    out("sha256:1") if a[-1] in s.get("images", []) else out("", 1, "Error: No such image: " + a[-1])
if a[:2] == ["manifest", "inspect"]:
    if a[-1] in s.get("published", {}):
        out(json.dumps({"manifests": [{"platform": {"os": "linux", "architecture": x}} for x in s["published"][a[-1]]]}))
    out("", 1, "no such manifest: " + a[-1])
if a[:1] == ["run"]:
    out(json.dumps({"free": int(s.get("free", 200e9)), "mtime": 5049129600 if s.get("dates", True) else 2147483647,
                    "rgym": s.get("core_rgym")}))
out("", 1, "stand-in: unexpected " + " ".join(a))
'''

KEYS = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY")


@pytest.fixture
def machine(tmp_path, monkeypatch):
    """A stand-in docker first on PATH, an empty current folder (no .env), no provider key set, a data root in
    tmp_path. Returns a function that writes the stand-in's answers and runs `rgym doctor`."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "docker").write_text(f"#!{sys.executable}\n{STAND_IN}")
    (bindir / "docker").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("STAND_IN_DOCKER", str(tmp_path / "docker.json"))
    monkeypatch.setenv("RGYM_DATA_ROOT", str(tmp_path / "data"))
    for k in ("DOCKER_BUILDKIT", "DOCKER_HOST", "DOCKER_CONTEXT"):
        monkeypatch.delenv(k, raising=False)
    for k in KEYS:
        monkeypatch.delenv(k, raising=False)
        monkeypatch.setenv("RGYM_UPSTREAM_" + k, "")     # empty is unset; what .env adds goes with the test
    monkeypatch.setattr(dotenv, "_file", {})
    monkeypatch.setattr(dotenv, "_copied", set())
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)

    def run(capsys, *flags, **answers):
        (tmp_path / "docker.json").write_text(json.dumps({"engine": "29.1.0", "compose": "5.8.1", **answers}))
        log = tmp_path / "docker.json.log"
        log.unlink(missing_ok=True)
        code = cli.main(["doctor", *flags])
        calls = [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []
        return code, capsys.readouterr().out, calls
    return run


def _lines(out):
    return {line.split(None, 1)[1]: line.split(None, 1)[0] for line in out.splitlines()}


def test_a_ready_machine_passes_and_names_keys_but_never_their_values(machine, capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("OPENAI_API_KEY", "never-printed-7c1d")
    # a key of rgym's own in .env: load() copies it into the environment, and it is still reported as the file's
    (tmp_path / "work" / ".env").write_text("RGYM_UPSTREAM_ANTHROPIC_API_KEY=never-printed-9e2a\n")
    code, out, calls = machine(capsys, images=["rgym-core:dev", "rgym-agent-base:dev", "rgym-agent-codex:dev"])
    assert code == 0
    levels = [line.split()[0] for line in out.splitlines()]
    assert set(levels) <= {"ok", "warn"} and len(levels) >= 15
    got = _lines(out)
    assert got["Docker Engine 29.1.0 (28 or later)"] == "ok"
    assert got["Docker runs on this machine (unix:///var/run/docker.sock, docker context default)"] == "ok"
    assert got["OPENAI_API_KEY is set"] == "ok"
    assert got["ANTHROPIC_API_KEY is set as RGYM_UPSTREAM_ANTHROPIC_API_KEY in .env"] == "ok"
    assert "never-printed-9e2a" not in out
    assert got["file dates past 2126 are kept on Docker's volumes"] == "ok"
    assert got["core image rgym-core:dev is on this machine"] == "ok"
    assert "never-printed-7c1d" not in out
    # the throw-away container: no network, never a pull, removed with its volume
    run = next(c for c in calls if c[0] == "run")
    assert run[:7] == ["run", "--rm", "--pull", "never", "--network", "none", "--mount"]
    assert not any(c[0] in ("pull", "build", "rmi") for c in calls)
    code, text, _ = machine(capsys, "--json", images=["rgym-core:dev"])
    doc = json.loads(text)
    assert code == 0 and doc["failed"] == 0 and "never-printed-7c1d" not in text
    assert {"engine", "buildkit", "compose", "architecture", "data-root", "key:OPENAI_API_KEY",
            "image:core"} <= {c["check"] for c in doc["checks"]}


def test_each_requirement_that_is_not_met_is_a_fail_line_and_exit_1(machine, capsys, monkeypatch, tmp_path):
    (tmp_path / "data-is-a-file").write_text("")
    monkeypatch.setenv("RGYM_DATA_ROOT", str(tmp_path / "data-is-a-file"))
    monkeypatch.setenv("DOCKER_HOST", "ssh://builder@remote.example")
    code, out, _ = machine(capsys, engine="27.5.1", compose=None, buildx=False, arch="riscv64", dates=False,
                           images=["rgym-core:dev"])
    assert code == 1
    failed = [line for line in out.splitlines() if line.startswith("FAIL")]
    assert len(failed) == 7, out
    for said in ("Docker Engine 27.5.1: rgym needs 28 or later", "'buildx' is not a docker command", "Compose plugin",
                 "architecture riscv64", "is not a folder", "does not keep file dates past 2126",
                 "Docker runs on another machine (ssh://remote.example, DOCKER_HOST)"):
        assert any(said in line for line in failed), said
    assert "builder@" not in out and "docker --help" not in out      # no user name; the plugin error's own line
    monkeypatch.setenv("DOCKER_HOST", "tcp://127.0.0.1:2375")
    monkeypatch.setenv("RGYM_DATA_ROOT", str(tmp_path / "data"))
    code, out, _ = machine(capsys, compose="2.24.6", images=["rgym-core:dev"])
    failed = [line for line in out.splitlines() if line.startswith("FAIL")]
    assert code == 1 and len(failed) == 1 and "Compose plugin 2.24.6: rgym needs 2.33.1 or later" in failed[0], out


def test_docker_not_answering_fails_once_and_asks_nothing_more_of_it(machine, capsys, monkeypatch, tmp_path):
    code, out, calls = machine(capsys, engine=None)
    assert code == 1
    assert "FAIL  Docker is not reachable: Cannot connect to the Docker daemon" in out
    assert "warn  images: not checked: Docker is not reachable" in out
    assert not any(c[0] in ("image", "run", "manifest", "info", "context") for c in calls)
    # no docker command at all: one FAIL line, and the plugins are not checked
    (tmp_path / "empty").mkdir()
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    code, out, _ = machine(capsys)
    failed = [line for line in out.splitlines() if line.startswith("FAIL")]
    assert code == 1 and failed == ["FAIL  Docker is not reachable: there is no docker command on PATH"], out


def test_no_line_names_the_user_of_an_ssh_docker_host(machine, capsys, monkeypatch):
    # what Docker prints when an ssh:// endpoint does not answer: the command it ran and ssh's own message. The login
    # is a name no real path holds: the data root line prints tmp_path, which is /tmp/pytest-of-<the login>/...
    user = "rgym-test-login"
    monkeypatch.setenv("DOCKER_HOST", f"ssh://{user}@10.255.255.1")
    said = (f'error during connect: Get "http://docker.example/v1.51/version": command [ssh -l {user} -o '
            'ConnectTimeout=30 -T -- 10.255.255.1 docker system dial-stdio] has exited with exit status 255, make sure '
            f'the URL is valid: stderr={user}@10.255.255.1: Permission denied (publickey).')
    for flags in ((), ("--json",)):
        code, out, _ = machine(capsys, *flags, engine=None, engine_err=said)
        assert code == 1 and user not in out and "exit status 255" in out and "10.255.255.1" in out, out
    assert "bob" not in doctor.redact("command [ssh -o user=bob -- host docker system dial-stdio] has exited")


def test_no_line_names_the_user_whose_home_folder_dockers_error_quotes(machine, capsys, monkeypatch, tmp_path):
    # Docker Desktop's socket in the home folder, when Desktop is not running: written ~, as the docker-host line
    # writes it; another user's home folder keeps its place with the name written <user>
    home = tmp_path / "alice"
    monkeypatch.setenv("HOME", str(home))
    said = f"Cannot connect to the Docker daemon at unix://{home}/.docker/run/docker.sock. Is it running?"
    code, out, _ = machine(capsys, engine=None, engine_err=said)
    assert code == 1 and "alice" not in out and "unix://~/.docker/run/docker.sock" in out, out
    other = tmp_path / "home" / "bob"
    assert doctor.redact(f"open {other}/.docker/config.json: denied") == \
        f"open {tmp_path}/home/<user>/.docker/config.json: denied"


def _check(text, check):
    return next(c for c in json.loads(text)["checks"] if c["check"] == check)


def test_images_of_a_release_are_looked_up_at_its_tag_and_an_untagged_install_builds_them(machine, capsys,
                                                                                          monkeypatch):
    monkeypatch.setattr(roots, "version", lambda: "0.1.0")
    core = "ghcr.io/saharalabsai/rgym-core:0.1.0"
    code, text, calls = machine(capsys, "--json", published={core: ["arm64", "amd64"]})
    assert code == 0
    # published, but a run uses the local tag and nothing pulls the published image: a warn with the build
    got = _check(text, "image:core")
    assert got["level"] == "warn" and core in got["fact"] and "rgym build" in got["fact"]
    got = _check(text, "image:agent-base")
    assert got["level"] == "warn" and "is not published" in got["fact"]
    # the published image alone on this machine is not the image a run uses, and no container is started of it
    code, text, calls = machine(capsys, "--json", images=[core], published={core: ["arm64", "amd64"]})
    assert _check(text, "image:core")["level"] == "warn" and not any(c[0] == "run" for c in calls)
    # a core image built by another rgym version
    code, text, _ = machine(capsys, "--json", images=["rgym-core:dev"], core_rgym="0.0.9")
    got = _check(text, "image:core")
    assert got["level"] == "warn" and "0.0.9" in got["fact"] and "rgym build --only core" in got["fact"]
    monkeypatch.setattr(roots, "version", lambda: "0.1.1.dev0")
    code, out, calls = machine(capsys, published={core: ["arm64", "amd64"]})
    assert "rgym 0.1.1.dev0 is an untagged install, which has no published images and builds them locally" in out
    assert not any(c[0] == "manifest" for c in calls)


def test_the_hf_extra_is_asked_for_only_when_a_registry_names_a_hugging_face_remote(machine, capsys, monkeypatch):
    entries = {"acme-prices-v1": {"remotes": ["hf://datasets/acme/prices@" + "0" * 40 + "/v1"]}}
    monkeypatch.setattr(registry, "merged", lambda beside=None: entries)
    real = metadata.version

    def no_hub(name):
        if name.replace("-", "_") == "huggingface_hub":
            raise metadata.PackageNotFoundError(name)
        return real(name)
    monkeypatch.setattr(doctor.metadata, "version", no_hub)
    monkeypatch.setattr(roots, "version", lambda: "0.1.0")
    _, out, _ = machine(capsys)
    assert ('warn  1 registry entry names a Hugging Face remote, and huggingface_hub 1.2 or later is not installed: '
            'install rgym with the hf extra, pip install "rgym[hf] @ git+https://github.com/SaharaLabsAI/ReLiveGym@v0.1.0"'
            ) in out
    # an untagged install keeps its rgym: only the package is advised
    monkeypatch.setattr(roots, "version", lambda: "0.1.1.dev0")
    _, out, _ = machine(capsys)
    assert 'pip install "huggingface_hub>=1.2"' in out
    assert "rgym[hf]" not in out
    monkeypatch.setattr(registry, "merged", lambda beside=None: {})
    _, out, _ = machine(capsys)
    assert "ok    the hf extra is not needed" in out
