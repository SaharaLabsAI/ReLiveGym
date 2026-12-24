"""The Hermes Agent CLI profile.

Every Hermes-specific fact the framework needs lives here; the contract is src/rgym/harness/__init__.py's:

    render_home_files(agent, tools, session) -> list  ~/.hermes/config.yaml and ~/.hermes/.env
    render_seed_files(features)              -> list  none: this harness has no CLI feature
    render_firing(when, limit_s, thread, wake) -> str one firing: `hermes chat --oneshot -q` in the shared frame
    render_crontab(session)                  -> str   the shared loop of src/rgym/harness/firing.py
    hang_limit_s(cadence), wake_limit_s(wake) -> int  shared
    wake_of(argv)                            -> str?  the wake a firing ran under: its session title (-c)
    exec_argv(prompt, *, model, ...)         -> (argv, stdin)  a driver-run one-shot turn
    run_command(*, resume, agent)            -> str   the command line the agent's how-to starts a run with
    validate_effort(effort)                  -> str?  Hermes's reasoning levels
    READER                                            the viewer's trajectory reader (hermes_trace.py)

Facts this module relies on, read from Hermes at 88a1c1f (images/agent/hermes/hermes.pin):
- Every turn runs in a long-lived gateway process; `hermes chat` is its client and starts a detached gateway
  (`gateway run --idle-exit`, its own session) when none runs. A one-shot turn (`--oneshot -q`) is a "finite" turn:
  Hermes never runs its post-turn review after one (agent/background_review.py:310-314).
- `-c NAME --create-if-missing` continues the session titled NAME, or creates it; a bare `-c` continues the latest
  session of the git root (hermes_cli/main.py:1114-1190), and boot makes /workspace a git repository. So a named
  wake's firings carry a title: a first-run wake (no cadence) or a `thread: last` wake its id, which later runs can
  continue by name; a cron wake with `thread: fresh` its id and the firing time (`<id>@<time>`), a new session each
  time. The title is how the detector's firing record is read back to its wake.
- The `openai-api` provider sends the Responses API to https://api.openai.com/v1 with OPENAI_API_KEY (the image's
  placeholder, replaced by the gate); Hermes reads config.yaml and then .env, and .env wins over the environment.
- A model call that goes silent is abandoned and retried after a stall timeout. A streamed call counts from its last
  event and reads `providers.<id>.stale_timeout_seconds`, by default 180 s floored to 600 s for gpt-5.6
  (agent/reasoning_timeouts.py). A non-streaming Responses call counts from its start, and Hermes raises its timeout
  by context size to 600 s above 10k tokens, 900 s above 50k and 1200 s above 100k, whatever the config says;
  only the env value HERMES_CODEX_HARD_TIMEOUT_SECONDS caps it (agent/chat_completion_helpers.py:
  openai_codex_stale_timeout_floor, _bound_openai_codex_stale_timeout). The calls measured below were streamed: their runaway
  calls ran 900 s, past the non-streaming limit (600 s at first, 180 s after STALL_TIMEOUT_S). So a stream that
  keeps sending is never stopped, and the Responses stream reader (agent/codex_runtime.py) has no repetition guard.

The seed is owned by the agent once boot has installed it.
"""

from __future__ import annotations

import os
from typing import Any, Mapping, Sequence

from rgym.harness import firing, hermes_trace

__all__ = ["NAME", "SUMMARY", "IMAGE", "TARGET", "BUILD_NEEDS", "BUILD_HINTS", "TASK_IMAGE_SUFFIX", "TOOL_TYPES",
           "RESP_HEADERS", "INSTRUCTION_FILE", "FIRING_ROOT", "RECORD_PATHS", "CRONTAB_HEADER", "PIN_DIRS",
           "SECCOMP_ENOSYS", "FEATURES", "PROVIDERS", "EFFORTS", "BIN", "FIRING_TEMPLATE",
           "PLACEHOLDER_KEY", "STALL_TIMEOUT_S", "config_for", "validate_effort", "render_home_files",
           "render_seed_files", "render_firing", "render_crontab", "hang_limit_s", "wake_limit_s", "wake_of",
           "exec_argv", "run_command", "READER"]

