"""`rgym doctor`: what this machine has of what rgym needs, one line per check.

    checks()            -> iterator of Check     every check, in the order below, each as soon as it is known
    line(check)         -> str                   `ok    <fact>`, `warn  <fact>` or `FAIL  <fact>`
    main(as_json, out)  -> exit code             prints the lines, or one JSON object; 1 when a check is FAIL

A FAIL is something no run can do without: Docker Engine 28 or later (the internal networks use a gateway mode added
in 28) on this machine (the runner reaches each run's clock on a loopback port and mounts folders of this machine),
BuildKit (the builds use named build contexts), the Compose plugin at COMPOSE_MIN or later, an architecture rgym has
images and a time library for (arm64, amd64), a data root rgym can write, a file system for Docker's volumes that
keeps file dates past 2126 (the time library stores the times a program sets about a hundred years ahead), and free
disk: under 5 GB where images go, under 1 GB where data goes.
A warn is something a later step may need: an image that is not here yet or was built by another rgym version, a
key that is not set, disk or memory that may be short, a fact that could not be measured.

The checks, in order:

    engine          `docker version`: the server's version
    docker-host     where the docker command sends its requests: $DOCKER_HOST, else the endpoint of the current
                    docker context. A unix socket, a named pipe or a loopback address is this machine
    buildkit        `docker buildx version`, and DOCKER_BUILDKIT not set to 0
    compose         `docker compose version`, at COMPOSE_MIN or later
    architecture    Docker's (`docker info`), else this machine's
    memory          the memory of Docker's machine (`docker info`): on macOS a virtual machine of its own
    disk-images     free disk where Docker keeps images: measured from inside a container of the core image when it is
                    here, else at Docker's data root when that folder is on this machine
    data-root       $RGYM_DATA_ROOT or ~/.cache/rgym/data: a folder rgym can write, or can create
    disk-data       free disk at the data root
    file-dates      one throw-away container of the core image, no network, with an anonymous volume: a file's time
                    set to 2130-01-01 and read back. Needs the core image; a warn without it
    key:<NAME>      each packaged provider's key variable, by name: set (and where) or not; never its value
    hf-extra        when a data registry rgym finds names a Hugging Face remote: whether huggingface_hub is installed
    image:core, image:agent-base
                    on this machine under the local tag (for the core image, the rgym version inside it is read in
                    the same throw-away container and compared with this command's); else, for an install of a
                    release version, whether the registry publishes it at that version for this architecture
                    (`docker manifest inspect`); an untagged install (a development or local version) has no
                    published images
    image:<harness> each built-in harness's image: on this machine, or the command that builds it

A release is a git tag `v<version>`, and its images are published as `<REGISTRY>/<local name>:<version>`
(`ghcr.io/saharalabsai/rgym-core:0.1.0`). A version with a development or local part (`0.1.1.dev0`,
`0.1.0+g1a2b3c`) is an install from an untagged commit. This version of rgym pulls no image: a run uses the local
tags only and builds the core and agent base images it lacks, so a published image is reported as a warn with the
command that builds it.

Nothing here pulls, builds or removes an image; the one container it starts is the throw-away one above, removed
with its volume. Nothing is sent anywhere but to Docker and, through `docker manifest inspect`, to the registry.
No line names a user: a path in the home folder is shown with `~`, an ssh:// endpoint without its user, and in
Docker's own error text, which a line may quote, the home folder is written `~` and each other user name <user>.
"""
from __future__ import annotations

import concurrent.futures
import ipaddress
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from dataclasses import asdict, dataclass
from importlib import metadata
from pathlib import Path
from typing import Iterator, TextIO
from urllib.parse import urlsplit

import yaml

from rgym import roots
from rgym.driver import dotenv, images

