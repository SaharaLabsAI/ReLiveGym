"""The OpenCode v2 CLI profile.

Every OpenCode-specific fact the framework needs lives here:

    render_home_files(agent, tools, session) -> list  ~/.config/opencode/opencode.json, service.json
    render_seed_files(features)              -> list  none (OpenCode declares no CLI feature)
    render_firing(when, limit_s, thread, wake) -> str the command of one firing, prompt on stdin
    render_crontab(session)                  -> str   the shared loop of src/rgym/harness/firing.py
    wake_limit_s(wake)                       -> int   shared
    wake_of(argv)                            -> str?  the wake a firing ran under: its `--agent`
    exec_argv(prompt, *, model, ...)         -> (argv, stdin)  a driver-run `opencode run`
    run_command(*, resume, agent)            -> str   the shell prefix of an agent-written run ({{run}})
    validate_effort(effort)                  -> str?  an OpenCode variant name, else the error
    model_ref(model, effort, route_host)     -> str   `<provider>/<model>[#<effort>]`, what `-m` and the config take
    READER                                           the viewer's trajectory reader (opencode_trace.py)
    MOCK_TOOLS                                       the tools the offline mock calls (no MOCK_POLL)

Facts this module relies on, as found in OpenCode 2.0.32:
- `opencode run` quotes every argv word that holds a space, but reads the prompt from stdin when it is
  given no message argument: firings pipe it in.
- `--standalone` runs a private `opencode serve --stdio` child that dies with the CLI, so a firing's
  model calls stay inside its process tree.
- `-m`/`model` take `<provider>/<model>[#<variant>]`; a variant is the reasoning effort. Only `-m` sets
  the model and variant of the session `opencode run` creates: the configured `model` keeps no variant
  and a primary agent's `model` is not read, so every firing line carries `-m`.
- A config agent that did not exist before is built from OpenCode's defaults, so `--agent <wake>` behaves
  like the built-in `build` agent; the `agents.<wake>` entries label the firings and serve agent-run
  `opencode` commands, and the built-in `title` agent's `model` is read (it writes session titles).

The seed is owned by the agent once boot has installed it. The image pins live in
images/agent/opencode/managed.json (/etc/opencode, root-owned), which this module never renders.
"""

from __future__ import annotations

import json
import shlex
from typing import Any, Mapping, Sequence

from rgym.harness import cron, firing, opencode_trace

__all__ = ["NAME", "SUMMARY", "IMAGE", "TARGET", "BUILD_NEEDS", "BUILD_HINTS", "TASK_IMAGE_SUFFIX", "TOOL_TYPES",
           "RESP_HEADERS", "INSTRUCTION_FILE", "FIRING_ROOT", "RECORD_PATHS", "CRONTAB_HEADER", "PIN_DIRS",
           "SECCOMP_ENOSYS", "FEATURES", "PROVIDERS", "EFFORTS", "READER", "FIRING_TEMPLATE",
           "MOCK_TOOLS", "model_ref", "validate_effort", "render_home_files", "render_seed_files", "render_firing",
           "render_crontab", "hang_limit_s", "wake_limit_s", "wake_of", "exec_argv", "run_command"]