NAME = "hermes"
SUMMARY = "Hermes Agent"
IMAGE = "rgym-agent-hermes:dev"
TARGET = "hermes"                           # images/agent/Dockerfile
BUILD_NEEDS: tuple[str, ...] = ()           # source, interpreter and wheels are fetched at build time (hermes.pin)
BUILD_HINTS: dict[str, str] = {}
TASK_IMAGE_SUFFIX = "-hermes"               # task layers: rgym-agent-<task>-hermes:dev
TOOL_TYPES: tuple[str, ...] = ()            # function tools only
RESP_HEADERS: tuple[str, ...] = ()
INSTRUCTION_FILE = "/workspace/AGENTS.md"   # loaded as a chain from the git root (/workspace) down to the cwd
FIRING_ROOT = "hermes"                      # comm of the CLI (/usr/local/bin/hermes; main() also sets it)
# The CLI's whole home (state.db with the sessions, cron jobs and outputs, skills with their ledger, memories, staged
# proposals, logs, curator reports) and the cron logs, where FIRING_TEMPLATE sends each firing's output. state.db
# sits at the home's top, so the home is one stream; the journal leaves it out (a stream is copied whole at the end).
RECORD_PATHS = (("hermes/home", "/home/agent/.hermes"), ("cron-logs", "/home/agent/cron-logs"))
CRONTAB_HEADER = firing.CRONTAB_HEADER
PIN_DIRS = ("/etc/rgym-hermes",)
SECCOMP_ENOSYS: tuple[str, ...] = ()        # CPython waits through libc, which the shim covers
FEATURES: tuple[str, ...] = ()              # no feature: a run that names one is refused
PROVIDERS = {"api.openai.com": "openai-api"}
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
PLACEHOLDER_KEY = "sk-local-0000000000000000"   # as in the image (ENV, /etc/environment); the gate swaps it
# The stall timeout of every model call, in seconds (the facts above). In one set of measured runs (2026-11-23)
# all 16,817 model calls were answered within 99 s (p99.9 83 s). Their 9 calls of 900 s were not stalls
# but runaway outputs that the upstream cut off, which this timeout does not stop. 180 s is Hermes's
# base default for streamed calls, before its 600 s floor for gpt-5.6.
STALL_TIMEOUT_S = 180
READER = hermes_trace.HermesReader()        # state.db of the `hermes/home` stream (rgym.viewer.reader)

BIN = "/usr/local/bin/hermes"
CONFIG_REL = ".hermes"                      # ~/.hermes, relative to the agent's home (HERMES_HOME)
LOCK = "/home/agent/.hermes-cron.lock"
# `{workdir}` and `{lock}` are firing.workdir and firing.lock_path(LOCK, wake); `{message}` is
# firing.message_suffix(wake), expanded by bash when the firing starts; `{session}` names the session (see
# _session_args); `{policy}` is a wake's own model and effort.
FIRING_TEMPLATE = (
    "cd {workdir} && flock -n {lock} timeout -s INT -k 120 {limit} "
    f'{BIN} chat --oneshot{{session}}{{policy}} -q "Scheduled run at {{when}}.{{message}}" </dev/null '
    ">>/home/agent/cron-logs/hermes.log 2>>/home/agent/cron-logs/hermes.stderr"
)
RUN_ARGS = ("chat", "--oneshot")
TITLE_SEP = "@"                             # `<wake id>@<firing time>`: a fresh cron wake's per-firing title

hang_limit_s = firing.hang_limit_s
wake_limit_s = firing.wake_limit_s


def validate_effort(effort: str | None) -> str | None:
    """None when Hermes takes `effort` (unset, or one of its reasoning levels), else the error text."""
    if effort is None or effort in EFFORTS:
        return None
    return f"harness {NAME} takes the efforts {', '.join(EFFORTS)}, not {effort!r}"


