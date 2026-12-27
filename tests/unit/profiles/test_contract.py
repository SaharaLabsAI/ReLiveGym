"""The harness contract: every harness of rgym.harness.NAMES that drives a model (every one but `command`, the user's
own program, which tests/unit/profiles/test_command.py checks) provides every name, with its type, and its
renderers keep the framework's assumptions: the firing is one bash line in the shared frame under cron's
900-character limit, the first run is the crontab line with its time filled in, the line and a firing's argv name
the wake the harness reads back, and the driver-run CLI is rooted at the firing root. Written for every harness, so
a new one is checked as soon as it is registered."""

import os
import shlex
from types import SimpleNamespace

import pytest

from rgym import manifest, harness as profiles
from rgym.manifest import Session, Wake
from rgym.harness import cron, firing

CLIS = [n for n in profiles.NAMES if profiles.takes_wakes(n)]
TUPLES = ("BUILD_NEEDS", "TOOL_TYPES", "RESP_HEADERS", "PIN_DIRS", "SECCOMP_ENOSYS", "FEATURES")
STRINGS = ("NAME", "SUMMARY", "IMAGE", "TARGET", "TASK_IMAGE_SUFFIX", "FIRING_ROOT", "INSTRUCTION_FILE")
FUNCTIONS = ("validate_effort", "render_home_files", "render_seed_files", "render_firing", "render_crontab",
             "hang_limit_s", "wake_limit_s", "wake_of", "exec_argv", "run_command")


def _host(p) -> str | None:
    if not p.PROVIDERS:
        return None
    return "api.openai.com" if "api.openai.com" in p.PROVIDERS else next(iter(p.PROVIDERS))


def _session(host: str) -> Session:
    """Two declared wakes (the first run's, without a cadence; a cron one with its own model and effort)."""
    return Session(policy="cron", first_run="setup", wakes=(
        Wake(id="setup", limit_s=10800, message="setup", route_host=host),
        Wake(id="watch", cadence="5 */6 * * *", message="watch", model="gpt-5.6-terra", reasoning_effort="high",
             route_host=host)))


@pytest.mark.parametrize("name", CLIS)
def test_every_contract_name_with_its_type(name):
    p = profiles.get(name)
    for attr in STRINGS:
        assert isinstance(getattr(p, attr), str), attr
    for attr in TUPLES:
        v = getattr(p, attr)
        assert isinstance(v, tuple) and all(isinstance(x, str) for x in v), attr
    for attr in FUNCTIONS:
        assert callable(getattr(p, attr)), attr
    assert p.NAME == name and p.IMAGE and p.TARGET and profiles.summary(name) == p.SUMMARY != ""
    # one naming rule for every CLI: its image is rgym-agent-<name>, a task's layer on it rgym-agent-<task>-<name>
    assert p.IMAGE == f"rgym-agent-{name}:dev" and p.TASK_IMAGE_SUFFIX == f"-{name}"
    assert isinstance(p.BUILD_HINTS, dict) and set(p.BUILD_HINTS) <= set(p.BUILD_NEEDS)
    if hasattr(p, "VERSION"):       # what BUILD_NEEDS says is what release() gives for the tested version
        assert (p.release().needs, p.release().build_args) == (p.BUILD_NEEDS[0], ())
    assert isinstance(p.PROVIDERS, dict) and all(isinstance(v, str) for v in p.PROVIDERS.values())
    # the CLI's own instruction file in /workspace, where boot installs the world's instruction (seeded as
    # /etc/rgym/seed/<its name>, compose.seed_configs); a wake's own goes to <workdir>/<its name>
    assert os.path.dirname(p.INSTRUCTION_FILE) == "/workspace" and p.INSTRUCTION_FILE.endswith(".md")
    assert tuple(p.CRONTAB_HEADER) == firing.CRONTAB_HEADER
    assert all(d.startswith("/") for d in p.PIN_DIRS)
    assert all(isinstance(a, str) and c.startswith("/home/agent/") for a, c in p.RECORD_PATHS)
    # the registry reads the same attributes
    assert (profiles.image(name), profiles.seccomp_enosys(name), profiles.pin_dirs(name), profiles.features(name),
            profiles.firing_root(name), profiles.record_paths(name)) == (
        p.IMAGE, p.SECCOMP_ENOSYS, p.PIN_DIRS, p.FEATURES, p.FIRING_ROOT, tuple(p.RECORD_PATHS))


def test_the_names_are_the_harnesses_and_nothing_else():
    """NAMES is every harness a run config names, `command` last; a name that is no harness is refused by get()
    and by the loader, and found by find() as nothing."""
    assert profiles.NAMES == ("codex", "opencode", "claude-code", "hermes", "command")
    for name in ("claude", "none", "program"):
        with pytest.raises(ValueError, match="unknown harness"):
            profiles.get(name)
        assert profiles.find(name) is None
    e = manifest._Errors()
    manifest._agent({"harness": "claude"}, e)
    assert [m.split(":")[0] for m in e.items] == ["agent.harness"]


def test_no_harness_is_neutral():
    """A run directory whose file names no harness (None): every helper gives its neutral value."""
    assert profiles.get(None) is None and profiles.image(None) is None
    assert (profiles.seccomp_enosys(None), profiles.pin_dirs(None), profiles.features(None)) == ((), (), ())
    assert profiles.gate_contributions(None) == ((), ()) and not profiles.takes_wakes(None)