NAME = "opencode"
SUMMARY = "OpenCode"
IMAGE = "rgym-agent-opencode:dev"
TARGET = "opencode"                         # images/agent/Dockerfile
BUILD_NEEDS: tuple[str, ...] = ()           # the tarball is fetched at build time (images/agent/opencode/opencode.pin)
BUILD_HINTS: dict[str, str] = {}
TASK_IMAGE_SUFFIX = "-opencode"             # task layers: rgym-agent-<task>-opencode:dev
TOOL_TYPES: tuple[str, ...] = ()            # function tools only; `namespace` is judged by its members (src/rgym/gate/llm.py)
RESP_HEADERS: tuple[str, ...] = ()
INSTRUCTION_FILE = "/workspace/AGENTS.md"   # found walking up from the cwd /workspace
FIRING_ROOT = "opencode"                    # comm of the CLI and of its `serve --stdio` child (nested, one firing)
# The CLI's own record: the SQLite store (opencode.db with -wal/-shm while it runs, log/, snapshot/) and the
# cron logs, where FIRING_TEMPLATE sends each firing's JSON events and stderr.
RECORD_PATHS = (("opencode/data", "/home/agent/.local/share/opencode"), ("cron-logs", "/home/agent/cron-logs"))
CRONTAB_HEADER = firing.CRONTAB_HEADER
PIN_DIRS = ("/etc/opencode",)
SECCOMP_ENOSYS = ("epoll_pwait2",)          # Bun issues it raw; ENOSYS sends it to libc epoll_pwait
FEATURES: tuple[str, ...] = ()              # no sleep tool: the shell's `sleep` is exact virtual time
# Model route host -> OpenCode provider id. The run's model is the slug the gate prices (OpenRouter's
# `openai/gpt-5.6-luna`); the provider comes from the route that prices it.
PROVIDERS = {"api.openai.com": "openai", "openrouter.ai": "openrouter", "api.anthropic.com": "anthropic"}
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
READER = opencode_trace.OpenCodeReader()

CONFIG_REL = ".config/opencode"             # the agent's global configuration directory, relative to its home
LOCK = "/home/agent/.opencode-cron.lock"
# `{message}` is firing.message_suffix(wake), expanded by bash when the firing starts; echo rather
# than printf, as `%` is special in a crontab line. `{agent}` is ` --agent <id>` for a named wake, `{cont}`
# is ` -c` for `thread: last`. `{workdir}` and `{lock}` are firing.workdir and firing.lock_path(LOCK, wake):
# /workspace and LOCK for every wake without a workdir of its own.
FIRING_TEMPLATE = (
    'cd {workdir} && echo "Scheduled run at {when}.{message}" | '
    "flock -n {lock} timeout -s INT -k 120 {limit} "
    "opencode run --standalone --auto --format json{model}{agent}{cont} "
    ">>/home/agent/cron-logs/opencode.jsonl 2>>/home/agent/cron-logs/opencode.stderr"
)
CONTINUE_ARGS = " -c"
# run_command ({{run}}, {{resume}}): exec_argv's command without `--format json` and `-m` (the text knows no
# model; such a run takes the configured `model`, which keeps no variant: the provider's default effort). The prompt
# the text appends is an argv word, which `opencode run` passes on in quotes when it holds a space.
BIN = "/usr/local/bin/opencode"
RUN_ARGS = "run --standalone --auto"
# OpenCode's built-in agents (core/src/agent.ts, core/src/plugin/agent.ts at v2.0.32). A wake is an
# `agents.<id>` entry, so a wake with one of these ids would rewrite that agent: refused.
BUILTIN_AGENTS = ("build", "plan", "general", "explore", "compaction", "title", "summary")
PERMISSIONS = [{"action": "*", "resource": "*", "effect": "allow"}]
_MCP_TIMEOUTS = (("startup_timeout_sec", "startup"), ("tool_timeout_sec", "execution"))    # world key -> mcp.ts

hang_limit_s = firing.hang_limit_s
wake_limit_s = firing.wake_limit_s


def _patch_add(path: str, text: str) -> dict:
    lines = "".join(f"+{line}\n" for line in text.splitlines()) or "+\n"
    return {"patchText": f"*** Begin Patch\n*** Add File: {path}\n{lines}*** End Patch"}


# How the offline mock (src/rgym/services/mockllm.py) names this CLI's tools for the abstract script
# steps: step -> (tool name, arguments from the step). `timeout: 0` turns the shell's 2-minute limit off, so a
# `sleep 3600` runs to its end; a step's Codex-only options (yield_time_ms) mean nothing here.
MOCK_TOOLS = {
    "shell": ("shell", lambda cmd, **_: {"command": cmd, "timeout": 0, "description": "run"}),
    "write": ("patch", _patch_add),
}