def _mcp(tools: Mapping[str, Any] | None) -> dict:
    """`agent.tools.mcp_servers` (the world's Codex-shaped keys) as Hermes `mcp_servers` entries (stdio)."""
    out = {}
    for name, srv in ((tools or {}).get("mcp_servers") or {}).items():
        entry: dict[str, Any] = {"command": srv["command"], "args": list(srv.get("args") or [])}
        if srv.get("env"):
            entry["env"] = dict(srv["env"])
        out[name] = entry
    return out


def config_for(model: str | None, effort: str | None, route_host: str | None = None,
               features: Sequence[str] = (), tools: Mapping[str, Any] | None = None) -> dict:
    """config.yaml: upstream defaults except the model route, the settings that match the Codex and Claude Code
    profiles and the keys that keep Hermes inside the world (no update checks, plugin installs, catalog fetches or
    guest logins), and the stall timeout of streamed and auxiliary calls (STALL_TIMEOUT_S; the .env caps the other
    calls')."""
    provider = PROVIDERS.get(route_host or "api.openai.com", "openai-api")
    model_cfg: dict[str, Any] = {"provider": provider}
    if model:
        model_cfg["default"] = model
    cfg: dict[str, Any] = {"model": model_cfg}
    if effort:
        cfg["agent"] = {"reasoning_effort": effort}
    cfg.update({
        "providers": {provider: {"stale_timeout_seconds": STALL_TIMEOUT_S}},
        "approvals": {"mode": "off"},                       # as the Codex and Claude Code profiles run (bypass flags)
        "security": {"allow_lazy_installs": False,          # no plugin installs from git/PyPI at boot
                     "protected_instruction_files": False}, # the agent may edit its AGENTS.md, as with those CLIs
        "cron": {"allow_agent_scheduling": True,            # a cron-started run may change its schedule
                 "output_retention": 0},                    # every fire's output kept for the record
        "updates": {"check": False},
        "plugins": {"auto_update_check_hours": 0},
        "model_catalog": {"enabled": False},
        "nous": {"guest": False},
    })
    mcp = _mcp(tools)
    if mcp:
        cfg["mcp_servers"] = mcp
    return cfg


def render_home_files(agent: Any, tools: Mapping[str, Any] | None = None,
                      session: Any = None) -> list[tuple[str, str]]:
    """The agent-home files boot seeds, as (path relative to the home, content): `.hermes/config.yaml` (config_for)
    and `.hermes/.env` (the placeholder key, the same as the image's: .env wins over the environment; and
    the cap on the stall timeout of large Responses calls, STALL_TIMEOUT_S). A wake's own model and effort ride on its
    firing line instead (render_firing)."""
    import yaml

    features = tuple(getattr(agent, "cli_features", None) or ())
    cfg = config_for(getattr(agent, "model", None), getattr(agent, "reasoning_effort", None),
                     getattr(agent, "route_host", None), features, tools)
    text = ("# Seeded by rgym (src/rgym/harness/hermes.py) at first boot; yours to change.\n"
            + yaml.safe_dump(cfg, sort_keys=False, default_flow_style=False))
    env = f"OPENAI_API_KEY={PLACEHOLDER_KEY}\nHERMES_CODEX_HARD_TIMEOUT_SECONDS={STALL_TIMEOUT_S}\n"
    return [(f"{CONFIG_REL}/config.yaml", text), (f"{CONFIG_REL}/.env", env)]


def render_seed_files(features: Sequence[str] = ()) -> list[tuple[str, str]]:
    """Nothing: this harness has no CLI feature, so a named one is an error."""
    unknown = [f for f in features if f not in FEATURES]
    if unknown:
        raise ValueError(f"hermes has no CLI feature {', '.join(unknown)}")
    return []