REGISTRY = "ghcr.io/saharalabsai"            # where the images of a release are published
GIT_URL = "https://github.com/SaharaLabsAI/ReLiveGym"   # rgym is installed from git, at a release's tag
ENGINE_MIN = 28
# The compose files rgym writes set a network's gw_priority, which Compose accepts from 2.33.1 on
COMPOSE_MIN = (2, 33, 1)
LOCAL_SCHEMES = ("unix", "npipe")   # a docker endpoint on this machine whatever its address
ARCHES = {"aarch64": "arm64", "arm64": "arm64", "x86_64": "amd64", "amd64": "amd64"}
GB = 1e9
DISK_IMAGES_FAIL_GB = 5             # below this, the core and the agent base image alone do not fit
DISK_IMAGES_GB = 35                 # every image built here, Codex from source included, with its build cache
DISK_DATA_FAIL_GB = 1
DISK_DATA_GB = 10                   # a task's data can be several GB
MEMORY_GB = 7.5                     # Codex's source build was measured on a machine of 8 GB (it reports about 7.7)
DATE_PROBE = 5049129600             # 2130-01-01T00:00:00Z
ASK_S = 20                          # how long Docker gets for a question
REGISTRY_S = 30                     # how long the registry gets to answer `docker manifest inspect`
PROBE_S = 120                       # the throw-away container
NOT_ASKED = "not checked: Docker is not reachable"
# What the registry says of an image it does not publish, or does not publish publicly
NOT_PUBLISHED = re.compile(r"no such manifest|manifest unknown|not found|unauthorized|denied", re.I)
# User names in what Docker says, which a line never repeats: Docker quotes the ssh command it ran for an ssh://
# endpoint (`ssh -l <user> …`) and ssh's own message (`<user>@host: Permission denied`); an address may carry a user
# (`ssh://<user>@host`, `tcp://<user>:<password>@host`). An image digest (`name@sha256:…`) is not a user name. A
# path in a home folder names its user as well: Docker Desktop's socket (`unix:///Users/<user>/.docker/run/docker.sock`)
# when Desktop is not running, a config file Docker cannot read.
RE_URL_USER = re.compile(r"\b([a-z][a-z0-9+.-]*://)[^@\s/]+@", re.I)
RE_SSH_USER = re.compile(r"(\bssh\b[^\]\n]*?\s(?:-l\s*|-o\s*(?i:user)=))([^\s\]]+)")
RE_HOME_USER = re.compile(r"([/\\](?:Users|home)[/\\])([^/\\\s\"':]+)")
RE_USER_AT = re.compile(r"(?<![\w.@/+<-])[\w.+-]+@(?!sha\d+:)(?=[\w\[])")
USER = "<user>"


@dataclass(frozen=True)
class Check:
    check: str          # a stable id (`engine`, `key:OPENAI_API_KEY`, `image:core`): the key of --json
    level: str          # ok | warn | FAIL
    fact: str


def line(c: Check) -> str:
    return f"{c.level:<5} {c.fact}"