@pytest.mark.parametrize("name", CLIS)
def test_renders_round_trip(name):
    p = profiles.get(name)
    host = _host(p)
    models = bool(p.PROVIDERS)
    agent = SimpleNamespace(model="gpt-5.6-luna" if models else None, reasoning_effort="medium" if models else None,
                            route_host=host)
    session = _session(host)
    files = p.render_home_files(agent, {"mcp_servers": {"ddg": {"command": "ddg", "args": ["-q"]}}}, session)
    assert (files or not models) and all(isinstance(t, str) and not rel.startswith("/") and ".." not in rel
                                         for rel, t in files)
    assert p.render_seed_files([]) == []
    for f in p.FEATURES:
        assert all(path.startswith("/") and isinstance(t, str) for path, t in p.render_seed_files([f]))
    assert p.validate_effort(None) is None
    for effort in ("low", "medium", "high"):
        assert (p.validate_effort(effort) is None) == models
    tab = p.render_crontab(session).splitlines()
    assert tab[:len(firing.CRONTAB_HEADER)] == list(firing.CRONTAB_HEADER) and len(tab) == len(firing.CRONTAB_HEADER) + 1
    line = tab[-1]
    assert line.startswith("5 */6 * * * cd /workspace && ") and "timeout -s INT -k 120 21300 " in line
    assert " $(cat /home/agent/wakes/watch.md)" in line
    assert len(line) <= manifest.MAX_FIRING_LINE
    # the first run is the same line with the time filled in (the cadence's five fields dropped)
    watch = session.wakes[1]
    first = p.render_firing("2026-10-06T14:00Z", p.wake_limit_s(watch), session.thread, watch)
    assert first == line.split(" ", 5)[5].replace(firing.CRON_WHEN, "2026-10-06T14:00Z")
    # the viewer's reading of a crontab line (rgym.viewer.index.line_wake): the tokens from the firing root on
    tokens = shlex.split(line)
    i = next(i for i, tok in enumerate(tokens) if os.path.basename(tok) == p.FIRING_ROOT)
    assert p.wake_of(tokens[i:]) == "watch" and profiles.wake_of(name, tokens[i:]) == "watch"
    setup = shlex.split(p.render_firing("2026-10-06T14:00Z", p.wake_limit_s(session.wakes[0]), "fresh",
                                        session.wakes[0]))
    assert p.wake_of(setup[next(i for i, t in enumerate(setup) if os.path.basename(t) == p.FIRING_ROOT):]) == "setup"
    with pytest.raises(cron.CronError):                     # no room for the hang guard
        p.render_crontab(Session(policy="cron", wakes=(Wake(id="w", cadence="*/5 * * * *", route_host=host),)))


@pytest.mark.parametrize("name", CLIS)
def test_exec_argv(name):
    p = profiles.get(name)
    argv, stdin = p.exec_argv("run the task", model="m-1")
    assert isinstance(argv, list) and all(isinstance(a, str) for a in argv) and os.path.basename(argv[0]) == p.FIRING_ROOT
    assert stdin is None or stdin == "run the task"
    assert ("run the task" in argv) != (stdin is not None)     # the prompt goes one way or the other
    if p.PROVIDERS:
        resumed, _ = p.exec_argv("go on", model="m-1", resume="s-1", extra_args=["--x"])
        assert "s-1" in resumed and "--x" in resumed
    else:                                                       # no model, no session
        assert "--x" in p.exec_argv("go on", model="m-1", extra_args=["--x"])[0]
        with pytest.raises(ValueError):
            p.exec_argv("go on", model="m-1", resume="s-1")
    for bad in ({"prompt": ""}, {"prompt": "a\x00b"}) + (({"model": "-m"},) if p.PROVIDERS else ()):
        kw = {"prompt": "p", "model": "m-1", **bad}
        with pytest.raises(ValueError):
            p.exec_argv(kw.pop("prompt"), **kw)


@pytest.mark.parametrize("name", CLIS)
def test_run_command_and_the_workdir_frame(name):
    """Wakes and workdirs: run_command is the absolute CLI binary at the firing root, its resume form the
    same binary with its words and more (Hermes takes the prompt as the value
    of its last flag, `-q`, so its resume words come before it); a wake with a workdir of its own fires in it
    under a lock of its own, one per workdir, and a wake in /workspace renders as one without a workdir."""
    p = profiles.get(name)
    run, resume = p.run_command(), p.run_command(resume=True)
    if p.PROVIDERS:
        words = shlex.split(run)
        assert words[0].startswith("/") and os.path.basename(words[0]) == p.FIRING_ROOT
        resumed = shlex.split(resume)
        assert resume != run and resumed[0] == words[0] and set(words) <= set(resumed)
    else:
        assert run is None and resume is None
    host = _host(p)
    plain = Wake(id="setup", limit_s=600, message=None, route_host=host)
    lines = {wd: p.render_firing("2026-10-06T14:00Z", 600, "fresh",
                                 Wake(id="setup", limit_s=600, message=None, route_host=host, workdir=wd))
             for wd in ("/workspace", "/workspace/markets/a", "/workspace/markets/b")}
    assert lines["/workspace"] == p.render_firing("2026-10-06T14:00Z", 600, "fresh", plain)
    locks = set()
    for wd, line in lines.items():
        words = shlex.split(line)
        assert words[:3] == ["cd", wd, "&&"] and "flock" in words
        locks.add(words[words.index("flock") + 2])
    assert len(locks) == 3 and all(lk.startswith("/home/agent/") for lk in locks)