def _session_args(when: str, thread: str, wake: Any) -> str:
    """The firing's session: for a named wake, ` -c <title> --create-if-missing` with the title its id (a wake
    without a cadence, i.e. a first run, or `thread: last`: later runs continue it by name) or `<id>@<when>` (a cron
    wake with `thread: fresh`: a new session per firing); for the unnamed wake, ` -c` (the git root's latest) under
    `thread: last`, else nothing."""
    wid = getattr(wake, "id", None)
    if wid is None:
        return " -c" if thread == "last" else ""
    if getattr(wake, "cadence", None) is None or thread == "last":
        return f" -c {wid} --create-if-missing"
    return f' -c "{wid}{TITLE_SEP}{when}" --create-if-missing'


def render_firing(when: str, limit_s: int, thread: str = "fresh", wake: Any = None, agent: Any = None) -> str:
    """One firing's command line: the wake message "Scheduled run at <when>." and, for a wake with a message, that
    message, as `hermes chat --oneshot -q`'s query; the session title (_session_args); a wake's own model and effort
    as `-m` and `--reasoning`. `agent` is not read: the agent's model and effort are in config.yaml."""
    policy = ""
    if getattr(wake, "model", None):
        policy += f" -m {wake.model}"
    if getattr(wake, "reasoning_effort", None):
        policy += f" --reasoning {wake.reasoning_effort}"
    return FIRING_TEMPLATE.format(limit=int(limit_s), when=when, message=firing.message_suffix(wake),
                                  workdir=firing.workdir(wake), lock=firing.lock_path(LOCK, wake),
                                  session=_session_args(when, thread, wake), policy=policy)


def render_crontab(session: Any, agent: Any = None) -> str:
    """The agent's seeded crontab for `session.policy: cron`: one line per wake with a cadence."""
    return firing.render_crontab(session, render_firing, agent=agent)


def wake_of(argv: Sequence[str] | None) -> str | None:
    """The wake a firing ran under: the session title of the first `-c X`, `--continue X` or `--continue=X` after
    argv[0], up to its first `@` (a fresh cron wake's per-firing title), as found (an agent may name sessions no run
    declared). None when there is none, or for a bare `-c` (the latest session)."""
    args = list(argv or [])[1:]
    for i, a in enumerate(args):
        if a in ("-c", "--continue"):
            value = args[i + 1] if i + 1 < len(args) else ""
            if value.startswith("-"):
                return None
        elif a.startswith("--continue="):
            value = a[len("--continue="):]
        else:
            continue
        return value.split(TITLE_SEP, 1)[0] or None
    return None


def exec_argv(prompt: str, *, model: str, resume: str | None = None,
              extra_args: Sequence[str] = ()) -> tuple[list[str], None]:
    """`hermes chat --oneshot -m <model> [-r <session>] [extra…] -q <prompt>`: Hermes takes the query as the value of
    `-q`, so it goes last, in argv."""
    if not isinstance(prompt, str) or prompt == "":
        raise ValueError("hermes prompt must be a non-empty string")
    if "\x00" in prompt:
        raise ValueError("hermes prompt must not contain a NUL byte")
    if not model or model.startswith("-"):
        raise ValueError("hermes model must be a model id")
    argv = ["hermes", *RUN_ARGS, "-m", model]
    if resume is not None:
        if not resume or resume.startswith("-"):
            raise ValueError("resume needs a session id")
        argv += ["-r", resume]
    return argv + list(extra_args) + ["-q", prompt], None


def run_command(*, resume: bool = False, agent: Any = None) -> str:
    """The shell prefix the agent's how-to starts a run with; the instruction text appends the query:
    `/usr/local/bin/hermes chat --oneshot [-c] -q`. `-c` continues the latest session of the git root (/workspace),
    shared by every directory below it: a how-to for several workdirs names the session instead (`-c <title>`)."""
    return " ".join((BIN, *RUN_ARGS, *(("-c",) if resume else ()), "-q"))


assert os.path.basename(BIN) == FIRING_ROOT