def _ask(*args: str, timeout: float = ASK_S) -> subprocess.CompletedProcess | None:
    """`docker ARGS`; None when there is no docker command or it gave no answer in time."""
    try:
        return subprocess.run(["docker", *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _out(r: subprocess.CompletedProcess | None) -> str | None:
    return r.stdout.decode("utf-8", "replace").strip() if r is not None and r.returncode == 0 else None


def redact(text: str) -> str:
    """`text` with the home folder written `~`, as _home writes it, and each other user name written <user>
    (RE_HOME_USER, RE_URL_USER, RE_SSH_USER, RE_USER_AT)."""
    try:
        home = str(Path.home())
    except RuntimeError:                 # no HOME and no entry for this user
        home = ""
    if len(home) > 1:
        text = re.sub(re.escape(home) + r"(?![\w.-])", "~", text)
    text = RE_HOME_USER.sub(lambda m: f"{m.group(1)}{USER}", text)
    text = RE_URL_USER.sub(lambda m: f"{m.group(1)}{USER}@", text)
    text = RE_SSH_USER.sub(lambda m: f"{m.group(1)}{USER}", text)
    return RE_USER_AT.sub(f"{USER}@", text)


def _err(r: subprocess.CompletedProcess | None, what: str, first: bool = False) -> str:
    """A line of what `docker` said on its standard error, with no user name: the last, which names the cause of a
    daemon error, or with `first` the first, since a missing plugin's message is followed by Docker's general help
    hint."""
    if r is None:
        return f"{what} gave no answer"
    said = [s.strip() for s in r.stderr.decode("utf-8", "replace").splitlines() if s.strip()]
    return redact(said[0] if first else said[-1]) if said else f"{what} exited {r.returncode}"


def _numbers(version: str) -> tuple[int, ...] | None:
    m = re.match(r"\s*v?(\d+)\.(\d+)(?:\.(\d+))?", version)
    return tuple(int(x or 0) for x in m.groups()) if m else None


def _gb(n: float) -> str:
    return f"{n / GB:.0f} GB" if n >= 10 * GB else f"{n / GB:.1f} GB"


def _home(p: Path) -> str:
    """`p` with the home folder written `~`."""
    try:
        return "~/" + p.relative_to(Path.home()).as_posix()
    except ValueError:
        return str(p)


def _major(version: str) -> int | None:
    m = re.match(r"\s*v?(\d+)\.", version)
    return int(m.group(1)) if m else None


def is_release(version: str | None) -> bool:
    """Whether `version` is a release's (`0.1.0`, `1.2.0rc1`): no development part, no local part."""
    return bool(version) and ".dev" not in version and "+" not in version and bool(re.match(r"\d", version))


def published(tag: str, version: str) -> str:
    """The published name of the local image `tag` (`rgym-core:dev`) for the release `version`."""
    return f"{REGISTRY}/{tag.split(':', 1)[0]}:{version}"


def _disk(free: float, fact: str, check: str, fail_gb: float, enough_gb: float, why: str) -> Check:
    if free < fail_gb * GB:
        return Check(check, "FAIL", f"{fact}: under {fail_gb} GB")
    if free < enough_gb * GB:
        return Check(check, "warn", f"{fact} ({why})")
    return Check(check, "ok", fact)


def _existing(p: Path) -> Path:
    """`p` or its nearest folder that exists."""
    while not p.exists() and p.parent != p:
        p = p.parent
    return p


# ------------------------------------------------------------------------------------------------------- Docker

def _engine() -> tuple[Check, bool, bool]:
    """The engine line, whether Docker answered, and whether there is a docker command at all."""
    r = _ask("version", "--format", "{{.Server.Version}}")
    if r is None and shutil.which("docker") is None:
        return Check("engine", "FAIL", images.NO_DOCKER), False, False
    version = _out(r)
    if not version:
        return Check("engine", "FAIL", "Docker is not reachable: " + _err(r, "docker version")), False, True
    major = _major(version)
    if major is None or major < ENGINE_MIN:
        return Check("engine", "FAIL", f"Docker Engine {version}: rgym needs {ENGINE_MIN} or later (its internal "
                                       f"networks use a gateway mode added in {ENGINE_MIN})"), True, True
    return Check("engine", "ok", f"Docker Engine {version} ({ENGINE_MIN} or later)"), True, True


def _endpoint(endpoint: str) -> tuple[bool, str]:
    """Whether a docker endpoint (`unix:///var/run/docker.sock`, `tcp://10.0.0.5:2376`, `ssh://user@host`) is a
    Docker Engine on this machine, and the endpoint as a line shows it: a socket in the home folder under `~`, and
    an ssh:// one without its user name."""
    parts = urlsplit(endpoint)
    if parts.scheme == "unix" and parts.path:
        return True, "unix://" + _home(Path(parts.path))
    if parts.scheme in LOCAL_SCHEMES or not parts.hostname:
        return parts.scheme in LOCAL_SCHEMES, endpoint
    host = parts.hostname
    shown = f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}{parts.path}"
    if host == "localhost":
        return True, shown
    try:
        return ipaddress.ip_address(host).is_loopback, shown
    except ValueError:
        return False, shown


def _docker_host(docker_up: bool) -> Check | None:
    """Where the docker command sends its requests, from $DOCKER_HOST or else the current context; None when
    neither says (the context is asked only while Docker answers)."""
    endpoint, whose = os.environ.get("DOCKER_HOST", "").strip(), "DOCKER_HOST"
    if not endpoint and docker_up:
        said = (_out(_ask("context", "inspect", "--format", "{{.Name}}\t{{.Endpoints.docker.Host}}")) or "").split("\t")
        if len(said) == 2 and said[1].strip():
            endpoint, whose = said[1].strip(), f"docker context {redact(said[0].strip())}"
    if not endpoint:
        return Check("docker-host", "warn", "where Docker runs: the docker context does not say") if docker_up \
            else None
    here, shown = _endpoint(endpoint)
    if here:
        return Check("docker-host", "ok", f"Docker runs on this machine ({shown}, {whose})")
    return Check("docker-host", "FAIL", f"Docker runs on another machine ({shown}, {whose}): run rgym on the Docker "
                                        "host itself; the runner reaches each run's clock on a loopback port and "
                                        "mounts folders of this machine into the containers")


def _no_cli(check: str, what: str) -> Check:
    return Check(check, "warn", f"{what}: not checked (there is no docker command)")


def _buildkit(have_cli: bool) -> Check:
    if os.environ.get("DOCKER_BUILDKIT", "").strip() == "0":
        return Check("buildkit", "FAIL", "BuildKit is switched off (DOCKER_BUILDKIT=0); rgym's builds need it")
    if not have_cli:
        return _no_cli("buildkit", "BuildKit")
    r = _ask("buildx", "version")
    said = _out(r)
    if said is None:
        return Check("buildkit", "FAIL", "BuildKit: the buildx plugin does not answer ("
                     + _err(r, "docker buildx", first=True)
                     + "); rgym's builds need it (on Linux, Docker's package docker-buildx-plugin)")
    m = re.search(r"\bv?(\d+\.\d+[\w.+-]*)", said)
    return Check("buildkit", "ok", "BuildKit" + (f" (buildx {m.group(1)})" if m else ""))


def _compose(have_cli: bool) -> Check:
    if not have_cli:
        return _no_cli("compose", "the Compose plugin")
    r = _ask("compose", "version", "--short")
    said = _out(r)
    if said is None:
        return Check("compose", "FAIL", "the Compose plugin does not answer (" + _err(r, "docker compose", first=True)
                     + "); rgym starts each run's containers with it (on Linux, Docker's package "
                       "docker-compose-plugin)")
    version, need = said.lstrip("v"), ".".join(map(str, COMPOSE_MIN))
    have = _numbers(version)
    if have is None:
        return Check("compose", "warn", f"Compose plugin {version}: its version does not read; rgym needs {need} "
                                        "or later")
    if have < COMPOSE_MIN:
        return Check("compose", "FAIL", f"Compose plugin {version}: rgym needs {need} or later (the compose files "
                                        "it writes set a network's gw_priority)")
    return Check("compose", "ok", f"Compose plugin {version} ({need} or later)")


def _info() -> dict:
    r = _ask("info", "--format", "{{json .}}")
    try:
        got = json.loads(_out(r) or "{}")
    except ValueError:
        return {}
    return got if isinstance(got, dict) else {}


def _architecture(info: dict, docker_up: bool) -> tuple[Check, str | None]:
    if docker_up and info.get("Architecture"):
        raw, whose = str(info["Architecture"]), "Docker's machine"
    else:
        raw, whose = platform.machine(), "this machine" + ("" if docker_up else "; Docker was not asked")
    arch = ARCHES.get(raw.lower())
    if arch is None:
        return Check("architecture", "FAIL", f"architecture {raw} ({whose}): rgym runs on arm64 and amd64"), None
    return Check("architecture", "ok", f"architecture {arch} ({whose})"), arch


def _memory(info: dict, docker_up: bool) -> Check:
    total = info.get("MemTotal") if docker_up else None
    if not isinstance(total, (int, float)) or total <= 0:
        return Check("memory", "warn", "memory of Docker's machine: " + (NOT_ASKED if not docker_up else "not stated"))
    fact = f"memory of Docker's machine {_gb(total)}"
    if total < MEMORY_GB * GB:
        return Check("memory", "warn", f"{fact} (building Codex from source needs about 8 GB)")
    return Check("memory", "ok", fact)


def _probe(core: str) -> dict | None:
    """One throw-away container of `core`, no network, an anonymous volume at /probe (removed with it): the free
    bytes of the container's file system, which is where Docker keeps images, a file time set past 2126 and read
    back, and the version of the rgym package installed in the image (None when it has none). None when the
    container did not run."""
    code = ("import json, os, shutil\n"
            "from importlib import metadata\n"
            "try:\n    v = metadata.version('rgym')\nexcept metadata.PackageNotFoundError:\n    v = None\n"
            f"p = '/probe/t'; open(p, 'w').close(); os.utime(p, ({DATE_PROBE}, {DATE_PROBE}))\n"
            "print(json.dumps({'free': shutil.disk_usage('/').free, 'mtime': int(os.stat(p).st_mtime), 'rgym': v}))")
    r = _ask("run", "--rm", "--pull", "never", "--network", "none", "--mount", "type=volume,target=/probe",
             "--entrypoint", "python3", core, "-c", code, timeout=PROBE_S)
    try:
        got = json.loads((_out(r) or "").splitlines()[-1])
    except (ValueError, IndexError):
        return None
    return got if isinstance(got, dict) else None


def _disk_images(info: dict, docker_up: bool, probe: dict | None) -> Check:
    if probe is not None and isinstance(probe.get("free"), int):
        free, where = probe["free"], "Docker's machine"
    else:
        root = info.get("DockerRootDir") if docker_up else None
        desktop = "desktop" in str(info.get("OperatingSystem", "")).lower()
        if not root or desktop or not Path(root).is_dir():
            why = NOT_ASKED if not docker_up else ("Docker keeps them inside its own machine; measured once the core "
                                                   "image is here")
            return Check("disk-images", "warn", f"free disk for images: not measured ({why})")
        free, where = shutil.disk_usage(root).free, root
    return _disk(free, f"free disk for images {_gb(free)} ({where})", "disk-images", DISK_IMAGES_FAIL_GB, DISK_IMAGES_GB,
                 f"building every image here, Codex from source included, takes about {DISK_IMAGES_GB} GB")


def _file_dates(docker_up: bool, core: str | None, probe: dict | None) -> Check:
    if not docker_up:
        return Check("file-dates", "warn", f"file dates past 2126: {NOT_ASKED}")
    if core is None:
        return Check("file-dates", "warn", "file dates past 2126: not checked (needs the core image: rgym build)")
    if probe is None or not isinstance(probe.get("mtime"), int):
        return Check("file-dates", "warn", f"file dates past 2126: not checked (a container of {core} did not run)")
    if probe["mtime"] != DATE_PROBE:
        return Check("file-dates", "FAIL", "the file system of Docker's volumes does not keep file dates past 2126 "
                                           "(a time set to 2130-01-01 read back otherwise): the time library stores "
                                           "the file times a program sets about a hundred years ahead")
    return Check("file-dates", "ok", "file dates past 2126 are kept on Docker's volumes")


# ----------------------------------------------------------------------------------------------------- this host

def _data_root() -> tuple[Check, Path]:
    from rgym.driver import artifacts
    root = artifacts.data_root()
    named = f"{artifacts.ROOT_VAR}" if os.environ.get(artifacts.ROOT_VAR) else f"the default; {artifacts.ROOT_VAR} moves it"
    here = _existing(root)
    shown = _home(root)
    if root.exists() and not root.is_dir():
        return Check("data-root", "FAIL", f"data root {shown} ({named}) is not a folder"), here
    if not (here.is_dir() and os.access(here, os.W_OK | os.X_OK)):
        return Check("data-root", "FAIL", f"data root {shown} ({named}): this user cannot write "
                                          f"{'there' if here == root else _home(here)}"), here
    return Check("data-root", "ok", f"data root {shown} ({named})" + ("" if root.exists() else
                                                                       ", made at the first fetch")), here


def _disk_data(here: Path) -> Check:
    try:
        free = shutil.disk_usage(here).free
    except OSError as e:
        return Check("disk-data", "warn", f"free disk for data: not measured ({e})")
    return _disk(free, f"free disk for data {_gb(free)} ({_home(here)})", "disk-data", DISK_DATA_FAIL_GB, DISK_DATA_GB,
                 "a task's data can be several GB")


def _keys() -> Iterator[Check]:
    from rgym.config import providers
    for name in providers.packaged():
        try:
            raw = yaml.safe_load((providers.PRESETS / f"{name}.yaml").read_text(encoding="utf-8")) or {}
            var = raw["key"]["env"]
        except (OSError, yaml.YAMLError, KeyError, TypeError):
            continue
        found = dotenv.where(var)
        if found is None:
            yield Check(f"key:{var}", "warn", f"{var} is not set (a run on {name} needs it)")
        else:
            yield Check(f"key:{var}", "ok", f"{var} is set{'' if found == 'in the shell' else ' ' + found}")


def _hf_extra(version: str | None) -> Check:
    from rgym.driver import registry, remotes
    try:
        entries = registry.merged()
    except (registry.RegistryError, OSError, ValueError) as e:
        return Check("hf-extra", "warn", f"data registry: {' '.join(str(e).split())}")
    hub = sorted(n for n, e in entries.items()
                 if any(isinstance(u, str) and u.startswith("hf://") for u in e.get("remotes") or []))
    if not hub:
        return Check("hf-extra", "ok", "the hf extra is not needed: no data registry here names a Hugging Face remote")
    named = f"{len(hub)} registry {'entry names' if len(hub) == 1 else 'entries name'} a Hugging Face remote"
    try:
        have = metadata.version("huggingface_hub")
    except metadata.PackageNotFoundError:
        have = None
    if have is None or remotes._version_tuple(have) < remotes.HUB_MIN:
        need = ".".join(str(x) for x in remotes.HUB_MIN)
        # An untagged install (a checkout, or a commit's) keeps its rgym: only the package goes in beside it
        how = (f'install rgym with the hf extra, pip install "rgym[hf] @ git+{GIT_URL}@v{version}"'
               if is_release(version) else f'pip install "huggingface_hub>={need}"')
        return Check("hf-extra", "warn", f"{named}, and huggingface_hub {need} or later is not installed"
                                         + (f" ({have} is)" if have else "") + ": " + how)
    token = remotes.token_var()
    tok = f"{token} is set" if dotenv.where(token) else f"{token} is not set (public data needs none)"
    with_hub = f"{len(hub)} registry {'entry' if len(hub) == 1 else 'entries'} with a Hugging Face remote"
    return Check("hf-extra", "ok", f"huggingface_hub {have} (the hf extra), for the {with_hub}; {tok}")


# ------------------------------------------------------------------------------------------------------- images

def _here(*refs: str) -> str | None:
    """The first of `refs` that is in the local image store."""
    for ref in refs:
        r = _ask("image", "inspect", "--format", "{{.Id}}", ref)
        if r is not None and r.returncode == 0:
            return ref
    return None


def _registry(ref: str) -> tuple[str, list[str]]:
    """What the registry says of `ref`: ("published", [architectures]), ("absent", []) or ("silent", [reason])."""
    r = _ask("manifest", "inspect", ref, timeout=REGISTRY_S)
    if r is None or r.returncode != 0:
        said = _err(r, "the registry")
        return ("absent", []) if r is not None and NOT_PUBLISHED.search(said) else ("silent", [said])
    try:
        doc = json.loads(r.stdout.decode("utf-8", "replace"))
    except ValueError:
        return "published", []
    arches = sorted({ARCHES.get(str(m.get("platform", {}).get("architecture")), str(m["platform"]["architecture"]))
                     for m in doc.get("manifests") or [] if isinstance(m, dict) and isinstance(m.get("platform"), dict)
                     and m["platform"].get("os") == "linux" and m["platform"].get("architecture")})
    return "published", arches


BUILDS_HERE = "rgym build builds it here, as does the question before a run"


def _fixed_images(version: str | None, arch: str | None, found: dict[str, str | None],
                  core_holds: str | None) -> Iterator[Check]:
    """The core and the agent base image: here, published for this version, or to be built here. `core_holds`: the
    rgym version inside the core image, as the probe read it (None when not read)."""
    fixed = [(b.key, b.tag) for b in images.FIXED]
    names = {"core": "core image", "agent-base": "agent base image"}
    release = is_release(version)
    asked: dict[str, tuple[str, list[str]]] = {}
    missing = [key for key, _ in fixed if found[key] is None]
    if release and missing:
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(missing)) as pool:
            jobs = {key: pool.submit(_registry, published(tag, version)) for key, tag in fixed if key in missing}
            asked = {key: job.result() for key, job in jobs.items()}
    for key, tag in fixed:
        name, ref = names.get(key, key), found[key]
        if ref is not None and key == "core" and core_holds and version and core_holds != version:
            yield Check(f"image:{key}", "warn", f"{name} {ref} is on this machine but holds rgym {core_holds}, and "
                                                f"this command is rgym {version}: rgym build --only core")
            continue
        if ref is not None:
            yield Check(f"image:{key}", "ok", f"{name} {ref} is on this machine")
            continue
        if not release:
            yield Check(f"image:{key}", "warn", f"{name} {tag} is not on this machine: rgym {version or '(not installed)'} "
                                                "is an untagged install, which has no published images and builds "
                                                "them locally (rgym build, or the question before a run)")
            continue
        pub = published(tag, version)
        state, said = asked[key]
        if state == "published" and (not said or arch is None or arch in said):
            # A run looks for the local tag only: nothing in this version pulls the published image
            yield Check(f"image:{key}", "warn", f"{name} {tag} is not on this machine; {pub} is published"
                                                + (f" for {' and '.join(said)}" if said else "")
                                                + f", but this rgym pulls no image: {BUILDS_HERE}")
        elif state == "published":
            yield Check(f"image:{key}", "warn", f"{name} {tag} is not on this machine; {pub} is published for "
                                                f"{' and '.join(said)} only, not {arch}: {BUILDS_HERE}")
        elif state == "absent":
            yield Check(f"image:{key}", "warn", f"{name} {tag} is not on this machine, and {pub} is not published: "
                                                f"{BUILDS_HERE}")
        else:
            yield Check(f"image:{key}", "warn", f"{name} {tag} is not on this machine, and the registry did not "
                                                f"answer for {pub} ({said[0]}): {BUILDS_HERE}")


