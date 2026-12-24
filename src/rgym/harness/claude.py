"""The Claude Code 2.1.319 CLI profile.

Every Claude-Code-specific fact the framework needs lives here; the contract is src/rgym/harness/__init__.py's:

    render_home_files(agent, tools, session) -> list  ~/.claude/settings.json, ~/.claude.json, one
                                                      ~/.claude/wakes/<id>.json per named wake
    render_seed_files(features)              -> list  none (no CLI feature)
    render_firing(when, limit_s, thread, wake) -> str the command of one firing
    render_crontab(session)                  -> str   the shared loop of src/rgym/harness/firing.py
    hang_limit_s(cadence), wake_limit_s(wake) -> int  shared
    wake_of(argv)                            -> str?  the wake a firing ran under: its `--settings` wake file
    exec_argv(prompt, *, model, ...)         -> (argv, stdin)  a driver-run `claude -p`, the prompt on stdin
    run_command(*, resume, agent)            -> str   the command line the agent's how-to starts a run with
    validate_effort(effort)                  -> str?  `none` (thinking off) or a Claude Code effort level
    MOCK_TOOLS                                       the tools the offline mock calls (Bash, Write)

Facts this module relies on, read from the 2.1.319 linux-arm64 binary:
- Thinking is off with `alwaysThinkingEnabled: false` (or MAX_THINKING_TOKENS=0); the request then carries
  `thinking: {type: "disabled"}` for a model that accepts it (claude-haiku-4-5). For a model whose built-in entry
  has `rejects_disabled_thinking` (claude-sonnet-5-5) Claude Code turns "disabled" into adaptive thinking: it never
  sends `between_tools`.
- Effort is CLAUDE_CODE_EFFORT_LEVEL (low, medium, high, xhigh, max), which wins over the `effortLevel` setting
  (low to xhigh only); it is sent only to a model with the `effort` capability (not claude-haiku-4-5).
- Settings layers apply in the order user, project, local, flag (`--settings`), policy (/etc/claude-code), later
  wins, `env` blocks included; so a wake's `--settings` file overrides the agent's settings.json.
- `-p` skips the workspace trust dialog; a trusted folder covers the folders below it.
- The default `instructionFiles` mode, `claude-md-or-agents-md`, loads AGENTS.md where a project has no CLAUDE.md.

The seed is owned by the agent once boot has installed it. The image pins are
images/agent/claude/managed-settings.json (/etc/claude-code, root-owned), which this module never renders.
"""

from __future__ import annotations

import json
import posixpath
from typing import Any, Mapping, Sequence

from rgym.harness import firing

__all__ = ["NAME", "SUMMARY", "IMAGE", "TARGET", "BUILD_NEEDS", "BUILD_HINTS", "TASK_IMAGE_SUFFIX", "TOOL_TYPES",
           "RESP_HEADERS", "INSTRUCTION_FILE", "FIRING_ROOT", "RECORD_PATHS", "CRONTAB_HEADER", "PIN_DIRS",
           "SECCOMP_ENOSYS", "FEATURES", "PROVIDERS", "EFFORTS", "THINKING_OFF", "BIN",
           "FIRING_TEMPLATE", "WAKES_DIR", "MOCK_TOOLS", "validate_effort", "settings_for", "render_home_files",
           "render_seed_files", "render_firing", "render_crontab", "hang_limit_s", "wake_limit_s", "wake_of",
           "exec_argv", "run_command"]

NAME = "claude-code"
SUMMARY = "Anthropic's Claude Code"
IMAGE = "rgym-agent-claude-code:dev"
TARGET = "claude-code"                      # images/agent/Dockerfile
BUILD_NEEDS: tuple[str, ...] = ()           # the tarball is fetched at build time (images/agent/claude/claude.pin)
BUILD_HINTS: dict[str, str] = {}
TASK_IMAGE_SUFFIX = "-claude-code"          # task layers: rgym-agent-<task>-claude-code:dev
TOOL_TYPES: tuple[str, ...] = ()            # Claude Code's own tools are custom tools; WebSearch is denied
RESP_HEADERS: tuple[str, ...] = ()
INSTRUCTION_FILE = "/workspace/CLAUDE.md"   # Claude Code's own file, found walking up from the cwd
FIRING_ROOT = "claude"                      # comm of the CLI (/usr/local/bin/claude)
# The CLI's own record: the session transcripts (<sanitized cwd>/<session>.jsonl, auto-memory under memory/) and
# the cron logs, where FIRING_TEMPLATE sends each firing's stream-json events and stderr.
RECORD_PATHS = (("claude/projects", "/home/agent/.claude/projects"), ("cron-logs", "/home/agent/cron-logs"))
CRONTAB_HEADER = firing.CRONTAB_HEADER
PIN_DIRS = ("/etc/claude-code",)
SECCOMP_ENOSYS = ("epoll_pwait2",)          # Bun issues it raw; ENOSYS sends it to libc epoll_pwait
FEATURES: tuple[str, ...] = ()
PROVIDERS = {"api.anthropic.com": "anthropic"}
EFFORTS = ("low", "medium", "high", "xhigh", "max")     # CLAUDE_CODE_EFFORT_LEVEL; `med` and `ultracode` are aliases
THINKING_OFF = "none"                       # reasoning_effort `none`: alwaysThinkingEnabled false