def validate_effort(effort: str | None) -> str | None:
    """None when OpenCode takes `effort` as a variant name (or it is unset), else the error text."""
    if effort is None or effort in EFFORTS:
        return None
    return f"harness {NAME} takes the efforts {', '.join(EFFORTS)}, not {effort!r}"


def model_ref(model: str, effort: str | None, route_host: str | None) -> str:
    """`<provider>/<model>[#<effort>]`, the provider read off the model's route host."""
    try:
        provider = PROVIDERS[route_host]  # type: ignore[index]
    except KeyError:
        raise ValueError(f"opencode has no provider for model route host {route_host!r}; "
                         f"it serves {', '.join(sorted(PROVIDERS))}") from None
    return f"{provider}/{model}" + (f"#{effort}" if effort else "")


def _mcp(tools: Mapping[str, Any] | None) -> dict:
    """`agent.tools.mcp_servers` (the world's Codex-shaped keys) as OpenCode `mcp` entries. The two timeouts
    map onto schema/src/mcp.ts TimeoutConfig, whose `startup` and `execution` are positive milliseconds."""
    out = {}
    for name, srv in ((tools or {}).get("mcp_servers") or {}).items():
        entry: dict[str, Any] = {"type": "local", "command": [srv["command"], *(srv.get("args") or [])]}
        if srv.get("env"):
            entry["environment"] = dict(srv["env"])
        timeout = {key: max(1, round(float(srv[k]) * 1000)) for k, key in _MCP_TIMEOUTS if srv.get(k) is not None}
        if timeout:
            entry["timeout"] = timeout
        out[name] = entry
    return out


def render_home_files(agent: Any, tools: Mapping[str, Any] | None = None,
                      session: Any = None) -> list[tuple[str, str]]:
    """The agent-home files boot seeds: `.config/opencode/opencode.json` and `.config/opencode/service.json`,
    as (path relative to the home, content). `agent` has `.model`, `.reasoning_effort` and `.route_host`; each
    named wake becomes an `agents.<id>` entry (selected with `--agent <id>`), carrying a model only when the wake
    sets a model or an effort. The built-in `title` agent gets the agent's model: by default it asks a small
    model first (`openai/gpt-6-luna` on OpenRouter), which the route does not price, so every firing made
    one refused call before falling back."""
    host = getattr(agent, "route_host", None)
    effort = getattr(agent, "reasoning_effort", None)
    config: dict[str, Any] = {"permissions": PERMISSIONS}
    if getattr(agent, "model", None):
        config["model"] = model_ref(agent.model, effort, host)
    agents = {}
    if getattr(agent, "model", None):
        agents["title"] = {"model": config["model"]}
    for w in firing.wakes(session):
        wid = getattr(w, "id", None)
        if wid is None:
            continue
        entry: dict[str, Any] = {"description": f"wake {wid}"}
        if getattr(w, "model", None) or getattr(w, "reasoning_effort", None):
            entry["model"] = model_ref(getattr(w, "model", None) or agent.model,
                                       getattr(w, "reasoning_effort", None) or effort,
                                       getattr(w, "route_host", None) or host)
        agents[wid] = entry
    if agents:
        config["agents"] = agents
    mcp = _mcp(tools)
    if mcp:
        config["mcp"] = mcp
    return [(f"{CONFIG_REL}/opencode.json", json.dumps(config, indent=2, sort_keys=True) + "\n"),
            (f"{CONFIG_REL}/service.json", json.dumps({"disabled": True}) + "\n")]


def render_seed_files(features: Sequence[str] = ()) -> list[tuple[str, str]]:
    """OpenCode declares no CLI feature, so it seeds nothing (the manifest refuses any feature
    first)."""
    unknown = [f for f in features if f not in FEATURES]
    if unknown:
        raise ValueError(f"opencode has no CLI feature {', '.join(unknown)}")
    return []


