"""Shared fixtures of the stack tests.

Opt-in:  pytest -m docker tests/integration

The tests need a running Docker daemon on linux/arm64 or linux/amd64 and the images built
beforehand (`rgym build`, `rgym build --harness codex` for test_codex.py, `rgym build
--harness opencode` for the OpenCode tests); nothing here builds an image. Every
test gets its own episode (unique id, run directory under pytest's temporary
directory), which is collected and brought down afterwards.

Fixtures
    experiment(preset, ...) -> SmokeRun a run config (a dict) of a copy of the time-smoke probe
                                        (tasks/probes/time-smoke), with the copy's task.yaml as `.task`;
                                        harness="opencode" runs OpenCode on a provider of the mock that answers
                                        openrouter.ai
    episode(experiment)     -> Episode  the task written back, create + up(); collect() + down() at teardown;
                                        also takes a plain run config with a `name` (a task's own config)
    agent_image(run)        -> str      the agent image a run config starts (its own, or its task's layer)
    artifacts(ep)           -> Path     collect() now (once) and return the artifacts directory
    stack                               the object behind the three above (runs_dir, require(image))
    kit                                 parsing helpers shared by the test files

Presets: T = sim + instant-model-call, F = sim + frozen, S = sim + scaled [1, 1], R = real.

The test directories have no __init__.py and pytest runs in importlib mode,
so test files cannot import this module; everything they share is a fixture.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SMOKE = ROOT / "tasks" / "probes" / "time-smoke"

CORE_IMAGE = "rgym-core:dev"
BASE_IMAGE = "rgym-agent-base:dev"
CODEX_IMAGE = "rgym-agent-codex:dev"
OPENCODE_IMAGE = "rgym-agent-opencode:dev"
HARNESS_IMAGES = {"codex": CODEX_IMAGE, "opencode": OPENCODE_IMAGE}     # harness -> its image (`rgym build --harness`)
UPSTREAM_KEY = "sk-upstream-test"           # the value of every provider key: the gate adds it, the mock checks none
KEY_VARIABLES = {"mock": "OPENAI_API_KEY", "mockrouter": "OPENROUTER_API_KEY"}     # provider -> its key variable
OPENCODE_MODEL = "openai/gpt-5.6-luna"      # OpenRouter's slug: what OpenCode's openrouter provider puts in `model`
# A provider of the same mock that answers openrouter.ai, which OpenCode calls: added to the task for
# harness="opencode" only. The price is the mock provider's rgym-mock price, so a call costs what a Codex call does.
MOCK_ROUTER = {
    "api": "openai", "hosts": ["openrouter.ai"], "target": "http://mockllm:8080", "base_path": "/api/v1",
    "allow": [{"method": "POST", "path": "/api/v1/chat/completions"}], "tool_types": ["function"],
    "server_header": "cloudflare", "prices": {OPENCODE_MODEL: {"input": 1.0, "cached_input": 0.1, "output": 10.0}},
}
# the time library's test image, tagged with the Docker host's architecture (shim/tests/run.sh builds it so)
SHIM_REPO = "rgym-a-shimtest"
# images no `rgym build` makes, by repository: the command that builds the tag
BUILD_HINTS = {SHIM_REPO: "docker build -f shim/tests/Dockerfile -t {tag} ."}

START_ISO = "2026-04-01T09:00:00Z"          # window.start of every sim run
END_ISO = "2026-04-01T12:00:00Z"            # start + 3 h
START = datetime(2026, 4, 1, 9, 0, 0, tzinfo=timezone.utc)

PRESETS = {
    "T": {"preset": "instant-model-call"},
    "F": {"preset": "frozen"},
    "S": {"preset": "scaled", "k": [1, 1]},
    "R": None,                               # real mode: no start, no end, the task's preset
}

_ISO = re.compile(r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)\.(\d{6})Z")


# ------------------------------------------------------------------ docker preconditions

def _docker(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True)


@pytest.fixture(scope="session")
def docker_platform() -> str:
    try:
        r = _docker("version", "--format", "{{.Server.Os}}/{{.Server.Arch}}")
    except FileNotFoundError:
        pytest.fail("the stack tests need the docker CLI on PATH")
    if r.returncode != 0:
        pytest.fail(f"the stack tests need a running Docker daemon: {r.stderr.strip()}")
    platform = r.stdout.strip()
    if platform not in ("linux/arm64", "linux/amd64"):
        # the detector's /proc readings are not meaningful under emulation
        pytest.skip(f"stack tests run on linux/arm64 and linux/amd64 only (daemon is {platform})")
    return platform


@pytest.fixture(scope="session")
def shim_image(docker_platform) -> str:
    """The time library's test image for the Docker host's architecture: rgym-a-shimtest:arm64 or :amd64."""
    return f"{SHIM_REPO}:{docker_platform.split('/', 1)[1]}"


@pytest.fixture(scope="session")
def require_image(docker_platform):
    """require_image(tag): fail with the build command when the image is not in the local store."""
    seen: dict[str, bool] = {}

    def _require(tag: str) -> None:
        if tag not in seen:
            seen[tag] = _docker("image", "inspect", tag).returncode == 0
        if not seen[tag]:
            cli = next((name for name, image in HARNESS_IMAGES.items() if image == tag), None)
            hint = BUILD_HINTS.get(tag.split(":", 1)[0])
            build = hint.format(tag=tag) if hint else (f"rgym build --harness {cli}" if cli else "rgym build")
            pytest.fail(f"image {tag} is missing; build it first with `{build}` (tests never build images)")

    return _require


# ------------------------------------------------------------------ runs

class SmokeRun(dict):
    """A run config of a copy of the time-smoke probe at `dir` (the dict itself), and the copy's task.yaml as a
    dict, `task`, which Stack.start writes back before it creates the run. `name` is the run's whole name."""

    def __init__(self, config: dict, folder: Path):
        super().__init__(config)
        self.dir = folder
        self.task = yaml.safe_load((folder / "task.yaml").read_text())

    @property
    def world(self) -> dict:
        return self.task["world"]

    @property
    def name(self) -> str:
        return self["name"]

    def write(self) -> None:
        (self.dir / "task.yaml").write_text(yaml.safe_dump(self.task, sort_keys=False))