def _harness_images() -> Iterator[Check]:
    from rgym import harness as profiles
    for name in images.cli_names():
        build = images.cli_build(name)
        if _here(build.tag):
            yield Check(f"image:{name}", "ok", f"{name} image {build.tag} is on this machine")
            continue
        slow = (" (compiled from source: about 20 to 50 minutes)" if getattr(profiles.get(name), "BUILD_NEEDS", ())
                else "")
        yield Check(f"image:{name}", "warn", f"{name} image {build.tag} is not on this machine: "
                                             f"rgym build --harness {name}{slow}")


# ----------------------------------------------------------------------------------------------------------- all

def checks() -> Iterator[Check]:
    """Every check, in the order of the module's docstring."""
    version = roots.version()
    engine, docker_up, have_cli = _engine()
    yield engine
    host = _docker_host(docker_up)
    if host is not None:
        yield host
    yield _buildkit(have_cli)
    yield _compose(have_cli)
    info = _info() if docker_up else {}
    arch_check, arch = _architecture(info, docker_up)
    yield arch_check
    yield _memory(info, docker_up)
    found: dict[str, str | None] = {}
    if docker_up:
        for b in images.FIXED:          # the local tag only: that is the image a run uses
            found[b.key] = _here(b.tag)
    core = found.get("core")
    probe = _probe(core) if core else None
    yield _disk_images(info, docker_up, probe)
    root_check, here = _data_root()
    yield root_check
    yield _disk_data(here)
    yield _file_dates(docker_up, core, probe)
    yield from _keys()
    yield _hf_extra(version)
    if not docker_up:
        yield Check("images", "warn", f"images: {NOT_ASKED}")
        return
    holds = probe.get("rgym") if probe is not None else None
    yield from _fixed_images(version, arch, found, holds if isinstance(holds, str) else None)
    yield from _harness_images()


def main(as_json: bool = False, out: TextIO | None = None) -> int:
    """Print every check on `out` (standard output): a line each as it is known, or with `as_json` one object
    {"rgym": version, "checks": [{"check", "level", "fact"}, …], "failed": n}. 1 when a check is FAIL."""
    out = sys.stdout if out is None else out
    done: list[Check] = []
    for c in checks():
        done.append(c)
        if not as_json:
            print(line(c), file=out, flush=True)
    failed = sum(c.level == "FAIL" for c in done)
    if as_json:
        print(json.dumps({"rgym": roots.version(), "checks": [asdict(c) for c in done], "failed": failed},
                         indent=2), file=out)
    return 1 if failed else 0