def _firing_model(wake: Any, agent: Any) -> str | None:
    """The `-m` of a firing: the wake's model and effort, else the agent's, on the wake's route (else the
    agent's). `opencode run` does not apply the `#variant` of the configured `model` or `agents.<id>.model`
    to the session it creates (cli/src/run/run.ts takes the session model from `-m` only; the configured
    default keeps no variant), so without `-m` every call went out at the provider's default effort
    (seen in the gate's ledgers of probe runs). Before the routes are known (the
    manifest's line check) the longest provider name stands in, so the line is never longer when real."""
    model = getattr(wake, "model", None) or getattr(agent, "model", None)
    if not model:
        return None
    effort = getattr(wake, "reasoning_effort", None) or getattr(agent, "reasoning_effort", None)
    host = getattr(wake, "route_host", None) or getattr(agent, "route_host", None)
    if host is None:
        return f"{max(PROVIDERS.values(), key=len)}/{model}" + (f"#{effort}" if effort else "")
    return model_ref(model, effort, host)


def render_firing(when: str, limit_s: int, thread: str = "fresh", wake: Any = None, agent: Any = None) -> str:
    """One firing's command line: the wake message "Scheduled run at <when>." and, for a wake
    with a message, that message, piped to `opencode run` on stdin; `-m <provider>/<model>[#<effort>]`
    when the wake or the agent names a model (_firing_model)."""
    wid = getattr(wake, "id", None)
    if wid in BUILTIN_AGENTS:
        raise cron.CronError(f"wake id {wid!r} is an OpenCode built-in agent ({', '.join(BUILTIN_AGENTS)}); "
                             "name the wake otherwise")
    ref = _firing_model(wake, agent)
    return FIRING_TEMPLATE.format(limit=int(limit_s), when=when, message=firing.message_suffix(wake),
                                  model=f" -m {shlex.quote(ref)}" if ref else "",
                                  agent=f" --agent {wid}" if wid is not None else "",
                                  cont=CONTINUE_ARGS if thread == "last" else "", workdir=firing.workdir(wake),
                                  lock=firing.lock_path(LOCK, wake))


def render_crontab(session: Any, agent: Any = None) -> str:
    """The agent's seeded crontab for `session.policy: cron`: one line per wake with a cadence."""
    return firing.render_crontab(session, render_firing, agent=agent)


def wake_of(argv: Sequence[str] | None) -> str | None:
    """The wake a firing ran under: the value of the first `--agent X` or `--agent=X` after argv[0], as
    found (an agent may name agents no run declared). None when there is none."""
    args = list(argv or [])[1:]
    for i, a in enumerate(args):
        if a == "--agent":
            return args[i + 1] if i + 1 < len(args) else None
        if a.startswith("--agent="):
            return a[len("--agent="):] or None
    return None


def exec_argv(prompt: str, *, model: str, resume: str | None = None,
              extra_args: Sequence[str] = ()) -> tuple[list[str], str]:
    """`opencode run --standalone --auto --format json -m <model> [-s <session>] [extra…]`, the
    prompt on stdin. `model` is the full `<provider>/<slug>[#variant]`."""
    if not isinstance(prompt, str) or prompt == "":
        raise ValueError("opencode prompt must be a non-empty string")
    if "\x00" in prompt:
        raise ValueError("opencode prompt must not contain a NUL byte")
    if not model or model.startswith("-"):
        raise ValueError("opencode model must be <provider>/<slug>")
    argv = ["opencode", "run", "--standalone", "--auto", "--format", "json", "-m", model]
    if resume is not None:
        if not resume or resume.startswith("-"):
            raise ValueError("resume needs a session id")
        argv += ["-s", resume]
    return argv + list(extra_args), prompt


def run_command(*, resume: bool = False, agent: Any = None) -> str:
    """The shell prefix that starts a run of OpenCode, for the task's own text ({{run}}, {{resume}}): a new
    session, or with `resume` (`-c`) the last one. The prompt follows as one shell word."""
    return f"{BIN} {RUN_ARGS}" + (CONTINUE_ARGS if resume else "")