def smoke_experiment(where: Path, preset: str = "T", *, image: str | None = None, harness: str | None = None,
                     cron: bool = False, script: str = "sleep_date.json", budget_usd: float | None = None,
                     source: str = "sim.yaml") -> SmokeRun:
    """A run of a copy of the time-smoke probe under `where`, from the task's tests/configs/<source>.

    The copy's task can vary per test (the mock's script, the world); the run config sets the mode, the window,
    the preset, the harness and the budget. Each provider takes a key (KEY_VARIABLES), as a company's does, so
    that the gate adds one and a test can look for it; the stack sets each to UPSTREAM_KEY. `harness` defaults to the harness of `image` (the user's own
    program, `command`, for the base image); `image` to the harness's image. Harness opencode adds the provider
    MOCK_ROUTER, names its slug as the model and makes the mock answer with OpenCode's tools (RGYM_MOCK_CLI); the
    task asks for no harness feature, so nothing else changes."""
    if harness is None:
        harness = next((name for name, tag in HARNESS_IMAGES.items() if tag == image), "command")
    image = image or HARNESS_IMAGES.get(harness, BASE_IMAGE)
    name = f"it-{preset.lower()}-{uuid.uuid4().hex[:10]}"
    folder = where / name / "tasks" / "probes" / "time-smoke"
    shutil.copytree(SMOKE, folder, ignore=shutil.ignore_patterns("__pycache__"))
    cfg = yaml.safe_load((SMOKE / "tests" / "configs" / source).read_text())
    run = SmokeRun({"schema": cfg.pop("schema"), "name": name, "task_path": str(folder), **cfg}, folder)
    if PRESETS[preset] is None:
        run.update(mode="real", window={"end": None})
        run.pop("clock", None)
    else:
        run.update(mode="sim", window={"start": START_ISO, "end": END_ISO}, clock=dict(PRESETS[preset]))
    # Codex runs need the Codex harness: it seeds the configuration that turns analytics, update checks and
    # hosted tools off. Without it Codex calls, unasked, a host of its vendor's that no provider lists.
    run["agent"] = {**run["agent"], "harness": harness, "image": image, "cron": cron}
    provider = "mock"
    if harness == "opencode":
        provider = "mockrouter"
        run.world["models"] = ["mock", provider]
        run.world["providers"][provider] = json.loads(json.dumps(MOCK_ROUTER))
        run.world["services"]["mockllm"]["env"].update(RGYM_MOCK_CLI="opencode", RGYM_MOCK_MODEL=OPENCODE_MODEL)
        run["agent"].update(model=OPENCODE_MODEL, effort="low")       # the firing's -m carries it
    for name, variable in KEY_VARIABLES.items():
        if name in run.world["providers"]:
            run.world["providers"][name]["key"] = {"env": variable}
    run.world["services"]["mockllm"]["files"] = {f"scripts/{script}": "/etc/rgym/script.json"}
    run["budgets"] = {provider: {"budget_usd": budget_usd if budget_usd is not None else 5.0}}
    return run