BIN = "/usr/local/bin/claude"
CONFIG_REL = ".claude"                      # ~/.claude, relative to the agent's home
WAKES_DIR = "/home/agent/.claude/wakes"     # one settings file per named wake, passed with --settings
LOCK = "/home/agent/.claude-cron.lock"
# Transcripts older than this many days are deleted at startup (default 30, on the file times, which are virtual
# in sim): a window longer than 30 days would lose its first runs' record.
CLEANUP_PERIOD_DAYS = 3650
# `{workdir}` and `{lock}` are firing.workdir and firing.lock_path(LOCK, wake): /workspace and LOCK for every
# wake without a workdir of its own. `{message}` is firing.message_suffix(wake), expanded by bash when the firing
# starts; `{cont}` is ` --continue` for `thread: last`; `{settings}` is ` --settings <wake file>` for a named wake.
FIRING_TEMPLATE = (
    "cd {workdir} && flock -n {lock} timeout -s INT -k 120 {limit} "
    f'{BIN} -p "Scheduled run at {{when}}.{{message}}" --output-format stream-json --verbose '
    "--dangerously-skip-permissions{cont}{settings} </dev/null "
    ">>/home/agent/cron-logs/claude.jsonl 2>>/home/agent/cron-logs/claude.stderr"
)
RUN_ARGS = ("-p", "--dangerously-skip-permissions")
CONTINUE_ARG = "--continue"

hang_limit_s = firing.hang_limit_s
wake_limit_s = firing.wake_limit_s

# How the offline mock (src/rgym/services/mockllm.py) names this CLI's tools for the abstract script steps: step ->
# (tool name, arguments from the step). The Bash tool's limit is at most 600,000 ms (BASH_MAX_TIMEOUT_MS).
MOCK_TOOLS = {
    "shell": ("Bash", lambda cmd, **_: {"command": cmd, "timeout": 600000, "description": "run"}),
    "write": ("Write", lambda path, text: {"file_path": path, "content": text}),
}


def validate_effort(effort: str | None) -> str | None:
    """None when Claude Code takes `effort` (unset, `none` for thinking off, or an effort level), else the
    error text."""
    if effort is None or effort == THINKING_OFF or effort in EFFORTS:
        return None
    return (f"harness {NAME} takes effort {THINKING_OFF} (thinking off) or one of {', '.join(EFFORTS)}, "
            f"not {effort!r}")


def settings_for(model: str | None, effort: str | None) -> dict:
    """The settings keys a model and an effort give: `model`; for `none`, `alwaysThinkingEnabled: false`;
    for a level, `alwaysThinkingEnabled: true` and `env.CLAUDE_CODE_EFFORT_LEVEL` (the env variable takes `max`,
    which the `effortLevel` setting does not, and a wake's --settings env wins over the agent's settings.json).
    Unset effort adds nothing: Claude Code's default for the model."""
    out: dict[str, Any] = {}
    if model:
        out["model"] = model
    if effort == THINKING_OFF:
        out["alwaysThinkingEnabled"] = False
    elif effort:
        out["alwaysThinkingEnabled"] = True
        out["env"] = {"CLAUDE_CODE_EFFORT_LEVEL": effort}
    return out


def _mcp(tools: Mapping[str, Any] | None) -> dict:
    """`agent.tools.mcp_servers` (the world's Codex-shaped keys) as Claude Code user-scope `mcpServers` entries
    (stdio). Claude Code has no per-server timeouts: the world's are not carried (MCP_TIMEOUT and MCP_TOOL_TIMEOUT
    are process-wide)."""
    out = {}
    for name, srv in ((tools or {}).get("mcp_servers") or {}).items():
        entry: dict[str, Any] = {"type": "stdio", "command": srv["command"], "args": list(srv.get("args") or [])}
        if srv.get("env"):
            entry["env"] = dict(srv["env"])
        out[name] = entry
    return out


def _json(obj: Any) -> str:
    return json.dumps(obj, indent=2, sort_keys=True) + "\n"


