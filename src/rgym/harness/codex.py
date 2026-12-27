"""The Codex CLI profile, tested with Codex 0.180.0 (VERSION).

Every Codex-specific fact the driver needs lives here; the contract is src/rgym/harness/__init__.py's:

    render_home_files(agent, tools, session)  -> list  the agent-home files boot seeds
    render_seed_config(agent, tools, session) -> str   $CODEX_HOME/config.toml, one of them
    render_seed_files(features)               -> list  the CLI features' files (the sleep tool)
    render_firing(when, limit_s, thread, wake) -> str  the command of one firing
    render_crontab(session)                   -> str   the seeded crontab, one line per wake with a cadence
    hang_limit_s(cadence), wake_limit_s(wake) -> int   the hang guard (shared: src/rgym/harness/firing.py)
    wake_of(argv)                             -> str?  the wake a firing ran under: its `-p`/`--profile`
    exec_argv(prompt, *, model, ...)          -> (argv, None)  a driver-run `codex exec`
    run_command(*, resume, agent)             -> str   the shell prefix of an agent-written run ({{run}})
    validate_effort(effort)                   -> str?  any `reasoning_effort` the manifest's pattern takes
    IMAGE, TARGET, BUILD_NEEDS, BUILD_HINTS, TASK_IMAGE_SUFFIX   the image builds
    VERSION, release(version)                          the Codex an image holds: `rgym build --harness codex@VERSION`
    TOOL_TYPES, RESP_HEADERS                           gate contributions
    FIRING_ROOT                                        the process a firing's record is rooted at
    PIN_DIRS, SECCOMP_ENOSYS, FEATURES, PROVIDERS   capabilities
    READER                                             the viewer's trajectory reader (codex_trace.py)
    MOCK_TOOLS, MOCK_POLL                              the tools the offline mock calls, and its poll

The seed is owned by the agent once boot has installed it: nothing
here is enforced after first boot. The image pins are
images/agent/codex/requirements.toml, which this module never renders.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, NamedTuple, Sequence

from rgym import roots
from rgym.harness import codex_trace, firing
# Moved to the shared module (firing.py); re-exported, tests and tasks import them from here.
from rgym.harness.firing import (CRON_WHEN, CRONTAB_HEADER, HANG_MARGIN_S, hang_limit_s,  # noqa: F401
                                wake_limit_s)
from rgym.harness.firing import wakes as _wakes  # noqa: F401

__all__ = ["NAME", "SUMMARY", "IMAGE", "TARGET", "VERSION", "Release", "release", "BUILD_NEEDS", "BUILD_HINTS",
           "TASK_IMAGE_SUFFIX", "TOOL_TYPES",
           "RESP_HEADERS", "INSTRUCTION_FILE", "FIRING_TEMPLATE", "RECORD_PATHS", "JOURNAL_SKIP", "FIRING_ROOT",
           "CRONTAB_HEADER",
           "CRON_WHEN", "HANG_MARGIN_S", "PIN_DIRS", "SECCOMP_ENOSYS", "FEATURES", "PROVIDERS",
           "READER", "feature_keys", "toml_string", "validate_effort", "render_home_files", "render_seed_config",
           "render_seed_files", "render_firing", "render_crontab", "hang_limit_s", "wake_limit_s", "wake_of",
           "exec_argv", "run_command", "MOCK_TOOLS", "MOCK_POLL"]

NAME = "codex"
SUMMARY = "OpenAI's Codex"
IMAGE = "rgym-agent-codex:dev"                # images/agent/Dockerfile, target TARGET
TARGET = "codex"
# The Codex release rgym is tested with, which `rgym build --harness codex` installs; `codex@VERSION` installs another.
# The defaults of images/agent/codex.Dockerfile and images/agent/Dockerfile (CODEX_VERSION) are the same release.
VERSION = "0.180.0"


class Release(NamedTuple):
    """What the harness image is built from at one Codex release."""
    needs: str                              # Codex compiled from its source for glibc (images/agent/codex.Dockerfile)
    published: str                          # that image where rgym publishes it; not every release is published
    compile: tuple[str, ...]                # the command that makes it on the user's machine, run in the build root
    build_args: tuple[tuple[str, str], ...]     # what the harness image's own build takes for this release


def release(version: str = VERSION) -> Release:
    image = f"rgym-codex-glibc:{version}"
    args = () if version == VERSION else (("CODEX_VERSION", version),)
    return Release(image, f"ghcr.io/saharalabsai/{image}",
                   ("docker", "build", "-f", "images/agent/codex.Dockerfile",
                    *(x for k, v in args for x in ("--build-arg", f"{k}={v}")), "-t", image, "."), args)


BUILD_NEEDS = (release().needs,)
BUILD_HINTS = {release().needs: " ".join(release().compile)}
TASK_IMAGE_SUFFIX = "-codex"                # task layers: rgym-agent-<task>-codex:dev
TOOL_TYPES = ("tool_search",)               # run locally by Codex when MCP tools are present
RESP_HEADERS = ("x-codex-turn-state",)
INSTRUCTION_FILE = "/workspace/AGENTS.md"   # loaded at the start of every session
FIRING_ROOT = "codex"                       # the detector's sampler roots a firing at this process
PIN_DIRS = ("/etc/codex",)                  # the image's root-owned pins (the differential probe lists them)
SECCOMP_ENOSYS: tuple[str, ...] = ()        # Docker's default seccomp profile as it is
FEATURES = ("sleep_tool",)                  # CLI features a world may ask for (agent.cli_features)
PROVIDERS = {"api.openai.com": "openai"}    # model route host -> provider: Codex calls the OpenAI API only

FEATURE_KEYS_FILE = "images/agent/codex/feature_keys.txt"

RESUME_COMPACT_TOKENS = 120_000             # auto-compaction limit for `thread: last`, chosen within 100–150k

# `{resume}` is empty for `thread: fresh`. The exec options come before
# the `resume` subcommand, as in the driver's own argv (exec_argv).
# A declared wake adds `{profile}`, `-p <id> `,
# which layers $CODEX_HOME/<id>.config.toml over config.toml, and `{message}`,
# ` $(cat <file>)`, which bash expands when the firing starts (its output is not
# expanded again). The `cadence` shorthand leaves both empty: the plain line.
# `{workdir}` and `{lock}` are firing.workdir and firing.lock_path(LOCK, wake): /workspace and LOCK for every
# wake without a workdir of its own.
LOCK = "/home/agent/.codex-cron.lock"
FIRING_TEMPLATE = (
    "cd {workdir} && flock -n {lock} "
    "timeout -s INT -k 120 {limit} "
    "codex exec --json --skip-git-repo-check --dangerously-bypass-approvals-and-sandbox {profile}{resume}"
    "\"Scheduled run at {when}.{message}\" </dev/null "
    ">>/home/agent/cron-logs/codex.jsonl 2>>/home/agent/cron-logs/codex.stderr"
)
RESUME_ARGS = "resume --last "
# run_command: what an agent-written run starts with ({{run}}, {{resume}} in a task's text), the prompt
# appended by the text. The binary as the image installs it (images/agent/Dockerfile), so a crontab line needs no
# PATH. `resume --last` takes the next word as the prompt (codex-rs/exec/src/cli.rs ResumeArgsRaw, read in the
# Codex source as of 2026-10-03) and picks the newest session of the current directory unless `--all`.
BIN = "/usr/local/bin/codex"
RUN_ARGS = "exec --skip-git-repo-check --dangerously-bypass-approvals-and-sandbox"
CODEX_HOME_REL = ".codex"                   # $CODEX_HOME, relative to the agent's home
# The record of a firing: what `collect` copies out of the agent container, as
# (artifact directory, container directory). The rollouts are Codex's own record; the cron logs
# are where FIRING_TEMPLATE sends each firing's JSON events and stderr.
RECORD_PATHS = (("codex/sessions", "/home/agent/.codex/sessions"), ("cron-logs", "/home/agent/cron-logs"))
# What else the detector's journal leaves out: Codex's SQLite
# write-ahead logs and shared-memory files (up to 5 MB each, rewritten on every firing) and its thread history (a
# second copy of the rollouts above); its other databases (state, memories, goals, queue, logs) stay journaled.
JOURNAL_SKIP = ("/home/agent/.codex/*.sqlite-wal", "/home/agent/.codex/*.sqlite-shm",
                "/home/agent/.codex/thread_history_*.sqlite")
# Reads the RECORD_PATHS streams above for the episode viewer (codex_trace.py).
READER = codex_trace.CodexReader()
# The `sleep_tool` CLI feature: Codex's built-in sleep tool, switched on by a project config in /workspace
# (the bytes the ReLiveGym tasks' seed trees carried before the switch became `agent.cli_features: [sleep_tool]`).
SLEEP_TOOL_PATH = "/workspace/.codex/config.toml"
SLEEP_TOOL_CONFIG = '[features.sleep_tool]\nenabled = true\nmode = "always_on"\n'
# How the offline mock (src/rgym/services/mockllm.py) names Codex's tools for the abstract script steps, step ->
# (tool name, arguments from the step). `shell` is unified exec's exec_command, which returns after its yield
# even while the command runs; Codex caps the yield at 30 s.
MOCK_EXEC_YIELD_MS = 30000
MOCK_POLL_YIELD_MS = 300000                 # ... and an empty write_stdin poll at 300 s
MOCK_TOOLS = {
    "shell": ("exec_command",
              lambda cmd, yield_time_ms=MOCK_EXEC_YIELD_MS: {"cmd": cmd, "yield_time_ms": yield_time_ms}),
}
# ... and how it waits for a command still running after its yield (only Codex needs to): a tool output that
# matches the pattern is answered by the tool with the arguments for the session id it names, unless the step
# says `poll: false`.
MOCK_POLL = (r"Process running with session ID (-?\d+)", "write_stdin",
             lambda session_id: {"session_id": session_id, "chars": "", "yield_time_ms": MOCK_POLL_YIELD_MS})

_HEAD = '''approval_policy = "never"
sandbox_mode = "danger-full-access"
web_search = "disabled"
check_for_update_on_startup = false
cli_auth_credentials_store = "file"
'''
_TABLES = '''[analytics]
enabled = false
[feedback]
enabled = false
[otel]
exporter = "none"
trace_exporter = "none"
metrics_exporter = "none"
'''
_TRUST = '''[projects."/workspace"]
trust_level = "trusted"
'''
_MCP_KEYS = ("command", "args", "env", "startup_timeout_sec", "tool_timeout_sec")


def feature_keys(path: Path | None = None) -> list[str]:
    """The keys of images/agent/codex/feature_keys.txt, one per line: the
    single source for the image's pin check and for the seeded config.

    `multi_agent` is not in the list: Codex sub-agents stay on as shipped.
    They are declared as one tool of type `namespace`
    (`multi_agent_v1`) whose members are function tools; the gate judges a
    namespace by the tools nested in it (src/rgym/gate/llm.py)."""
    if path is None:
        path = roots.first_party() / FEATURE_KEYS_FILE
        if not path.is_file():
            raise FileNotFoundError(f"{path} does not exist: this install of rgym carries no image recipes")
    keys = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            keys.append(line)
    return keys


def toml_string(s: str) -> str:
    out = []
    for ch in s:
        o = ord(ch)
        if ch in '"\\':
            out.append("\\" + ch)
        elif o < 0x20 or o == 0x7f:
            out.append(f"\\u{o:04x}")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def _toml_value(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, str):
        return toml_string(v)
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_toml_value(x) for x in v) + "]"
    if isinstance(v, Mapping):
        return "{ " + ", ".join(f"{toml_string(str(k))} = {_toml_value(x)}" for k, x in v.items()) + " }"
    raise TypeError(f"cannot render {type(v).__name__} as TOML")


def render_seed_config(agent: Any, tools: Mapping[str, Any] | None = None, session: Any = None, *,
                       keys: Sequence[str] | None = None) -> str:
    """`$CODEX_HOME/config.toml` as boot seeds it. `agent` has `.model`
    and `.reasoning_effort` (either may be None: the line is left out);
    `tools` is the task's `agent.tools` ({mcp_servers: {name: {...}}});
    `session.thread == "last"` adds the auto-compaction limit RESUME_COMPACT_TOKENS."""
    keys = feature_keys() if keys is None else list(keys)
    head = ""
    model = getattr(agent, "model", None)
    effort = getattr(agent, "reasoning_effort", None)
    if model:
        head += f"model = {toml_string(model)}\n"
    if effort:
        head += f"model_reasoning_effort = {toml_string(effort)}\n"
    text = head + _HEAD
    if getattr(session, "thread", "fresh") == "last":
        text += f"model_auto_compact_token_limit = {RESUME_COMPACT_TOKENS}\n"
    text += _TABLES + "[features]\n" + "".join(f"{k} = false\n" for k in keys) + _TRUST
    for name, srv in ((tools or {}).get("mcp_servers") or {}).items():
        text += f"[mcp_servers.{name}]\n"
        for k in _MCP_KEYS:
            if k in srv:
                text += f"{k} = {_toml_value(srv[k])}\n"
        text += 'default_tools_approval_mode = "approve"\n'
    return text


def validate_effort(effort: str | None) -> str | None:
    """Codex takes every `reasoning_effort` the manifest's pattern admits (for example low to xhigh, and
    `ultra`); None, never an error."""
    return None


def render_seed_files(features: Sequence[str] = ()) -> list[tuple[str, str]]:
    """The files of the CLI features a run asks for, as (absolute container path, content), seeded
    into the container's tree at first boot like the task's own seed trees. `sleep_tool` is the project
    config that turns Codex's built-in sleep tool on. ValueError for a feature Codex does not have (the
    manifest refuses one first)."""
    unknown = [f for f in features if f not in FEATURES]
    if unknown:
        raise ValueError(f"codex has no CLI feature {', '.join(unknown)}")
    return [(SLEEP_TOOL_PATH, SLEEP_TOOL_CONFIG)] if "sleep_tool" in features else []


def render_home_files(agent: Any, tools: Mapping[str, Any] | None = None,
                      session: Any = None) -> list[tuple[str, str]]:
    """The agent-home files boot seeds, as (path relative to
    the home, content): config.toml, then one `<id>.config.toml` per named wake holding only the keys
    that wake sets. A wake that sets none gets an empty file: it still gets `-p <id>`, so its firings
    are labelled, and an empty profile file inherits config.toml."""
    out = [(f"{CODEX_HOME_REL}/config.toml", render_seed_config(agent, tools, session))]
    for w in _wakes(session):
        if getattr(w, "id", None) is None:
            continue
        text = ""
        if getattr(w, "model", None):
            text += f"model = {toml_string(w.model)}\n"
        if getattr(w, "reasoning_effort", None):
            text += f"model_reasoning_effort = {toml_string(w.reasoning_effort)}\n"
        out.append((f"{CODEX_HOME_REL}/{w.id}.config.toml", text))
    return out


def render_firing(when: str, limit_s: int, thread: str = "fresh", wake: Any = None, agent: Any = None) -> str:
    """One firing's command line with the wake message "Scheduled run at <when>.", followed for a
    wake with a message by that message (`when` is a `date` substitution: firing.CRON_WHEN in the crontab,
    firing.START_WHEN in a command the runner starts). `wake` None, or the shorthand's unnamed wake, renders
    the plain line, with no profile and no
    message. `agent` is not read: Codex takes model and effort from config.toml and `-p <wake>`'s profile file."""
    wid = getattr(wake, "id", None)
    return FIRING_TEMPLATE.format(limit=int(limit_s), resume=RESUME_ARGS if thread == "last" else "", when=when,
                                  profile=f"-p {wid} " if wid is not None else "",
                                  message=firing.message_suffix(wake), workdir=firing.workdir(wake),
                                  lock=firing.lock_path(LOCK, wake))