@pytest.fixture
def experiment(tmp_path):
    return lambda *a, **kw: smoke_experiment(tmp_path / "tasks", *a, **kw)


def agent_image(run: dict) -> str:
    """The agent image a run config starts: its `agent.image` when it names one (a SmokeRun does), else the image
    its task gives its harness (the task's layer, `rgym build --harness <h> --task <task>`)."""
    from rgym import manifest
    image = (run.get("agent") or {}).get("image")
    return image or manifest.load_run(dict(run), keys_required=False).agent.image


@pytest.fixture(name="agent_image")
def agent_image_fixture():
    return agent_image


# ------------------------------------------------------------------ episodes

class Stack:
    """Episodes of one test: started here, collected and brought down at teardown."""

    def __init__(self, runs_dir: Path, require_image):
        self.runs_dir = runs_dir
        self.require = require_image
        self._episodes: list = []                  # every created episode: all are brought down
        self._up: set[int] = set()                 # those whose up() succeeded: only these are collected
        self._collected: dict[int, Path] = {}

    def start(self, run: dict):
        """`run` is a SmokeRun, whose task copy is written back first, or a plain run config with a `name` (a task's
        own config, as the task tests pass it)."""
        from rgym.driver.episode import Episode      # imported late: collection works without the driver

        self.require(CORE_IMAGE)
        if isinstance(run, SmokeRun):
            run.write()
        self.require(agent_image(run))
        ep = Episode.create(run, runs_dir=self.runs_dir, overrides={"episode": run["name"]})
        self._episodes.append(ep)                  # registered before up(): a failed up() is still torn down
        ep.up()
        self._up.add(id(ep))
        return ep

    def collect(self, ep) -> Path:
        if id(ep) not in self._collected:
            self._collected[id(ep)] = ep.collect()
        return self._collected[id(ep)]

    def close(self) -> None:
        errors = []
        for ep in reversed(self._episodes):
            try:
                if id(ep) in self._up:
                    self.collect(ep)
            except Exception as e:                 # still bring the stack down
                errors.append(e)
            finally:
                ep.down(purge=True, force=True)
        if errors:
            raise errors[0]


@pytest.fixture
def stack(tmp_path, monkeypatch, require_image):
    # each provider of the smoke runs takes a key; its override variable, which wins, is set to the same value
    for variable in KEY_VARIABLES.values():
        monkeypatch.setenv(variable, UPSTREAM_KEY)
        monkeypatch.setenv(f"RGYM_UPSTREAM_{variable}", UPSTREAM_KEY)
    s = Stack(tmp_path / "runs", require_image)
    yield s
    s.close()


@pytest.fixture
def episode(stack):
    """episode(run) -> a started Episode, held by `boot` at the window's start; `run` is a SmokeRun or a plain run
    config with a `name`."""
    return stack.start


@pytest.fixture
def artifacts(stack):
    """artifacts(ep) -> runs/<episode>/artifacts, collecting now (teardown will not collect again)."""
    return stack.collect


# ------------------------------------------------------------------ helpers