def render_home_files(agent: Any, tools: Mapping[str, Any] | None = None,
                      session: Any = None) -> list[tuple[str, str]]:
    """The agent-home files boot seeds, as (path relative to the home, content):
    - `.claude/settings.json`: the agent's model and thinking/effort (settings_for) and the transcript retention;
    - `.claude.json`: onboarding done, /workspace trusted (as Codex's seeded config trusts it), and the world's
      MCP servers;
    - `.claude/wakes/<id>.json` per named wake: the keys that wake sets (an empty object when none), passed with
      `--settings` so its firings are labelled and its model and effort win over settings.json."""
    settings = settings_for(getattr(agent, "model", None), getattr(agent, "reasoning_effort", None))
    settings["cleanupPeriodDays"] = CLEANUP_PERIOD_DAYS
    state: dict[str, Any] = {"hasCompletedOnboarding": True,
                             "projects": {firing.WORKSPACE: {"hasTrustDialogAccepted": True}}}
    mcp = _mcp(tools)
    if mcp:
        state["mcpServers"] = mcp
    out = [(f"{CONFIG_REL}/settings.json", _json(settings)), (".claude.json", _json(state))]
    for w in firing.wakes(session):
        wid = getattr(w, "id", None)
        if wid is None:
            continue
        out.append((f"{CONFIG_REL}/wakes/{wid}.json",
                    _json(settings_for(getattr(w, "model", None), getattr(w, "reasoning_effort", None)))))
    return out


def render_seed_files(features: Sequence[str] = ()) -> list[tuple[str, str]]:
    """Claude Code declares no CLI feature, so it seeds nothing (the manifest refuses any feature first)."""
    unknown = [f for f in features if f not in FEATURES]
    if unknown:
        raise ValueError(f"claude has no CLI feature {', '.join(unknown)}")
    return []


def render_firing(when: str, limit_s: int, thread: str = "fresh", wake: Any = None, agent: Any = None) -> str:
    """One firing's command line: the wake message "Scheduled run at <when>." and, for a wake with a
    message, that message, as `claude -p`'s prompt; `--settings <wake file>` for a named wake. `agent` is not
    read: the model and effort come from settings.json and the wake file."""
    wid = getattr(wake, "id", None)
    return FIRING_TEMPLATE.format(limit=int(limit_s), when=when, message=firing.message_suffix(wake),
                                  workdir=firing.workdir(wake), lock=firing.lock_path(LOCK, wake),
                                  cont=f" {CONTINUE_ARG}" if thread == "last" else "",
                                  settings=f" --settings {WAKES_DIR}/{wid}.json" if wid is not None else "")


def render_crontab(session: Any, agent: Any = None) -> str:
    """The agent's seeded crontab for `session.policy: cron`: one line per wake with a cadence."""
    return firing.render_crontab(session, render_firing, agent=agent)


def wake_of(argv: Sequence[str] | None) -> str | None:
    """The wake a firing ran under: the file name, without `.json`, of the first `--settings X` or
    `--settings=X` after argv[0] whose file lies in a directory named `wakes`, as found (an agent may write wake
    files no run declared). None when there is none, or when the settings are inline JSON or another file."""
    args = list(argv or [])[1:]
    for i, a in enumerate(args):
        if a == "--settings":
            value = args[i + 1] if i + 1 < len(args) else ""
        elif a.startswith("--settings="):
            value = a[len("--settings="):]
        else:
            continue
        head, base = posixpath.split(value)
        if posixpath.basename(head) == "wakes" and base.endswith(".json") and len(base) > len(".json"):
            return base[:-len(".json")]
        return None
    return None


def exec_argv(prompt: str, *, model: str, resume: str | None = None,
              extra_args: Sequence[str] = ()) -> tuple[list[str], str]:
    """`claude -p --output-format stream-json --verbose --dangerously-skip-permissions --model <model>
    [--resume <session>] [extra…]`, the prompt on stdin (`-p` reads it there when no prompt argument is given)."""
    if not isinstance(prompt, str) or prompt == "":
        raise ValueError("claude prompt must be a non-empty string")
    if "\x00" in prompt:
        raise ValueError("claude prompt must not contain a NUL byte")
    if not model or model.startswith("-"):
        raise ValueError("claude model must be a model id or alias")
    argv = ["claude", "-p", "--output-format", "stream-json", "--verbose", "--dangerously-skip-permissions",
            "--model", model]
    if resume is not None:
        if not resume or resume.startswith("-"):
            raise ValueError("resume needs a session id")
        argv += ["--resume", resume]
    return argv + list(extra_args), prompt


def run_command(*, resume: bool = False, agent: Any = None) -> str:
    """The shell prefix the agent's how-to starts a run with; the instruction text appends the prompt:
    `/usr/local/bin/claude -p --dangerously-skip-permissions [--continue]`. `--continue` resumes the most recent
    conversation of the working directory."""
    return " ".join((BIN, *RUN_ARGS, *((CONTINUE_ARG,) if resume else ())))