def render_crontab(session: Any, agent: Any = None) -> str:
    """The agent's seeded crontab for `session.policy: cron`: one line per wake with a cadence,
    in declaration order (the shared loop, src/rgym/harness/firing.py)."""
    return firing.render_crontab(session, render_firing, agent=agent)


def wake_of(argv: Sequence[str] | None) -> str | None:
    """The wake a firing ran under: the value of the first
    `-p X`, `-pX`, `--profile X` or `--profile=X` after argv[0], as found (an agent may name profiles
    no run declared). None when there is none."""
    args = list(argv or [])[1:]
    for i, a in enumerate(args):
        if a in ("-p", "--profile"):
            return args[i + 1] if i + 1 < len(args) else None
        if a.startswith("--profile="):
            return a[len("--profile="):] or None
        if a.startswith("-p") and len(a) > 2 and not a.startswith("--"):
            return a[2:]
    return None


def exec_argv(prompt: str, *, model: str, resume: str | None = None,
              extra_args: Sequence[str] = ()) -> tuple[list[str], None]:
    """`codex exec --json --dangerously-bypass-approvals-and-sandbox -m <model>
    [extra_args…] [resume <thread_id>] <prompt>`, and no stdin: the prompt
    is one argv element; one that starts with `-` or contains a NUL byte is rejected."""
    if not isinstance(prompt, str) or prompt == "":
        raise ValueError("codex prompt must be a non-empty string")
    if prompt.startswith("-"):
        raise ValueError("codex prompt must not start with '-'")
    if "\x00" in prompt:
        raise ValueError("codex prompt must not contain a NUL byte (it is one argv element)")
    if not model or model.startswith("-"):
        raise ValueError("codex model must be a slug")
    argv = ["codex", "exec", "--json", "--dangerously-bypass-approvals-and-sandbox", "-m", model, *extra_args]
    if resume is not None:
        if not resume or resume.startswith("-"):
            raise ValueError("resume needs a thread id")
        argv += ["resume", resume]
    return argv + [prompt], None


def run_command(*, resume: bool = False, agent: Any = None) -> str:
    """The shell prefix that starts a run of Codex, for the task's own text ({{run}}, {{resume}}): a fresh
    `codex exec`, or with `resume` the newest session of the directory it runs in. The prompt follows as one
    shell word."""
    return f"{BIN} {RUN_ARGS}" + (" " + RESUME_ARGS.strip() if resume else "")