class Kit:
    START = START
    START_S = int(START.timestamp())
    START_NS = START_S * 10 ** 9
    UPSTREAM_KEY = UPSTREAM_KEY
    CORE_IMAGE = CORE_IMAGE
    BASE_IMAGE = BASE_IMAGE
    CODEX_IMAGE = CODEX_IMAGE
    OPENCODE_IMAGE = OPENCODE_IMAGE
    OPENCODE_MODEL = OPENCODE_MODEL

    # `stamp S` prints "S <date -u +%s.%N>": a clock reading taken inside the container
    STAMP = 'stamp() { printf "%s " "$1"; date -u +%s.%N; }\n'

    @staticmethod
    def ns(text: str) -> int:
        """`date +%s.%N` output -> integer nanoseconds (no float rounding)."""
        m = re.fullmatch(r"(\d+)\.(\d{9})", text.strip())
        assert m, f"not a `date +%s.%N` value: {text!r}"
        return int(m[1]) * 10 ** 9 + int(m[2])

    @staticmethod
    def marks(stdout: str, name: str) -> list[str]:
        """Values of the lines `<name> <value>` in order."""
        return [line[len(name) + 1:].strip() for line in stdout.splitlines()
                if line.startswith(name + " ") or line == name]

    @classmethod
    def mark(cls, stdout: str, name: str) -> str:
        found = cls.marks(stdout, name)
        assert len(found) == 1, f"expected one {name!r} line, got {found} in:\n{stdout}"
        return found[0]

    @classmethod
    def stamp(cls, stdout: str, name: str) -> int:
        return cls.ns(cls.mark(stdout, name))

    @classmethod
    def stamps(cls, stdout: str, name: str) -> list[int]:
        return [cls.ns(v) for v in cls.marks(stdout, name)]

    @staticmethod
    def secs(a_ns: int, b_ns: int) -> float:
        return (b_ns - a_ns) / 1e9

    @staticmethod
    def iso_ns(text: str) -> int:
        """An `_iso` time (exactly six fraction digits, literal Z) -> integer nanoseconds."""
        m = _ISO.fullmatch(text.strip())
        assert m, f"not an _iso time: {text!r}"
        y, mo, d, h, mi, s, us = (int(g) for g in m.groups())
        whole = datetime(y, mo, d, h, mi, s, tzinfo=timezone.utc)
        return int(whole.timestamp()) * 10 ** 9 + us * 1000

    @classmethod
    def run(cls, ep, script: str, *, timeout_s: float = 300.0):
        """Run a bash script in `main` as `agent` -> (ExecResult, clock log of the exec).

        The log starts at the `hold exec-<n>` row and ends at `hold exit-<n>`:
        `log_seq` is read under the hold that precedes the exec."""
        s0 = ep.clock.state()["log_seq"]
        res = ep.exec(cls.STAMP + script, timeout_s=timeout_s)
        return res, ep.clock.log(since=s0)

    @staticmethod
    def rows(rows: list[dict], **want) -> list[dict]:
        """Rows whose fields include `want`."""
        return [r for r in rows if all(r.get(k) == v for k, v in want.items())]

    @staticmethod
    def mock_text(ep) -> str:
        return ep.service_file("mockllm", "/state/requests.jsonl").decode()

    @classmethod
    def mock_posts(cls, ep) -> list[dict]:
        """POST rows of the mock's request log, in order."""
        rows = [json.loads(line) for line in cls.mock_text(ep).splitlines() if line.strip()]
        return [r for r in rows if r["method"] == "POST"]

    @staticmethod
    def wall_time(output: str) -> float:
        """The `Wall time: <s> seconds` header of a Codex tool output."""
        m = re.search(r"^Wall time: ([0-9.]+) seconds", output, re.M)
        assert m, f"no Wall time header in {output!r}"
        return float(m[1])

    @staticmethod
    def epochs(output: str) -> list[int]:
        """`date +%s` values printed by the command (text after the `Output:` header)."""
        return [int(x) for x in re.findall(r"^(\d{10})\s*$", output.partition("Output:")[2], re.M)]

    @staticmethod
    def epoch_lines(text: str) -> list[int]:
        """`date +%s` values on lines of their own anywhere in `text` (a tool output with no header)."""
        return [int(x) for x in re.findall(r"^(\d{10})\s*$", text, re.M)]

    @staticmethod
    def files_containing(root: Path, needle: str) -> list[Path]:
        data = needle.encode()
        return [p for p in sorted(Path(root).rglob("*")) if p.is_file() and data in p.read_bytes()]

    @staticmethod
    def jumps_are_sound(log: list[dict]) -> list[dict]:
        """Checks every clock log makes: vmono never decreases, a jump only
        wakes waiters whose deadline it crossed, and flow wakes nobody before
        virtual time reached the deadline (the row's vmono is read after the
        V the clock served, so this cannot fail on a correct clock; it sees
        early wakes larger than that read gap). Returns the jump rows."""
        vmono = [r["vmono_ns"] for r in log]
        assert vmono == sorted(vmono), "vmono_ns decreases in the clock log"
        jumps = [r for r in log if r["ev"] == "jump"]
        for j in jumps:
            for w in j["woken"]:
                assert j["from_vmono_ns"] < w["deadline_vmono_ns"] <= j["to_vmono_ns"], j
        for f in (r for r in log if r["ev"] == "flow"):
            for w in f["woken"]:
                assert w["deadline_vmono_ns"] <= f["vmono_ns"], f
        return jumps


@pytest.fixture
def kit():
    return Kit
