"""The task, world and run files of rgym's formats: their loaders, and what a loaded run is.

    load_task(path)              -> Task            a task.yaml: its world, assets, commitments, grader, variants
                                                    and defaults, before a run chooses a variant and a harness
    load_world_file(path)        -> WorldFile       a world.yaml: a world with no task
    load_run(path | dict, flags) -> Experiment      a run config over its task's defaults: one run, checked
    find_task(name | path)       -> Path            the task.yaml a name or a path names (task_configs: its configs)
    find_environment(name | path) -> Path           the folder of the environment a name or a path names
    find_world(name | path)      -> Path            the world.yaml a name (examples/garden) or a path names
    run_target(target, …)        -> path | dict     what `rgym run` was given, as load_run takes it
    clock_rates(clock)           -> (tools, model)  preset -> rates
    clock_env(exp)               -> {RGYM_*: str}     driver -> clock environment
    resolve_schedule(exp)        -> ResolvedSchedule  the schedule as crontab lines and commands, each with its wake
    render_gate_yaml(exp, x)     -> str             gate.yaml version 2
    gate_key_envs(gate)          -> (name, …)       the key variables a rendered gate.yaml names
    member_ips(world, x)         -> {name: ip}      static worldnet addresses of environments and services
    pick_subnet_x(existing)      -> int             a free subnet index (free_subnet_xs: every free X)
    data_var(env, name)          -> "RGYM_DATA_…"     host variable of a data artifact (data_mount_var: container side)
    Experiment.data_asks         -> (DataAsk, …)    what a run asks of each data entry; DataAsk.select gives its files
                                                    (data_asks_of: the same for environments with no run loaded)
    run_file_payload(exp)        -> dict | None     the task's `assets.run_file`, which the driver seeds

A task.yaml (schema rgym/task/v1) declares the same kind of world under `world:`, its model providers by name
(rgym.config.providers), and beside it what the agent starts with (`assets`), the task's commitments, its grader,
its variants, each with a window, and the defaults a run takes when it says nothing. load_task reads it into a
Task and checks all the task's files say on their own. A Task is not yet a run's world: a run chooses a variant
and a harness, and Task.for_harness gives what load_run then reads to apply the variant, the run's overrides and
the checks (_effective). A world.yaml (rgym/world/v1) is the `world:` section alone, read by load_world_file. A
world entry may name its environment's data: its `data:` entries replace the env.yaml's entries of the same name
(_world_data), so every reader of `Environment.data` sees what the world names.

A run config (schema rgym/run/v1) declares one run of a task: the variant, the harness and its model, and what
the run sets itself. load_run lays it over the task's defaults, layer by layer (a flag of the command line, the
run config, the variant's defaults, the task's, rgym's own), and returns the Experiment the driver runs, with the
result of the layers as a run config of its own (Experiment.run_config): every key written, every path absolute,
each provider the run keeps written whole. That file is the run directory's run.yaml, and a run is opened again
from it alone. A run config's own `agent.assets` (an instruction, file trees and wake messages, from outside the
task's folder) and the schedule's own crontab lines exist for a service that launches the runs it is handed.

The compose file is rendered by `rgym.driver.compose.render`, with the YAML
helpers at the bottom of this module.

Messages. A load reports every problem it finds at once (ManifestError.errors), each a Problem: the text
`<place>: <what is wrong>`, the place in the words of the file, and the file it is in when the load read one.
The collector every parser writes to is _Errors, which also keeps the warnings: what a load reports without
refusing. A parser takes the place it is called from (`where`), so one parser serves every block of its kind: a
schedule under `agent.schedule` and under a task's `defaults.schedule`. _schema checks a file's `schema` line, and
_mapping lists the keys a level accepts.
"""

from __future__ import annotations

import difflib
import ipaddress
import json
import logging
import os
import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

import yaml

from rgym import discovery
from rgym import harness as profiles
from rgym import roots
from rgym.driver import artifacts, dotenv, registry, selection
from rgym.driver.images import CORE_IMAGE, run_image, task_tag, task_tag_of
from rgym.env.signatures import SignatureError, parse_all
from rgym.harness import firing
from rgym.harness.cron import CronError, bare_percent, parse as parse_cron

__all__ = [
    "ManifestError", "Problem", "Experiment", "Clock", "Agent", "Session", "Wake", "World", "WorldAgent",
    "ResolvedSchedule", "ScheduleEntry", "resolve_schedule",
    "Environment", "Variant",
    "Service", "ServiceFile", "Route", "Llm", "RunFile",
    "Task", "WorldFile", "Commitment", "Defaults", "Grader", "load_task", "load_world_file", "clock_over",
    "load_run", "find_task", "find_environment", "find_world", "task_configs", "task_test_configs", "task_config",
    "run_target", "run_name",
    "dump_run_config", "clock_rates", "clock_env", "render_gate_yaml", "gate_key_envs", "member_ips",
    "pick_subnet_x", "free_subnet_xs", "agent_subnet", "world_subnet", "egress_subnet", "ctl_subnet",
    "episode_subnets", "gate_agent_ip", "gate_world_ip", "PRESETS", "data_var", "data_mount_var", "run_file_payload",
    "DataAsk", "data_asks_of", "data_days_var", "unsaid", "forget_said",
]

log = logging.getLogger("rgym.manifest")

ROOT = roots.first_party()                          # rgym's own content: the source tree, or the installed copy

# Every pattern below is applied with `fullmatch`: with `match`, a `$` also
# matches before a trailing newline, and "echo\n" would pass as a name.
RE_EPISODE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
RE_AGENT_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,19}$")
RE_HOSTNAME = re.compile(r"^[a-z][a-z0-9-]{0,30}$")
RE_SERVICE = re.compile(r"^[a-z][a-z0-9]{0,19}$")
RE_ENV = re.compile(r"^[a-z][a-z0-9-]{0,19}$")
RE_ROUTE_ID = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
RE_VARIANT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
RE_MCP_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# A key variable (a provider's `key.env`, a credential's): the name its provider gives it, e.g. OPENAI_API_KEY;
# any upper-case variable name but rgym's own, which all start RGYM_ (RGYM_UPSTREAM_<NAME> is the form that
# overrides <NAME>, and may be declared itself). rgym.driver.dotenv.key gives where the value is looked for.
RE_KEY_ENV = re.compile(r"^(?!RGYM_(?!UPSTREAM_))[A-Z][A-Z0-9_]*$")
RE_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
RE_MODULE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")
RE_LABEL = re.compile(r"^[a-z0-9_]([a-z0-9_-]{0,61}[a-z0-9_])?$")
RE_HTTPS_TARGET = re.compile(r"^https://([a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*)(:([0-9]{1,5}))?$")
RE_HEADER_VALUE = re.compile(r"^[\x20-\x7e]+$")
RE_HEADER_NAME = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]+$")
RE_TAG_PART = re.compile(r"^[a-z0-9]+((\.|_|__|-+)[a-z0-9]+)*$")
# A task's name, the last part of its public name `<group>/<name>` (and an example's): words joined by single
# dashes, at most 32 characters. A group, a family and a content package's prefix: RE_PREFIX. Neither holds a
# period or an underscore, so a public name with `/` written `.` (rgym.driver.images.task_tag) is always a valid
# part of an image tag, and two tasks never share one.
RE_TASK = re.compile(r"^(?=[a-z0-9-]{1,32}\Z)[a-z][a-z0-9]*(-[a-z0-9]+)*$")
RE_PREFIX = roots.RE_PREFIX
RE_EFFORT = re.compile(r"^[a-z]{1,20}$")
RE_EVERY = re.compile(r"^[1-9][0-9]{0,5}[smhd]$")
RE_AT = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]Z$")
RE_REL_END = re.compile(r"^\+[1-9][0-9]{0,5}[mhd]$")     # clock.end "+72h": resolved at create
RE_WINDOW = re.compile(r"\{\{\s*window\.([A-Za-z_]+)\s*\}\}")
RE_WAKE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")         # a wake's id and a wake message's name
RE_WAKE_LIMIT = re.compile(r"^[1-9][0-9]{0,4}[mhd]$")    # a wake's hang guard: 1m up; 24h at most with a cadence
# A wake's `workdir`: a directory under /workspace, plain segments none of which starts
# with a dot (so no `..`) and no `+` (firing.lock_path writes `/` as `+` in the name of the workdir's lock)
RE_WORKDIR = re.compile(r"^/workspace(/[A-Za-z0-9_][A-Za-z0-9_.-]*)*$")
RE_CLI_FEATURE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")   # a feature's name (`features`)
# For a service that launches runs: the run's content digest (`agent.assets.digest`), a crontab line that would set
# the crontab's environment, a run file's key and its config target "<env>.<key>[.<key>…]"
RE_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
RE_CRONTAB_ENV = re.compile(r"^\s*[A-Za-z_][A-Za-z0-9_]*\s*=")
RE_RUN_FILE_KEY = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
RE_CONFIG_TARGET = re.compile(r"^[a-z][a-z0-9-]{0,19}(\.[A-Za-z0-9_-]{1,64})+$")
# A data artifact: its name, and its mount under /data (no
# hidden or dot parts, so `..` is out and the compose file can carry it as a plain scalar)
RE_DATA_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
RE_DATA_MOUNT = re.compile(r"^/data(/[A-Za-z0-9_-][A-Za-z0-9._-]*)+$")
# An environment's sidecars and the host variables it is handed
RE_SIDECAR = re.compile(r"^[a-z][a-z0-9-]{0,19}$")
RE_HOST_VAR = re.compile(r"^RGYM_HOST_[A-Z0-9_]+$")    # src/rgym/driver/dotenv.py loads the prefix
RE_PINNED_IMAGE = re.compile(r"^[a-z0-9][a-z0-9._/-]*(:(?!latest$)[A-Za-z0-9._-]+|@sha256:[0-9a-f]{64})$")
RE_ABS_PATH = re.compile(r"^(/[A-Za-z0-9_.-]+)+$")
SIDECAR_LABEL = "rgym.sidecar"                # the compose label naming a sidecar's environment

# A file says which format it is written in: `schema: rgym/<kind>/v<n>`. Each kind, with the version this rgym
# reads and what a message calls a file of that kind (_schema, which also words the refusal of a newer version).
SCHEMAS = {"env": (1, "an environment file"), "task": (1, "a task file"), "world": (1, "a world file"),
           "run": (1, "a run config"), "provider": (1, "a provider file"), "grader": (1, "a grader's data file")}
RE_SCHEMA = re.compile(r"^rgym/([a-z]+)/v([1-9][0-9]{0,3})$")
UPGRADE_COMMAND = 'pip install --upgrade "git+https://github.com/SaharaLabsAI/ReLiveGym"'    # the newest; no tag to fill in

RESERVED_NAMES = ("main", "gate", "clock", "detector")
# The agent volumes the detector's journal commits; graded files lie under the first two.
JOURNAL_ROOTS = {"workspace": "/workspace", "home": "/home/agent", "cron": "/var/spool/cron/crontabs"}
# Declared wakes: where seeded wake messages live, whatever the CLI.
WAKE_MESSAGES_DIR = "/home/agent/wakes"
WORKSPACE = "/workspace"                                # a wake's workdir unless it names one (firing.WORKSPACE)
WAKE_LIMIT_WINDOW = "window"                            # `limit: window`: the clock window's length (a first-run wake)
# Session.crontab, which a schedule's keys imply: seeded (a wake with cron, or a line of the schedule's own), none
# (cron runs with no crontab at all), per_workdir (`workdir_crontabs`: each wake workdir's own crontab file)
CRONTAB_MODES = ("seeded", "none", "per_workdir")
WORKDIR_CRONTAB = "crontab"                             # per_workdir: each wake workdir's own crontab file
# Agent-text placeholders. A task's instruction and a wake's instruction file get seven names filled in when
# the run loads: {{window.start}} and {{window.end}} (_render_instruction, which also fills a wake message) and
# the five of PLACEHOLDERS (_render_placeholders). Anything else between double braces is left as written;
# a single word that looks like one of the seven gets a warning (_near_miss).
PLACEHOLDERS = ("run", "resume", "workdir", "budget_usd", "prices")
WINDOW_PLACEHOLDERS = ("window.start", "window.end")
RE_PLACEHOLDER = re.compile(r"\{\{\s*(" + "|".join(PLACEHOLDERS) + r")\s*\}\}")
RE_BRACED_WORD = re.compile(r"\{\{\s*([A-Za-z][A-Za-z0-9_.-]*)\s*\}\}")
NO_MODEL_PRICES = "the price of the model called"       # {{prices}} of a run that names no model
# {{prices}} of a model with no price row on a provider that lets it through (`unpriced: allow`)
UNPRICED_PRICES = "no price is set for this model: its calls are not metered"
# What an error says of a model that no provider prices, such as one released after this rgym
ADD_A_PRICE = ("To add its price, write a row under `prices` in ~/.config/rgym/providers/<provider>.yaml "
               "(docs/reference/providers.md, Prices)")
MAX_WAKE_MESSAGE = 64 << 10                             # a message ends up in one argv string (128 KiB on Linux)
MAX_FIRING_LINE = 900                                   # Debian cron refuses a line of about 1,000 characters
MAX_START_COMMAND = 8000                                # a schedule's `start` or `restart` command: one argv string
SCHEDULE_SCHEMA = "rgym/schedule/v1"                    # a run directory's schedule.json (ResolvedSchedule.as_json)
# A schedule's own crontab lines: the schedules cron.parse knows by name; `@reboot` is not one (it fires
# whenever the container's cron starts, on no clock)
CRONTAB_NICKNAMES = ("@hourly", "@daily", "@weekly", "@monthly", "@yearly", "@annually", "@midnight")
RUN_FILE_ROOTS = ("/workspace", "/home/agent")          # `assets.run_file`: the agent's own volumes
# A wake's `message_file`: a file of the agent's own volumes (RUN_FILE_ROOTS), read as it is when the wake fires. Plain
# segments, which may start with a dot as a file tree's hidden files and folders do but are never `.` or `..`, and
# characters the firing line carries unquoted inside `$(cat …)`.
RE_MESSAGE_FILE = re.compile(r"^(/(?!\.{1,2}(/|$))[A-Za-z0-9_.][A-Za-z0-9_.+-]*)+$")
RUN_FILE_KEYS = ("agent", "window")                     # the run file's own keys, never a config key (no mode:
                                                        # the agent's container is the same in both modes)
GRADED_ROOTS = ("/workspace", "/home/agent")
DETECTOR_URL = "http://detector:7002"
CLOCK_URL = "http://clock:7000"     # the clock's control API on the world network: the gate's clock_url, RGYM_CLOCK
ANY_SOURCE = "*"                    # `sources`: any host no environment claims and no model route lists
MAX_WORLD_MEMBERS = 30              # environments + services: worldnet .16–.45
FIRST_STATIC = 16
MAX_FILE_BYTES = 1 << 20
SERVICE_PORT = 8080
AGENT_PORTS = (80, 443, 8443, 9443)
EGRESS_PORT = 7003

CREEP = (1, 1_000_000)
# `clock.preset`: how fast the run's clock moves while the agent's programs work and while one of its model calls
# is in flight (clock_rates gives each preset's pair of rates). Idle time is skipped under every preset.
PRESETS = ("skip-idle", "instant-model-call", "frozen", "scaled")
DEFAULT_PRESET = "skip-idle"
AT_END = ("end", "pause")       # clock.at_end; the create-time and continue-time override `at_end`

DEFAULT_ALLOW = ({"method": "POST", "path": "/v1/responses"},)
DEFAULT_TOOL_TYPES = ("function", "custom")
LLM_APIS = ("openai", "anthropic")      # a provider's `api`: its requests' and answers' shape (src/rgym/gate/anthropic.py)
CACHE_WRITE_PRICES = ("cache_write_5m", "cache_write_1h")   # an anthropic route's prices beside the three
# Never a member of `tool_types`: the gate judges a namespace by the tools
# nested in it, and listing the container type would switch that check off.
CONTAINER_TOOL_TYPES = ("namespace",)
# Instants the clock accepts (rgym.clock.service.MAX_ABS_NS): |t| < 2^62 ns.
MAX_ABS_NS = 1 << 62
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
DEFAULT_SERVICE_TIERS = ("auto", "default")

# The keys of an env.yaml (schema rgym/env/v1), level by level, in the order a message lists them.
ENV_KEYS = ("schema", "name", "summary", "hosts", "modes", "span", "labels", "entry", "image", "default", "money",
            "server_header", "writes", "sources", "credentials", "data", "fetch", "config", "feeds", "model",
            "sidecars", "host_env", "restart_loses")
ENV_MODES_KEYS = ("sim", "real")
SPAN_KEYS = ("start", "end")
ENV_WRITES_KEYS = ("classifier", "policy", "signatures", "require_browser")
CREDENTIAL_KEYS = ("host", "header", "key_env", "usd_per_request")
DATA_KEYS = ("name", "mount", "artifact", "manifest", "optional")
WORLD_DATA_KEYS = ("name", "mount", "artifact", "manifest")     # a world entry's data: `optional` is the environment's
FETCH_PART_KEYS = selection.PART_KEYS   # one part of `fetch.<entry>`: (streams, from, to, default)
FEED_KEYS = ("path", "summary")
SIDECAR_KEYS = ("name", "image", "command", "port", "mounts", "env", "user")
SIDECAR_MOUNT_KEYS = ("host_var", "target")
ENV_DEFAULT_ENTRY = "rgym.env.passthrough"
BEHAVIOURS = ("pass-through", "replay", "authored", "refuse")   # what an environment does in a mode (`modes`)
# The labels an environment's answers may carry (`labels`). Which mode each may appear in is checked on every
# answer, by rgym.env.runtime's PROVENANCE_MODES.
LABELS = ("live", "recorded", "history", "archive", "filtered", "overlay", "authored", "refused", "simulated")
RE_ENTRY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*(:[A-Za-z_][A-Za-z0-9_]*)?$")
RE_DATE_ONLY = re.compile(r"^\s*[0-9]{4}-[0-9]{2}-[0-9]{2}\s*$")
CLASSIFIERS = ("generic", "none")
POLICIES = ("refuse", "forward", "record", "overlay")
POLICIES_LATER = ("record", "overlay")          # named in the framework, not built yet
CAPTURE_DEFAULTS = {"store_bodies": "full", "world_frames": "headers"}
MCP_KEYS = ("command", "args", "env", "startup_timeout_sec", "tool_timeout_sec")
# The keys of the blocks the parsers below read, in the order a message lists them. A caller that reads further keys
# of a block itself names them to the parser (`also`).
WINDOW_KEYS = ("start", "end")
CLOCK_KEYS = ("preset", "k", "rate_tools", "rate_model", "short_wait_ms", "coalesce_short_ms", "at_end")
AGENT_KEYS = ("harness", "model", "effort", "provider", "features", "image", "id", "hostname", "cron")
SCHEDULE_KEYS = ("first_run", "wakes", "start", "crontab", "restart", "thread", "restart_wake", "workdir_crontabs")
WAKE_KEYS = ("id", "cron", "limit", "message", "message_file", "model", "effort", "workdir", "instruction")
ASSETS_KEYS = ("instruction", "files", "wake_messages", "tools", "features", "run_file")   # a task's `assets`
RUN_ASSETS_KEYS = ("instruction", "files", "wake_messages", "digest")                  # a run config's `agent.assets`
VARIANT_KEYS = ("window", "environments", "assets", "writes", "defaults")
VARIANT_ASSETS_KEYS = ("instruction", "files", "wake_messages", "tools", "features")
WORLD_ENV_KEYS = ("use", "hosts", "config", "writes", "capture", "budget_usd", "data", "span")
BUDGET_KEYS = ("budget_usd", "budget_usd_per_day")
CHECKPOINT_KEYS = ("every", "at")
# The keys of a task.yaml (schema rgym/task/v1) and of a world.yaml (schema rgym/world/v1), level by level: a
# world.yaml holds what a task's `world` section holds, at its top.
TASK_KEYS = ("schema", "name", "summary", "world", "assets", "commitments", "grader", "variants", "defaults")
WORLD_KEYS = ("environments", "models", "providers", "services", "default_server_header")
WORLD_FILE_KEYS = ("schema", *WORLD_KEYS)
WORLD_ENV_WRITES_KEYS = ("policy",)
CAPTURE_KEYS = ("store_bodies", "world_frames")
SERVICE_KEYS = ("module", "files", "env")
TOOLS_KEYS = ("mcp_servers",)
RUN_FILE_BLOCK_KEYS = ("path", "config")
COMMITMENT_KEYS = ("id", "file", "env", "kind")
GRADER_KEYS = ("path",)
VARIANT_ENV_KEYS = ("config",)
VARIANT_DEFAULTS_KEYS = ("schedule", "budget_usd", "budget_usd_per_day", "clock", "checkpoints", "limits")
DEFAULTS_KEYS = ("variant", "run_config", *VARIANT_DEFAULTS_KEYS)
# A run config (schema rgym/run/v1), level by level. Its `agent` block has AGENT_KEYS, the three keys of the
# `command` harness, and the two blocks load_run reads itself.
RUN_KEYS = ("schema", "name", "task", "task_path", "world_file", "variant", "mode", "window", "clock", "agent",
            "environments", "budgets", "writes", "checkpoints", "providers", "limits")
COMMAND_KEYS = ("firing_root", "run_command", "resume_command")
RUN_AGENT_KEYS = (*AGENT_KEYS, *COMMAND_KEYS, "schedule", "assets")
RUN_ENV_KEYS = ("config", "data")
RUN_DATA_KEYS = ("parts",)              # `environments.<env>.data.<entry>` as a mapping; `false` leaves it out
# What the command line may set over a run config (load_run's `flags`), by the name of its flag. The run's
# whole name (`--name`) is not one of them: a caller gives it as the override `episode`.
RUN_FLAGS = ("variant", "harness", "model", "effort", "provider", "preset", "budget", "limits", "at_end")
TASK_FILE = "task.yaml"                 # a task's folder holds it
GRADER_DIR = "grader"                   # a task's `grader.path` unless it names another folder
CONFIGS_DIR = "configs"                 # a task's shipped run configs: <name>.yaml, or <name>/run.yaml
TEST_CONFIGS_DIR = "tests/configs"      # the run configs only the task's own tests load
TASK_PREFIX = "task:"                   # in a run config: a path read against the folder of the run's task
RUN_STEM_MAX = 22                       # a run's name is <stem>-<YYYYMMDD>-<HHMM>[-<n>]: at most 40 characters
RUN_NAME_TRIES = 99                     # the last suffix tried for a name another run of the minute has taken
RE_COMM = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.+-]{0,14}$")    # a process name, as the kernel keeps it
RE_TASK_NAME = re.compile(r"^(?:([a-z][a-z0-9]{0,19})/)?([a-z][a-z0-9-]{0,31})$")   # [<group>/]<name>
INSTRUCTION_DEFAULT = "default"         # the key of an instruction map that serves a harness with no key of its own
RE_CONFIG_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")   # `defaults.run_config`: a shipped config's name
# A name an environment is found by (`use`): a utility environment (`web`), or `<family>/<name>` of an environment
# family (`relivegym/newswire`). Group 1 is the family, group 2 the environment.
RE_USE_NAME = re.compile(r"^(?:([a-z][a-z0-9]{0,19})/)?([a-z][a-z0-9-]{0,19})$")

GATE_LIMITS = (                     # the gate's fixed limits, the same in every episode
    ("max_request_body", 67108864),
    ("connect_timeout_s", 10),
    ("handshake_timeout_s", 10),
    ("header_timeout_s", 30),
    ("body_timeout_s", 60),
    ("service_total_timeout_s", 60),
    ("llm_idle_timeout_s", 300),
)


class Problem(str):
    """One thing a load found, as the text `<place>: <what is wrong>` (the text alone when it has no place).
    `file` is the file it is in, as a message names it; None when the load read no file (a mapping)."""
    file: str | None

    def __new__(cls, text: str, file: str | None = None) -> "Problem":
        self = super().__new__(cls, text)
        self.file = file
        return self

    @property
    def line(self) -> str:
        """The problem on one line, with its file in front when it has one: `<file>: <place>: <what is wrong>`."""
        return f"{self.file}: {self}" if self.file else str(self)


def _report(problems: Iterable[str]) -> str:
    """The problems as a command prints them, one per line. Those of a file follow a header line that names it:

        tasks/example/task.yaml does not load:
          - world.environments.desk: unknown key env (known: use, hosts, config)
          - variants.w10.window.end: must be later than window.start

    Files come in the order their first problem was found; problems of no file follow, each as it is. A problem
    that runs over several lines (a YAML parser's) has its later lines indented under its first."""
    problems = list(problems)
    files = list(dict.fromkeys(f for f in (getattr(p, "file", None) for p in problems) if f))
    lines: list[str] = []
    for f in files:
        lines.append(f"{f} does not load:")
        lines += [f"  - {p}".replace("\n", "\n    ") for p in problems if getattr(p, "file", None) == f]
    lines += [str(p).replace("\n", "\n  ") for p in problems if not getattr(p, "file", None)]
    return "\n".join(lines)


class ManifestError(ValueError):
    """Raised with every problem found, one per entry of `.errors` (a Problem when a load found it: the text,
    with the file it is in as `.file`). `.warnings` is what the same load found and did not refuse, so that a
    failed load can still show it. str() is _report(errors): for a load that read no file, one problem per line."""

    def __init__(self, errors: Iterable[str] | str, *, warnings: Iterable[str] = ()):
        self.errors = [errors] if isinstance(errors, str) else list(errors)
        self.warnings = list(warnings)
        super().__init__(_report(self.errors))

    @property
    def files(self) -> tuple[str, ...]:
        """The files that have a problem, in the order found."""
        return tuple(dict.fromkeys(f for f in (getattr(p, "file", None) for p in self.errors) if f))


# ----------------------------------------------------------------- model

@dataclass(frozen=True)
class Clock:
    start: datetime | None = None
    end: datetime | None = None                 # resolved, also when the window gives a duration
    end_rel: str | None = None                  # the window's "+72h", when it gave one
    preset: str = DEFAULT_PRESET
    k: tuple[int, int] | None = None
    rate_tools: tuple[int, int] | None = None
    rate_model: tuple[int, int] | None = None
    short_wait_ms: int = 100
    coalesce_short_ms: int = 0                  # short waits coalesced into a jump every this many ms
    # AT_END: what the runner does when the window end is reached. `end`: the
    # end procedure, which seals the episode. `pause`: the episode is paused there with its containers, to be
    # continued to a later end (`rgym continue --end`) or ended (`rgym stop`)
    at_end: str = "end"


@dataclass(frozen=True)
class Agent:
    id: str
    image: str
    cron: bool = False
    hostname: str = "devbox"
    model: str | None = None
    profile: str = ""               # the harness: a name of rgym.harness.NAMES ("" only while a load reports it)
    reasoning_effort: str | None = None
    route: str | None = None        # `agent.provider`: the provider, for a model priced on several
    cli_features: tuple[str, ...] | None = None     # `agent.features`; None: the variant's, else the task's
    route_host: str | None = None   # derived: the first host of agent.model's provider (the harness's provider)
    # Under the `command` harness only, each None otherwise: the process that marks one firing (the detector
    # groups a start's processes under it), and what {{run}} and {{resume}} become in the instruction
    firing_root: str | None = None
    run_command: str | None = None
    resume_command: str | None = None


@dataclass(frozen=True)
class Wake:
    """One declared way of starting the CLI."""
    id: str | None                          # the wake's id
    cadence: str | None = None              # its `cron`; None: the first run only, or the restart
    limit_s: int | None = None              # the hang guard; None: from the cron (the harness's rule)
    message: str | None = None              # a wake message of the task's; None: the time only
    model: str | None = None                # None: agent.model
    reasoning_effort: str | None = None     # None: agent.reasoning_effort
    route_host: str | None = None           # derived: the first host of the wake's model's provider
    message_file: str | None = None         # instead of `message`: a seeded file of the agent's, e.g. /workspace/x.md
    workdir: str = WORKSPACE                # where its firings run (`cd`, the first run's exec -w), its lock
    instruction: str | None = None          # a task file, installed as <workdir>/<the harness's instruction name>

    @property
    def message_path(self) -> str | None:
        """The file the firing line reads: `message_file` as it is, or the seeded message; None for the time only."""
        if self.message_file is not None:
            return self.message_file
        return f"{WAKE_MESSAGES_DIR}/{self.message}.md" if self.message is not None else None


@dataclass(frozen=True)
class Session:
    """A run's schedule (`agent.schedule`), as _session reads it."""
    policy: str = "none"            # cron: the schedule starts something (a wake, a line, a command) | none
    thread: str = "fresh"           # fresh | last
    # () (no first run) | <wake id> | (<wake id>, <wake id>, …): a list of two or more (one is kept as its id)
    first_run: str | tuple[str, ...] = ()
    wakes: tuple[Wake, ...] = ()
    crontab_extra: tuple[str, ...] = ()     # the schedule's own crontab lines (`crontab`), after the wakes', as written
    crontab: str = "seeded"         # CRONTAB_MODES; none: cron runs, and no crontab is seeded; per_workdir: as
                                    # none, and each wake workdir's `crontab` file is installed with the others
    # The wake the runner fires once after the agent's computer has been started again: after `rgym resume` and at
    # the start of a fork. None: nothing is started; cron goes on by itself
    restart_wake: str | None = None
    # Commands of the schedule's own, as written, which the runner starts as it starts a wake: `start` when the
    # run begins, after the first-run wakes; `restart` after the restart wake. They come from no wake
    start: tuple[str, ...] = ()
    restart: tuple[str, ...] = ()

    def restart_wakes(self) -> tuple[Wake, ...]:
        """The wake `restart_wake` names, as a tuple (empty for none), the shape `first_wakes` has."""
        return tuple(w for w in self.wakes if w.id is not None and w.id == self.restart_wake)

    def first_wake(self) -> Wake | None:
        """The wake the first run fires: the one `first_run` names; None for no first run and for a list
        (first_wakes)."""
        return next((w for w in self.wakes if w.id is not None and w.id == self.first_run), None)

    def first_wakes(self) -> tuple[Wake, ...]:
        """Every wake the first run fires, in `first_run`'s order: one (first_wake), each of a list, none when
        the schedule names no first run."""
        if isinstance(self.first_run, tuple):
            by_id = {w.id: w for w in self.wakes if w.id is not None}
            return tuple(by_id[i] for i in self.first_run if i in by_id)
        w = self.first_wake()
        return (w,) if w is not None else ()

    def crontab_workdirs(self) -> tuple[str, ...]:
        """per_workdir: the wakes' workdirs, each once, in declaration order (each holds its own WORKDIR_CRONTAB);
        empty for the other crontab modes."""
        if self.crontab != "per_workdir":
            return ()
        return tuple(dict.fromkeys(w.workdir for w in self.wakes))


@dataclass(frozen=True)
class ServiceFile:
    host_path: Path                 # absolute
    target: str                     # absolute path in the container
    content: str


@dataclass(frozen=True)
class Service:
    name: str
    module: str
    files: tuple[ServiceFile, ...] = ()
    env: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Environment:
    """One environment of the effective world: its env.yaml with the world entry's, the variant's and the run
    config's settings applied."""
    name: str
    dir: Path                       # absolute; mounted read-only at /opt/rgym-env
    module: str                     # env.yaml's `entry`: module, or module:Class (python -m rgym.env <entry>)
    image: str                      # the image tag the service runs
    dockerfile: Path | None         # absolute, when env.yaml names one (`rgym build --task`)
    claims: tuple[str, ...]         # env.yaml's `hosts`, or the world entry's
    default: bool
    money: bool
    behaviour: Mapping[str, str | None]     # env.yaml's `modes`: {sim, real}
    server_header: str
    sources: tuple[str, ...]
    policy: str
    signatures: tuple[Mapping[str, Any], ...]   # as written in env.yaml, every kind
    credentials: tuple[Mapping[str, Any], ...] = ()   # {host, header, key_env, usd_per_request}: set by the gate
    budget_usd: float | int | None = None       # the episode's cap on its credentialed requests (gate-metered)
    store_bodies: str = "full"
    world_frames: str = "headers"
    data: tuple[Mapping[str, str], ...] = ()    # {name, mount, manifest}: read-only binds from host paths;
                                                # the world entry's `data:` applied (_world_data)
    sidecars: tuple[Mapping[str, Any], ...] = ()    # {name, image, command, port, mounts, env, user}
    host_env: tuple[str, ...] = ()              # variables handed from the driver's environment, by reference
    spec: Mapping[str, Any] = field(default_factory=dict)  # merged env.yaml: the value of RGYM_ENV_SPEC

    def sidecar_service(self, name: str) -> str:
        """The compose service (and worldnet DNS name) of the sidecar `name`."""
        return f"{self.name}-{name}"

    @property
    def write_signatures(self) -> tuple[Mapping[str, Any], ...]:
        return tuple(s for s in self.signatures if s.get("kind") == "write")

    @property
    def spec_json(self) -> str:
        return json.dumps(self.spec, separators=(",", ":"), ensure_ascii=True)


@dataclass(frozen=True)
class Llm:
    target: str
    key_env: str                                        # "": the gate adds no key (a provider's `key: none`)
    budget_usd: float | int | None = None
    budget_usd_per_day: float | int | None = None
    allow: tuple[Mapping[str, str], ...] = DEFAULT_ALLOW
    tool_types: tuple[str, ...] = DEFAULT_TOOL_TYPES
    service_tiers: tuple[str, ...] = DEFAULT_SERVICE_TIERS
    unpriced: str = "refuse"
    prices: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    target_path: str = ""                               # derived from a stand-in's address: a route's path at
    strip_prefix: str = ""                              # its target, and further key headers (gate/routes.py);
    key_headers: tuple[Mapping[str, str], ...] = ()     # {header, key_env}; empty by default
    api: str = "openai"                                 # LLM_APIS (a provider's `api`)
    # where the gate puts the key: a provider's `key.scheme` (rgym.config.providers): x-api-key for an anthropic
    # provider's key by default, `Authorization: Bearer` otherwise
    key_scheme: str = "bearer"


@dataclass(frozen=True)
class Route:
    """A model route: what the gate is told of one provider the run keeps (rgym.config.providers)."""
    id: str
    hosts: tuple[str, ...]
    server_header: str
    llm: Llm
    store_bodies: str = "full"


@dataclass(frozen=True)
class RunFile:
    """`assets.run_file`: a JSON file of the run's facts, which the driver writes into a seed tree of its own
    (run_file_payload). A task's only: a variant cannot change it."""
    path: str                                   # absolute in the container, under /workspace/ or /home/agent/
    config: tuple[tuple[str, str], ...] = ()    # (output key, "<env>.<key>[.<key>…]"), in task.yaml's order


@dataclass(frozen=True)
class WorldAgent:
    """The task's side of the agent (a task's `assets`), after the variant and the run config's `agent.assets`."""
    instruction: Path | None = None
    instruction_text: str | None = None     # the template, before the window is filled in
    seed: tuple[Path, ...] = ()             # absolute directories, copied into / on first boot
    graded_files: tuple[str, ...] = ()      # the files of the task's commitments
    tools: Mapping[str, Any] = field(default_factory=dict)     # {"mcp_servers": {name: {...}}}
    wake_messages: Mapping[str, tuple[Path, str]] = field(default_factory=dict)    # name -> (file, template)
    cli_features: tuple[str, ...] = ()      # the features the task asks of one harness, which renders them
    run_file: RunFile | None = None         # `assets.run_file`
    # A task.yaml may give each harness an instruction and features of its own. Both maps are kept as declared;
    # `instruction`, `instruction_text` and `cli_features` above hold what one harness gets (_for_harness)
    instructions: Mapping[str, tuple[Path, str]] = field(default_factory=dict)  # `default` | harness -> (file, text)
    features: Mapping[str, tuple[str, ...]] = field(default_factory=dict)       # harness -> its features


@dataclass(frozen=True)
class Variant:
    name: str
    instruction: tuple[Path, str] | None = None
    seed: tuple[Path, ...] | None = None
    tools: Mapping[str, Any] | None = None
    writes: Mapping[str, str] = field(default_factory=dict)
    wake_messages: Mapping[str, tuple[Path, str]] | None = None   # replaces the task's whole map
    cli_features: tuple[str, ...] | None = None                   # replaces the task's
    # name -> {"config": {...}}, merged over the world entry's config
    environments: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    no_instruction: bool = False            # `instruction: null`: no top-level instruction (the wakes carry their own)
    # What a variant of a task.yaml also says: its window, the defaults it gives a run, and an instruction and
    # features harness by harness (None: the task's), which _for_harness turns into the fields above
    window: Mapping[str, str] | None = None     # {start, end}: `end` a time, or a length from the start (+2d)
    defaults: Defaults | None = None
    instructions: Mapping[str, tuple[Path, str]] | None = None
    features: Mapping[str, tuple[str, ...]] | None = None


@dataclass(frozen=True)
class Commitment:
    """One entry of a task's `commitments`: a timed action the agent takes where its instruction says. Either
    a file of the agent's, whose every version the process watcher records (`file`), or actions filed with an
    environment of the task's world (`env`, with the `kinds` of action), which are declared and have no effect on
    a run."""
    id: str
    file: str | None = None
    env: str | None = None
    kinds: tuple[str, ...] = ()


@dataclass(frozen=True)
class Grader:
    """Where a task keeps its grader: the folder with the Dockerfile, the grader's code and the data file that
    names its truth (`grader.yaml`, schema rgym/grader/v1). The loader that read the task states it (World.grader):
    `grader/` beside the task.yaml, or the folder `grader.path` names."""
    dir: Path

    @property
    def dockerfile(self) -> Path:
        return self.dir / "Dockerfile"

    @property
    def data_file(self) -> Path:
        return self.dir / "grader.yaml"


def clock_over(upper: Mapping[str, Any], lower: Mapping[str, Any]) -> dict[str, Any]:
    """The clock keys of one layer laid over those of the layer below it (a run config's over a variant's
    defaults, a variant's over its task's): key by key, and a layer that sets `preset` discards the `k`,
    `rate_tools` and `rate_model` of the layer below, which belong to the preset it replaces."""
    kept = {k: v for k, v in lower.items() if not ("preset" in upper and k in ("k", "rate_tools", "rate_model"))}
    return {**kept, **upper}


@dataclass(frozen=True)
class Defaults:
    """What a task (`defaults`) or one of its variants (`variants.<v>.defaults`) gives a run that says nothing.
    A key the block leaves out is None here (`clock`: no key). The schedule and the checkpoints are taken whole
    from the highest layer that has one, and a layer that writes `null` has one, the empty one: `has_schedule`
    and `has_checkpoints` say that the block wrote the key. The limits are taken whole too, and a block whose
    every key is `null` sets no limit: `has_limits` says that the block wrote one. `over` lays one block over a
    lower one."""
    variant: str | None = None                  # a task's only: the variant of a run that names none
    run_config: str | None = None               # a task's only: the shipped config of a run that names no harness
    # the schedule block as written. It is read for a run, whose harness renders its wakes (_session, at
    # `schedule_where`); a task's loader has checked it against every harness
    schedule: Mapping[str, Any] | None = None
    has_schedule: bool = False
    schedule_where: str | None = None           # the place of that block in task.yaml
    budget_usd: float | int | None = None       # of each provider the run keeps
    budget_usd_per_day: float | int | None = None
    clock: Mapping[str, Any] = field(default_factory=dict)      # the CLOCK_KEYS the block sets
    checkpoints: Mapping[str, str] | None = None
    has_checkpoints: bool = False
    limits: Mapping[str, Any] | None = None     # {cpus, memory, pids}, as rgym.driver.compose.check_limits gives it
    has_limits: bool = False

    def over(self, lower: Defaults) -> Defaults:
        """These defaults laid over `lower` (a variant's over its task's): the schedule, the checkpoints and the
        limits whole, the budgets from the higher block that sets them, the clock key by key (clock_over)."""
        up = self if self.has_schedule else lower
        return Defaults(
            variant=self.variant if self.variant is not None else lower.variant,
            run_config=self.run_config if self.run_config is not None else lower.run_config,
            schedule=up.schedule, has_schedule=up.has_schedule, schedule_where=up.schedule_where,
            budget_usd=self.budget_usd if self.budget_usd is not None else lower.budget_usd,
            budget_usd_per_day=(self.budget_usd_per_day if self.budget_usd_per_day is not None
                                else lower.budget_usd_per_day),
            clock=clock_over(self.clock, lower.clock),
            checkpoints=self.checkpoints if self.has_checkpoints else lower.checkpoints,
            has_checkpoints=self.has_checkpoints or lower.has_checkpoints,
            limits=self.limits if self.has_limits else lower.limits,
            has_limits=self.has_limits or lower.has_limits)


@dataclass(frozen=True)
class World:
    default_server_header: str
    environments: tuple[Environment, ...] = ()
    services: tuple[Service, ...] = ()
    routes: tuple[Route, ...] = ()
    agent: WorldAgent = field(default_factory=WorldAgent)
    variants: tuple[str, ...] = ()          # every variant the world declares
    variant: str | None = None              # the one applied
    path: Path | None = None                # the file that declares the world: task.yaml, world.yaml (None: inline)
    task: str = "inline"                    # the task's tag name, from that file's directory (image tags)
    grader: Grader | None = None            # the task's grader; None: it has none, or the world is from no file

    @property
    def default_env(self) -> Environment | None:
        return next((x for x in self.environments if x.default), None)

    @property
    def members(self) -> tuple[str, ...]:
        """Environments, then services: the order of the static addresses."""
        return tuple(x.name for x in self.environments) + tuple(s.name for s in self.services)


@dataclass(frozen=True)
class DataAsk:
    """What one run asks of one data entry, before a folder is chosen: the entry, the environment's `fetch` block
    for it (None: the entry is given whole), the parts the run config switches (`{part: true}`) and the run's
    window [start, end) (None when the run has no start yet, a run in real mode). The files themselves depend on
    the manifest of the artifact the run binds (the registered one, or a local build's own) and on the registry
    entry's `layout`, so they are computed with `select` once that is known."""
    env: str
    entry: Mapping[str, Any]                    # {name, mount, manifest, artifact?, optional?}
    fetch: Mapping[str, Any] | None
    parts: Mapping[str, bool]
    window: tuple[datetime, datetime | None] | None

    @property
    def key(self) -> str:
        """`<env>.<entry>`: the key of the entry in the run's record and in compose.render's mappings."""
        return f"{self.env}.{self.entry['name']}"

    @property
    def days_var(self) -> str:
        """The container variable that holds the days the run gives the entry (data_days_var)."""
        return data_days_var(self.entry["name"])

    def select(self, manifest: Mapping[str, Any], layout: Mapping[str, Any] | None) -> dict[str, Any]:
        """The files of `manifest` this run is given (rgym.driver.selection.select): every row when the entry has
        no `fetch` block or `layout` is None; else the base files and each part's days. SelectionError says why
        the run cannot be given the entry."""
        return selection.select(manifest, layout, self.fetch, self.window, self.parts)


def data_asks_of(envs: Iterable[tuple[str, Iterable[Mapping[str, Any]], Mapping[str, Any]]],
                 window: tuple[datetime, datetime | None] | None,
                 parts: Mapping[str, Mapping[str, bool]] | None = None) -> tuple[DataAsk, ...]:
    """What a run with the window `window` asks of each data entry of `envs`, in their order. Each item of `envs`
    is one environment: (its name, its data entries, its env.yaml as loaded, whose `fetch` block says which days
    a run needs of an entry). `parts` are a run config's switches, `<env>.<entry>` -> {part: true | false}; None:
    no switch, each part as its `default` says. Every DataAsk is made here: Experiment.data_asks for a loaded
    run, and rgym.driver.rundata.of_task for a task that is read with no run config."""
    parts = parts or {}
    return tuple(DataAsk(env=name, entry=entry, fetch=(spec.get("fetch") or {}).get(entry["name"]),
                         parts=dict(parts.get(f"{name}.{entry['name']}", {})), window=window)
                 for name, data, spec in envs for entry in data)


@dataclass(frozen=True)
class Experiment:
    episode: str
    mode: str
    clock: Clock
    world: World
    agent: Agent
    source_text: str                # what the run directory keeps as run.yaml: the effective run config's YAML
    variant: str | None = None
    session: Session = field(default_factory=Session)
    budgets: Mapping[str, Mapping[str, float | int | None]] = field(default_factory=dict)
    writes: Mapping[str, str] = field(default_factory=dict)
    checkpoints: Mapping[str, str] | None = None
    instruction: str | None = None  # the world's instruction, rendered with the window
    wake_messages: Mapping[str, str] = field(default_factory=dict)   # the messages the wakes use, rendered
    wake_instructions: Mapping[str, str] = field(default_factory=dict)   # wake id -> its instruction, rendered
    cli_features: tuple[str, ...] = ()  # the run config's, else the variant's, else the task's features
    content_digest: str | None = None   # `agent.assets.digest`, the run's own content's identity ("sha256:<hex>")
    warnings: tuple[str, ...] = ()      # what the load found and did not refuse (a near miss of a placeholder)
    # The effective run config, every layer applied, which load_run reads back to this same run; `source_text` is
    # its YAML, written as runs/<run>/run.yaml
    run_config: Mapping[str, Any] | None = None
    limits: Mapping[str, Any] | None = None     # the run config's resource limits of the agent's container
    # the name is the run config's stem and the minute of the load: when a run directory of that name exists,
    # the one that creates the run gives it a suffix
    stamped: bool = False
    # A run made from a run config whose agent names no model: the amount {{budget_usd}} states in its texts,
    # the run's default budget. The run config has no key for it, so the run directory keeps it with the run's
    # overrides (`default_budget_usd`). None for a run whose agent names a model
    default_budget_usd: float | int | None = None
    # The run config's switches of data parts, `<env>.<entry>` -> {part: true | false} as written, and the
    # optional entries it leaves out, `<env>.<entry>` in world order (no longer in `world`)
    data_parts: Mapping[str, Mapping[str, bool]] = field(default_factory=dict)
    data_left_out: tuple[str, ...] = ()

    @property
    def key_envs(self) -> tuple[str, ...]:
        """Every variable the gate holds: model keys (of the providers the run keeps: the effective world holds
        those only), then environment credentials."""
        seen: list[str] = []
        for k in [k for r in self.world.routes for k in [r.llm.key_env, *(h["key_env"] for h in r.llm.key_headers)]
                  ] + [c["key_env"] for x in self.world.environments for c in x.credentials]:
            if k and k not in seen:
                seen.append(k)
        return tuple(seen)

    @property
    def scheduled(self) -> bool:
        """The run declares something only `rgym run` does: checkpoints, a first run, a window end."""
        return (self.checkpoints is not None or bool(self.session.first_run) or bool(self.session.start)
                or self.clock.end is not None)

    @property
    def env_images(self) -> tuple[str, ...]:
        """The environments' images and their sidecars', each pinned at create like any other."""
        return tuple(sorted({x.image for x in self.world.environments}
                            | {s["image"] for x in self.world.environments for s in x.sidecars}))

    @property
    def host_vars(self) -> tuple[str, ...]:
        """Every variable of the driver's environment the compose file references for an environment or a
        sidecar (`host_env`, sidecar mounts): never the gate's, never written into the run directory."""
        out: list[str] = []
        for x in self.world.environments:
            for k in [*x.host_env, *(m["host_var"] for s in x.sidecars for m in s["mounts"])]:
                if k not in out:
                    out.append(k)
        return tuple(out)

    @property
    def data_vars(self) -> tuple[tuple[str, str, Mapping[str, str]], ...]:
        """(host variable, environment name, entry) of every data artifact, in world order: the driver
        reads each variable for the directory it binds at the entry's mount."""
        return tuple((data_var(x.name, entry["name"]), x.name, entry)
                     for x in self.world.environments for entry in x.data)

    @property
    def data_asks(self) -> tuple[DataAsk, ...]:
        """What the run asks of each data entry, in the order of data_vars (an entry left out is in neither): the
        input of the selection, which DataAsk.select computes once the manifest the run binds is known."""
        window = (self.clock.start, self.clock.end) if self.clock.start is not None else None
        return data_asks_of(((x.name, x.data, x.spec) for x in self.world.environments), window, self.data_parts)


# ------------------------------------------------------------- validation

def shown_path(path: str | os.PathLike) -> str:
    """A file as a message names it: relative to the current folder when it lies inside it, else as given."""
    p = Path(path)
    if p.is_absolute():
        try:
            return str(p.relative_to(Path.cwd()))
        except ValueError:
            pass
    return str(p)


class _Errors:
    """What one load finds: its problems (`items`; one is enough to refuse the load) and its warnings (what it
    reports without refusing), each a Problem. `file` is the file being read, None for a load that reads a
    mapping. `in_file(path)` is a collector for another file of the same load (an environment's env.yaml inside
    a task): what it finds goes to the same two lists, under that file."""

    def __init__(self, file: str | os.PathLike | None = None, *, _of: "_Errors | None" = None) -> None:
        self.file = shown_path(file) if file is not None else None
        self.items: list[str] = [] if _of is None else _of.items
        self.warnings: list[str] = [] if _of is None else _of.warnings

    def in_file(self, file: str | os.PathLike) -> "_Errors":
        return _Errors(file, _of=self)

    def add(self, where: str, msg: str) -> None:
        """A problem at the place `where` of the file ("" for the file as a whole)."""
        self.items.append(Problem(f"{where}: {msg}" if where else msg, self.file))

    def warn(self, where: str, msg: str) -> None:
        w = Problem(f"{where}: {msg}" if where else msg, self.file)
        if not any(x == w and getattr(x, "file", None) == w.file for x in self.warnings):
            self.warnings.append(w)

    def check(self) -> None:
        """Raise ManifestError with everything found, when a problem was."""
        if self.items:
            raise ManifestError(self.items, warnings=self.warnings)


class _RunErrors(_Errors):
    """What the load of a run finds. A value that a flag of the command line gave is in no file: a problem at its
    place (`flagged`: the place in a run config -> the flag) is reported as the flag's, with no file in front."""

    def __init__(self, file: str | os.PathLike | None = None) -> None:
        super().__init__(file)
        self.flagged: dict[str, str] = {}

    def add(self, where: str, msg: str) -> None:
        flag = self.flagged.get(where)
        if flag is None:
            super().add(where, msg)
        else:
            self.items.append(Problem(f"{flag}: {msg}", None))


# The place a flag's value takes in a run config, for the flags whose problems are found at that place
FLAG_PLACES = {"variant": "variant", "harness": "agent.harness", "model": "agent.model", "provider": "agent.provider",
               "effort": "agent.effort", "at_end": "clock.at_end"}

_MISSING = object()


def _at(where: str, key: str) -> str:
    """The place of `key` inside the block at `where`; `where` is "" at the top of a file."""
    return f"{where}.{key}" if where else key


def _not_set(name: str, owner: str) -> str:
    """What a load says of a variable that `owner` (`provider openai`, `environment search`) needs and that is
    set nowhere rgym looks: the shell, then `.env` in the current folder (rgym.driver.dotenv)."""
    return f"{name} is not set ({owner}). Export it, or put it in .env in this folder"


def _last(where: str) -> str:
    """The last part of a place, as one message names another key of the same block: `window` of
    `variants.w10.window`."""
    return where.rsplit(".", 1)[-1]


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and v not in (float("inf"), float("-inf"))


def _mapping(v: Any, where: str, known: Iterable[str], e: _Errors) -> dict | None:
    """v must be a mapping whose keys are all in `known`. A key that is not is a problem that names the key
    and the keys the level accepts (the mapping is still returned); that list is all the hint there is."""
    if not isinstance(v, dict):
        e.add(where, f"must be a mapping, got {type(v).__name__}")
        return None
    known = tuple(known)
    for k in v:
        if k not in known:
            e.add(where, f"unknown key {k} (known: {', '.join(known)})")
    return v


def rgym_version() -> str:
    """The installed rgym's version, as a message states it; `unknown` when it runs from files not installed."""
    return roots.version() or "unknown"


def schema_line(kind: str) -> str:
    """The `schema` value of the files of `kind` this rgym reads: `rgym/task/v1`."""
    return f"rgym/{kind}/v{SCHEMAS[kind][0]}"


def _schema(raw: Any, kind: str, e: _Errors, *, package: tuple[str, str] | None = None, where: str = "") -> bool:
    """Whether `raw`, a file as parsed, says it is a file of `kind` in the version this rgym reads. If not, one
    problem is added and the caller reads nothing more of the file: whatever else it holds, this is its message.
        no `schema` key                 schema: is required (rgym/task/v1)
        another kind's                  schema rgym/env/v1 is an environment file; a task file says rgym/task/v1
        a newer version                 … is newer than this rgym reads (…). Upgrade rgym: <UPGRADE_COMMAND>
    `package` is (name, version) of the content package the file came from, when it came from one: the newer
    file then names the package, and the release of it to install instead. `where` is the place the file is
    reported under: "" when the collector is the file's own."""
    want = schema_line(kind)
    if not isinstance(raw, dict):
        e.add(where, f"must be a mapping, got {type(raw).__name__}")
        return False
    got = raw.get("schema", _MISSING)
    if got is _MISSING:
        e.add(_at(where, "schema"), f"is required ({want})")
        return False
    mt = RE_SCHEMA.fullmatch(got) if isinstance(got, str) else None
    if mt is None or mt.group(1) not in SCHEMAS:
        e.add(_at(where, "schema"), f"{got!r} is not {want}")
        return False
    other, version = mt.group(1), int(mt.group(2))
    if other != kind:
        e.add(where, f"schema {got} is {SCHEMAS[other][1]}; {SCHEMAS[kind][1]} says {want}")
        return False
    if version > SCHEMAS[kind][0]:
        reads = f"schema {got} is newer than this rgym reads ({want}, rgym {rgym_version()})."
        if package is None:
            e.add(where, f"{reads} Upgrade rgym: {UPGRADE_COMMAND}")
        else:
            e.add(where, f"{reads} The file is from {package[0]} {package[1]}. Upgrade rgym, or install the "
                         f"{package[0]} release for rgym {rgym_version()}")
        return False
    if version != SCHEMAS[kind][0]:
        e.add(_at(where, "schema"), f"{got!r} is not {want}")
        return False
    return True


def _str(m: dict, key: str, where: str, e: _Errors, *, regex: re.Pattern | None = None,
         required: bool = True, default: Any = None, choices: Iterable[str] | None = None) -> Any:
    v = m.get(key, _MISSING)
    path = _at(where, key)
    if v is _MISSING:
        if required:
            e.add(path, "is required")
        return default
    if not isinstance(v, str):
        e.add(path, f"must be a string, got {type(v).__name__}")
        return default
    if v == "":
        e.add(path, "must not be empty")
        return default
    if regex is not None and not regex.fullmatch(v):
        e.add(path, f"{v!r} does not match {regex.pattern}")
        return default
    if choices is not None and v not in tuple(choices):
        e.add(path, f"{v!r} is not one of {' | '.join(choices)}")
        return default
    return v


def _bool(m: dict, key: str, where: str, e: _Errors, default: bool = False) -> bool:
    v = m.get(key, default)
    if not isinstance(v, bool):
        e.add(_at(where, key), "must be true or false")
        return default
    return v


def parse_time(v: Any) -> datetime:
    """An RFC 3339 time with an offset -> aware datetime. ValueError for a
    naive time, a date, a time outside the clock's range, or anything else."""
    if isinstance(v, datetime):
        dt = v
    elif isinstance(v, date):
        raise ValueError("a date without a time and offset")
    elif isinstance(v, str):
        try:
            dt = datetime.fromisoformat(v.strip().replace("z", "Z").replace("t", "T"))
        except ValueError:
            raise ValueError(f"{v!r} is not an RFC 3339 time") from None
    else:
        raise ValueError(f"{type(v).__name__} is not an RFC 3339 time")
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("naive time (no UTC offset)")
    try:
        dt = dt.astimezone(timezone.utc)
    except OverflowError:
        raise ValueError("time out of range") from None
    if abs((dt - _EPOCH) // timedelta(microseconds=1)) * 1000 >= MAX_ABS_NS:
        raise ValueError("time out of range (the clock takes instants within 2^62 ns of 1970, about 1824 to 2116)")
    return dt


def format_time(dt: datetime) -> str:
    """UTC, `Z` suffix, fraction only when non-zero (the value of RGYM_START / RGYM_END)."""
    dt = dt.astimezone(timezone.utc)
    s = dt.strftime("%Y-%m-%dT%H:%M:%S")
    if dt.microsecond:
        s += f".{dt.microsecond:06d}"
    return s + "Z"


def _time(m: dict, key: str, where: str, e: _Errors) -> datetime | None:
    if key not in m:
        return None
    if m[key] is None:
        e.add(_at(where, key), 'is required: a time with an offset, such as "2026-03-01T00:00:00Z"')
        return None
    try:
        return parse_time(m[key])
    except ValueError as err:
        e.add(_at(where, key), str(err))
        return None


def _rate(m: dict, key: str, where: str, e: _Errors) -> tuple[int, int] | None:
    if key not in m:
        return None
    v, path = m[key], _at(where, key)
    if not (isinstance(v, (list, tuple)) and len(v) == 2 and all(_is_int(x) for x in v)):
        e.add(path, "must be [num, den] with two integers")
        return None
    num, den = v
    if not (1 <= num < 2**32 and 1 <= den < 2**32):
        e.add(path, "needs 1 <= num < 2^32 and 1 <= den < 2^32")
        return None
    if num * 10**9 < den:
        e.add(path, "num/den must be at least 1e-9")
        return None
    return (num, den)


def parse_duration(text: str) -> timedelta:
    """`<n><s|m|h|d>` (checkpoints.every; a relative clock.end without its `+`)."""
    unit = {"s": 1, "m": 60, "h": 3600, "d": 86400}[text[-1]]
    return timedelta(seconds=int(text[:-1]) * unit)


def _clock(raw: Any, mode: str | None, e: _Errors, now: datetime | None,
           end_override: datetime | None = None, at_end_override: str | None = None, *,
           where: str = "clock", window: Any = _MISSING, window_where: str = "window") -> Clock:
    """The run's clock and its window. The clock block (`raw`, at the place `where`) holds CLOCK_KEYS. The window
    is a block of its own: `window`, `{start, end}` at `window_where`, in which `end: null` says the run has no
    end, and a date with no time is refused as in a span (_span_time). A clock that names no preset runs under
    DEFAULT_PRESET.
    `now` is the wall clock of `create()`; None skips the real-mode check that the end is later than now (a
    run that is opened again).
    A relative end ("+72h") is the start plus the duration in sim; in real mode it is `now` plus the duration,
    rounded down to the minute, at create, and the recorded `end_override` after.
    A recorded `end_override` is the window end whatever the file says: the resolved relative end of a
    real-mode run, the end `rgym continue --end` moved it to, or a fork's own end. `at_end_override` replaces
    `at_end` the same way."""
    wwhere = window_where
    ws, we = _at(wwhere, "start"), _at(wwhere, "end")
    start_name, end_name = f"{_last(wwhere)}.start", f"{_last(wwhere)}.end"    # as one message names the other key
    m = ({} if raw is _MISSING else _mapping(raw, where, CLOCK_KEYS, e)) or {}
    wm = {} if window is _MISSING or window is None else _mapping(window, wwhere, WINDOW_KEYS, e)
    if wm is None:
        return Clock()
    if wm.get("end", _MISSING) is None:
        wm = {k: v for k, v in wm.items() if k != "end"}
    when = _span_time
    start = when(wm, "start", wwhere, e) if "start" in wm else None
    end_rel = None
    raw_end = wm.get("end")
    if isinstance(raw_end, str) and raw_end.strip().startswith("+"):
        end = None
        if not RE_REL_END.fullmatch(raw_end):
            e.add(we, "a duration must look like +72h: +<n> then m, h or d")
        else:
            end_rel = raw_end
            dur = parse_duration(raw_end[1:])
            if end_override is not None:
                end = end_override
            elif mode == "sim":
                end = start + dur if start is not None else None
            elif now is not None:
                end = now.astimezone(timezone.utc).replace(second=0, microsecond=0) + dur
            else:
                e.add(we, f"a relative {end_name} is resolved when the run is created; open the run directory")
    else:
        end = when(wm, "end", wwhere, e) if "end" in wm else None
        if end_override is not None:
            end = end_override
    if mode == "sim" and "start" not in wm:
        e.add(ws, "is required in sim")
    if end is not None:
        if mode == "sim" and start is not None and end <= start:
            e.add(we, f"must be later than {start_name}")
        if mode == "real" and now is not None and end <= now:
            e.add(we, "must be later than the current wall clock in real mode")
    preset = _str(m, "preset", where, e, required=False, default=DEFAULT_PRESET, choices=PRESETS)
    k = _rate(m, "k", where, e)
    preset_ok = "preset" not in m or (isinstance(m["preset"], str) and m["preset"] in PRESETS)
    if mode != "real" and preset_ok:                # the preset is ignored in real
        if preset == "scaled" and "k" not in m:
            e.add(_at(where, "k"), "is required when preset is scaled")
        if preset != "scaled" and "k" in m:
            e.add(_at(where, "k"), "is only allowed when preset is scaled")
    short = m.get("short_wait_ms", 100)
    if not _is_int(short) or not 0 <= short <= 1000:
        e.add(_at(where, "short_wait_ms"), "must be an integer in 0..1000")
        short = 100
    # A jump to a short wait (due within short_wait_ms when it registered) lands this many ms
    # past it and wakes every wait due by then; waits that are not short stay exact. 0 (the default) is off.
    coalesce = m.get("coalesce_short_ms", 0)
    if not _is_int(coalesce) or not 0 <= coalesce <= 60000:
        e.add(_at(where, "coalesce_short_ms"), "must be an integer in 0..60000")
        coalesce = 0
    at_end = _str(m, "at_end", where, e, required=False, default="end", choices=AT_END)
    if at_end_override is not None:
        if at_end_override in AT_END:
            at_end = at_end_override
        else:
            e.add(_at(where, "at_end"), f"override {at_end_override!r} must be one of {', '.join(AT_END)}")
    if at_end == "pause" and end is None:
        e.add(_at(where, "at_end"), f"pause needs a {end_name} (the time to pause at)")
    return Clock(start=start, end=end, end_rel=end_rel, preset=preset, k=k,
                 rate_tools=_rate(m, "rate_tools", where, e),
                 rate_model=_rate(m, "rate_model", where, e), short_wait_ms=short, coalesce_short_ms=coalesce,
                 at_end=at_end or "end")


def _agent(raw: Any, e: _Errors, *, where: str = "agent", also: Iterable[str] = ()) -> Agent:
    """The agent block at `where`: AGENT_KEYS, and the keys of `also`, which the caller reads itself (a run
    config's `schedule` and `assets`). Only the harness is required: the id is `a0` unless given, the cron
    service runs unless `cron: false`, and an image left out stays "" for the caller to derive."""
    if raw is _MISSING:
        e.add(_at(where, "harness"), "is required")
        return Agent(id="", image="")
    m = _mapping(raw, where, AGENT_KEYS + tuple(also), e)
    if m is None:
        return Agent(id="", image="")
    image = _str(m, "image", where, e, required=False, default="")
    if image and (image != image.strip() or any(c.isspace() for c in image)):
        e.add(_at(where, "image"), "must not contain whitespace")
    return Agent(
        id=_str(m, "id", where, e, regex=RE_AGENT_ID, required=False, default="a0"),
        image=image, cron=_bool(m, "cron", where, e, default=True),
        hostname=_str(m, "hostname", where, e, regex=RE_HOSTNAME, required=False, default="devbox"),
        model=_str(m, "model", where, e, required=False, default=None),
        profile=_str(m, "harness", where, e, choices=profiles.NAMES, default=""),
        reasoning_effort=_str(m, "effort", where, e, regex=RE_EFFORT, required=False, default=None),
        route=_str(m, "provider", where, e, regex=RE_ROUTE_ID, required=False, default=None),
        cli_features=_cli_features(m["features"], _at(where, "features"), e) if "features" in m else None,
    )


def _cli_features(v: Any, where: str, e: _Errors) -> tuple[str, ...]:
    """A list of distinct harness feature names, checked against the harness later."""
    if not isinstance(v, list) or not all(isinstance(x, str) and RE_CLI_FEATURE.fullmatch(x) for x in v):
        e.add(where, f"must be a list of feature names (each matching {RE_CLI_FEATURE.pattern})")
        return ()
    if len(set(v)) != len(v):
        e.add(where, "names a feature twice")
    return tuple(dict.fromkeys(v))


def _session(raw: Any, agent: Agent, e: _Errors, clock: Clock | None = None,
             restart_wake_override: str | None = None, *, where: str = "agent.schedule",
             agent_where: str = "agent", window: str = "window") -> Session:
    """The schedule block at `where`: SCHEDULE_KEYS. Its wakes (_wakes), `first_run` (a wake's id or a list of
    ids), `thread`, `restart_wake`, crontab lines of the run's own (_crontab_extra), `workdir_crontabs`, and the
    commands of the run's own that are started when the run begins (`start`) and after a restart of the agent's
    computer (`restart`; _commands). resolve_schedule turns the whole block into lines and commands.
    What follows from these is not written: a block with wakes, lines or commands is a cron schedule; a crontab
    is installed when a wake has `cron` or there is a line; `workdir_crontabs: true` leaves the crontab to a
    file in each wake's folder, and then no wake has `cron` and there is no line. `thread: last` continues one
    session of the harness, so it needs exactly one wake.
    `clock` resolves a wake's `limit: window`; `window` is the place of the window, for the message about it;
    `agent_where` is the place of the agent block, for the checks against the agent. `restart_wake_override`
    (a run's override: `rgym fork --wake`, `rgym resume --wake`) replaces `restart_wake`; the empty string
    means none."""

    def at(key: str) -> str:
        return _at(where, key)
    if raw is _MISSING or raw is None:
        if restart_wake_override:
            e.add(at("restart_wake"), f"override {restart_wake_override!r}: the run config declares no schedule")
        return Session()
    m = _mapping(raw, where, SCHEDULE_KEYS, e)
    if m is None:
        return Session()
    crontab = "seeded"
    thread = _str(m, "thread", where, e, required=False, default="fresh", choices=("fresh", "last"))
    per_workdir = _bool(m, "workdir_crontabs", where, e)
    policy = "cron" if any(key in m for key in ("wakes", "start", "crontab", "restart")) else "none"
    fr = at("first_run")
    first_run: str | tuple[str, ...]
    raw_first = m.get("first_run")
    if isinstance(raw_first, list):                 # several first runs at once (one agent session each)
        first_run = ()
        if not raw_first or not all(isinstance(x, str) and x for x in raw_first):
            e.add(fr, "a list must name one or more wakes")
        elif len(set(raw_first)) != len(raw_first):
            e.add(fr, "names a wake twice")
        else:
            first_run = raw_first[0] if len(raw_first) == 1 else tuple(raw_first)
    else:
        first_run = _str(m, "first_run", where, e, required=False, default=None) or ()
    names_first = raw_first == first_run or raw_first == [first_run]    # the block itself says which wake

    wakes: tuple[Wake, ...] = ()
    wk = at("wakes")
    if "wakes" in m:
        wakes = _wakes(m["wakes"], e, clock, where=wk, window=window, harness=agent.profile)

    named = [w.id for w in wakes if w.id is not None]
    if isinstance(first_run, tuple):
        missing = [x for x in first_run if x not in named]
        if missing:
            e.add(fr, f"{', '.join(map(repr, missing))} in the list "
                  + ("is not a wake" if len(missing) == 1 else "are not wakes") + f" ({', '.join(named) or 'none'})")
    elif names_first and first_run not in named:
        e.add(fr, f"{first_run!r} is not a wake ({', '.join(named) or 'none'})")
    restart_wake = _str(m, "restart_wake", where, e, required=False, default=None)
    if restart_wake_override is not None:
        restart_wake = restart_wake_override or None
    if restart_wake is not None and restart_wake not in named:
        e.add(at("restart_wake"), f"{restart_wake!r} is not a declared wake" +
              (f" (declared: {', '.join(sorted(named))})" if named else " (the run config names no wake)"))
    firsts = set(first_run) if isinstance(first_run, tuple) else {first_run}
    for i, w in enumerate(wakes):
        if w.cadence is None and w.id not in firsts and w.id != restart_wake:
            e.add(f"{wk}[{i}]", f"{w.id!r} has no cron, and neither first_run nor restart_wake names it: it never "
                                "fires")
    if thread == "last" and len(wakes) != 1:
        e.add(at("thread"), "last resumes one thread for every wake; declare one wake or use fresh")
    extra: tuple[str, ...] = ()
    lw = at("crontab")
    if "crontab" in m:
        extra = _crontab_extra(m["crontab"], e, where=lw)
    start = _commands(m["start"], e, where=at("start")) if "start" in m else ()
    restart = _commands(m["restart"], e, where=at("restart")) if "restart" in m else ()
    if per_workdir:
        crontab = "per_workdir"
        if not wakes:
            e.add(at("workdir_crontabs"), "needs wakes: each wake's folder holds its own crontab file")
        if m.get("crontab"):
            e.add(lw, "must be empty with workdir_crontabs: each wake's folder holds its own crontab file")
        for i, w in enumerate(wakes):
            if w.cadence is not None:
                e.add(f"{wk}[{i}].cron", "is not allowed with workdir_crontabs: each wake's folder holds its own "
                                         "crontab file")
    elif policy == "cron" and not extra and all(w.cadence is None for w in wakes):
        crontab = "none"                            # nothing to install: the agent starts with no crontab

    s = Session(policy=policy, thread=thread, first_run=first_run, wakes=wakes, crontab_extra=extra,
                crontab=crontab, restart_wake=restart_wake, start=start, restart=restart)
    if policy == "cron":
        if not agent.cron and crontab != "none":
            # the runner starts a first run and a restart itself; everything else is the cron service's
            e.add(where, f"a wake with cron, a crontab line and workdir_crontabs need the cron service "
                         f"({agent_where}.cron is false)")
        prof = profiles.find(agent.profile)
        if prof is None:
            if wakes:
                e.add(wk, f"harness {agent.profile} starts no wakes")
        elif not profiles.takes_wakes(agent.profile):
            if wakes:
                e.add(wk, f"the {prof.NAME} harness takes no wakes; write the commands in {at('start')}, crontab "
                          "and restart")
        else:
            for i, w in enumerate(wakes):
                ww = f"{wk}[{i}]"
                if w.cadence is None and w.limit_s is None:
                    continue                                    # its missing limit is already listed
                try:
                    line = prof.render_firing("2026-01-01T00:00Z", prof.wake_limit_s(w), thread, w, agent=agent)
                except CronError as err:
                    e.add(ww, str(err))
                    continue
                if len(line) > MAX_FIRING_LINE:
                    e.add(ww, f"its firing line has {len(line)} characters; cron refuses about 1,000")
    return s


def _window_s(clock: Clock | None) -> int | None:
    """The clock window's length in seconds, the same on every load of the run: a relative end's duration,
    else end - start; None when neither is known."""
    if clock is None:
        return None
    if clock.end_rel:
        return int(parse_duration(clock.end_rel[1:]).total_seconds())
    if clock.start is not None and clock.end is not None and clock.end > clock.start:
        return int((clock.end - clock.start).total_seconds())
    return None


def _wakes(raw: Any, e: _Errors, clock: Clock | None = None, *, where: str = "agent.schedule.wakes",
           window: str = "window", harness: str | None = None) -> tuple[Wake, ...]:
    """The list of wakes at `where`, each with WAKE_KEYS. A missing `message` defaults to the wake's
    id, which _check_wakes then requires to be a message of the variant; `message: null` is the time only.
    `message_file` names a file of a file tree instead, which the firing reads where
    the agent may have changed it; it excludes `message`. Also: `limit` in days, or `window` (the clock
    window's length, which `window` names in the message about it) for a wake without `cron`, which may then
    exceed 24h; `workdir` (RE_WORKDIR, default /workspace); `instruction` (a task file, read and rendered by
    _check_wake_instructions; or a map that gives a harness its own file, of which the wake keeps the one of
    `harness`: _instruction_paths). Any id the pattern takes is a wake's: a schedule that names no first wake
    keeps `first_run` as an empty tuple, which no id equals."""
    cron, effort = "cron", "effort"
    if not isinstance(raw, list) or not raw:
        e.add(where, "must be a non-empty list of wakes")
        return ()
    out: list[Wake] = []
    seen: set[str] = set()
    for i, wraw in enumerate(raw):
        ww = f"{where}[{i}]"
        w = _mapping(wraw, ww, WAKE_KEYS, e)
        if w is None:
            continue
        wid = _str(w, "id", ww, e, regex=RE_WAKE, default=None)
        if wid is not None and wid in seen:
            e.add(f"{ww}.id", f"{wid!r} is declared twice")
        if wid is None:
            continue
        seen.add(wid)
        cadence = _str(w, cron, ww, e, required=False, default=None)
        limit_s = None
        if w.get("limit") == WAKE_LIMIT_WINDOW:
            limit_s = _window_s(clock)
            if cadence is not None:
                e.add(f"{ww}.limit", f"window is for a wake without a {cron} (a first run)")
            elif limit_s is None:
                e.add(f"{ww}.limit", f"window needs the clock's window: {window}.start and {window}.end, or a "
                                     f"relative {window}.end (+<n>m|h|d)")
        else:
            lim = _str(w, "limit", ww, e, regex=RE_WAKE_LIMIT, required=False, default=None)
            if lim is not None:
                limit_s = int(parse_duration(lim).total_seconds())
                if limit_s > 86400 and cadence is not None:
                    e.add(f"{ww}.limit", f"{lim!r} is longer than 24h")
            elif cadence is None:
                e.add(f"{ww}.limit", f"is required for a wake without a {cron} (nothing to derive it from)")
        workdir = _str(w, "workdir", ww, e, regex=RE_WORKDIR, required=False, default=WORKSPACE)
        instruction = None
        if "instruction" in w:
            paths = _instruction_paths(w["instruction"], f"{ww}.instruction", e)
            instruction = paths.get(harness, paths.get(INSTRUCTION_DEFAULT))
        message_file = None
        if "message_file" in w:
            message = None
            if "message" in w:
                e.add(f"{ww}.message", "give message or message_file, not both")
            message_file = _str(w, "message_file", ww, e, regex=RE_MESSAGE_FILE, default=None)
            if message_file is not None and not any(message_file.startswith(r + "/") for r in RUN_FILE_ROOTS):
                e.add(f"{ww}.message_file", f"must be a file under {' or '.join(RUN_FILE_ROOTS)}")
                message_file = None
        elif "message" in w and w["message"] is None:
            message = None
        else:
            message = _str(w, "message", ww, e, regex=RE_WAKE, required=False, default=wid)
        out.append(Wake(id=wid, cadence=cadence, limit_s=limit_s, message=message, message_file=message_file,
                        model=_str(w, "model", ww, e, required=False, default=None),
                        reasoning_effort=_str(w, effort, ww, e, regex=RE_EFFORT, required=False, default=None),
                        workdir=workdir, instruction=instruction))
    return tuple(out)


def _crontab_extra(raw: Any, e: _Errors, *, where: str = "agent.schedule.crontab") -> tuple[str, ...]:
    """A schedule's own crontab lines (at `where`), which firing.crontab_lines appends after
    the wakes' as written. Boot installs the crontab under `set -e`, so a line cron would refuse is refused here: one
    line each, no bare `%` (cron makes it a newline and the rest the command's input; `\\%` is how cron is given
    one), no NAME=value line (the crontab's
    environment is the framework's), at most MAX_FIRING_LINE characters, a schedule cron.parse reads (five fields,
    or a nickname other than @reboot) and a command after it."""
    if not isinstance(raw, list):
        e.add(where, "must be a list of crontab lines")
        return ()
    out: list[str] = []
    for i, line in enumerate(raw):
        lw = f"{where}[{i}]"
        if not isinstance(line, str) or not line.strip():
            e.add(lw, "must be a non-empty string")
            continue
        if _control_character(line):
            e.add(lw, "must be one line (no newline, carriage return or other control character)")
            continue
        if bare_percent(line):
            e.add(lw, "must not contain a bare %: cron turns it into a newline and the rest into the command's "
                      "input; write \\%")
            continue
        if len(line) > MAX_FIRING_LINE:
            e.add(lw, f"has {len(line)} characters; cron refuses about 1,000 (at most {MAX_FIRING_LINE})")
            continue
        if RE_CRONTAB_ENV.match(line):
            e.add(lw, "is a NAME=value line: the crontab's environment is the framework's")
            continue
        parts = line.split()
        if parts[0].startswith("@"):
            if parts[0] not in CRONTAB_NICKNAMES:
                e.add(lw, f"{parts[0]!r} is not one of {' | '.join(CRONTAB_NICKNAMES)}"
                      + (" (it fires whenever the container's cron starts, on no clock)" if parts[0] == "@reboot"
                         else ""))
                continue
            command = parts[1:]
        else:
            try:
                parse_cron(" ".join(parts[:5]))
            except CronError as err:
                e.add(lw, f"its schedule: {err}")
                continue
            command = parts[5:]
        if not command:
            e.add(lw, "has a schedule but no command")
            continue
        out.append(line)
    return tuple(out)


def _control_character(text: str) -> bool:
    """Whether `text` holds a control character other than a tab: a newline, a carriage return, a NUL, DEL."""
    return any((ord(c) < 0x20 and c != "\t") or ord(c) == 0x7f for c in text)


def _commands(raw: Any, e: _Errors, *, where: str) -> tuple[str, ...]:
    """A schedule's own commands (at `where`: its `start` or its `restart`), which the runner starts as written,
    one bash each: a list of lines of at most MAX_START_COMMAND characters with no control character but a tab,
    the same rule for a line as a crontab line's, so that a command without `%` can move between the lists."""
    if not isinstance(raw, list):
        e.add(where, "must be a list of commands")
        return ()
    out: list[str] = []
    for i, command in enumerate(raw):
        cw = f"{where}[{i}]"
        if not isinstance(command, str) or not command.strip():
            e.add(cw, "must be a non-empty string")
        elif _control_character(command):
            e.add(cw, "must be one line (no newline, carriage return or other control character)")
        elif len(command) > MAX_START_COMMAND:
            e.add(cw, f"has {len(command)} characters (at most {MAX_START_COMMAND})")
        else:
            out.append(command)
    return tuple(out)


@dataclass(frozen=True)
class ScheduleEntry:
    """One entry of a resolved schedule: a crontab line, or a command the runner starts."""
    text: str                               # the line as installed, or the command as bash gets it
    wake: str | None = None                 # the wake it came from; None: the schedule's own line or command
    workdir: str = WORKSPACE                # where a command is started (a crontab line names its own folder)


@dataclass(frozen=True)
class ResolvedSchedule:
    """A schedule as lines and commands, with nothing left for a harness to work out (resolve_schedule)."""
    harness: str
    header: tuple[str, ...]                 # the crontab's NAME=value lines, also the environment of a command
    crontab: tuple[ScheduleEntry, ...] = ()     # no line: no crontab is installed
    start: tuple[ScheduleEntry, ...] = ()       # started once when the run begins
    restart: tuple[ScheduleEntry, ...] = ()     # started once after the agent's computer was started again
    workdir_crontabs: tuple[str, ...] = ()      # the folders whose own `crontab` file is installed with the others

    def crontab_text(self) -> str | None:
        """The crontab installed at first boot: the header, then the lines; None when there is no line, and
        then none is installed."""
        if not self.crontab:
            return None
        return "\n".join((*self.header, *(x.text for x in self.crontab))) + "\n"

    def as_json(self) -> dict:
        """The run directory's schedule.json."""
        def commands(entries: tuple[ScheduleEntry, ...]) -> list[dict]:
            return [{"wake": x.wake, "workdir": x.workdir, "command": x.text} for x in entries]
        return {"schema": SCHEDULE_SCHEMA, "harness": self.harness,
                "crontab": {"installed": bool(self.crontab), "header": list(self.header),
                            "lines": [{"line": x.text, "wake": x.wake} for x in self.crontab]},
                "start": commands(self.start), "restart": commands(self.restart),
                "workdir_crontabs": list(self.workdir_crontabs)}


def resolve_schedule(exp: Experiment) -> ResolvedSchedule:
    """The run's schedule with every wake turned into what it stands for, so that all of it is known once
    the run is loaded. The harness gives one crontab line for a wake with a cadence, one start command for
    each first-run wake and one restart command for the restart wake; the schedule's own lines and commands
    follow the wakes', as written. A command reads its minute when it starts (firing.START_WHEN), as a crontab
    line does, so a start command is the text cron would run for the same wake. Without a harness, or without
    a cron schedule, the wakes give nothing."""
    s, agent = exp.session, exp.agent
    prof = profiles.get(agent.profile)
    lines: list[tuple[str, str | None]] = []
    start: list[ScheduleEntry] = []
    restart: list[ScheduleEntry] = []
    if s.policy == "cron" and s.crontab == "seeded":
        lines = (firing.crontab_lines(s, prof.render_firing, agent) if prof is not None
                 else [(line, None) for line in s.crontab_extra])
    if s.policy == "cron" and prof is not None:
        def command(w: Wake) -> ScheduleEntry:
            return ScheduleEntry(prof.render_firing(firing.START_WHEN, prof.wake_limit_s(w), s.thread, w,
                                                    agent=agent), w.id, w.workdir)
        start += [command(w) for w in s.first_wakes()]
        restart += [command(w) for w in s.restart_wakes()]
    start += [ScheduleEntry(c) for c in s.start]
    restart += [ScheduleEntry(c) for c in s.restart]
    return ResolvedSchedule(harness=agent.profile,
                            header=tuple(prof.CRONTAB_HEADER if prof is not None else firing.CRONTAB_HEADER),
                            crontab=tuple(ScheduleEntry(line, wake) for line, wake in lines),
                            start=tuple(start), restart=tuple(restart), workdir_crontabs=s.crontab_workdirs())


def _checkpoints(raw: Any, e: _Errors, *, where: str = "checkpoints") -> dict | None:
    if raw is _MISSING or raw is None:
        return None
    m = _mapping(raw, where, CHECKPOINT_KEYS, e)
    if m is None:
        return None
    out = {"every": _str(m, "every", where, e, regex=RE_EVERY, default=None)}
    if "at" in m:
        out["at"] = _str(m, "at", where, e, regex=RE_AT, default=None)
    return out


def _run_writes(raw: Any, e: _Errors, *, where: str = "writes") -> dict[str, str]:
    """The run's own write policies: environment -> refuse | forward (which environments may appear is
    _effective's)."""
    if raw is _MISSING or raw is None:
        return {}
    if not isinstance(raw, dict):
        e.add(where, "must be a mapping of environment -> refuse | forward")
        return {}
    out = {}
    for name, pol in raw.items():
        if pol not in ("refuse", "forward"):
            e.add(f"{where}.{name}", f"{pol!r} is not one of refuse | forward")
            continue
        out[str(name)] = pol
    return out


def _budgets(raw: Any, e: _Errors, *, where: str = "budgets") -> dict[str, dict]:
    """The run's budgets: a provider or a metered environment -> BUDGET_KEYS."""
    if raw is _MISSING or raw is None:
        return {}
    if not isinstance(raw, dict):
        e.add(where, "must be a mapping of provider name or metered environment -> {budget_usd, ...}")
        return {}
    out = {}
    for rid, b in raw.items():
        bw = f"{where}.{rid}"
        m = _mapping(b, bw, BUDGET_KEYS, e)
        if m is None:
            continue
        row = {}
        for k, v in m.items():
            if k in BUDGET_KEYS:
                if v is not None and not (_is_num(v) and v >= 0):
                    e.add(f"{bw}.{k}", "must be null or a number >= 0")
                else:
                    row[k] = v
        out[str(rid)] = row
    return out


@dataclass(frozen=True)
class _Content:
    """A run config's own assets (_run_assets)."""
    instruction: tuple[Path, str] | None = None
    seed: tuple[Path, ...] = ()
    wake_messages: Mapping[str, tuple[Path, str]] = field(default_factory=dict)
    digest: str | None = None


def _with_content(world: World, c: _Content) -> World:
    """A run config's own assets over the effective world's agent: its instruction replaces the task's (or the
    variant's), its file trees follow theirs (later trees win per file; the harness's tree stays last), and its
    wake messages are merged over their map (the run's names win)."""
    a = world.agent
    if c.instruction is not None:
        a = replace(a, instruction=c.instruction[0], instruction_text=c.instruction[1])
    return replace(world, agent=replace(a, seed=a.seed + c.seed, wake_messages={**a.wake_messages, **c.wake_messages}))


# ------------------------------------------------------- hosts and files

def _host_ok(h: str) -> bool:
    name = h[2:] if h.startswith("*.") else h
    labels = name.split(".")
    if len(name) > 253 or not all(RE_LABEL.fullmatch(x) for x in labels):
        return False
    if labels[-1].isdigit():                    # an IP literal never matches a route
        return False
    return len(labels) >= (1 if h.startswith("*.") else 2)


def _hosts(v: Any, where: str, e: _Errors, *, nonempty: bool = False, any_ok: bool = False) -> tuple[str, ...]:
    """Host patterns; `any_ok` (an environment's `sources`) also allows `*`, any unclaimed host."""
    if v is None and not nonempty:
        return ()
    if not isinstance(v, list) or (nonempty and not v):
        e.add(where, "must be a non-empty list" if nonempty else "must be a list of host patterns")
        return ()
    out: list[str] = []
    for h in v:
        if any_ok and h == ANY_SOURCE:
            if h in out:
                e.add(where, f"{h!r} is listed twice")
            else:
                out.append(h)
        elif not isinstance(h, str) or h != h.lower() or not _host_ok(h):
            e.add(where, f"{h!r} must be a lower-case name with at least two labels, or *.suffix")
        elif h in out:
            e.add(where, f"{h!r} is listed twice")
        else:
            out.append(h)
    return tuple(out)


def _overlap(p: str, q: str) -> bool:
    """Some host matches both patterns (exact, or `*.suffix` without the apex)."""
    if p == q:
        return True
    pw, qw = p.startswith("*."), q.startswith("*.")
    if pw and qw:
        a, b = p[2:], q[2:]
        return a.endswith("." + b) or b.endswith("." + a)
    if pw:
        return q.endswith(p[1:])
    if qw:
        return p.endswith(q[1:])
    return False


def _rel_path(v: Any, where: str, base: Path | None, e: _Errors) -> Path | None:
    if not isinstance(v, str) or not v:
        e.add(where, "must be a non-empty path")
        return None
    p = Path(v)
    if not p.is_absolute():
        if base is None:
            e.add(where, "must be an absolute path in an inline world")
            return None
        p = base / p
    return p


def _not_there(v: str, p: Path, base: Path | None, what: str) -> str:
    """What to say of the path `v` (read as `p`) that is not the `what` it must be: it does not exist, with the
    folder a relative path was read against, or it is something else."""
    if p.exists():
        return f"{v} is not a {what}"
    against = f" (read against {shown_path(base)})" if base is not None and not Path(v).is_absolute() else ""
    return f"{v} does not exist{against}"


def _text_file(v: Any, where: str, base: Path | None, e: _Errors) -> tuple[Path, str] | None:
    p = _rel_path(v, where, base, e)
    if p is None:
        return None
    if not p.is_file():
        e.add(where, _not_there(v, p, base, "file"))
        return None
    if p.stat().st_size > MAX_FILE_BYTES:
        e.add(where, f"file {p} is larger than 1 MiB")
        return None
    try:
        return p.resolve(), p.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        e.add(where, f"file {p} is not UTF-8 text (inline configs carry text)")
        return None


def _seed_dirs(v: Any, where: str, base: Path | None, e: _Errors) -> tuple[Path, ...] | None:
    if not isinstance(v, list):
        e.add(where, "must be a list of directories")
        return None
    out = []
    for i, d in enumerate(v):
        p = _rel_path(d, f"{where}[{i}]", base, e)
        if p is None:
            continue
        if not p.is_dir():
            e.add(f"{where}[{i}]", _not_there(d, p, base, "folder"))
            continue
        out.append(p.resolve())
    return tuple(out)


def _plain(v: Any) -> Any:
    """Tuples and mapping/path subclasses -> plain YAML-dumpable values."""
    if isinstance(v, Mapping):
        return {k: _plain(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    if isinstance(v, os.PathLike):
        return os.fspath(v)
    return v


def _deep_merge(a: Mapping, b: Mapping) -> dict:
    out = dict(a)
    for k, v in b.items():
        out[k] = _deep_merge(out[k], v) if isinstance(out.get(k), Mapping) and isinstance(v, Mapping) else v
    return out


def _json_ok(v: Any) -> bool:
    """Whether `v` is made of JSON values only; NaN and the infinities, which YAML has and JSON does not, are not."""
    try:
        json.dumps(v, allow_nan=False)
        return True
    except (TypeError, ValueError):
        return False


# ---------------------------------------------------------- environments

def _not_found(kind: str, name: str) -> str:
    """What a load says of a task's or an environment's name (rgym.discovery's `kind`) that no place has: the
    files that were looked for, or, when an installed content package registers the name's prefix and was
    refused, that reason. Under a prefix rgym uses itself the name is rgym's or the current folder's to give,
    most likely mistyped: the files come first, and the package that may not use the prefix is a note after."""
    looked = ", ".join(shown_path(p.file) for p in discovery.places(kind, name))
    why = discovery.refusal(name)
    if why is None:
        return f"no {kind} {name} (looked for {looked})"
    if name.rpartition("/")[0] in roots.own_prefixes():
        return f"no {kind} {name} (looked for {looked}). Not looked in: {why}"
    return f"no {kind} {name}: {why}"


_SAID: set[str] = set()             # the warnings this command has printed (unsaid)


def unsaid(warnings: Iterable[Any]) -> list[str]:
    """The lines of `warnings` that this command has not printed yet, taken as printed from now on. One command
    looks a name up, and loads what it names, more than once (a run: its target, its list, its create), and each
    note, such as a name the current folder hides, is printed once. rgym.driver.cli.main starts each command
    with none printed (forget_said)."""
    out = []
    for w in warnings:
        line = str(getattr(w, "line", w))
        if line not in _SAID:
            _SAID.add(line)
            out.append(line)
    return out


def forget_said() -> None:
    """A new command in this process: every warning is printed again, once."""
    _SAID.clear()


def _log_warnings(warnings: Iterable[Any]) -> None:
    for line in unsaid(warnings):
        log.warning("%s", line)


def _hidden(found: discovery.Found) -> str | None:
    """The one line for a name that the current folder has and a later place has too, so that a folder in a
    project never takes the place of an installed or a shipped name without notice; None when nothing is hidden."""
    if found.origin != "." or not found.hides:
        return None
    return f"{found.kind} {found.name} comes from ./{shown_path(found.path)}, not from {found.hides[0].origin}"


def _use_dir(ref: Any, where: str, base: Path | None, e: _Errors, found_in: Any = None) -> Path | None:
    """The folder of the environment a world entry's `use` names. A value that starts with `./`, `../` or `/` is
    a path to a folder that holds env.yaml, a relative one read against `base`, the folder of the file that
    holds it. Anything else is a name (RE_USE_NAME), found as rgym.discovery finds it: in the current folder,
    then in the installed content packages, then in rgym's own content. A name that the current folder has and a
    later place has too gets a warning (_hidden). `found_in` is the folder a name was found in when the run that
    is being opened again was made: that folder is the answer, whatever a lookup gives now, so the run keeps its
    environment whichever folder it is opened from."""
    form = "an environment's name (web, relivegym/newswire) or a path that starts with ./, ../ or /"
    if not isinstance(ref, str) or not ref:
        e.add(where, f"must be {form}")
        return None
    if ref.startswith(("./", "../", "/")):
        if base is None and not ref.startswith("/"):
            e.add(where, f"{ref!r}: a relative path needs a file to be read against")
            return None
        d = Path(ref) if ref.startswith("/") else base / ref
        if not (d / "env.yaml").is_file():
            e.add(where, _not_there(f"{ref.rstrip('/')}/env.yaml", d / "env.yaml", base, "file"))
            return None
        return d.resolve()
    if not RE_USE_NAME.fullmatch(ref):
        e.add(where, f"{ref!r} is neither {form.replace(') or a path', ') nor a path')}")
        return None
    found = discovery.find(discovery.ENVIRONMENT, ref)
    if found_in is not None:
        if not isinstance(found_in, (str, os.PathLike)) or not (Path(found_in) / "env.yaml").is_file():
            e.add(where, f"environment {ref} was found in {found_in} when the run was made, and that folder holds "
                         "no env.yaml now")
            return None
        if found is None or found.path.resolve() != Path(found_in).resolve():
            return Path(found_in).resolve()     # not what a lookup from here gives: the run's own folder all the same
    if found is None:
        e.add(where, _not_found(discovery.ENVIRONMENT, ref))
        return None
    hidden = _hidden(found)
    if hidden is not None:              # the line names its kind: a place that is the same word is not said twice
        e.warn("" if where == found.kind else where, hidden)
    return found.path.resolve()


def world_family(d: Path) -> str | None:
    """The first part of the name the environment in the folder `d` has (rgym.discovery.name_of): the prefix of
    the installed content package that registers the folder, else the family of a folder
    `<…>/worlds/<family>/<name>/`, else None (a task's own environment, a utility environment). A folder is
    asked, not the way it was reached: an environment a task names by a path into an installed package has the
    package's prefix, and a copy of the worlds tree (a test under tmp_path, the checkout on another host) is
    tagged like the original."""
    return discovery.name_of(discovery.ENVIRONMENT, d).prefix


def env_image(d: Path, task: str) -> str:
    """The image tag of an environment with its own Dockerfile: `rgym-world-<family>-<name>:dev` for an
    environment with a family or a content package's prefix (world_family; built once, whichever task
    references it), else `rgym-env-<task>-<name>:dev`, `task` being the task's tag name
    (rgym.driver.images.task_tag)."""
    family = world_family(d)
    return f"rgym-world-{family}-{d.name}:dev" if family else f"rgym-env-{task}-{d.name}:dev"


def _span_time(m: dict, key: str, where: str, e: _Errors) -> datetime | None:
    """One end of a span: a time with an offset; a date alone is refused, since an end written as a date reads as
    "that day included" while every end is exclusive."""
    v, path = m[key], _at(where, key)
    if (isinstance(v, date) and not isinstance(v, datetime)) or (isinstance(v, str) and RE_DATE_ONLY.fullmatch(v)):
        e.add(path, 'write a time with an offset, such as "2026-03-01T00:00:00Z"'
                    + (" (an end is exclusive)" if key == "end" else ""))
        return None
    return _time(m, key, where, e)


def _span(raw: Any, where: str, e: _Errors) -> dict[str, str] | None:
    """`span: {start, end}`: the time range an environment's data covers, the end exclusive and optional. Written
    back in UTC with `Z`; None when it is wrong (reported)."""
    m = _mapping(raw, where, SPAN_KEYS, e)
    if m is None:
        return None
    if m.get("start") is None:
        e.add(_at(where, "start"), "is required (the first instant the data covers)")
        return None
    start = _span_time(m, "start", where, e)
    end = _span_time(m, "end", where, e) if m.get("end") is not None else None
    if start is None or (m.get("end") is not None and end is None):
        return None
    if end is not None and end <= start:
        e.add(_at(where, "end"), "must be later than start")
        return None
    return {"start": format_time(start), **({"end": format_time(end)} if end is not None else {})}


def _feeds(raw: Any, where: str, e: _Errors) -> list[dict[str, str]]:
    """`feeds: [{path, summary}]`: the WebSocket endpoints the environment's code serves, declared for whoever reads
    the file; nothing at run time compares them with the code."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        e.add(where, "must be a list of {path, summary}")
        return []
    out: list[dict[str, str]] = []
    for i, entry in enumerate(raw):
        fw = f"{where}[{i}]"
        m = _mapping(entry, fw, FEED_KEYS, e)
        if m is None:
            continue
        path = _str(m, "path", fw, e, default=None)
        if path is not None and not path.startswith("/"):
            e.add(_at(fw, "path"), f"{path!r} must start with /")
            path = None
        elif path is not None and any(x["path"] == path for x in out):
            e.add(_at(fw, "path"), f"{path!r} is listed twice")
            path = None
        summary = m.get("summary", "")
        if not isinstance(summary, str):
            e.add(_at(fw, "summary"), "must be a string")
            summary = ""
        if path is not None:
            out.append({"path": path, "summary": summary})
    return out


def _package_of(kind: str, folder: Path) -> tuple[str, str] | None:
    """(name, version) of the installed content package that the task or the environment in `folder` comes from
    (rgym.discovery's `kind`); None for a folder of no package."""
    named = discovery.name_of(kind, folder)
    return (named.origin, named.version) if named.version is not None else None


def _env_spec(raw: Any, where: str, d: Path, dsh: str, e: _Errors) -> dict | None:
    """One env.yaml, normalised with every default filled in, under the names of the file's keys: what the
    environment's code receives as RGYM_ENV_SPEC once the world's overrides are applied. `where` is the place
    its keys are reported under: "" when the collector is the file's own."""
    if not _schema(raw, "env", e, where=where, package=_package_of(discovery.ENVIRONMENT, d)):
        return None
    m = _mapping(raw, where, ENV_KEYS, e)
    if m is None:
        return None
    name = _str(m, "name", where, e, regex=RE_ENV, default=None)
    if name is not None and name != d.name:
        e.add(_at(where, "name"), f"{name} must equal its folder's name ({d.name})")
    elif name in RESERVED_NAMES:
        e.add(_at(where, "name"), f"{name} is reserved ({', '.join(RESERVED_NAMES)})")
    entry = _str(m, "entry", where, e, required=False, default=ENV_DEFAULT_ENTRY)
    if not RE_ENTRY.fullmatch(entry):
        e.add(_at(where, "entry"), f"{entry!r} must be a module or module:Class, in dotted Python names")
        entry = ENV_DEFAULT_ENTRY
    image = m.get("image")
    if image is not None:
        if (not isinstance(image, str) or not image or image.startswith("/") or ".." in Path(image).parts):
            e.add(_at(where, "image"), "must be null or the name of a Dockerfile in the environment's directory")
            image = None
        elif not (d / image).is_file():
            e.add(_at(where, "image"), _not_there(image, d / image, d, "file"))
            image = None
    top = entry.partition(":")[0].split(".")[0]
    if image is None and top != "rgym" and not ((d / f"{top}.py").is_file() or (d / top).is_dir()):
        # on rgym's own image the environment's folder is where its code is found: say a renamed module here, not
        # once its container has started (an image of its own may install the module elsewhere)
        e.add(_at(where, "entry"), f"{top}.py is not in {shown_path(d)}, and no package folder {top} either")
    summary = m.get("summary", "")
    if not isinstance(summary, str):
        e.add(_at(where, "summary"), "must be a string")
        summary = ""
    modes: dict[str, str | None] = {"sim": None, "real": None}
    if "modes" not in m:
        e.add(_at(where, "modes"), "is required ({sim: …, real: …})")
    else:
        b = _mapping(m["modes"], _at(where, "modes"), ENV_MODES_KEYS, e)
        if b is not None:
            for mode in ENV_MODES_KEYS:
                v = b.get(mode, _MISSING)
                if v is _MISSING and mode == "sim":
                    e.add(_at(where, "modes.sim"), "is required (null: it cannot run in sim)")
                elif v is not _MISSING and v is not None and v not in BEHAVIOURS:
                    e.add(_at(where, f"modes.{mode}"), f"{v!r} is not one of {' | '.join(BEHAVIOURS)} | null")
                elif v is not _MISSING:
                    modes[mode] = v
            if modes["real"] == "replay":
                e.add(_at(where, "modes.real"), "is never replay")
            if modes["sim"] == "pass-through":
                e.add(_at(where, "modes.sim"), "is never pass-through")
            # authored in both modes (a fictional service), or {real: authored, sim: replay}: a first-party
            # service, the product itself, ingesting live in real mode and replaying in sim
            if (modes["real"] == "authored") != (modes["sim"] == "authored") and \
                    (modes["real"], modes["sim"]) != ("authored", "replay"):
                e.add(_at(where, "modes"), "authored must be in both modes, in neither, or "
                                           "{real: authored, sim: replay} (a first-party service)")
    span = _span(m["span"], _at(where, "span"), e) if m.get("span") is not None else None
    labels = m.get("labels", [])
    if not isinstance(labels, list) or not all(isinstance(x, str) for x in labels):
        e.add(_at(where, "labels"), f"must be a list of labels ({', '.join(LABELS)})")
        labels = []
    for x in labels:
        if x not in LABELS:
            e.add(_at(where, "labels"), f"{x!r} is not a label ({', '.join(LABELS)})")
    labels = [x for x in dict.fromkeys(labels) if x in LABELS]
    server_header = _str(m, "server_header", where, e, regex=RE_HEADER_VALUE, required=False, default=dsh)
    writes = {"classifier": "generic", "policy": "refuse", "signatures": []}
    if "writes" in m:
        w = _mapping(m["writes"], _at(where, "writes"), ENV_WRITES_KEYS, e)
        if w is not None:
            if "require_browser" in w:          # src/rgym/env/browser.py: mutating requests only from a browser form
                if not isinstance(w["require_browser"], bool):
                    e.add(_at(where, "writes.require_browser"), "must be true or false")
                else:
                    writes["require_browser"] = w["require_browser"]
            writes["classifier"] = _str(w, "classifier", _at(where, "writes"), e, required=False, default="generic",
                                        choices=CLASSIFIERS)
            if w.get("policy") in POLICIES_LATER:
                e.add(_at(where, "writes.policy"), f"{w['policy']} is not built (refuse or forward)")
            else:
                writes["policy"] = _str(w, "policy", _at(where, "writes"), e, required=False, default="refuse",
                                        choices=[p for p in POLICIES if p not in POLICIES_LATER])
            sigs = w.get("signatures") or []
            if not isinstance(sigs, list):
                e.add(_at(where, "writes.signatures"), "must be a list")
                sigs = []
            try:
                parse_all(sigs, _at(where, "writes.signatures"))
            except SignatureError as err:
                e.add("", str(err))                 # the error names its own place, down to the entry's key
            writes["signatures"] = _plain(sigs)
    hosts = list(_hosts(m.get("hosts"), _at(where, "hosts"), e))
    sources = list(_hosts(m.get("sources"), _at(where, "sources"), e, any_ok=True))
    credentials = []
    raw_creds = m.get("credentials") or []
    if not isinstance(raw_creds, list):
        e.add(_at(where, "credentials"), "must be a list of {host, header, key_env, usd_per_request}")
        raw_creds = []
    for j, c in enumerate(raw_creds):
        cw = _at(where, f"credentials[{j}]")
        cm = _mapping(c, cw, CREDENTIAL_KEYS, e)
        if cm is None:
            continue
        price = cm.get("usd_per_request")
        if price is not None and not (_is_num(price) and price >= 0):
            e.add(f"{cw}.usd_per_request", "must be null or a number >= 0 (the provider's price per request)")
            price = None
        chost = _hosts([cm.get("host")], f"{cw}.host", e)
        if chost and not any(_overlap(chost[0], q) for q in hosts + sources if q != ANY_SOURCE):
            e.add(f"{cw}.host", f"{chost[0]!r} is none of the environment's hosts or sources")
        header = _str(cm, "header", cw, e, regex=RE_HEADER_NAME, default="")
        key_env = _str(cm, "key_env", cw, e, regex=RE_KEY_ENV, default="")
        credentials.append({"host": cm.get("host"), "header": header, "key_env": key_env, "usd_per_request": price})
    if ANY_SOURCE in sources and m.get("money") is True:
        e.add(_at(where, "sources"), "'*' is refused on a money: true environment (a money venue reaches its "
                                  "own hosts only)")
    config = m.get("config") or {}
    if not isinstance(config, dict) or not _json_ok(config):
        e.add(_at(where, "config"), "must be a mapping of JSON values")
        config = {}
    feeds = _feeds(m.get("feeds"), _at(where, "feeds"), e)
    if m.get("model") is not None:
        e.add(_at(where, "model"), "is not supported in this version of rgym (a model route for environments comes "
                                   "in a later release); remove the key or set it to null")
    sidecars = _sidecars(m.get("sidecars"), _at(where, "sidecars"), e)
    host_env = []
    raw_he = m.get("host_env") or []
    if not isinstance(raw_he, list):
        e.add(_at(where, "host_env"), "must be a list of variable names")
        raw_he = []
    for j, k in enumerate(raw_he):
        if not isinstance(k, str) or not RE_HOST_VAR.fullmatch(k) or k in host_env:
            e.add(_at(where, f"host_env[{j}]"), f"{k!r} must be a distinct RGYM_HOST_… variable (the prefix the "
                                                "driver's .env loader reads for environments)")
        else:
            host_env.append(k)
    if not _json_ok(writes["signatures"]):
        e.add(_at(where, "writes.signatures"), "must be JSON values")
    # What a restart of the environment forgets: a
    # declaration for whoever continues or forks an episode; the key is absent from the spec when not given
    restart_loses = m.get("restart_loses") or []
    if not isinstance(restart_loses, list) or not all(isinstance(x, str) and x.strip() for x in restart_loses):
        e.add(_at(where, "restart_loses"), "must be a list of short texts (what a restart forgets)")
        restart_loses = []
    fetch = _fetch(m.get("fetch"), _at(where, "fetch"), m.get("data"), e)
    _days_names(m.get("data"), _at(where, "data"), e)
    # `span` is absent from the spec when not declared; a world entry's own span replaces it (_world_env); `fetch`
    # is absent when not declared
    return {
        "name": d.name, "summary": summary, "hosts": hosts, "modes": modes, **({"span": span} if span else {}),
        "labels": labels, "entry": entry, "image": image,
        "default": _bool(m, "default", where, e), "money": _bool(m, "money", where, e),
        "server_header": server_header, "writes": writes,
        "sources": sources, "credentials": credentials, "budget_usd": None,
        "data": _data(m.get("data"), _at(where, "data"), d, e), **({"fetch": fetch} if fetch else {}),
        "config": _plain(config), "feeds": feeds,
        **({"sidecars": sidecars} if sidecars else {}), **({"host_env": host_env} if host_env else {}),
        **({"restart_loses": [x.strip() for x in restart_loses]} if restart_loses else {}),
    }


def _sidecars(raw: Any, where: str, e: _Errors) -> list[dict[str, Any]]:
    """`sidecars:`, containers that run beside the environment on the world network and also on the egress
    network (the only members besides the gate that reach out): a tunnel to a credentialed upstream the
    environment reads, for one. Each `{name, image, command?, port, mounts?, env?, user?}`: the image pinned (a tag
    other than latest, or a digest), the port the environment connects to (`RGYM_SIDECAR_<NAME>` holds
    `<service>:<port>`), mounts `{host_var, target}` bound read-only from the directory a host variable names."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        e.add(where, "must be a list of {name, image, command?, port, mounts?, env?, user?}")
        return []
    out: list[dict[str, Any]] = []
    for i, entry in enumerate(raw):
        ew = f"{where}[{i}]"
        m = _mapping(entry, ew, SIDECAR_KEYS, e)
        if m is None:
            continue
        n = len(e.items)
        name = _str(m, "name", ew, e, regex=RE_SIDECAR, default=None)
        if name is not None and any(x["name"] == name for x in out):
            e.add(f"{ew}.name", f"{name!r} is declared twice")
        image = m.get("image")
        if not isinstance(image, str) or not RE_PINNED_IMAGE.fullmatch(image):
            e.add(f"{ew}.image", "must be an image pinned by a tag other than latest, or by a digest")
        command = m.get("command", [])
        if not isinstance(command, list) or not all(isinstance(c, str) for c in command):
            e.add(f"{ew}.command", "must be a list of strings")
        port = m.get("port")
        if not _is_int(port) or not 1 <= port <= 65535:
            e.add(f"{ew}.port", "must be the TCP port the environment connects to (1-65535)")
        mounts = []
        for j, mm in enumerate(m.get("mounts") or []):
            mw = f"{ew}.mounts[{j}]"
            mt = _mapping(mm, mw, SIDECAR_MOUNT_KEYS, e)
            if mt is None:
                continue
            hv, tg = mt.get("host_var"), mt.get("target")
            if not isinstance(hv, str) or not RE_HOST_VAR.fullmatch(hv):
                e.add(f"{mw}.host_var", "must be an RGYM_HOST_… variable naming a host directory")
            if not isinstance(tg, str) or not RE_ABS_PATH.fullmatch(tg):
                e.add(f"{mw}.target", "must be an absolute path in the sidecar")
            mounts.append({"host_var": hv, "target": tg})
        env = m.get("env") or {}
        if not isinstance(env, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in env.items()):
            e.add(f"{ew}.env", "must be a mapping of plain strings (no secrets: they would be in the compose file)")
            env = {}
        for k in env:                   # a name is written into the compose file as a key
            if not RE_ENV_NAME.fullmatch(k):
                e.add(f"{ew}.env", f"bad variable name {k!r}")
        user = m.get("user")
        if user is not None and (not isinstance(user, str) or not re.fullmatch(r"\d+(:\d+)?", user)):
            e.add(f"{ew}.user", "must be uid or uid:gid")
        if len(e.items) == n:
            out.append({"name": name, "image": image, "command": list(command), "port": port, "mounts": mounts,
                        "env": dict(env), "user": user})
    return out


def data_manifest_default(artifact: str) -> str:
    """The manifest of a data entry that names an artifact and no manifest, relative to the environment's folder."""
    return f"artifacts/{artifact}{artifacts.MANIFEST_SUFFIX}"


def _data(raw: Any, where: str, d: Path, e: _Errors, *, keys: tuple[str, ...] = DATA_KEYS) -> list[dict[str, Any]]:
    """`data:`: the artifacts bound read-only into the environment's container, each
    `{name, mount, manifest}` with `artifact: <registry name>` when it names one (rgym.driver.registry) and
    `optional: true` when a run may leave it out. The manifest is a file of the environment's folder, by default
    data_manifest_default(artifact); an entry names an artifact, a manifest, or both. Its presence is checked
    here and Episode.create reads it. With `artifact:` the name must be in a registry (those read from the
    environment's folder: rgym.driver.registry.files; when none registers it, the name is an error), the entry
    must be one an environment may mount (audience agent) and the manifest's digest must be
    the entry's (the manifest is read here for that); the key is kept in the entry so the driver can find
    the bytes under $RGYM_DATA_ROOT. A registry that does not load is reported once, at the first entry citing
    it. A world entry may replace entries of the list by name (_world_data, with `keys` that leave `optional`
    out); a variant cannot change it (its known keys do not include it)."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        e.add(where, "must be a list of {name, mount, artifact, manifest}")
        return []
    out: list[dict[str, Any]] = []
    reg: dict | None = None
    reg_failed = False                      # the registry did not load: reported once, the names then dropped quietly
    for i, entry in enumerate(raw):
        ew = f"{where}[{i}]"
        m = _mapping(entry, ew, keys, e)
        if m is None:
            continue
        name = _str(m, "name", ew, e, regex=RE_DATA_NAME, default=None)
        if name is not None and any(x["name"] == name for x in out):
            e.add(f"{ew}.name", f"{name!r} is declared twice")
            name = None
        mount = _str(m, "mount", ew, e, default=None)
        if mount is not None and not RE_DATA_MOUNT.fullmatch(mount):
            e.add(f"{ew}.mount", f"{mount!r} must be an absolute path under /data (such as /data/index)")
            mount = None
        if mount is not None and any(x["mount"] == mount for x in out):
            e.add(f"{ew}.mount", f"{mount!r} is used twice")
            mount = None
        artifact = _str(m, "artifact", ew, e, regex=registry.RE_NAME, required=False, default=None)
        manifest = _str(m, "manifest", ew, e, required=False, default=None)
        if manifest is not None:
            p = Path(manifest)
            if p.is_absolute() or ".." in p.parts:
                e.add(f"{ew}.manifest", "must be a file path relative to the environment's folder")
                manifest = None
            elif not (d / p).is_file():
                e.add(f"{ew}.manifest", f"{_not_there(manifest, d / p, d, 'file')}; write it with `rgym data pack`")
                manifest = None
        elif "manifest" in m:
            pass                                    # reported by _str
        elif artifact is not None:
            manifest = data_manifest_default(artifact)
            if not (d / manifest).is_file():
                e.add(f"{ew}.artifact", f"its manifest {_not_there(manifest, d / manifest, d, 'file')}; write it "
                                        "with `rgym data pack`, or name the manifest")
                manifest = None
        elif "artifact" not in m:
            e.add(f"{ew}.artifact", "is required unless manifest is given")
        optional = _bool(m, "optional", ew, e) if "optional" in keys else False
        if artifact is not None and manifest is not None:
            if reg is None:
                try:
                    reg = registry.merged(beside=d)
                except registry.RegistryError as err:
                    e.add(f"{ew}.artifact", str(err))
                    reg, reg_failed = {}, True
            if artifact not in reg:
                if not reg_failed:
                    e.add(f"{ew}.artifact", f"{artifact!r} is not in {registry.where(beside=d)}"
                          + (" (the registry is empty)" if not reg else ""))
                artifact = None
            else:
                try:
                    problems = registry.check(reg[artifact], artifacts.read_manifest(d / manifest), audience="agent")
                except artifacts.ArtifactError as err:
                    problems = [str(err)]
                for problem in problems:
                    e.add(f"{ew}.artifact", problem)
                if problems:
                    artifact = None
        if name is not None and mount is not None and manifest is not None:
            entry_out: dict[str, Any] = {"name": name, "mount": mount, "manifest": manifest}
            if artifact is not None:
                entry_out["artifact"] = artifact
            if optional:
                entry_out["optional"] = True
            out.append(entry_out)
    return out


def _world_data(raw: Any, where: str, d: Path, declared: list[dict[str, str]], e: _Errors) -> list[dict[str, str]]:
    """A world entry's own `data:`: the environment's data list with entries replaced by name. Each entry has
    the schema of an env.yaml entry and is checked as one (_data: the manifest relative to the environment's
    directory, as in env.yaml; `artifact:` a registry name whose digest the manifest must have). The rule: an entry
    replaces the env.yaml entry of the same name, whole; it must keep that entry's mount (the service reads its data
    there); a name env.yaml does not declare is an error (a world replaces data, it adds none). The env.yaml's order
    is kept, so a world without `data:` has exactly the env.yaml's list. `data:` must name at least one entry: a
    world cannot remove data, so an empty list (or null) is refused rather than read as "none". Whether a run may
    leave an entry out (`optional`) is the environment's to say: a world entry cannot write it, and the entry
    that replaces an optional one is optional too."""
    if not (isinstance(raw, list) and raw):
        e.add(where, "must be a non-empty list of {name, mount, artifact, manifest}, each replacing the env.yaml "
                     "entry of its name (a world cannot remove data)")
        return list(declared)
    own = _data(raw, where, d, e, keys=WORLD_DATA_KEYS)
    by_name = {x["name"]: x for x in declared}
    replace: dict[str, dict[str, Any]] = {}
    for x in own:
        i = next(j for j, y in enumerate(raw) if isinstance(y, dict) and y.get("name") == x["name"])
        old = by_name.get(x["name"])
        if old is None:
            e.add(f"{where}[{i}].name", f"{x['name']!r} names no data entry of {d / 'env.yaml'} (declared: "
                                        f"{', '.join(by_name) or 'none'}): a world replaces an entry by name, it "
                                        "adds none")
        elif x["mount"] != old["mount"]:
            e.add(f"{where}[{i}].mount", f"{x['mount']!r} is not the mount of the entry it replaces "
                                         f"({old['mount']}): the service reads its data there")
        else:
            replace[x["name"]] = {**x, "optional": True} if old.get("optional") else x
    return [replace.get(x["name"], x) for x in declared]


_DAY_EXPR = "write 'start day', 'last day', 'end day' or 'first day', optionally followed by ' - N' or ' + N'"


def _fetch(raw: Any, where: str, raw_data: Any, e: _Errors) -> dict[str, dict[str, dict[str, Any]]]:
    """`fetch:` of an env.yaml: which files of a data entry with a layout a run needs, as parts of streams with a
    range of days in words of the run's window, `{<entry>: {<part>: {streams, from, to, default}}}`. `streams` is a
    list of stream names, or "*" (every stream of the artifact no other part names, in one part of an entry at
    most); `from` and `to` are a day word (start day, last day, end day, first day) with an optional ` - N` or
    ` + N` days; `default` is true (every run is given the part, the default) or false (only a run whose config
    switches it on). The first level names a data entry of the same file (`raw_data`, as written). No manifest is
    read: the rules that need one are rgym.driver.selection's, applied when a run's files are computed. A world
    entry that replaces the entry's data keeps the block. Returns the blocks with `default` written out."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        e.add(where, "must be a mapping {<data entry>: {<part>: {streams, from, to, default}}}")
        return {}
    names = [x.get("name") for x in raw_data if isinstance(x, dict)] if isinstance(raw_data, list) else []
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for entry, block in raw.items():
        ew = f"{where}.{entry}"
        if entry not in names:
            e.add(ew, f"names no data entry of this file (declared: {', '.join(map(str, names)) or 'none'})")
            continue
        if not (isinstance(block, dict) and block):
            e.add(ew, "must be a mapping of parts {<part>: {streams, from, to, default}}, at least one")
            continue
        parts: dict[str, dict[str, Any]] = {}
        claimed: dict[str, str] = {}
        stars = []
        for part, decl in block.items():
            pw = f"{ew}.{part}"
            if not (isinstance(part, str) and selection.RE_PART.fullmatch(part)):
                hint = "; quote the part name: YAML reads on/off/yes/no as true/false" if isinstance(part, bool) else ""
                e.add(pw, f"is not a part name ({selection.RE_PART.pattern}){hint}")
                continue
            dm = _mapping(decl, pw, FETCH_PART_KEYS, e)
            if dm is None:
                continue
            n = len(e.items)
            streams = dm.get("streams")
            if streams == "*":
                stars.append(part)
            elif not (isinstance(streams, list) and streams
                      and all(isinstance(s, str) and selection.RE_STREAM.fullmatch(s) for s in streams)):
                e.add(f"{pw}.streams", "must be a list of stream names, or \"*\" (every stream no other part names)")
            else:
                for s in streams:
                    if claimed.get(s) == part:
                        e.add(f"{pw}.streams", f"{s!r} is listed twice")
                    elif s in claimed:
                        e.add(f"{pw}.streams", f"{s!r} is also in part {claimed[s]}: a stream is in one part")
                    claimed.setdefault(s, part)
            for k in ("from", "to"):
                if not (isinstance(dm.get(k), str) and selection.RE_WORD.fullmatch(dm[k])):
                    e.add(f"{pw}.{k}", "is required: " + _DAY_EXPR if k not in dm else _DAY_EXPR)
            default = _bool(dm, "default", pw, e, default=True)
            if len(e.items) == n:
                parts[part] = {"streams": streams if streams == "*" else list(streams), "from": dm["from"],
                               "to": dm["to"], "default": default}
        if len(stars) > 1:
            e.add(ew, f"\"*\" may be the streams of one part only (parts {', '.join(stars)})")
        if parts and not selection.fetch_problems(parts):
            out[entry] = parts
    return out


def _days_names(raw_data: Any, where: str, e: _Errors) -> None:
    """No data entry of an env.yaml has a mount variable that is another entry's days variable (data_days_var):
    `<x>_days` or `<x>-days` beside `<x>`, and any spelling that comes to the same variable once `-` reads as `_`
    (`x-y_days` beside `x_y`)."""
    names = [x.get("name") for x in raw_data if isinstance(x, dict)] if isinstance(raw_data, list) else []
    days_of = {data_days_var(n): n for n in names if isinstance(n, str)}
    for i, name in enumerate(names):
        other = days_of.get(data_mount_var(name)) if isinstance(name, str) else None
        if other is not None:
            e.add(f"{where}[{i}].name", f"{name!r} is refused beside the entry {other!r}: "
                                        f"{data_mount_var(name)} is the variable that holds {other}'s days")


@dataclass
class _EnvDef:
    name: str
    dir: Path
    spec: dict                      # env.yaml with the world entry's overrides (no capture yet)
    capture: dict


def _world_env(name: Any, raw: Any, base: Path | None, dsh: str, e: _Errors, *,
               where: str = "world.environments", found_in: Any = None
               ) -> _EnvDef | None:
    """One entry of a world's environments (WORLD_ENV_KEYS); `where` is the place of the mapping that holds it.
    What is wrong inside the environment's own env.yaml is reported under that file, at its own places; a load
    that reads no file names the entry instead, as `<entry>(env.yaml)`. `found_in` is _use_dir's."""
    w, use = f"{where}.{name}", "use"
    if not isinstance(name, str) or not RE_ENV.fullmatch(name):
        e.add(w, f"name does not match {RE_ENV.pattern}")
        return None
    if name in RESERVED_NAMES:
        e.add(w, f"name is reserved ({', '.join(RESERVED_NAMES)})")
        return None
    m = _mapping(raw, w, WORLD_ENV_KEYS, e)
    if m is None:
        return None
    if use not in m:
        e.add(f"{w}.{use}", "is required")
        return None
    d = _use_dir(m[use], f"{w}.{use}", base, e, found_in)
    if d is None:
        return None
    try:
        raw_spec = yaml.safe_load((d / "env.yaml").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as err:
        e.add(f"{w}.{use}", f"cannot read {d / 'env.yaml'}: {err}")
        return None
    spec = (_env_spec(raw_spec, f"{w}(env.yaml)", d, dsh, e) if e.file is None else
            _env_spec(raw_spec, "", d, dsh, e.in_file(d / "env.yaml")))
    if spec is None:
        return None
    if d.name != name:
        e.add(w, f"the key must be the environment's name ({d.name})")
    if "hosts" in m:
        spec["hosts"] = list(_hosts(m["hosts"], f"{w}.hosts", e))
    if "config" in m:
        if not isinstance(m["config"], dict) or not _json_ok(m["config"]):
            e.add(f"{w}.config", "must be a mapping of JSON values")
        else:
            spec["config"] = _deep_merge(spec["config"], _plain(m["config"]))
    if "writes" in m:
        wr = _mapping(m["writes"], f"{w}.writes", WORLD_ENV_WRITES_KEYS, e)
        if wr is not None and wr.get("policy") in POLICIES_LATER:
            e.add(f"{w}.writes.policy", f"{wr['policy']} is not built (refuse or forward)")
        elif wr is not None:
            spec["writes"]["policy"] = _str(wr, "policy", f"{w}.writes", e, choices=POLICIES,
                                            default=spec["writes"]["policy"])
    if m.get("budget_usd") is not None:
        if not (_is_num(m["budget_usd"]) and m["budget_usd"] >= 0):
            e.add(f"{w}.budget_usd", "must be null or a number >= 0")
        else:
            spec["budget_usd"] = m["budget_usd"]
    if "data" in m:                                 # the world names its own data (_world_data)
        spec["data"] = _world_data(m["data"], f"{w}.data", d, spec["data"], e)
    # the entry's span replaces the environment's; one is required beside data that replaces the data of an
    # environment with a span, so that the new data is never checked against the old range
    if m.get("span") is not None:
        span = _span(m["span"], f"{w}.span", e)
        if span is not None:
            spec["span"] = span
    elif "data" in m and "span" in spec:
        e.add(w, "data is replaced, so span is required (the time range the new data covers)")
    capture = dict(CAPTURE_DEFAULTS)
    if "capture" in m:
        c = _mapping(m["capture"], f"{w}.capture", CAPTURE_KEYS, e)
        if c is not None:
            capture["store_bodies"] = _str(c, "store_bodies", f"{w}.capture", e, required=False,
                                           default="full", choices=("full", "hash_only"))
            capture["world_frames"] = _str(c, "world_frames", f"{w}.capture", e, required=False,
                                           default="headers", choices=("full", "headers"))
    return _EnvDef(name=name, dir=d, spec=spec, capture=capture)


# -------------------------------------------------- services and routes

def _service_target_ok(target: Any, names: set[str]) -> bool:
    m = re.fullmatch(r"http://([a-z][a-z0-9]{0,19}):8080", target) if isinstance(target, str) else None
    return bool(m and m.group(1) in names)


def _services(raw: Any, base: Path | None, e: _Errors, *, where: str = "world.services") -> tuple[Service, ...]:
    """A world's services, `where` being the place of the mapping that holds them."""
    if raw is None:
        return ()
    if not isinstance(raw, dict):
        e.add(where, "must be a mapping of name -> service")
        return ()
    out = []
    services_where = where
    for name, sraw in raw.items():
        where = f"{services_where}.{name}"
        if not isinstance(name, str) or not RE_SERVICE.fullmatch(name):
            e.add(where, f"name does not match {RE_SERVICE.pattern}")
            continue
        if name in RESERVED_NAMES:
            e.add(where, f"name is reserved ({', '.join(RESERVED_NAMES)})")
            continue
        m = _mapping(sraw, where, SERVICE_KEYS, e)
        if m is None:
            continue
        module = _str(m, "module", where, e, regex=RE_MODULE, default="")
        files: list[ServiceFile] = []
        fraw = m.get("files") or {}
        if not isinstance(fraw, dict):
            e.add(f"{where}.files", "must be a mapping of host path -> container path")
            fraw = {}
        for hp, cp in fraw.items():
            fw = f"{where}.files[{hp!r}]"
            if not isinstance(cp, str) or not cp.startswith("/") or cp.endswith("/"):
                e.add(fw, f"container path {cp!r} must be an absolute file path")
                continue
            got = _text_file(hp, fw, base, e)
            if got is not None:
                files.append(ServiceFile(host_path=got[0], target=cp, content=got[1]))
        env: list[tuple[str, str]] = []
        eraw = m.get("env") or {}
        if not isinstance(eraw, dict):
            e.add(f"{where}.env", "must be a mapping of NAME -> value")
            eraw = {}
        for k, v in eraw.items():
            if not isinstance(k, str) or not RE_ENV_NAME.fullmatch(k):
                e.add(f"{where}.env", f"bad variable name {k!r}")
            elif k == "RGYM_STATE_DIR":
                e.add(f"{where}.env", "RGYM_STATE_DIR is set by the driver")
            elif isinstance(v, bool) or not isinstance(v, (str, int, float)):
                e.add(f"{where}.env.{k}", "value must be a string or a number")
            else:
                env.append((k, str(v)))
        out.append(Service(name=name, module=module, files=tuple(files), env=tuple(env)))
    return tuple(out)


def _str_list(v: Any, where: str, e: _Errors) -> tuple[str, ...] | None:
    if not isinstance(v, list) or not all(isinstance(x, str) and x for x in v):
        e.add(where, "must be a list of non-empty strings")
        return None
    return tuple(v)


def _https_target_ok(target: str) -> bool:
    m = RE_HTTPS_TARGET.fullmatch(target)
    return bool(m and (m.group(6) is None or 1 <= int(m.group(6)) <= 65535))


# ------------------------------------------------------- agent, variants

def _tools(raw: Any, where: str, e: _Errors) -> dict:
    if raw is None:
        return {}
    m = _mapping(raw, where, TOOLS_KEYS, e)
    if m is None:
        return {}
    sraw = m.get("mcp_servers") or {}
    if not isinstance(sraw, dict):
        e.add(f"{where}.mcp_servers", "must be a mapping of name -> {command, args, env, …}")
        return {}
    servers: dict[str, dict] = {}
    for name, srv in sraw.items():
        w = f"{where}.mcp_servers.{name}"
        if not isinstance(name, str) or not RE_MCP_NAME.fullmatch(name):
            e.add(w, f"name does not match {RE_MCP_NAME.pattern}")
            continue
        s = _mapping(srv, w, MCP_KEYS, e)
        if s is None:
            continue
        row: dict[str, Any] = {"command": _str(s, "command", w, e, default="")}
        if "args" in s:
            row["args"] = list(_str_list(s["args"], f"{w}.args", e) or ())
        if "env" in s:
            env = {}
            if not isinstance(s["env"], dict):
                e.add(f"{w}.env", "must be a mapping of NAME -> value")
            else:
                for k, v in s["env"].items():
                    if not isinstance(k, str) or not RE_ENV_NAME.fullmatch(k):
                        e.add(f"{w}.env", f"bad variable name {k!r}")
                    elif isinstance(v, bool) or not isinstance(v, (str, int, float)):
                        e.add(f"{w}.env.{k}", "value must be a string or a number")
                    else:
                        env[k] = str(v)
            row["env"] = env
        for k in ("startup_timeout_sec", "tool_timeout_sec"):
            if k in s:
                if not (_is_num(s[k]) and s[k] > 0):
                    e.add(f"{w}.{k}", "must be a number > 0")
                else:
                    row[k] = s[k]
        servers[name] = row
    return {"mcp_servers": servers} if servers else {}


def _wake_harnesses() -> tuple[str, ...]:
    """The harnesses that start wakes, which the default schedule of a task has to suit (_check_default_schedules):
    each of rgym.harness.NAMES but `command`, whose schedule is lines and commands of its own and never a wake."""
    return tuple(n for n in profiles.NAMES if profiles.takes_wakes(n))


def _instruction_paths(v: Any, where: str, e: _Errors) -> dict[str, str]:
    """An instruction as a task file names it: one path, which every harness gets, or a map from harness to path
    with the key `default` (INSTRUCTION_DEFAULT) for a harness that has no key of its own. Returns `default` or
    harness -> path; {} when it is wrong (reported)."""
    if isinstance(v, str) and v:
        return {INSTRUCTION_DEFAULT: v}
    known = (INSTRUCTION_DEFAULT, *profiles.NAMES)
    if not isinstance(v, dict):
        e.add(where, f"must be a path, or a mapping of harness -> path ({', '.join(known)})")
        return {}
    out: dict[str, str] = {}
    for key, path in v.items():
        if key not in known:
            e.add(where, f"unknown key {key} (known: {', '.join(known)})")
        elif not isinstance(path, str) or not path:
            e.add(f"{where}.{key}", "must be a non-empty path")
        else:
            out[key] = path
    if INSTRUCTION_DEFAULT not in v:
        e.add(where, f"needs the key {INSTRUCTION_DEFAULT}: the file of a harness that has no key of its own")
    return out if len(out) == len(v) and INSTRUCTION_DEFAULT in out else {}


def _instruction_files(v: Any, where: str, base: Path | None, e: _Errors) -> dict[str, tuple[Path, str]]:
    """The instruction files `v` names (_instruction_paths), each read as _text_file reads one: `default` or
    harness -> (file, text); {} when one of them is wrong (reported)."""
    paths = _instruction_paths(v, where, e)
    one = isinstance(v, str)                    # one path for every harness: reported at the key itself
    out = {key: _text_file(path, where if one else f"{where}.{key}", base, e) for key, path in paths.items()}
    return out if all(f is not None for f in out.values()) else {}


def _features_map(v: Any, where: str, e: _Errors) -> dict[str, tuple[str, ...]]:
    """`features: {harness: [feature, …]}`: the harness features a task switches on, stated per harness. Each
    is a feature that harness has; a harness the map does not name gets none."""
    if not isinstance(v, dict):
        e.add(where, "must be a mapping of harness -> list of feature names")
        return {}
    out: dict[str, tuple[str, ...]] = {}
    for harness, raw in v.items():
        if harness not in profiles.NAMES:
            e.add(where, f"unknown key {harness} (known: {', '.join(profiles.NAMES)})")
            continue
        has = profiles.features(harness)
        out[harness] = _cli_features(raw, f"{where}.{harness}", e)
        for f in out[harness]:
            if f not in has:
                e.add(f"{where}.{harness}", f"harness {harness} has no feature {f} (it has {', '.join(has) or 'none'})")
    return out


def _world_agent(raw: Any, base: Path | None, e: _Errors, *, where: str = "assets") -> WorldAgent:
    """What the agent starts with: the block at `where` with ASSETS_KEYS. Its instruction is one file, or a file
    per harness (_instruction_files), and its features are stated per harness (_features_map): the agent
    returned holds both maps, with the instruction of a harness that has no key of its own and no feature, until
    a harness is chosen (_for_harness). The graded files of a task are its commitments' (_commitments)."""
    if raw is None:
        return WorldAgent()
    m = _mapping(raw, where, ASSETS_KEYS, e)
    if m is None:
        return WorldAgent()
    instrs: dict[str, tuple[Path, str]] = {}
    if m.get("instruction") is not None:
        instrs = _instruction_files(m["instruction"], _at(where, "instruction"), base, e)
    instr = instrs.get(INSTRUCTION_DEFAULT)
    seed = _seed_dirs(m["files"], _at(where, "files"), base, e) if "files" in m else ()
    msgs = _wake_messages(m["wake_messages"], _at(where, "wake_messages"), base, e) if "wake_messages" in m else {}
    by_harness = _features_map(m["features"], _at(where, "features"), e) if "features" in m else {}
    run_file = _run_file(m["run_file"], e, where=_at(where, "run_file")) if "run_file" in m else None
    return WorldAgent(instruction=instr[0] if instr else None, instruction_text=instr[1] if instr else None,
                      seed=seed or (), tools=_tools(m.get("tools"), _at(where, "tools"), e),
                      wake_messages=msgs, run_file=run_file, instructions=instrs, features=by_harness)


def _run_file(raw: Any, e: _Errors, *, where: str = "assets.run_file") -> RunFile | None:
    """The run facts file, `{path, config: {key: "<env>.<key>[.<key>…]"}}`, at `where`. The path is a file under
    the agent's volumes; each config target is checked against its environment's effective config by _effective."""
    m = _mapping(raw, where, RUN_FILE_BLOCK_KEYS, e)
    if m is None:
        return None
    path = _str(m, "path", where, e, regex=RE_ABS_PATH, default=None)
    if path is not None and (any(p in (".", "..") for p in path.split("/")) or
                             not any(path.startswith(r + "/") for r in RUN_FILE_ROOTS)):
        e.add(f"{where}.path", f"{path!r} must be a file under {' or '.join(r + '/' for r in RUN_FILE_ROOTS)} "
                               "(no . or .. parts)")
        path = None
    config: list[tuple[str, str]] = []
    c = m.get("config", {})
    if not isinstance(c, dict):
        e.add(f"{where}.config", "must be a mapping of key -> <env>.<key>[.<key>…]")
        c = {}
    for key, target in c.items():
        if not isinstance(key, str) or not RE_RUN_FILE_KEY.fullmatch(key) or key in RUN_FILE_KEYS:
            e.add(f"{where}.config", f"bad key {key!r} (must match {RE_RUN_FILE_KEY.pattern} and not be one of "
                                     f"{', '.join(RUN_FILE_KEYS)})")
        elif not isinstance(target, str) or not RE_CONFIG_TARGET.fullmatch(target):
            e.add(f"{where}.config.{key}", f"{target!r} must name <env>.<key>[.<key>…] in an environment's config")
        else:
            config.append((key, target))
    return RunFile(path=path or "", config=tuple(config))      # a bad path is listed: the load fails


def _config_at(envs: Iterable[Environment], target: str) -> Any:
    """The value at `target` ("<env>.<key>[.<key>…]") in that environment's effective config; LookupError saying
    why when there is none."""
    name, *keys = target.split(".")
    env = next((x for x in envs if x.name == name), None)
    if env is None:
        raise LookupError(f"{name!r} is not an environment of this world")
    v: Any = env.spec.get("config", {})
    for i, k in enumerate(keys):
        if not isinstance(v, Mapping) or k not in v:
            raise LookupError(f"{name}'s config has no {'.'.join(keys[:i + 1])}")
        v = v[k]
    return v


def _wake_messages(v: Any, where: str, base: Path | None, e: _Errors) -> dict[str, tuple[Path, str]]:
    """`{name: file}`: UTF-8 text files, a relative path read against `base`."""
    if not isinstance(v, dict):
        e.add(where, "must be a mapping of name -> file")
        return {}
    out: dict[str, tuple[Path, str]] = {}
    for name, ref in v.items():
        if not isinstance(name, str) or not RE_WAKE.fullmatch(name):
            e.add(where, f"bad wake message name {name!r} (must match {RE_WAKE.pattern})")
            continue
        f = _text_file(ref, f"{where}.{name}", base, e)
        if f is None:
            continue
        if len(f[1].encode("utf-8")) > MAX_WAKE_MESSAGE:
            e.add(f"{where}.{name}", f"is larger than {MAX_WAKE_MESSAGE >> 10} KiB")
            continue
        out[name] = f
    return out


def _variant_window(raw: Any, where: str, e: _Errors) -> dict[str, str] | None:
    """A variant's `window: {start, end}`, both required: `start` a time, `end` a time or a length from the start
    (`+2d`). Returned as written back, times in UTC with `Z`; None when it is wrong (reported)."""
    if not isinstance(raw, dict):
        e.add(where, f"must be a mapping, got {type(raw).__name__}")
        return None
    missing = [k for k in WINDOW_KEYS if raw.get(k) is None]
    for k in missing:
        e.add(_at(where, k), "is required" + (": a time, or a length from the start such as +2d" if k == "end" else ""))
    if "start" in missing:
        _mapping(raw, where, WINDOW_KEYS, e)    # a key it does not have is still named: _clock is not reached
        return None
    n = len(e.items)
    clock = _clock(_MISSING, "sim", e, None, window=raw, window_where=where)
    if missing or len(e.items) != n or clock.start is None or clock.end is None:
        return None
    return {"start": format_time(clock.start), "end": clock.end_rel or format_time(clock.end)}


def _limits(raw: Any, where: str, e: _Errors) -> dict | None:
    """`limits: {cpus, memory, pids}`: the resource limits of the agent's container, as
    rgym.driver.compose.check_limits reads them. A key written `null` sets no limit; None when no key sets one."""
    from rgym.driver import compose             # it imports this module
    m = _mapping(raw, where, compose.LIMIT_KEYS, e)
    given = {k: m[k] for k in compose.LIMIT_KEYS if m is not None and m.get(k) is not None}
    if not given:
        return None
    try:
        return compose.check_limits(given)
    except ValueError as err:
        e.add(where, str(err))
        return None


def _defaults(raw: Any, where: str, e: _Errors, *, keys: tuple[str, ...] = DEFAULTS_KEYS) -> Defaults:
    """The defaults at `where`: a task's `defaults` (DEFAULTS_KEYS) or a variant's (VARIANT_DEFAULTS_KEYS).
    The budgets, the checkpoints and the limits are checked here. The clock block is kept as written and checked
    by the task's loader, laid over the block below it (_check_default_clocks); the schedule block likewise,
    against every harness that could start its wakes (_check_default_schedules). `schedule: null` and
    `checkpoints: null` say that a run takes none, whatever the block below gives; no other key takes `null`."""
    m = None if raw is None else _mapping(raw, where, keys, e)
    if m is None:
        return Defaults()
    for k in ("clock", "limits"):
        if k in m and m[k] is None:
            e.add(_at(where, k), "must be a mapping: leave the key out to set nothing (only schedule and "
                                 "checkpoints take null)")
    budgets: dict[str, Any] = {}
    for k in BUDGET_KEYS:
        if k in m and _is_num(m[k]) and m[k] >= 0:
            budgets[k] = m[k]
        elif k in m:
            e.add(_at(where, k), "must be a number >= 0")
    clock = m.get("clock") or {}
    if not isinstance(clock, dict):
        e.add(_at(where, "clock"), f"must be a mapping, got {type(clock).__name__}")
        clock = {}
    schedule = m.get("schedule")
    if schedule is not None and not isinstance(schedule, dict):
        e.add(_at(where, "schedule"), f"must be a mapping, or null for no schedule; got {type(schedule).__name__}")
        schedule = None
    return Defaults(
        variant=_str(m, "variant", where, e, regex=RE_VARIANT, required=False) if "variant" in keys else None,
        run_config=(_str(m, "run_config", where, e, regex=RE_CONFIG_NAME, required=False)
                    if "run_config" in keys else None),
        schedule=schedule, has_schedule="schedule" in m,
        schedule_where=_at(where, "schedule") if "schedule" in m else None,
        budget_usd=budgets.get("budget_usd"), budget_usd_per_day=budgets.get("budget_usd_per_day"),
        clock=_plain(clock),
        checkpoints=_checkpoints(m["checkpoints"], e, where=_at(where, "checkpoints")) if "checkpoints" in m else None,
        has_checkpoints="checkpoints" in m,
        limits=_limits(m["limits"], _at(where, "limits"), e) if m.get("limits") is not None else None,
        has_limits=m.get("limits") is not None)


def _commitments(raw: Any, env_names: set[str] | None, e: _Errors, *, where: str = "commitments"
                 ) -> tuple[Commitment, ...]:
    """A task's `commitments` (each with COMMITMENT_KEYS): `{id, file}`, a file of the agent's under
    GRADED_ROOTS whose every version is recorded, or `{id, env, kind}`, actions filed with an environment of the
    task's world, `kind` one name or a list of names. The files, in order, are the task's graded files.
    `env_names` None checks no name: the world's environments are not known, and the load has said why."""
    if raw is None:
        return ()
    if not isinstance(raw, list):
        e.add(where, "must be a list of {id, file} or {id, env, kind}")
        return ()
    out: list[Commitment] = []
    for i, entry in enumerate(raw):
        cw = f"{where}[{i}]"
        m = _mapping(entry, cw, COMMITMENT_KEYS, e)
        if m is None:
            continue
        n = len(e.items)
        cid = _str(m, "id", cw, e, regex=RE_ROUTE_ID, default=None)
        if cid is not None and any(c.id == cid for c in out):
            e.add(f"{cw}.id", f"{cid!r} is declared twice")
        if ("file" in m) == ("env" in m or "kind" in m):
            e.add(cw, "has file, or env and kind: one of the two")
            continue
        if "file" in m:
            f = m["file"]
            if not (isinstance(f, str) and any(f.startswith(r + "/") for r in GRADED_ROOTS)):
                e.add(f"{cw}.file", f"must be an absolute path under {' or '.join(r + '/' for r in GRADED_ROOTS)}: "
                                    "the files of the agent whose versions are recorded")
            elif len(e.items) == n:
                out.append(Commitment(id=cid, file=f))
            continue
        env = _str(m, "env", cw, e, default=None)
        if env is not None and env_names is not None and env not in env_names:
            e.add(f"{cw}.env", f"{env} is not an environment of this task ({', '.join(sorted(env_names)) or 'none'})")
        kind = m.get("kind", _MISSING)
        kinds = [kind] if isinstance(kind, str) else kind
        if kind is _MISSING:
            e.add(f"{cw}.kind", "is required")
        elif not (isinstance(kinds, list) and kinds and all(isinstance(k, str) and RE_ROUTE_ID.fullmatch(k)
                                                             for k in kinds)):
            e.add(f"{cw}.kind", f"must be a name, or a list of names (each matching {RE_ROUTE_ID.pattern})")
        elif len(set(kinds)) != len(kinds):
            e.add(f"{cw}.kind", "names a kind twice")
        if len(e.items) == n:
            out.append(Commitment(id=cid, env=env, kinds=tuple(kinds)))
    return tuple(out)


def _variants(raw: Any, base: Path | None, env_names: set[str] | None, e: _Errors, *, where: str = "variants",
) -> dict[str, Variant]:
    """The variants at `where`, each with VARIANT_KEYS: its window (_variant_window; every variant has one), the
    defaults it gives a run (_defaults), settings of the environments, write policies, and what it starts the
    agent with, its `assets` block: VARIANT_ASSETS_KEYS, each replacing the task's, the instruction and the
    features again by harness (_world_agent).
    `env_names` None checks no environment's name, as in _commitments."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        e.add(where, "must be a mapping of name -> overrides")
        return {}
    out: dict[str, Variant] = {}
    for name, vraw in raw.items():
        w = f"{where}.{name}"
        if not isinstance(name, str) or not RE_VARIANT.fullmatch(name):
            e.add(w, f"name does not match {RE_VARIANT.pattern}")
            continue
        m = _mapping(vraw if vraw is not None else {}, w, VARIANT_KEYS, e)
        aw = f"{w}.assets"
        a = ({} if m is None or m.get("assets") is None else
             _mapping(m["assets"], aw, VARIANT_ASSETS_KEYS, e) or {})
        if m is None:
            continue
        no_instr = "instruction" in a and a["instruction"] is None     # the wakes carry their own
        window, instrs, by_harness = None, None, None
        if "window" in m:
            window = _variant_window(m["window"], f"{w}.window", e)
        else:
            e.add(f"{w}.window", "is required: every variant has a window, {start, end}")
        defaults = _defaults(m.get("defaults"), f"{w}.defaults", e, keys=VARIANT_DEFAULTS_KEYS)
        if "instruction" in a and not no_instr:
            instrs = _instruction_files(a["instruction"], f"{aw}.instruction", base, e)
        instr = instrs.get(INSTRUCTION_DEFAULT) if instrs else None
        if "features" in a:
            by_harness = _features_map(a["features"], f"{aw}.features", e)
        seed = _seed_dirs(a["files"], f"{aw}.files", base, e) if "files" in a else None
        tools = _tools(a["tools"], f"{aw}.tools", e) if "tools" in a else None
        writes: dict[str, str] = {}
        if "writes" in m:
            if not isinstance(m["writes"], dict):
                e.add(f"{w}.writes", "must be a mapping of environment -> policy")
            else:
                for env_name, pol in m["writes"].items():
                    if env_names is not None and env_name not in env_names:
                        e.add(f"{w}.writes.{env_name}", "is not an environment of this task")
                    elif pol in POLICIES_LATER:                 # said where the variant wrote it
                        e.add(f"{w}.writes.{env_name}", f"{pol} is not built (refuse or forward)")
                    elif pol not in POLICIES:
                        e.add(f"{w}.writes.{env_name}", f"{pol!r} is not one of {' | '.join(POLICIES)}")
                    else:
                        writes[env_name] = pol
        msgs = _wake_messages(a["wake_messages"], f"{aw}.wake_messages", base, e) if "wake_messages" in a else None
        environments: dict[str, dict[str, Any]] = {}
        if "environments" in m:
            if not isinstance(m["environments"], dict):
                e.add(f"{w}.environments", "must be a mapping of environment -> {config: …}")
            else:
                for env_name, over in m["environments"].items():
                    ew = f"{w}.environments.{env_name}"
                    if env_names is not None and env_name not in env_names:
                        e.add(ew, "is not an environment of this task")
                        continue
                    om = _mapping(over, ew, VARIANT_ENV_KEYS, e)
                    if om is None:
                        continue
                    config = om.get("config", _MISSING)
                    if config is _MISSING:
                        e.add(f"{ew}.config", "is required")
                    elif not isinstance(config, dict) or not _json_ok(config):
                        e.add(f"{ew}.config", "must be a mapping of JSON values")
                    else:
                        environments[env_name] = {"config": _plain(config)}
        out[name] = Variant(name=name, instruction=instr, seed=seed, tools=tools, writes=writes,
                            wake_messages=msgs, environments=environments, no_instruction=no_instr, window=window,
                            defaults=defaults, instructions=instrs, features=by_harness)
    return out


# ------------------------------------------------------------- the world

@dataclass
class _WorldDef:
    default_server_header: str
    envs: list[_EnvDef]
    services: tuple[Service, ...]
    routes: tuple[Route, ...]
    agent: WorldAgent
    variants: dict[str, Variant]
    path: Path | None               # the file that declares the world (None: a mapping)
    task: str
    # where its parts are in that file, for what _effective finds in them
    envs_where: str = "world.environments"
    agent_where: str = "assets"
    variants_where: str = "variants"
    grader: Grader | None = None    # the task's grader, as the loader that read the file finds it


def _world_members(m: dict, base: Path | None, task: str, env: Mapping[str, str] | None, e: _Errors, *,
                   where: str = "world",
                   routes: Callable[[set[str]], tuple[Route, ...]] = lambda services: (),
                   env_dirs: Mapping[str, Any] | None = None
                   ) -> tuple[str, list[_EnvDef], tuple[Service, ...], tuple[Route, ...]]:
    """The environments and services of the world block `m` (at `where`; "" when the block is a whole file), with
    the checks across them: (default server header, environments, services, model routes). `routes` is called
    with the services' names, once they are known, for the world's model routes: a route may target a service,
    and no environment may answer for a route's host. `task` is the task's tag name (image tags). `env` None
    skips the check that the variables the environments name are set in the driver's environment. `env_dirs`
    (environment -> folder) are the folders a run that exists found its environments in: an entry that names
    its environment is given that folder and looks nothing up (_use_dir)."""
    ew, sw = _at(where, "environments"), _at(where, "services")
    dsh = _str(m, "default_server_header", where, e, regex=RE_HEADER_VALUE, required=False, default="nginx")

    envs: list[_EnvDef] = []
    eraw = m.get("environments")
    if not isinstance(eraw, dict) or not eraw:
        e.add(ew, "must be a non-empty mapping of name -> {use: …} (one is the default)")
        eraw = {}
    for name, x in eraw.items():
        d = _world_env(name, x, base, dsh, e, where=ew,
                       found_in=env_dirs.get(name) if env_dirs and isinstance(name, str) else None)
        if d is not None:
            envs.append(d)
    # the image tag's parts: the task directory for the task's own environments, the family for a world's
    if any(d.spec["image"] and world_family(d.dir) is None for d in envs) and not RE_TAG_PART.fullmatch(task):
        e.add(where, f"task directory {task!r} cannot be part of an image tag (rgym-env-<task>-<name>:dev)")
    for d in envs:
        family = world_family(d.dir)
        if d.spec["image"] and family is not None and not RE_TAG_PART.fullmatch(family):
            e.add(f"{ew}.{d.name}", f"family directory {family!r} cannot be part of an image tag "
                                    "(rgym-world-<family>-<name>:dev)")
    services = _services(m.get("services"), base, e, where=sw)
    snames = {s.name for s in services}
    for d in envs:
        if d.name in snames:
            e.add(f"{sw}.{d.name}", "is also an environment: the two share one namespace")
    n = len(eraw) + (len(m["services"]) if isinstance(m.get("services"), dict) else 0)
    if n > MAX_WORLD_MEMBERS:
        e.add(where, f"at most {MAX_WORLD_MEMBERS} environments plus services (worldnet addresses), got {n}")
    world_routes = routes(snames)
    if env is not None:
        for d in envs:
            for j, c in enumerate(d.spec["credentials"]):
                if c["key_env"] and not dotenv.key(c["key_env"], env):
                    e.add(f"{ew}.{d.name}.credentials[{j}].key_env", _not_set(c["key_env"], f"environment {d.name}"))
            for k in d.spec.get("host_env", ()):    # variables handed to the environment by reference
                if not env.get(k):
                    e.add(f"{ew}.{d.name}.host_env", _not_set(k, f"environment {d.name}"))
            for s in d.spec.get("sidecars", ()):
                for mt in s["mounts"]:
                    hv = env.get(mt["host_var"])
                    if not hv or not Path(hv).is_absolute() or not Path(hv).is_dir():
                        e.add(f"{ew}.{d.name}.sidecars.{s['name']}",
                              f"{mt['host_var']} must be the absolute path of a directory on this host (it is "
                              f"bound read-only at {mt['target']})")
    for d in envs:
        for s in d.spec.get("sidecars", ()):
            if f"{d.name}-{s['name']}" in {x.name for x in envs} | snames:
                e.add(f"{ew}.{d.name}.sidecars.{s['name']}",
                      f"its service name {d.name}-{s['name']} is also a member of the world")
    # the host variable of a data artifact folds `-` into `_`: two artifacts must not share one
    data_vars: dict[str, str] = {}
    for d in envs:
        for j, entry in enumerate(d.spec["data"]):
            var = data_var(d.name, entry["name"])
            if var in data_vars:
                e.add(f"{ew}.{d.name}(env.yaml).data[{j}]",
                      f"its host variable {var} is also that of {data_vars[var]}")
            data_vars[var] = f"{d.name}.{entry['name']}"

    # hosts: exclusive, never a model route's host; sources never another environment's hosts
    host = "host"
    defaults = [d.name for d in envs if d.spec["default"]]
    if eraw and len(defaults) != 1 and (defaults or len(envs) == len(eraw)):    # one that did not load may be it
        e.add(ew, f"exactly one environment must be the default, got {len(defaults)}"
              + (f" ({', '.join(defaults)})" if defaults else ""))
    for i, a in enumerate(envs):
        for b in envs[i + 1:]:
            for p in a.spec["hosts"]:
                for q in b.spec["hosts"]:
                    if _overlap(p, q):
                        e.add(f"{ew}.{b.name}", f"{host} {q!r} overlaps {a.name}'s {host} {p!r}")
        for r in world_routes:
            for p in a.spec["hosts"]:
                for q in r.hosts:
                    if _overlap(p, q):
                        e.add(f"{ew}.{a.name}", f"{host} {p!r} overlaps model provider {r.id}'s host {q!r}")
        for b in envs:
            if b is a:
                continue
            for s in a.spec["sources"]:
                for q in b.spec["hosts"]:
                    if s != ANY_SOURCE and _overlap(s, q):     # `*` excludes every host by definition
                        e.add(f"{ew}.{a.name}", f"source {s!r} overlaps {b.name}'s {host} {q!r}")
    return dsh, envs, services, world_routes


def _effective(wd: _WorldDef, e: _Errors, *, mode: str | None, variant: str | None = None,
               variant_given: bool = False, writes: Mapping[str, str] | None = None,
               budgets: Mapping[str, Mapping] | None = None,
               settings: Mapping[str, Mapping] | None = None,
               left_out: Mapping[str, Iterable[str]] | None = None) -> World:
    """The variant, then the run's overrides, then the checks that
    depend on them. `variant_given=False` (a world on its own) applies none.
    `settings` (environment -> config) is a run config's own layer of settings, merged over the variant's;
    `left_out` (environment -> names) are the optional data entries the run leaves out, which the environment
    then does not have: nothing is mounted for them and no variable names them.
    `budgets` are the run's rows of the environments it meters (the providers' are load_run's). What the run
    asks for is reported at its own places (`variant`, `writes.<environment>`, `budgets.<name>`).
    What is wrong in the world's part (an environment's entry, the run facts file) is reported at the places
    `wd` names and, in a load that names files, under the file that declares the world."""
    writes, budgets = writes or {}, budgets or {}
    we = e.in_file(wd.path) if e.file is not None and wd.path is not None else e
    v: Variant | None = None
    if variant_given:
        if wd.variants:
            if variant is None:
                e.add("variant", f"is required: the task has variants ({', '.join(wd.variants)})")
            elif variant not in wd.variants:
                e.add("variant", f"{variant!r} is not one of {', '.join(wd.variants)}")
            else:
                v = wd.variants[variant]
        elif variant is not None:
            e.add("variant", "the task has no variants")
    agent = wd.agent
    policies = {d.name: d.spec["writes"]["policy"] for d in wd.envs}
    if v is not None:
        if v.instruction is not None:
            agent = replace(agent, instruction=v.instruction[0], instruction_text=v.instruction[1])
        elif v.no_instruction:
            agent = replace(agent, instruction=None, instruction_text=None)
        if v.seed is not None:
            agent = replace(agent, seed=v.seed)
        if v.tools is not None:
            agent = replace(agent, tools=v.tools)
        if v.wake_messages is not None:
            agent = replace(agent, wake_messages=v.wake_messages)
        if v.cli_features is not None:
            agent = replace(agent, cli_features=v.cli_features)
        policies.update(v.writes)
    # where a policy that is not the world entry's own was written, for a problem with it
    written = {name: (we, f"{wd.variants_where}.{v.name}.writes.{name}")
               for name in (v.writes if v is not None else ())}
    dflt = next((d.name for d in wd.envs if d.spec["default"]), None)
    for name, pol in writes.items():
        if name != dflt:
            e.add(f"writes.{name}", f"only the default environment ({dflt}) may appear")
        elif v is not None and name in v.writes:
            e.add(f"writes.{name}", f"is set by variant {v.name}; a run config may not override it")
        else:
            policies[name] = pol
            written[name] = (e, f"writes.{name}")

    env_budgets = {}
    for name, b in budgets.items():
        d = next((x for x in wd.envs if x.name == name), None)
        if d is None:
            continue
        if set(b) - {"budget_usd"}:
            e.add(f"budgets.{name}", "an environment has budget_usd only")
        if not d.spec["credentials"]:
            e.add(f"budgets.{name}", "has no credentials to meter")
        env_budgets[name] = b.get("budget_usd", d.spec["budget_usd"])

    # No write may move money, even under `forward`: the default environment's always-refuse entries that name no
    # host (transaction broadcast) hold in every environment, whoever serves the host; matching tries them first
    # (rgym.env.signatures)
    protocol = [s for d in wd.envs if d.spec["default"] for s in d.spec["writes"]["signatures"]
                if s.get("always_refuse") and "host" not in s]
    envs: list[Environment] = []
    for d in wd.envs:
        where = f"{wd.envs_where}.{d.name}"
        spec = json.loads(json.dumps(d.spec))           # a copy the overrides can change
        if v is not None and d.name in v.environments:  # after the world entry's config (_world_env)
            spec["config"] = _deep_merge(spec["config"], v.environments[d.name]["config"])
        if settings and d.name in settings:             # the run's own, last
            spec["config"] = _deep_merge(spec["config"], settings[d.name])
        if left_out and d.name in left_out:
            spec["data"] = [x for x in spec["data"] if x["name"] not in set(left_out[d.name])]
            for name in left_out[d.name]:
                spec.get("fetch", {}).pop(name, None)
            if "fetch" in spec and not spec["fetch"]:
                del spec["fetch"]
        if not spec["default"]:
            spec["writes"]["signatures"] += json.loads(json.dumps(protocol))
        spec["budget_usd"] = env_budgets.get(d.name, spec["budget_usd"])
        if spec["budget_usd"] is not None and (not spec["credentials"] or any(
                c["usd_per_request"] is None for c in spec["credentials"])):
            if "budget_usd" not in budgets.get(d.name, {}):     # the world entry's own budget
                we.add(f"{where}.budget_usd", "needs credentials, each with usd_per_request")
            elif spec["credentials"]:           # the run's row; one for an environment with no credential is said
                e.add(f"budgets.{d.name}", "needs usd_per_request on each of the environment's credentials")
        pol = policies[d.name]
        spec["writes"]["policy"] = pol
        spec["capture"] = dict(d.capture)
        if pol in POLICIES_LATER and (v is not None or mode is not None):
            we.add(f"{where}.writes.policy", f"{pol!r} is not built yet (refuse | forward)")
        if pol == "forward" and spec["money"]:
            col, place = written.get(d.name, (we, f"{where}.writes.policy"))
            col.add(place, "forward is refused on a money: true environment")
        if mode in ENV_MODES_KEYS and spec["modes"][mode] is None:
            we.add(where, f"cannot run in {mode} (modes.{mode} is null in its env.yaml)")
        image = env_image(d.dir, wd.task) if spec["image"] else CORE_IMAGE
        envs.append(Environment(
            name=d.name, dir=d.dir, module=spec["entry"], image=image,
            dockerfile=(d.dir / spec["image"]) if spec["image"] else None, claims=tuple(spec["hosts"]),
            default=spec["default"], money=spec["money"], behaviour=dict(spec["modes"]),
            server_header=spec["server_header"], sources=tuple(spec["sources"]), policy=pol,
            signatures=tuple(spec["writes"]["signatures"]), credentials=tuple(spec["credentials"]),
            budget_usd=spec["budget_usd"],
            store_bodies=d.capture["store_bodies"],
            world_frames=d.capture["world_frames"], data=tuple(spec["data"]),
            sidecars=tuple(spec.get("sidecars", ())), host_env=tuple(spec.get("host_env", ())), spec=spec))
    if agent.run_file is not None:          # the run file reads the configs the environments are served
        for key, target in agent.run_file.config:
            try:
                _config_at(envs, target)
            except LookupError as err:
                we.add(f"{wd.agent_where}.run_file.config.{key}", f"{target!r}: {err}")

    return World(default_server_header=wd.default_server_header, environments=tuple(envs),
                 services=wd.services, routes=tuple(wd.routes), agent=agent, variants=tuple(wd.variants),
                 variant=v.name if v is not None else None, path=wd.path, task=wd.task, grader=wd.grader)


def _render_instruction(text: str | None, clock: Clock, e: _Errors, where: str = "assets.instruction", *,
                        window: str = "window") -> str | None:
    """`{{window.start}}` / `{{window.end}}` from the run's window; also wake messages. `where` is the place of
    the text, `window` the place of the window that a message names."""
    if text is None:
        return None
    values = {"start": clock.start, "end": clock.end}

    def sub(mt: re.Match) -> str:
        key = mt.group(1)
        if key not in values:
            e.add(where, f"unknown placeholder {{{{window.{key}}}}} (window.start, window.end)")
            return mt.group(0)
        if values[key] is None:
            if not (key == "end" and clock.end_rel):        # unresolved relative end: the window's end says why
                e.add(where, f"uses {{{{window.{key}}}}} but {window}.{key} is not set")
            return mt.group(0)
        return format_time(values[key])
    return RE_WINDOW.sub(sub, text)


def _read_yaml(path: Path) -> tuple[Any, str]:
    """A YAML file as (parsed, text). ManifestError when it cannot be read or parsed: a problem of the file."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as err:
        raise ManifestError([Problem(f"cannot be read: {err}", shown_path(path))]) from None
    try:
        return yaml.safe_load(text), text
    except yaml.YAMLError as err:
        raise ManifestError([Problem(f"is not valid YAML: {err}", shown_path(path))]) from None


# --------------------------------------------------- a task file, a world file

def _for_harness(wd: _WorldDef, harness: str | None) -> _WorldDef:
    """`wd` as a run under `harness` reads it: the task's agent, and each variant that states its own, get the
    instruction file of that harness (its key of the instruction map, else `default`) and that harness's
    features. None, or a harness the task names nowhere, gets the default instruction and no feature."""
    def pick(files: Mapping[str, tuple[Path, str]]) -> tuple[Path, str]:
        return files.get(harness, files[INSTRUCTION_DEFAULT])
    agent = replace(wd.agent, cli_features=tuple(wd.agent.features.get(harness, ())))
    if agent.instructions:
        file, text = pick(agent.instructions)
        agent = replace(agent, instruction=file, instruction_text=text)
    variants = {}
    for name, v in wd.variants.items():
        if v.instructions:
            v = replace(v, instruction=pick(v.instructions))
        if v.features is not None:
            v = replace(v, cli_features=tuple(v.features.get(harness, ())))
        variants[name] = v
    return replace(wd, agent=agent, variants=variants)


class _Declared:
    """What a task file and a world file both declare: a world (`definition`), and the model providers its
    agent may call (`models`, with the file's own layer `providers`)."""

    def resolve_providers(self, e: _Errors, *, folder: Path | None, run: Any = None,
                          stand_in: str | None = None) -> tuple[Any, ...]:
        """The world's providers for one run (rgym.config.providers.resolve), each from its layers: the packaged
        preset, this file's `providers`, the file of the user's folder `folder` (rgym.config.providers.user_dir();
        None reads none) and `run`, the run config's layer (a rgym.config.providers.Layer with the run config's
        collector). `stand_in` is the provider the run names. `e` is the collector of the load that asks: what is
        wrong in this file's part is reported under this file. A provider with a problem is missing from the
        result, so the caller checks `e` before it uses what is returned."""
        from rgym.config import providers       # it imports this module
        own = e.in_file(self.path)
        where = self.definition.envs_where.rpartition("environments")[0].rstrip(".")    # of the world's keys
        return providers.resolve(list(self.models), own, where=_at(where, "models"), folder=folder,
                                 task=providers.Layer(self.providers, _at(where, "providers"), own), run=run,
                                 services=[x.name for x in self.definition.services],
                                 environments=[d.name for d in self.definition.envs], stand_in=stand_in)


@dataclass(frozen=True)
class WorldFile(_Declared):
    """A world with no task, as its world.yaml declares it (load_world_file): what a shell on a world runs in."""
    path: Path                              # world.yaml
    definition: _WorldDef                   # its environments, services and model routes, as _effective reads them
    models: tuple[str, ...] = ()            # `models`: the providers its agent may call, by name
    providers: Mapping[str, Any] = field(default_factory=dict)      # `providers`, as written
    warnings: tuple[str, ...] = ()          # what the load found and did not refuse

    def world(self) -> World:
        """The world as a run gets it. Raises ManifestError."""
        e = _Errors(self.path)
        world = _effective(self.definition, e, mode=None)
        e.check()
        return world


@dataclass(frozen=True)
class Task(_Declared):
    """A task as its task.yaml declares it (load_task), before a run chooses a variant and a harness."""
    name: str                               # its own name, which is its folder's: `price-check`
    # The first part of its public name (rgym.discovery.name_of): the folder it lies in under tasks/
    # (`relivegym`), or the prefix of the installed content package it comes from; None for a task with neither
    group: str | None
    summary: str
    path: Path                              # task.yaml
    # the world, the assets and the variants as _effective reads them, under no harness (for_harness): the
    # default instruction and no feature
    definition: _WorldDef
    models: tuple[str, ...] = ()            # `world.models`: the providers its agent may call, by name
    providers: Mapping[str, Any] = field(default_factory=dict)      # `world.providers`, as written
    commitments: tuple[Commitment, ...] = ()
    grader: Grader | None = None            # None: the task is not graded
    truth: tuple[Mapping[str, Any], ...] = ()       # the data entries of the grader's data file (rgym.driver.grade)
    defaults: Defaults = field(default_factory=Defaults)    # the task's own; defaults_of(variant) for a run's
    warnings: tuple[str, ...] = ()          # what the load found and did not refuse

    @property
    def public_name(self) -> str:
        """The name a run config and the command line say: `<group>/<name>`, or `<name>` for a task in no group."""
        return f"{self.group}/{self.name}" if self.group else self.name

    @property
    def tag(self) -> str:
        """The task's tag name, the part of an image tag that names it (rgym.driver.images.task_tag)."""
        return self.definition.task

    @property
    def dir(self) -> Path:
        """The task's folder."""
        return self.path.parent

    @property
    def variants(self) -> Mapping[str, Variant]:
        return self.definition.variants

    @property
    def default_variant(self) -> str | None:
        """The variant of a run that names none: `defaults.variant`, else the task's only variant; None for a
        task with several and no default."""
        if self.defaults.variant is not None:
            return self.defaults.variant
        return next(iter(self.variants)) if len(self.variants) == 1 else None

    def defaults_of(self, variant: str) -> Defaults:
        """What a run of `variant` takes where its run config says nothing: the variant's defaults over the
        task's (Defaults.over)."""
        own = self.variants[variant].defaults
        return own.over(self.defaults) if own is not None else self.defaults

    def for_harness(self, harness: str | None, routes: Iterable[Route] | None = None) -> _WorldDef:
        """The task as _effective reads it for a run under `harness`: that harness's instruction and features
        (_for_harness). `routes` are the run's model routes, in place of the ones the task was loaded with, which
        have no budget and no layer of a run config."""
        wd = _for_harness(self.definition, harness)
        return wd if routes is None else replace(wd, routes=tuple(routes))

    def world(self, variant: str | None = None, harness: str | None = None, *, mode: str | None = None) -> World:
        """The task's world as a run of `variant` (default: default_variant) under `harness` gets it, the
        variant's settings and assets applied. `mode` adds the check that every environment runs in that mode.
        Raises ManifestError."""
        variant = variant if variant is not None else self.default_variant
        if variant is None:
            raise ManifestError(f"task {self.public_name} has variants {', '.join(self.variants)} and no "
                                "defaults.variant; name one")
        e = _Errors(self.path)
        world = _effective(self.for_harness(harness), e, mode=mode, variant=variant, variant_given=True)
        e.check()
        return world


def _said(e: _Errors, place: str) -> bool:
    """Whether the load has a problem at `place`, or at a place inside it, in the file `e` collects for."""
    return any(getattr(x, "file", None) == e.file and x.startswith((f"{place}:", f"{place}.", f"{place}["))
               for x in e.items)


def _add_distinct(e: _Errors, found: _Errors) -> None:
    """What `found` holds goes to `e`, each problem and each warning once: a check that is made for every
    variant of a task finds the same thing each time."""
    for src, dst in ((found.items, e.items), (found.warnings, e.warnings)):
        for x in src:
            if not any(y == x and getattr(y, "file", None) == getattr(x, "file", None) for y in dst):
                dst.append(x)


def _declared_world(m: dict, base: Path, task: str, env: Mapping[str, str] | None, e: _Errors, *, where: str,
                    providers_dir: Path | None, models: bool = True, env_dirs: Mapping[str, Any] | None = None
                    ) -> tuple[str, list[_EnvDef], tuple[Service, ...], tuple[Route, ...]]:
    """The world that a task file or a world file declares at `where` (WORLD_KEYS): _world_members, with the
    model routes of the providers `models` lists, each built from the packaged preset, the file's own
    `providers` and the file of the user's folder `providers_dir` (rgym.config.providers.resolve). A route has
    no budget here: a run gives each provider it keeps one. `models=False` builds no route and reads no
    provider: the load is for a run that recorded its providers whole. `env_dirs` is _world_members's."""
    from rgym.config import providers           # it imports this module
    if not models:
        return _world_members(m, base, task, env, e, where=where, env_dirs=env_dirs)
    names = [n for n in m["environments"] if isinstance(n, str)] if isinstance(m.get("environments"), dict) else []
    return _world_members(m, base, task, env, e, where=where, env_dirs=env_dirs, routes=lambda services: tuple(
        x.route() for x in providers.resolve(m.get("models"), e, where=_at(where, "models"), folder=providers_dir,
                                             task=providers.Layer(m.get("providers"), _at(where, "providers"), e),
                                             services=services, environments=names)))


def _models(m: dict) -> tuple[str, ...]:
    return tuple(x for x in m["models"] if isinstance(x, str)) if isinstance(m.get("models"), list) else ()


def _grader(m: dict, base: Path, e: _Errors) -> Grader | None:
    """A task's `grader`: `{path}`, the folder of the task that holds the grader's Dockerfile, its code and its
    data file; `null` for a task that is not graded. Left out, it is the folder GRADER_DIR when the task has
    one."""
    raw = m["grader"] if "grader" in m else ({} if (base / GRADER_DIR).is_dir() else None)
    g = None if raw is None else _mapping(raw, "grader", GRADER_KEYS, e)
    if g is None:
        return None
    n = len(e.items)
    path = _str(g, "path", "grader", e, required=False, default=GRADER_DIR)
    if len(e.items) != n:
        return None
    if Path(path).is_absolute() or ".." in Path(path).parts:
        e.add("grader.path", "must be a folder of the task, relative to its task.yaml")
    elif not (base / path).is_dir():
        e.add("grader.path", _not_there(path, base / path, base, "folder"))
    elif not (base / path / "Dockerfile").is_file():
        e.add("grader.path", f"{path} holds no Dockerfile: the grader's image is built from one")
    else:
        return Grader((base / path).resolve())
    return None


# A window that stands in for a run's while a clock block is checked on its own.
_ANY_WINDOW = {"start": "2026-01-01T00:00:00Z", "end": "2026-01-02T00:00:00Z"}


def _check_default_clocks(task: Defaults, variants: Mapping[str, Variant], e: _Errors) -> None:
    """The clock blocks of a task's defaults: the task's on its own, since nothing but the framework's default
    lies below it, then each variant's laid over the task's, as a run that says nothing takes it."""
    n = len(e.items)
    if task.clock:
        _clock(task.clock, "sim", e, None, where="defaults.clock", window=_ANY_WINDOW)
    if len(e.items) != n:
        return                                  # a variant's block lies over one that is wrong: said once
    for v in variants.values():
        if v.defaults is not None and v.defaults.clock:
            _clock(clock_over(v.defaults.clock, task.clock), "sim", e, None,
                   where=f"variants.{v.name}.defaults.clock", window=_ANY_WINDOW)


def _check_default_schedules(task: Defaults, variants: Mapping[str, Variant], agent: WorldAgent, base: Path,
                             e: _Errors) -> None:
    """The schedule that a run of each variant takes when its run config has none: the variant's, else the
    task's. A task does not know which harness will run it, so the block is read once for every harness that
    starts wakes (_session, with the variant's window for `limit: window`); what only some of them refuse is
    reported with their names. Each wake's message is a wake message of the variant, or its message file lies in
    a file tree of the variant, and each wake's instruction files are there: without them a run by name could
    not start. No two instructions go to one path, which each harness names its own way (instruction_file): two
    wakes of one folder, or a wake in /workspace beside the variant's own instruction, as a run refuses them
    (_check_wake_instructions). A block that serves several variants is checked under each, and a problem is
    reported once."""
    found = _Errors(e.file)
    for v in variants.values():
        d = v.defaults.over(task) if v.defaults is not None else task
        if d.schedule is None or v.window is None:
            continue
        where = d.schedule_where
        clock = _clock(_MISSING, "sim", _Errors(), None, window=v.window)
        raw_wakes = d.schedule.get("wakes")
        index: dict[str, int] = {}              # a wake's id -> its place in the list as written
        for i, wraw in enumerate(raw_wakes if isinstance(raw_wakes, list) else ()):
            if isinstance(wraw, dict) and isinstance(wraw.get("id"), str):
                index.setdefault(wraw["id"], i)
        top = v.instruction is not None or (not v.no_instruction and agent.instruction is not None)
        per: dict[str, list[str]] = {}
        session = Session()
        for harness in _wake_harnesses():
            refused = _Errors()
            session = _session(d.schedule, Agent(id="a0", image="", cron=True, profile=harness), refused, clock,
                               where=where, window=f"variants.{v.name}.window")
            taken = {instruction_file(harness): "the task's instruction"} if top else {}
            for w in session.wakes:
                if w.instruction is None or w.id not in index:
                    continue
                target = instruction_file(harness, w.workdir)
                if target in taken:
                    refused.add(f"{where}.wakes[{index[w.id]}].instruction",
                                f"{target} is also where {taken[target]} goes")
                else:
                    taken[target] = f"wake {w.id}'s instruction"
            per[harness] = [str(x) for x in refused.items]
        for text in dict.fromkeys(t for texts in per.values() for t in texts):
            under = [h for h, texts in per.items() if text in texts]
            found.items.append(Problem(text if len(under) == len(per) else
                                       f"{text} (under harness {', '.join(under)})", found.file))
        messages = v.wake_messages if v.wake_messages is not None else agent.wake_messages
        # a wake message that did not load has said why: that the variant lacks it is not reported on top
        unread = _said(e, f"variants.{v.name}.assets.wake_messages" if v.wake_messages is not None else
                       "assets.wake_messages")
        trees = v.seed if v.seed is not None else agent.seed
        by_id = {w.id: w for w in session.wakes}
        for i, wraw in enumerate(raw_wakes if isinstance(raw_wakes, list) else ()):
            wid = wraw.get("id") if isinstance(wraw, dict) else None
            w = by_id.get(wid) if isinstance(wid, str) else None
            if w is None:
                continue                        # a wake that did not load: _session said why
            ww = f"{where}.wakes[{i}]"
            if w.message_file is not None:
                _check_message_file(w.message_file, trees, f"{ww}.message_file", found)
            elif w.message is not None and w.message not in messages and not unread:
                hint = " (write message: null for the time only)" if w.message == w.id else ""
                found.add(f"{ww}.message", f"variant {v.name} has no wake message {w.message!r}{hint}")
            if "instruction" in wraw:
                _instruction_files(wraw["instruction"], f"{ww}.instruction", base, found)
    _add_distinct(e, found)


def load_task(path: str | os.PathLike, *, env: Mapping[str, str] | None = None,
              providers_dir: Path | None = None, models: bool = True,
              env_dirs: Mapping[str, Any] | None = None) -> Task:
    """A task.yaml (schema rgym/task/v1), given by its path or by the folder that holds it: the task with its
    world, its assets, its commitments, its grader, its variants and its defaults. Raises ManifestError listing
    every problem, each with its place and under the file it is in (the task.yaml, an environment's env.yaml, a
    provider file, the grader's data file). The task's public name and its tag name are those its folder has
    (rgym.discovery.name_of): a task of an installed content package carries the package's prefix, by whatever
    name or path its folder was reached.

    The load checks all that the task's files say on their own, for every variant: the world as each variant
    sets it (_effective), the clock a run would take by default, and the default schedule under every harness.
    What depends on a run is left to the run's load: the harness, the model and its provider, the budgets, the
    keys, and whether the window lies inside the environments' spans.

    `env` is the environment the variables that environments name are looked up in (a paid key, a host
    variable); None, the default, skips that check. `providers_dir` is the user's folder of provider files
    (rgym.config.providers.user_dir()), whose files are a layer of the task's providers; None reads none.
    `models=False` reads no provider at all, for a run that recorded its own (load_run): the task then has no
    model route. `env_dirs` (environment -> folder) is for a run that exists, too: the folder each environment
    was found in when the run was made. An entry that names its environment (`use: web`) then takes that
    folder, where a new load looks the name up from the current folder on."""
    p = Path(path)
    p = (p / TASK_FILE if p.is_dir() else p).resolve()
    e = _Errors(p)
    raw, _ = _read_yaml(p)
    base = p.parent
    named = discovery.name_of(discovery.TASK, base)     # the folder's name and prefix, however it was reached
    if not _schema(raw, "task", e, package=(named.origin, named.version) if named.version is not None else None):
        e.check()
    m = _mapping(raw, "", TASK_KEYS, e)
    name = _str(m, "name", "", e, regex=RE_TASK, default=base.name)
    if name != base.name:
        e.add("name", f"{name} must equal its folder's name ({base.name})")
    group = named.prefix
    if group is not None and not RE_PREFIX.fullmatch(group):
        e.add("name", f"the task's group is its folder under {discovery.TASKS_DIR}/, {group!r}, which does not "
                      f"match {RE_PREFIX.pattern}")
    summary = _str(m, "summary", "", e, default="")
    if "world" not in m:
        e.add("world", "is required")
    wm = _mapping(m["world"], "world", WORLD_KEYS, e) if "world" in m else None
    if wm is None:
        e.check()                               # everything below is read against the world's environments
    tag = task_tag(named.name)
    dsh, envs, services, routes = _declared_world(wm, base, tag, env, e, where="world", providers_dir=providers_dir,
                                                  models=models, env_dirs=env_dirs)
    # The names a commitment or a variant may say are the ones the world writes. An environment that did not load
    # has said why, and what names it is not reported on top of that; nothing is checked against a block that is
    # itself wrong
    written = wm.get("environments")
    env_names = {n for n in written if isinstance(n, str)} if isinstance(written, dict) and written else None
    commitments = _commitments(m.get("commitments"), env_names, e)
    agent = replace(_world_agent(m.get("assets"), base, e, where="assets"),
                    graded_files=tuple(c.file for c in commitments if c.file is not None))
    variants = _variants(m.get("variants"), base, env_names, e, where="variants")
    if m.get("variants") is None or m["variants"] == {}:
        e.add("variants", "is required: a task has at least one variant, each with its window")
    defaults = _defaults(m.get("defaults"), "defaults", e)
    if defaults.variant is not None and variants and defaults.variant not in variants:
        e.add("defaults.variant", f"{defaults.variant!r} is not one of {', '.join(variants)}")
    rc = defaults.run_config
    if rc is not None and not any((base / CONFIGS_DIR / f).is_file() for f in (f"{rc}.yaml", f"{rc}/run.yaml")):
        e.add("defaults.run_config", f"the task has no config {rc}: neither {CONFIGS_DIR}/{rc}.yaml nor "
                                     f"{CONFIGS_DIR}/{rc}/run.yaml exists (read against {shown_path(base)})")
    _check_default_clocks(defaults, variants, e)
    _check_default_schedules(defaults, variants, agent, base, e)
    grader = _grader(m, base, e)
    truth: tuple[Mapping[str, Any], ...] = ()
    if grader is not None:
        from rgym.driver import grade           # it imports this module
        loaded = env_names is not None and len(envs) == len(env_names)     # else an entry's data is not known
        truth = tuple(grade.truth_entries(grader, e.in_file(grader.data_file), environments={
            d.name: [x["name"] for x in d.spec["data"]] for d in envs} if loaded else None))
    wd = _WorldDef(default_server_header=dsh, envs=envs, services=services, routes=routes, agent=agent,
                   variants=variants, path=p, task=tag, grader=grader)
    found = _Errors(p)
    for v in variants:
        _effective(wd, found, mode=None, variant=v, variant_given=True)
    _add_distinct(e, found)
    e.check()
    return Task(name=name, group=group, summary=summary, path=p, definition=wd, models=_models(wm),
                providers=_plain(wm.get("providers") or {}), commitments=commitments, grader=grader, truth=truth,
                defaults=defaults, warnings=tuple(e.warnings))


def load_world_file(path: str | os.PathLike, *, env: Mapping[str, str] | None = None,
                    providers_dir: Path | None = None, models: bool = True,
                    env_dirs: Mapping[str, Any] | None = None) -> WorldFile:
    """A world.yaml (schema rgym/world/v1): a world with no task, so no assets, no variant, no window and no
    grader; the keys of a task's `world` section at the top of the file. `env`, `providers_dir`, `models` and
    `env_dirs` are load_task's. Raises ManifestError listing every problem."""
    p = Path(path).resolve()
    e = _Errors(p)
    raw, _ = _read_yaml(p)
    if not _schema(raw, "world", e):
        e.check()
    m = _mapping(raw, "", WORLD_FILE_KEYS, e)
    tag = task_tag_of(p.parent)
    dsh, envs, services, routes = _declared_world(m, p.parent, tag, env, e, where="", providers_dir=providers_dir,
                                                  models=models, env_dirs=env_dirs)
    wd = _WorldDef(default_server_header=dsh, envs=envs, services=services, routes=routes, agent=WorldAgent(),
                   variants={}, path=p, task=tag, envs_where="environments")
    _effective(wd, e, mode=None)
    e.check()
    return WorldFile(path=p, definition=wd, models=_models(m), providers=_plain(m.get("providers") or {}),
                     warnings=tuple(e.warnings))


# --------------------------------------------------------------- a run config

def _without_nulls(m: Any, keep: Iterable[str] = ()) -> Any:
    """A block of a run config without the keys it writes `null`. In a run config a key written `null` is a key
    not written, so that the effective run config, which writes every key, is a run config too. `keep` are the
    keys of the block whose `null` says something of its own (`checkpoints: null`, a wake's `message: null`)."""
    if not isinstance(m, dict):
        return m
    return {k: v for k, v in m.items() if v is not None or k in keep}


def _rows_without_nulls(m: Any) -> Any:
    """A block of a run config that maps names to rows (`budgets`, `providers`), by the same rule: without the
    names it writes `null`, and each row without the keys it writes `null`, so that the layers below give them."""
    if not isinstance(m, dict):
        return m
    return {name: _without_nulls(row) for name, row in m.items() if row is not None}


def _task_file(ref: Any, where: str, base: Path | None, e: _Errors) -> Path | None:
    """The task.yaml that `ref` names, by the rule a world entry's `use` follows (_use_dir): a value that starts
    with `./`, `../` or `/` is a path to the task's folder, a relative one read against `base`; anything else is
    a task's name (RE_TASK_NAME), found as rgym.discovery finds it: in the current folder, then in the installed
    content packages, then in rgym's own content. A name that the current folder has and a later place has too
    gets a warning (_hidden)."""
    form = "a task's name (relivegym/price-check) or a path that starts with ./, ../ or /"
    if not isinstance(ref, str) or not ref:
        e.add(where, f"must be {form}")
        return None
    if ref.startswith(("./", "../", "/")):
        if base is None and not ref.startswith("/"):
            e.add(where, f"{ref!r}: a relative path needs a file to be read against")
            return None
        d = Path(ref) if ref.startswith("/") else base / ref
        if not (d / TASK_FILE).is_file():
            e.add(where, _not_there(f"{ref.rstrip('/')}/{TASK_FILE}", d / TASK_FILE, base, "file"))
            return None
        return (d / TASK_FILE).resolve()
    if not RE_TASK_NAME.fullmatch(ref):
        e.add(where, f"{ref!r} is neither {form.replace(') or a path', ') nor a path')}")
        return None
    found = discovery.find(discovery.TASK, ref)
    if found is None:
        e.add(where, _not_found(discovery.TASK, ref))
        return None
    hidden = _hidden(found)
    if hidden is not None:
        e.warn("" if where == found.kind else where, hidden)
    return found.file.resolve()


def find_task(ref: str | os.PathLike, *, base: Path | None = None) -> Path:
    """The task.yaml of the task `ref` names: a task's name, or a path to its folder that starts with `./`,
    `../` or `/` (read against `base`, default the current folder). Raises ManifestError when there is none,
    with the places a name was looked for in, or with the reason a content package of its prefix was refused.
    A name that the current folder has and a later place has too is logged as a warning, once, here: the run
    that follows is given the folder, and looks nothing up."""
    e = _Errors()
    f = _task_file(os.fspath(ref), "task", Path.cwd() if base is None else base, e)
    e.check()
    _log_warnings(e.warnings)
    return f


def find_environment(ref: str | os.PathLike, *, base: Path | None = None) -> Path:
    """The folder of the environment `ref` names, by the rule of a world entry's `use` (_use_dir): an
    environment's name, or a path to its folder that starts with `./`, `../` or `/` (read against `base`, default
    the current folder). Raises ManifestError when there is none, as find_task does, and logs a hidden name as it
    does. rgym.discovery.name_of gives the folder's name and where it comes from."""
    e = _Errors()
    d = _use_dir(os.fspath(ref), "environment", Path.cwd() if base is None else base, e)
    e.check()
    _log_warnings(e.warnings)
    return d


RE_WORLD_NAME = re.compile(rf"^{discovery.EXAMPLES_DIR}/[a-z][a-z0-9-]{{0,31}}$")     # examples/<name>


def _world_file(ref: Any, where: str, base: Path | None, e: _Errors) -> Path | None:
    """The world.yaml that `ref` names, by the rule a task's name follows (_task_file): a value that starts with
    `./`, `../` or `/` is a path to the file or to a folder that holds one, a relative one read against `base`;
    anything else is the name of an example world, `examples/<name>`, found as rgym.discovery finds it: in the
    current folder, then in rgym's own content (an installed rgym carries its examples). A name that the current
    folder has and rgym has too gets a warning (_hidden)."""
    form = f"a world's name ({discovery.EXAMPLES_DIR}/garden) or a path that starts with ./, ../ or /"
    if not isinstance(ref, str) or not ref:
        e.add(where, f"must be {form}")
        return None
    if ref.startswith(("./", "../", "/")):
        if base is None and not ref.startswith("/"):
            e.add(where, f"{ref!r}: a relative path needs a file to be read against")
            return None
        p = Path(ref) if ref.startswith("/") else base / ref
        f = p / discovery.FILES[discovery.WORLD] if p.is_dir() else p
        if not f.is_file():
            shown = ref if not p.is_dir() else f"{ref.rstrip('/')}/{discovery.FILES[discovery.WORLD]}"
            e.add(where, _not_there(shown, f, base, "file"))
            return None
        return f.resolve()
    if not RE_WORLD_NAME.fullmatch(ref):
        e.add(where, f"{ref!r} is neither {form.replace(') or a path', ') nor a path')}")
        return None
    found = discovery.find(discovery.WORLD, ref)
    if found is None:
        e.add(where, _not_found(discovery.WORLD, ref))
        return None
    hidden = _hidden(found)
    if hidden is not None:
        e.warn("" if where == found.kind else where, hidden)
    return found.file.resolve()


def find_world(ref: str | os.PathLike, *, base: Path | None = None) -> Path:
    """The world.yaml that `ref` names, for a shell on a world with no task (`rgym bash --world`): a world's name,
    `examples/<name>`, or a path that starts with `./`, `../` or `/` to the file or to a folder that holds one
    (read against `base`, default the current folder), by the rule of a run config's `world_file` (_world_file).
    Raises ManifestError when there is none, with the files looked for; a name the current folder has and rgym
    has too is logged as a warning, once, as find_task does."""
    e = _Errors()
    f = _world_file(os.fspath(ref), "world", Path.cwd() if base is None else base, e)
    e.check()
    _log_warnings(e.warnings)
    return f


def task_configs(task_dir: str | os.PathLike) -> dict[str, Path]:
    """The run configs a task ships, by name, in the order of their names: `configs/<name>.yaml`, or
    `configs/<name>/run.yaml` for a config that has files of its own beside it. Only the names are read: a
    config is loaded when a run names it."""
    d = Path(task_dir) / CONFIGS_DIR
    out: dict[str, Path] = {}
    for f in sorted(d.iterdir()) if d.is_dir() else ():
        if f.is_file() and f.suffix == ".yaml" and RE_CONFIG_NAME.fullmatch(f.stem):
            out[f.stem] = f
        elif f.is_dir() and (f / "run.yaml").is_file() and RE_CONFIG_NAME.fullmatch(f.name):
            out.setdefault(f.name, f / "run.yaml")
    return dict(sorted(out.items()))


def task_test_configs(task_dir: str | os.PathLike) -> dict[str, Path]:
    """The run configs only a task's own tests load, `tests/configs/<name>.yaml`, by name. A task with no config
    and no instruction for a harness (a probe) runs only through them, so the messages that would send the reader
    to `--harness` name these instead."""
    d = Path(task_dir) / TEST_CONFIGS_DIR
    return {f.stem: f for f in sorted(d.iterdir()) if f.is_file() and f.suffix == ".yaml"} if d.is_dir() else {}


def test_configs_text(task_dir: str | os.PathLike) -> str:
    """`its test configs run with: rgym run <path>, rgym run <path>`, or "" for a task that has none."""
    found = task_test_configs(task_dir)
    return ("its test configs run with: " + ", ".join(f"rgym run {shown_path(f)}" for f in found.values())
            if found else "")


def task_config(task_dir: str | os.PathLike, name: str) -> Path:
    """The shipped config `name` of the task in `task_dir` (task_configs). Raises ManifestError that names the
    configs the task has."""
    found = task_configs(task_dir)
    if name not in found:
        raise ManifestError(f"the task in {shown_path(task_dir)} has no config {name} ({CONFIGS_DIR}/{name}.yaml or "
                            f"{CONFIGS_DIR}/{name}/run.yaml); it has {', '.join(found) or 'none'}")
    return found[name]


def _enclosing_task(config: Path) -> Path | None:
    """The task.yaml of the task a run config sits in: the nearest folder above it that holds one, when the
    config lies in that task's configs/ or tests/configs/ folder. None for a config anywhere else."""
    for d in config.parents:
        if (d / TASK_FILE).is_file():
            inside = config.relative_to(d).as_posix().startswith((CONFIGS_DIR + "/", TEST_CONFIGS_DIR + "/"))
            return d / TASK_FILE if inside else None
    return None


def run_target(target: str | os.PathLike, *, config: str | None = None, harness: str | None = None) -> Path | dict:
    """What `rgym run` was given, as load_run takes it. `target` is read by one rule: a value that ends in
    `.yaml` or `.yml` is a run config's file; one that starts with `./`, `../` or `/` is a task's folder;
    anything else is a task's name (find_task). For a task, `config` names one of its shipped configs
    (task_config); without it, a `harness` (the command line's flag) makes the run the task's by name, a run
    config that says its task and nothing else; with neither, the run is the config that the task's
    `defaults.run_config` names. Raises ManifestError: a task that has no such default is refused with the
    names of its configs."""
    text = os.fspath(target)
    if text.endswith((".yaml", ".yml")):
        if config is not None:
            raise ManifestError(f"{text} is a run config: --config {config} names a config of a task, and goes with "
                                "a task")
        return Path(text)
    task_file = find_task(text)
    if config is not None:
        return task_config(task_file.parent, config)
    if harness is not None:
        return {"schema": schema_line("run"), "task_path": str(task_file.parent)}
    task = load_task(task_file)
    if task.defaults.run_config is not None:
        return task_config(task.dir, task.defaults.run_config)
    names = ", ".join(task_configs(task.dir))
    tests = test_configs_text(task.dir)
    if not names and not task.definition.agent.instructions and tests:     # nothing a harness could be told
        raise ManifestError(f"task {task.public_name} ships no config and gives a harness no instruction; {tests}")
    raise ManifestError(f"task {task.public_name}: name a harness (--harness)"
                        + (f" or one of its configs (--config {names})" if names else "; it ships no config"))


def run_name(stem: str, now: datetime) -> str:
    """The name of a run made from a run config: `<stem>-<YYYYMMDD>-<HHMM>`, the minute in UTC. The stem is cut
    to RUN_STEM_MAX characters, so that the name stays within the 40 a run's name may have, also with the
    suffix `-<n>` it gets when another run of the same minute has the name already."""
    return f"{stem[:RUN_STEM_MAX].rstrip('-')}-{now.astimezone(timezone.utc):%Y%m%d-%H%M}"


def dump_run_config(config: Mapping[str, Any]) -> str:
    """A run config as YAML text, its keys in the order given: what a run directory's run.yaml holds."""
    return yaml.safe_dump(_plain(config), sort_keys=False, default_flow_style=None, width=4096, allow_unicode=True)


def _task_ref(v: Any, where: str, base: Path | None, task_dir: Path | None, e: _Errors
              ) -> tuple[Any, Path | None]:
    """A path that a run config names, as (the path, the folder it is read against): `task:<path>` is a file of
    the run's task and is read against the task's folder, any other relative path against `base`, the run
    config's folder."""
    if isinstance(v, str) and v.startswith(TASK_PREFIX):
        if task_dir is None:
            e.add(where, f"{v!r}: {TASK_PREFIX} names a file of the run's task, and this run has no task")
            return None, None
        return v[len(TASK_PREFIX):], task_dir
    return v, base


def _one_line(m: dict, key: str, where: str, e: _Errors) -> str | None:
    """An optional command of the agent block (`run_command`, `resume_command`): one line of text."""
    v = _str(m, key, where, e, required=False, default=None)
    if v is not None and (_control_character(v) or len(v) > MAX_START_COMMAND):
        e.add(_at(where, key), f"must be one line of at most {MAX_START_COMMAND} characters")
        return None
    return v


def _run_assets(raw: Any, where: str, base: Path | None, task_dir: Path | None, e: _Errors) -> _Content | None:
    """A run config's own assets (RUN_ASSETS_KEYS, at `where`): an instruction in place of the task's, file trees
    after the task's, and wake messages over the task's by name. A path is read against the run config's
    folder, or against the task's with `task:` (_task_ref); what is returned holds absolute paths, as the
    effective run config writes them. `digest` is an identity of this content, kept with the run."""
    if raw is _MISSING or raw is None:
        return None
    m = _without_nulls(_mapping(raw, where, RUN_ASSETS_KEYS, e))
    if m is None:
        return None
    instr = None
    if "instruction" in m:
        ref, b = _task_ref(m["instruction"], f"{where}.instruction", base, task_dir, e)
        instr = _text_file(ref, f"{where}.instruction", b, e) if ref is not None else None
    seed: list[Path] = []
    if "files" in m and not isinstance(m["files"], list):
        e.add(f"{where}.files", "must be a list of folders")
    for i, d in enumerate(m["files"] if isinstance(m.get("files"), list) else ()):
        w = f"{where}.files[{i}]"
        ref, b = _task_ref(d, w, base, task_dir, e)
        folder = _rel_path(ref, w, b, e) if ref is not None else None
        if folder is not None and not folder.is_dir():
            e.add(w, _not_there(ref, folder, b, "folder"))
        elif folder is not None:
            seed.append(folder.resolve())
    msgs: dict[str, tuple[Path, str]] = {}
    if "wake_messages" in m and not isinstance(m["wake_messages"], dict):
        e.add(f"{where}.wake_messages", "must be a mapping of name -> file")
    for name, f in (m["wake_messages"] if isinstance(m.get("wake_messages"), dict) else {}).items():
        ref, b = _task_ref(f, f"{where}.wake_messages.{name}", base, task_dir, e)
        if ref is not None:
            msgs.update(_wake_messages({name: ref}, f"{where}.wake_messages", b, e))
    digest = _str(m, "digest", where, e, regex=RE_DIGEST, required=False, default=None)
    return _Content(instruction=instr, seed=tuple(seed), wake_messages=msgs, digest=digest)


def _leaf_keys(config: Mapping[str, Any], prefix: str = "") -> list[str]:
    """The settings a mapping of settings sets, each as its dotted path: `{a: {b: 1}, c: 2}` gives `a.b`, `c`."""
    out: list[str] = []
    for k, v in config.items():
        out += _leaf_keys(v, f"{prefix}{k}.") if isinstance(v, Mapping) and v else [f"{prefix}{k}"]
    return out


def _run_environments(raw: Any, envs: Iterable[_EnvDef], e: _Errors, *, where: str = "environments"
                      ) -> tuple[dict[str, dict], dict[str, set[str]], dict[str, dict], dict[str, dict]]:
    """A run config's `environments` (each entry with RUN_ENV_KEYS): `config`, settings laid over the variant's,
    and `data`, one value per data entry: `false` leaves out an entry the environment marks optional, and
    `{parts: {<part>: true}}` gives the run a part of the entry's `fetch` block whose `default` is false (`false`
    for such a part changes nothing; a part whose default is true takes no switch). Returns (environment ->
    settings, environment -> the entries left out, the block as the effective run config writes it,
    `<env>.<entry>` -> the switches {part: bool})."""
    settings: dict[str, dict] = {}
    left_out: dict[str, set[str]] = {}
    written: dict[str, dict] = {}
    switches: dict[str, dict] = {}
    if raw is _MISSING or raw is None:
        return settings, left_out, written, switches
    if not isinstance(raw, dict):
        e.add(where, "must be a mapping of environment -> {config, data}")
        return settings, left_out, written, switches
    by_name = {d.name: d for d in envs}
    for name, block in raw.items():
        w = f"{where}.{name}"
        if name not in by_name:
            e.add(w, f"is not an environment of this run ({', '.join(by_name) or 'none'})")
            continue
        m = _mapping(block, w, RUN_ENV_KEYS, e)
        if m is None:
            continue
        out: dict[str, Any] = {}
        if m.get("config") is not None:
            if not isinstance(m["config"], dict) or not _json_ok(m["config"]):
                e.add(f"{w}.config", "must be a mapping of JSON values")
            else:
                settings[name] = out["config"] = _plain(m["config"])
        if m.get("data") is not None:
            entries = {x["name"]: x for x in by_name[name].spec["data"]}
            if not isinstance(m["data"], dict):
                e.add(f"{w}.data", "must be a mapping of data entry -> false | {parts: {<part>: true}}")
                continue
            fetch = by_name[name].spec.get("fetch", {})
            for entry, value in m["data"].items():
                dw = f"{w}.data.{entry}"
                if entry not in entries:
                    e.add(dw, f"is not a data entry of environment {name} ({', '.join(entries) or 'it has none'})")
                elif value is False:
                    if not entries[entry].get("optional"):
                        e.add(dw, "only an optional entry can be left out")
                    else:
                        left_out.setdefault(name, set()).add(entry)
                        out.setdefault("data", {})[entry] = False
                elif not isinstance(value, dict):
                    e.add(dw, "must be false (leave an optional entry out) or {parts: {<part>: true}}")
                elif _mapping(value, dw, RUN_DATA_KEYS, e) is not None and value.get("parts") in (None, {}):
                    e.add(dw, "must be false (leave an optional entry out) or {parts: {<part>: true}}, "
                              "with at least one part")
                elif value.get("parts") is not None:
                    parts = _run_parts(value["parts"], f"{dw}.parts", name, entry, fetch.get(entry), e)
                    if parts:
                        switches[f"{name}.{entry}"] = parts
                        out.setdefault("data", {})[entry] = {"parts": dict(parts)}
        if out:
            written[name] = out
    return settings, left_out, written, switches


def _run_parts(raw: Any, where: str, env: str, entry: str, fetch: Mapping[str, Any] | None,
               e: _Errors) -> dict[str, bool]:
    """A run config's `environments.<env>.data.<entry>.parts`: {<part>: true | false} over the parts of the
    entry's `fetch` block. `true` gives the run a part whose `default` is false, and `false` for such a part
    changes nothing; a part whose default is true is given to every run and takes no switch."""
    if not isinstance(raw, dict):
        e.add(where, "must be a mapping {<part>: true}")
        return {}
    out: dict[str, bool] = {}
    for part, value in raw.items():
        pw = f"{where}.{part}"
        if fetch is None:
            e.add(pw, f"{env} gives {entry} whole: its env.yaml declares no fetch.{entry}, so the entry has no parts")
        elif part not in fetch:
            e.add(pw, f"fetch.{entry} of environment {env} declares no such part (it has {', '.join(fetch)})")
        elif not isinstance(value, bool):
            e.add(pw, "must be true or false")
        elif fetch[part]["default"]:
            e.add(pw, f"part {part} of {env}.{entry} is given to every run")
        else:
            out[part] = value
    return out


def _wake_instruction_paths(raw: Any, where: str, base: Path | None, task_dir: Path | None, harness: str,
                            e: _Errors) -> Any:
    """The schedule block `raw` with each wake's `instruction` as the absolute path of the file this run's harness
    gets. Of a map by harness, the harness's own key is taken, else `default`. A path of a run config is read
    against its folder, or against the task's with `task:` (_task_ref); one of a task's default schedule against
    the task's folder, which is then `base`. A file that is not there is reported with the folder it was read
    against, and the wake is left with none."""
    if not isinstance(raw, dict) or not isinstance(raw.get("wakes"), list):
        return raw
    wakes = []
    for i, w in enumerate(raw["wakes"]):
        if isinstance(w, dict) and "instruction" in w:
            at = f"{where}.wakes[{i}].instruction"
            paths = _instruction_paths(w["instruction"], at, e)
            ref, b = _task_ref(paths.get(harness, paths.get(INSTRUCTION_DEFAULT)), at, base, task_dir, e)
            f = _text_file(ref, at, b, e) if ref is not None else None
            w = {k: v for k, v in w.items() if k != "instruction"}
            if f is not None:
                w["instruction"] = str(f[0])
        wakes.append(w)
    return {**raw, "wakes": wakes}


def _schedule_block(s: Session, raw: Any) -> dict[str, Any] | None:
    """A schedule as the effective run config writes it: None for a schedule with nothing in it, else every key
    of SCHEDULE_KEYS, `first_run` and `wakes` only when the schedule has them (neither has an empty form).
    `raw` is the block the schedule was read from: a wake's `limit` is written as it was (`window` stays
    `window`, whatever the window's length is when the file is read again)."""
    if s == Session():
        return None
    written = {w.get("id"): w for w in raw.get("wakes") or () if isinstance(w, dict)} if isinstance(raw, dict) else {}
    first = list(s.first_run) if isinstance(s.first_run, tuple) else [] if not s.first_run else [s.first_run]
    out: dict[str, Any] = {"first_run": first} if first else {}
    if s.wakes:
        out["wakes"] = [{"id": w.id, "cron": w.cadence, "limit": written.get(w.id, {}).get("limit"),
                         **({} if w.message_file is not None else {"message": w.message}),
                         "message_file": w.message_file, "model": w.model, "effort": w.reasoning_effort,
                         "workdir": w.workdir, "instruction": w.instruction} for w in s.wakes]
    out.update(start=list(s.start), crontab=list(s.crontab_extra), restart=list(s.restart), thread=s.thread,
               restart_wake=s.restart_wake, workdir_crontabs=s.crontab == "per_workdir")
    return out


def load_run(src: str | os.PathLike | Mapping, flags: Mapping[str, Any] | None = None, *,
             env: Mapping[str, str] | None = None, now: datetime | None = None, for_create: bool = False,
             overrides: Mapping[str, Any] | None = None, providers_dir: Path | None = None,
             recorded: bool = False, keys_required: bool = True) -> Experiment:
    """Load a run config (schema rgym/run/v1: a YAML file, or the file as a mapping) over its task, and check
    the run. Raises ManifestError listing every problem, each under the file it is in. The Experiment returned
    carries the result of the layers as `run_config`, the effective run config.

    The task is the one the config sits in (a config in a task's configs/ or tests/configs/ folder names none),
    else `task_path`, else `task` (a name or a path: _task_file); `world_file` (a name or a path: _world_file)
    names a world.yaml for a run with no task. The layers, highest first: `flags`, the run config, the variant's
    defaults, the task's, rgym's own.
        variant, harness, model, effort, provider      the highest layer that sets it
        clock                                           key by key; a layer that sets `preset` drops the rates
                                                        of the layers below (clock_over)
        window                                          key by key over the variant's; `end: null` is no end
        agent.schedule, checkpoints, limits             whole, from the highest layer that has the block; a
                                                        schedule or checkpoints written `null` is the empty one
        budgets                                         per provider and per key; `flags["budget"]` sets both
                                                        keys of every provider the run keeps
        environments.<e>.config                         merged over the variant's settings
        agent.assets                                    its instruction replaces the task's, its file trees
                                                        follow the task's, its wake messages win by name
    `flags` has keys of RUN_FLAGS, as the command line's flags give them; a key whose value is None is not set.

    The providers the run keeps are the ones its models are priced on (the agent's, a wake's), or the one
    `agent.provider` names. A run that names neither keeps every provider of the task whose key is set, with a
    warning that names the others; it may keep none. Each kept provider needs a total budget, from a flag, its
    row in `budgets` or the defaults, and its key: a key that is not set is a problem, or a warning with
    `keys_required=False` (a load that starts nothing).

    `env` is where variables are looked up (default os.environ, with `.env`: rgym.driver.dotenv.key).
    `providers_dir` is the user's folder of provider files (rgym.config.providers.user_dir()); None reads none.
    `for_create` is the load that makes the run: it checks a real-mode end against `now` (default: the wall
    clock), names the run `<stem>-<minute of now>` when no name is given (Experiment.stamped), and prints the
    warnings. `overrides` are a run's recorded overrides (episode.json `overrides`): `episode` is the run's
    whole name, `clock_end`, `at_end`, `restart_wake`, `budgets`, a fork's own rows, and `limits`. Two more are facts
    that the load which made the run found and that a run config has no key for; the run directory keeps
    them with its overrides, and a load that has them uses them:
        default_budget_usd      the amount {{budget_usd}} states for a run whose agent names no model
                                (Experiment.default_budget_usd), in place of a flag and the defaults
        environment_dirs        environment -> the folder it was found in; read by a `recorded` load only

    `recorded` reads a run directory's run.yaml: the effective run config of a run that exists. Its providers
    are the ones it wrote whole, with no preset, no layer of the task and no file of the user's read, and all of
    them are kept; every other key is in the file, so no default of the task is taken. The task's own files
    (its world, its instruction) are read again from `task_path`, and an environment that the task names is
    read from the folder `environment_dirs` gives, whatever the current folder holds. Without those two
    overrides (a run.yaml read on its own) the load falls back on what a new run would take: the task's
    default budget as it is now, and a lookup of each name from the current folder on."""
    overrides = dict(overrides or {})
    flags = {k: v for k, v in (flags or {}).items() if v is not None}
    unknown = sorted(set(flags) - set(RUN_FLAGS))
    if unknown:
        raise ValueError(f"unknown flag(s) {', '.join(unknown)} (known: {', '.join(RUN_FLAGS)})")
    env = os.environ if env is None else env
    now = (now if now is not None else datetime.now(timezone.utc)) if for_create else None
    if isinstance(src, Mapping):
        raw: Any = _plain(src)
        path, base, e = None, Path.cwd(), _RunErrors()
    else:
        path = Path(src).resolve()
        base, e = path.parent, _RunErrors(path)
        raw, _ = _read_yaml(path)
    if not _schema(raw, "run", e):
        e.check()
    # a value a flag gave: its problem is the flag's, of no file. `e` says so for the places of FLAG_PLACES, and
    # `fe` takes the problems that are found where the flag is read (the budget, the preset, the run's name)
    e.flagged = {place: f"--{flag.replace('_', '-')}" for flag, place in FLAG_PLACES.items() if flag in flags}
    fe = _Errors(_of=e)
    m = _without_nulls(_mapping(raw, "", RUN_KEYS, e), keep=("checkpoints",))

    # ---- the task, or the world file
    inside = _enclosing_task(path) if path is not None else None
    task_file = world_path = None
    if inside is not None:
        for key in ("task", "task_path", "world_file"):
            if key in m:
                e.add(key, f"a config in a task's {CONFIGS_DIR}/ or {TEST_CONFIGS_DIR}/ folder names no task: its "
                           f"task is the one it sits in ({shown_path(inside.parent)})")
        task_file = inside
    elif "world_file" in m and ("task" in m or "task_path" in m):
        e.add("world_file", "a run has a task or a world file, not both")
    elif "task_path" in m:              # where the task is: used as given, and nothing is searched
        d = _rel_path(m["task_path"], "task_path", base, e)
        if d is not None and not (d / TASK_FILE).is_file():
            e.add("task_path", _not_there(f"{str(m['task_path']).rstrip('/')}/{TASK_FILE}", d / TASK_FILE, base,
                                          "file"))
        elif d is not None:
            task_file = d / TASK_FILE
    elif "task" in m:
        task_file = _task_file(m["task"], "task", base, e)
    elif "world_file" in m:
        world_path = _world_file(m["world_file"], "world_file", base, e)
    else:
        e.add("task", "is required: a task's name, or a path that starts with ./, ../ or / (world_file, for a run "
                      f"of a world with no task); only a config in a task's {CONFIGS_DIR}/ folder leaves it out")
    if task_file is None and world_path is None:
        e.check()
    task: Task | None = None
    env_dirs = overrides.get("environment_dirs") if recorded else None
    if env_dirs is not None and not isinstance(env_dirs, Mapping):
        e.add("environments", f"the recorded environment folders must be a mapping of environment -> folder, got "
                              f"{type(env_dirs).__name__}")
        env_dirs = None
    try:
        if task_file is not None:
            declared: Task | WorldFile = load_task(task_file, env=env if keys_required else None,
                                                   providers_dir=providers_dir, models=not recorded,
                                                   env_dirs=env_dirs)
            task = declared
        else:
            declared = load_world_file(world_path, env=env if keys_required else None,
                                       providers_dir=providers_dir, models=not recorded, env_dirs=env_dirs)
    except ManifestError as err:        # the task does not load: its problems, after the run config's so far
        raise ManifestError([*e.items, *err.errors], warnings=[*e.warnings, *err.warnings]) from None
    e.warnings.extend(w for w in declared.warnings if w not in e.warnings)
    task_dir = task.dir if task is not None else None

    # ---- the variant, and the defaults it gives
    variant = flags["variant"] if "variant" in flags else m.get("variant")
    defaults, window = Defaults(), {}
    task_budget = None                  # the task's default budget for this variant, as it is now
    if variant is not None and not (isinstance(variant, str) and RE_VARIANT.fullmatch(variant)):
        e.add("variant", f"{variant!r} does not match {RE_VARIANT.pattern}")
        e.check()
    if task is not None:
        variant = variant if variant is not None else task.default_variant
        if variant is None:
            e.add("variant", f"task {task.public_name} has variants {', '.join(task.variants)} and no "
                             "defaults.variant; name one with --variant")
        elif variant not in task.variants:
            e.add("variant", f"{variant!r} is not one of {', '.join(task.variants)}")
        if variant not in task.variants:
            e.check()                   # everything below lies over the variant's defaults
        defaults, window = task.defaults_of(variant), dict(task.variants[variant].window or {})
        task_budget = defaults.budget_usd
        if recorded:                    # the run's file wrote every key: it takes no default of the task
            defaults = Defaults()
    elif variant is not None:
        e.add("variant", "a world file has no variants")
        variant = None
    mode = _str(m, "mode", "", e, required=False, default="sim", choices=("sim", "real")) or "sim"

    # ---- the agent: the harness, the model, the image
    araw = m.get("agent", _MISSING)
    by_name = araw is _MISSING          # the run config has no agent block: a task run by name, its harness a flag
    given = {k: flags[k] for k in ("harness", "model", "effort", "provider") if k in flags}
    if isinstance(araw, dict):
        araw = {**_without_nulls(araw, keep=("schedule",)), **given}
    elif araw is _MISSING and given:
        araw = given
    agent = _agent(araw, e, also=RUN_AGENT_KEYS[len(AGENT_KEYS):])
    if agent.profile not in profiles.NAMES:
        e.check()                       # the schedule, the instruction and the providers depend on the harness
    am = araw if isinstance(araw, dict) else {}
    command = agent.profile == profiles.COMMAND
    for key in COMMAND_KEYS:
        if key in am and not command:
            e.add(f"agent.{key}", f"is for the command harness only: harness {agent.profile} has its own")
    if command:
        root = profiles.firing_root(agent.profile)      # the launcher, unless the run config names its own
        agent = replace(agent, run_command=_one_line(am, "run_command", "agent", e),
                        resume_command=_one_line(am, "resume_command", "agent", e),
                        firing_root=_str(am, "firing_root", "agent", e, regex=RE_COMM, required=False,
                                         default=root) or root)
    derived = run_image(task_dir, declared.definition.task, agent.profile)
    if not agent.image:
        agent = replace(agent, image=derived)
    elif agent.image != derived:
        e.warn("agent.image", f"{agent.image} is used in place of the derived image {derived}")

    # ---- the clock and the window
    craw = m.get("clock", {})
    if not isinstance(craw, dict):
        e.add("clock", f"must be a mapping, got {type(craw).__name__}")
        craw = {}
    layers = clock_over(_without_nulls(craw), defaults.clock)
    if "preset" in flags and flags["preset"] not in PRESETS:
        fe.add("--preset", f"{flags['preset']!r} is not one of {', '.join(PRESETS)}")
    elif flags.get("preset") == "scaled":       # a preset laid over a layer drops that layer's rates (clock_over)
        fe.add("--preset", "scaled needs its rate, which no flag gives: write both in a run config, as clock.preset "
                           "and clock.k")
    elif "preset" in flags:
        layers = clock_over({"preset": flags["preset"]}, layers)
    if "at_end" in flags:
        layers = {**layers, "at_end": flags["at_end"]}
    wraw = m.get("window", {})
    if isinstance(wraw, dict):          # key by key; `end: null` takes the variant's end away
        window = {**window, **_without_nulls(wraw, keep=("end",))}
    else:
        e.add("window", f"must be a mapping, got {type(wraw).__name__}")
    if mode == "real":
        window.pop("start", None)       # a real run starts when it is created: a start is ignored
    end_override = None
    if overrides.get("clock_end") is not None:
        try:
            end_override = parse_time(overrides["clock_end"])
        except ValueError as err:
            e.add("window.end", f"recorded override: {err}")
    at_end = overrides.get("at_end")
    clock = _clock(layers or _MISSING, mode, e, now, end_override, at_end if isinstance(at_end, str) else None,
                   window=window)
    if mode == "sim" and task is not None and window.get("end") is None and end_override is None:
        e.add("window.end", "a sim run of a task needs an end (null is for real mode, and for a run of a world file)")
    try:                                # the preset's rates written out, so that the recorded clock says them
        tools, model = clock_rates(clock)
        clock = replace(clock, rate_tools=tools, rate_model=model)
    except ManifestError:
        pass                            # `scaled` with no `k`: already a problem in sim, and no rate in real
    if _said(e, "window"):
        # The window has a problem, reported above. What follows is checked against a window that has both ends, so
        # that a wake whose limit is the window, and a text that names the window's start or end, add nothing to
        # that problem. The load fails all the same.
        start = clock.start if clock.start is not None else _EPOCH
        clock = replace(clock, start=start, end=clock.end if clock.end is not None and clock.end > start
                        else start + timedelta(days=1))

    # ---- the schedule: whole, from the highest layer that has one
    rw = overrides.get("restart_wake")
    sraw: Any = None
    se, swhere, sbase = e, "agent.schedule", base
    if "schedule" in am:                # the run config's own; `null` is the schedule with nothing in it
        sraw = _without_nulls(am["schedule"])
        if isinstance(sraw, dict) and isinstance(sraw.get("wakes"), list):
            sraw["wakes"] = [_without_nulls(w, keep=("message",)) for w in sraw["wakes"]]
    elif task is not None and defaults.schedule is not None and not (
            not profiles.takes_wakes(agent.profile) and defaults.schedule.get("wakes")):
        # the variant's or the task's default; a harness that starts no wake (`command`) takes no default that
        # has one
        sraw, se, swhere, sbase = dict(defaults.schedule), e.in_file(task.path), defaults.schedule_where, task_dir
    sraw = _wake_instruction_paths(sraw, swhere, sbase, task_dir, agent.profile, se)
    session = _session(sraw, agent, se, clock, rw if isinstance(rw, str) else None, where=swhere)

    # ---- checkpoints and limits, each whole; the run's own writes, budgets, assets and settings
    if "checkpoints" in m:              # `null`: none but the final one, whatever the defaults say
        checkpoints = _checkpoints(_without_nulls(m["checkpoints"]), e)
    else:
        checkpoints = dict(defaults.checkpoints) if defaults.checkpoints else None
    from rgym.driver import compose     # it imports this module
    limits: Mapping[str, Any] | None = defaults.limits
    if "limits" in flags:
        try:
            given_limits = flags["limits"]
            limits = (compose.parse_limits(given_limits) if isinstance(given_limits, str)
                      else compose.check_limits(given_limits))
        except ValueError as err:
            fe.add("--limits", str(err))
    elif "limits" in m:
        limits = _limits(m["limits"], "limits", e)
    if overrides.get("limits") is not None:             # a fork's own limits, in place of the run's
        try:
            given_limits = overrides["limits"]
            limits = (compose.parse_limits(given_limits) if isinstance(given_limits, str)
                      else compose.check_limits(given_limits))
        except ValueError as err:
            e.add("limits", f"recorded override: {err}")
    writes = _run_writes(_without_nulls(m.get("writes", _MISSING)), e)
    rows = _budgets(_rows_without_nulls(m.get("budgets", _MISSING)), e)
    if overrides.get("budgets") is not None:            # a fork's own budgets, over the run's, key by key
        for name, row in _budgets(overrides["budgets"], e).items():
            rows[name] = {**rows.get(name, {}), **row}
    content = _run_assets(am.get("assets"), "agent.assets", base, task_dir, e)
    wd = declared.definition
    settings, left_out, env_block, data_parts = _run_environments(_without_nulls(m.get("environments")), wd.envs,
                                                                  e)

    # ---- the providers: every layer for a new run, the recorded ones for a run that exists
    from rgym.config import providers as provider_mod   # it imports this module
    found = len(e.items)
    if recorded:
        resolved = provider_mod.from_record(m.get("providers"), e, services=[x.name for x in wd.services])
    else:
        resolved = declared.resolve_providers(e, folder=providers_dir, stand_in=agent.route,
                                              run=provider_mod.Layer(_rows_without_nulls(m.get("providers")),
                                                                     "providers", e))
    # Whether the providers of the run are known: every one resolved, and every model found its own. When they
    # are not, a problem has said why, and what would follow from the providers is not reported on top of it:
    # a missing budget, a key, a row of `budgets`, a money placeholder
    placed = len(e.items) == found
    kept = resolved
    named = [(col, where, model) for col, where, model in (
        [(e, "agent.model", agent.model)]
        + [(se, f"{swhere}.wakes[{i}].model", w.model) for i, w in enumerate(session.wakes)]) if model is not None]
    if placed and named and not resolved and agent.route is None:
        # a model that no provider can serve: the run would start, and its harness's first call would fail
        none = ("its run.yaml records none" if recorded else
                f"{'world.models' if task is not None else 'models'} is empty")
        for col, where, model in named:
            col.add(where, f"{model} is on no provider of this {'task' if task is not None else 'world file'} "
                           f"({none})")
        placed = False
    elif placed and not recorded and not named and agent.route is None:
        # A run that names no model and no provider keeps the providers it has a key for. The user's own program
        # may call any of them (ANY_PROVIDER). A harness that drives a model calls fixed hosts: it can use a
        # provider whose first host is one of them, and no other
        calls = None if profiles.any_provider(agent.profile) else tuple(profiles.get(agent.profile).PROVIDERS)
        able = [p for p in resolved if calls is None or p.hosts[0] in calls]
        beyond = [p for p in resolved if p not in able]
        kept = tuple(p for p in able if provider_mod.has_key(p, env))
        lacking = [p for p in able if p not in kept]
        said = ", ".join(f"{p.name} ({p.key_env})" for p in lacking)
        if calls is not None and not able:
            # nothing this harness can call: the run is refused, as one whose model is on such a provider is
            if not resolved:
                e.add("agent.harness", f"harness {agent.profile} drives a model, and this "
                                       f"{'task' if task is not None else 'world file'} lists no provider "
                                       f"({'world.models' if task is not None else 'models'} is empty)")
            for p in beyond:
                e.add("agent.harness", f"harness {agent.profile} cannot call provider {p.name}, which answers "
                                       f"{p.hosts[0]} (it calls {', '.join(calls)})")
            placed = False
        elif calls is not None and not kept:
            # a harness with no provider can do nothing: the key of one it can call is needed
            (e.add if keys_required else e.warn)("", _not_set(lacking[0].key_env, f"provider {lacking[0].name}")
                                                 if len(lacking) == 1 else
                                                 f"no key of a provider that harness {agent.profile} can call is "
                                                 f"set: {said}. Export one of them, or put it in .env in this "
                                                 "folder")
            placed = not keys_required
        elif lacking and kept:
            e.warn("", f"this run names no model: it keeps {', '.join(p.name for p in kept)}, and leaves out the "
                       f"providers whose key is not set: {said}")
        elif lacking:
            e.warn("", f"this run names no model, and no provider's key is set ({said}): the agent can call "
                       "no model")
        if beyond and able:
            e.warn("", f"this run names no model: it leaves out the providers harness {agent.profile} cannot call "
                       f"({', '.join(f'{p.name}, which answers {p.hosts[0]}' for p in beyond)})")
    wd = replace(task.for_harness(agent.profile) if task is not None else wd, routes=tuple(p.route() for p in kept))
    env_names = {x.name for x in wd.envs}
    world = _effective(wd, e, mode=mode, variant=variant, variant_given=task is not None, writes=writes,
                       budgets={n: row for n, row in rows.items() if n in env_names}, settings=settings,
                       left_out=left_out)
    if content is not None:             # before the instruction and the wake messages are rendered and checked
        world = _with_content(world, content)
    found = len(e.items)
    world, agent, session = _active_routes(world, agent, session, e if placed else _Errors())
    placed = placed and len(e.items) == found

    # ---- the budget of each provider the run keeps: the flag, its row, the defaults; key by key
    budget = flags.get("budget")
    if budget is not None and not (_is_num(budget) and budget >= 0):
        fe.add("--budget", f"{budget!r} must be a number >= 0")
        budget = None
    budgets: dict[str, dict] = {}
    funded = True                       # every provider the run keeps has a total budget
    for r in world.routes:
        row = rows.get(r.id, {})
        budgets[r.id] = {k: budget if budget is not None else row[k] if k in row else low
                         for k, low in (("budget_usd", defaults.budget_usd),
                                        ("budget_usd_per_day", defaults.budget_usd_per_day))}
        if budgets[r.id]["budget_usd"] is None and placed:
            funded = False
            e.add("", f"no budget for provider {r.id}: give --budget USD, or budgets.{r.id}.budget_usd in the run "
                      "config")
    world = replace(world, routes=tuple(replace(r, llm=replace(r.llm, **budgets[r.id])) for r in world.routes))
    for name in rows:
        if name in env_names or name in budgets or not placed:
            continue
        if name in {p.name for p in resolved}:
            e.add(f"budgets.{name}", f"the run does not keep provider {name} (it keeps "
                                     f"{', '.join(budgets) or 'none'})")
        else:
            e.add(f"budgets.{name}", "is not a provider or an environment of this run")
    budgets.update({n: dict(row) for n, row in rows.items() if n in env_names})
    for r in world.routes if placed else ():    # the key of every provider the run keeps
        for k in (r.llm.key_env, *(h["key_env"] for h in r.llm.key_headers)):
            if k and not dotenv.key(k, env):
                (e.add if keys_required else e.warn)("", _not_set(k, f"provider {r.id}"))
    if not keys_required:               # an environment's paid key: the task was loaded without the check
        for x in world.environments:
            for c in x.credentials:
                if c["key_env"] and not dotenv.key(c["key_env"], env):
                    e.warn("", _not_set(c["key_env"], f"environment {x.name}"))

    # ---- what the run asks of its harness
    features = _harness_asks(agent, session, world, e)
    agent = replace(agent, cli_features=tuple(features))
    if agent.route is None and named and len(world.routes) == 1:
        agent = replace(agent, route=world.routes[0].id)        # the provider its models were found on

    # ---- the texts the agent reads
    # The run's default budget, which a text states where it has no model to take a budget from: what the load
    # that made the run found, when the run's overrides keep it; else the flag, the variant's default or the
    # task's, and 0 when there is none
    default_budget = overrides.get("default_budget_usd")
    if default_budget is not None and not (_is_num(default_budget) and default_budget >= 0):
        e.add("budgets", f"the recorded default budget {default_budget!r} must be a number >= 0")
        default_budget = None
    if default_budget is None:
        default_budget = budget if budget is not None else task_budget if task_budget is not None else 0
    own = content is not None and content.instruction is not None
    ie, iw = (e, "agent.assets.instruction") if own or task is None else (e.in_file(task.path), "assets.instruction")
    instruction = _render_instruction(world.agent.instruction_text, clock, ie, iw)
    wake_messages = _check_wakes(session, world, clock, se, wakes_where=f"{swhere}.wakes")
    instruction = _render_placeholders(instruction, iw, ie, agent=agent, world=world,
                                       default_budget_usd=default_budget, placed=placed and funded)
    wake_instructions = _check_wake_instructions(session, world, agent, clock, instruction is not None, se,
                                                 wakes_where=f"{swhere}.wakes", default_budget_usd=default_budget,
                                                 placed=placed and funded)
    if by_name and not command and task is not None and instruction is None and not wake_instructions:
        def loads(config: Path) -> bool:        # a config that would be refused is not offered (it has an agent
            try:                                # block of its own, so its load never comes here again)
                load_run(config, env=env, providers_dir=providers_dir, keys_required=False)
            except ManifestError:
                return False
            return True
        configs = [f"rgym run {task.public_name} --config {n}" for n, f in task_configs(task.dir).items() if loads(f)]
        tests = test_configs_text(task.dir)
        e.add("", f"task {task.public_name} has no instruction for a harness; "
              + (f"run one of its configs: {', '.join(configs)}" if configs else
                 tests if tests else "a run config gives one in agent.assets.instruction"))
    changed = [f"{n}.{k}" for n, config in settings.items() for k in _leaf_keys(config)]
    if changed:
        e.warn("environments", f"this run changes settings of the task: {', '.join(changed)}")
    for key, parts in data_parts.items():
        for part in (p for p, on in parts.items() if on):
            e.warn("environments", f"this run is given part {part} of {key}, which runs are not given by default")

    # ---- the run's name
    stem = _str(m, "name", "", e, regex=RE_EPISODE, required=False, default=None)
    if stem is None:
        folder = declared.path.parent.name
        stem = task.name if task is not None else folder if RE_EPISODE.fullmatch(folder) else "world"
    episode, stamped = stem, False
    if overrides.get("episode") is not None:
        episode = overrides["episode"]
        if not isinstance(episode, str) or not RE_EPISODE.fullmatch(episode):       # the whole name: `--name`
            fe.add("--name", f"the run's name {episode!r} must match {RE_EPISODE.pattern}")
    elif now is not None:
        episode, stamped = run_name(stem, now), True
    e.check()

    # ---- the effective run config: every layer applied, every key written, every path absolute
    config: dict[str, Any] = {"schema": schema_line("run"), "name": stem}
    if task is not None:
        config.update(task=task.public_name, task_path=str(task.dir), variant=variant)
    else:
        config["world_file"] = str(declared.path)
    config["mode"] = mode
    config["window"] = {**({"start": format_time(clock.start)} if clock.start is not None else {}),
                        "end": clock.end_rel or (format_time(clock.end) if clock.end is not None else None)}
    config["clock"] = {"preset": clock.preset,
                       **({"k": list(clock.k)} if clock.preset == "scaled" and clock.k is not None else {}),
                       **({"rate_tools": list(clock.rate_tools)} if clock.rate_tools is not None else {}),
                       **({"rate_model": list(clock.rate_model)} if clock.rate_model is not None else {}),
                       "short_wait_ms": clock.short_wait_ms, "coalesce_short_ms": clock.coalesce_short_ms,
                       "at_end": clock.at_end}
    config["agent"] = {
        "harness": agent.profile, "model": agent.model, "effort": agent.reasoning_effort, "provider": agent.route,
        "features": list(features), "image": agent.image, "id": agent.id, "hostname": agent.hostname,
        "cron": agent.cron,
        **({key: getattr(agent, key) for key in COMMAND_KEYS} if command else {}),
        "schedule": _schedule_block(session, sraw),
        "assets": {"instruction": str(content.instruction[0]) if own else None,
                   "files": [str(d) for d in content.seed] if content is not None else [],
                   "wake_messages": ({name: str(f) for name, (f, _) in content.wake_messages.items()}
                                     if content is not None else {}),
                   "digest": content.digest if content is not None else None}}
    active = {r.id for r in world.routes}
    config.update(environments=env_block, budgets=_plain(budgets), writes=dict(writes),
                  checkpoints=dict(checkpoints) if checkpoints else None,
                  providers={p.name: p.whole() for p in kept if p.name in active},
                  limits={k: (limits or {}).get(k) for k in compose.LIMIT_KEYS})
    exp = Experiment(episode=episode, mode=mode, clock=clock, world=world, agent=agent,
                     source_text=dump_run_config(config), variant=variant, session=session, budgets=budgets,
                     writes=writes, checkpoints=checkpoints, instruction=instruction, wake_messages=wake_messages,
                     wake_instructions=wake_instructions, cli_features=features,
                     content_digest=content.digest if content is not None else None, warnings=tuple(e.warnings),
                     run_config=config, limits=limits, stamped=stamped,
                     default_budget_usd=default_budget if agent.model is None else None, data_parts=data_parts,
                     data_left_out=tuple(f"{d.name}.{x['name']}" for d in wd.envs for x in d.spec["data"]
                                         if x["name"] in left_out.get(d.name, ())))
    if for_create:                      # printed by the load that makes the run; every load keeps them
        _log_warnings(exp.warnings)
    return exp


def _active_routes(world: World, agent: Agent, session: Session, e: _Errors) -> tuple[World, Agent, Session]:
    """The model routes of the providers the run keeps, which the effective world keeps (so the gate, the keys and
    the budgets see those only), and the first host of the provider of the agent's and each wake's model (what the
    harness calls). A model's provider is the one whose prices name it, or the one `agent.provider` names; a model
    no provider prices goes to the providers with `unpriced: allow`, and is refused when every provider refuses.
    A run that names no model keeps every provider it was given. A model that runs with no price gets a warning
    (_unmetered)."""
    routes = world.routes
    pinned_where = "agent.provider"
    if not routes:
        if agent.route is not None:
            e.add(pinned_where, f"{agent.route!r}: the task has no model providers")
        return world, agent, session
    by_id = {r.id: r for r in routes}
    allow = [r for r in routes if r.llm.unpriced == "allow"]
    pinned = None
    if agent.route is not None:
        pinned = by_id.get(agent.route)
        if pinned is None:
            e.add(pinned_where, f"{agent.route!r} is not a model provider of this task ({', '.join(by_id)})")
    named = [(where, m) for where, m in [("agent.model", agent.model)] + [
        (f"agent.schedule.wakes[{i}].model", w.model) for i, w in enumerate(session.wakes)] if m is not None]
    route_of: dict[str, Route] = {}
    active: set[str] = set()
    for where, m in named:
        if m in route_of:
            continue
        if pinned is not None:
            if m in pinned.llm.prices or pinned.llm.unpriced == "allow":
                route_of[m] = pinned
                active.add(pinned.id)
                if m not in pinned.llm.prices:
                    e.warn(where, _unmetered(m, f"provider {pinned.id}"))
            else:
                e.add(where, f"{m!r} has no price on provider {pinned.id!r} ({pinned_where}), which refuses "
                             f"unpriced models. {ADD_A_PRICE}")
            continue
        pricing = [r for r in routes if m in r.llm.prices]
        if len(pricing) > 1:
            e.add(where, f"{m!r} is priced on several model providers ({', '.join(r.id for r in pricing)}); "
                         f"name its provider with {pinned_where}")
        elif pricing:
            route_of[m] = pricing[0]
            active.add(pricing[0].id)
        elif allow:
            route_of[m] = allow[0]
            active.update(r.id for r in allow)
            e.warn(where, _unmetered(m, "any model provider"))
        else:
            e.add(where, f"{m!r} has no price on any model provider, and every provider refuses unpriced models. "
                         f"{ADD_A_PRICE}")
    if not named:
        active = {pinned.id} if pinned is not None else set(by_id)
    if not active:                          # every model was refused above: nothing to narrow
        return world, agent, session

    def host(model: str | None) -> str | None:
        r = route_of.get(model) if model is not None else pinned
        return r.hosts[0] if r is not None and r.hosts else None
    agent = replace(agent, route_host=host(agent.model))
    session = replace(session, wakes=tuple(replace(w, route_host=host(w.model or agent.model))
                                           for w in session.wakes))
    return replace(world, routes=tuple(r for r in routes if r.id in active)), agent, session


def _unmetered(model: str, on: str) -> str:
    """The warning for a model that runs on a provider with no price for it (`unpriced: allow`)."""
    return f"{model!r} has no price on {on}: its calls are not metered, and no budget is ever reached"


def _harness_asks(agent: Agent, session: Session, world: World, e: _Errors) -> tuple[str, ...]:
    """What the run asks of its harness: each reasoning effort is one the harness takes, the provider of each
    model one it can call, and each feature one it has. Returns the run's harness features (the agent block's,
    else the variant's, else the task's)."""
    prof = profiles.find(agent.profile)
    if prof is None:                        # a harness that is no harness: the load has said so already
        return ()
    features_where = "agent.features"
    efforts = [("agent.effort", agent.reasoning_effort)] + [
        (f"agent.schedule.wakes[{i}].effort", w.reasoning_effort) for i, w in enumerate(session.wakes)]
    for where, value in efforts:
        msg = prof.validate_effort(value) if value is not None else None
        if msg:
            e.add(where, msg)
    hosts = [("agent.harness", agent.route_host)] + [
        (f"agent.schedule.wakes[{i}].model", w.route_host) for i, w in enumerate(session.wakes)
        if w.model is not None]
    for where, h in hosts if not profiles.any_provider(agent.profile) else ():
        if h is not None and h not in prof.PROVIDERS:
            # a harness calls fixed hosts, and can use a provider whose first host is one of them
            provider = next((r.id for r in world.routes if r.hosts[:1] == (h,)), h)
            e.add(where, f"harness {prof.NAME} cannot call provider {provider}, which answers {h} (it calls "
                         f"{', '.join(prof.PROVIDERS)})")
    features = agent.cli_features if agent.cli_features is not None else world.agent.cli_features
    for f in features:
        if f not in prof.FEATURES:
            e.add(features_where, f"harness {prof.NAME} has no feature {f} (it has "
                                  f"{', '.join(prof.FEATURES) or 'none'})")
    return tuple(features)


def _check_wakes(session: Session, world: World, clock: Clock, e: _Errors, *,
                 wakes_where: str = "agent.schedule.wakes", messages_where: str = "assets.wake_messages",
                 window: str = "window") -> dict[str, str]:
    """What needs the world: each wake's message is a message of the
    task (that every model the run names is priced is _active_routes's). Returns the used messages, rendered
    (only those: nothing the run does not declare reaches it). A message gets the window filled and nothing
    else: one of the five PLACEHOLDERS in it is left as written, with a warning. `wakes_where` is the place of
    the list of wakes, `messages_where` that of the wake messages, `window` that of the window a message names."""
    out: dict[str, str] = {}
    msgs = world.agent.wake_messages
    for i, w in enumerate(session.wakes):
        if w.message_file is not None:
            _check_message_file(w.message_file, world.agent.seed, f"{wakes_where}[{i}].message_file", e)
            continue
        if w.message is None:
            continue
        if w.message not in msgs:
            hint = " (set message: null for the time only)" if w.message == w.id else ""
            e.add(f"{wakes_where}[{i}].message", f"the variant has no wake message {w.message!r}{hint}")
        elif w.message not in out:
            where = f"{messages_where}.{w.message}"
            out[w.message] = _render_instruction(msgs[w.message][1], clock, e, where, window=window) or ""
            _warn_near_misses(out[w.message], where, e, WINDOW_PLACEHOLDERS)
            for mt in RE_PLACEHOLDER.finditer(out[w.message]):
                e.warn(where, f"{mt.group(0)} is left as written: a wake message gets {{{{window.start}}}} and "
                              f"{{{{window.end}}}} filled, and no other placeholder")
    return out


def _check_message_file(path: str, seeds: Iterable[Path], where: str, e: _Errors) -> None:
    """A wake's `message_file` is in a file tree: the last tree that holds it (later trees win per file) has a
    regular file there, UTF-8, at most MAX_WAKE_MESSAGE, without `{{window.…}}` (the firing reads it unrendered)."""
    found = None
    for tree in seeds:
        p = Path(tree) / path.lstrip("/")
        if p.is_file() and not p.is_symlink():
            found = p
    if found is None:
        e.add(where, f"{path} is in no file tree: the run would start without it")
        return
    if found.stat().st_size > MAX_WAKE_MESSAGE:
        e.add(where, f"{path} is larger than {MAX_WAKE_MESSAGE >> 10} KiB")
        return
    try:
        text = found.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as err:
        e.add(where, f"{path} cannot be read as UTF-8 text: {err}")
        return
    if RE_WINDOW.search(text):
        e.add(where, f"{path} uses a {{{{window.…}}}} placeholder, which a message file never has filled in")


# ----------------------------------------------- wake instructions, agent-text placeholders

def instruction_file(profile: str | None, workdir: str = WORKSPACE) -> str:
    """Where an instruction is installed: <workdir>/<the name of the profile's INSTRUCTION_FILE> (AGENTS.md,
    CLAUDE.md; AGENTS.md for profile none). With the default workdir, the profile's INSTRUCTION_FILE itself."""
    p = profiles.find(profile)
    name = (p.INSTRUCTION_FILE if p is not None else DEFAULT_INSTRUCTION_FILE).rsplit("/", 1)[-1]
    return f"{workdir}/{name}"


def _check_wake_instructions(session: Session, world: World, agent: Agent, clock: Clock, top: bool,
                             e: _Errors, *,
                             wakes_where: str = "agent.schedule.wakes", window: str = "window",
                             default_budget_usd: float | int | None = None, placed: bool = True
                             ) -> dict[str, str]:
    """Each wake's `instruction`: a task file, relative to the folder of the file that declares the world (or
    absolute), rendered like the task's instruction ({{window.…}}, then the other five with the wake's workdir
    and model), installed at instruction_file(profile, workdir). Two instructions at one path (two wakes of one
    workdir, or a wake in /workspace beside the task's own instruction, `top`) are refused. Returns wake id ->
    text. `wakes_where` is the place of the list of wakes, `window` that of the window a message names,
    `default_budget_usd` the run's default budget and `placed` whether its models have their providers and
    those a budget, both as _render_placeholders takes them."""
    out: dict[str, str] = {}
    base = world.path.parent if world.path is not None else None
    taken = {instruction_file(agent.profile): "the task's instruction"} if top else {}
    for i, w in enumerate(session.wakes):
        if w.instruction is None or w.id is None:
            continue
        where = f"{wakes_where}[{i}].instruction"
        f = _text_file(w.instruction, where, base, e)
        if f is None:
            continue
        target = instruction_file(agent.profile, w.workdir)
        if target in taken:
            e.add(where, f"{target} is also where {taken[target]} goes")
            continue
        taken[target] = f"wake {w.id}'s instruction"
        out[w.id] = _render_placeholders(_render_instruction(f[1], clock, e, where, window=window), where, e,
                                         agent=agent, world=world, wake=w,
                                         default_budget_usd=default_budget_usd, placed=placed) or ""
    return out


def _render_placeholders(text: str | None, where: str, e: _Errors, *, agent: Agent, world: World,
                         wake: Wake | None = None, default_budget_usd: float | int | None = None,
                         placed: bool = True) -> str | None:
    """The five placeholders of an instruction that the window does not fill:
        {{run}}, {{resume}}     the profile's run_command(agent=…), run_command(resume=True, agent=…); under
                                `command`, the agent block's run_command and resume_command, else the module's
                                RUN_TEXT and RESUME_TEXT
        {{workdir}}             the wake's workdir; /workspace in the task's instruction
        {{budget_usd}}          budget_usd of the model's route: $20, $20.50
        {{prices}}              the model's prices on that route: "input $1.00, cached input $0.10, output $5.00
                                per million tokens", then ", cache writes $1.25 (5-minute) / $2.00 (1-hour)"
                                for a model priced with cache writes; the text UNPRICED_PRICES for a model
                                that its provider lets through with no price (`unpriced: allow`)
    The model is the wake's, else agent.model. A run that names no model has no route to read. A caller that
    knows the run's default budget passes it as `default_budget_usd` (0 for a run that has none): {{budget_usd}}
    is then that amount and {{prices}} the text NO_MODEL_PRICES. Without it (None) the two cannot be filled.
    One of the five that the run cannot fill is an error. Any other `{{…}}` is left as written, with a warning
    for a word that looks like one of the seven names (_near_miss). `placed=False` is for a load that has
    already reported why the run's models have no provider, or a provider no budget: {{budget_usd}} and
    {{prices}} are then left as written, and not reported a second time."""
    if text is None or "{{" not in text:
        return text
    prof = profiles.find(agent.profile)

    def value(key: str) -> str:
        if key == "workdir":
            return wake.workdir if wake is not None else WORKSPACE
        if key in ("run", "resume"):
            run = getattr(prof, "run_command", None)
            cmd = run(resume=key == "resume", agent=agent) if run is not None else None
            if not cmd:
                raise LookupError(f"harness {agent.profile} has no command for a run of the agent's own")
            return cmd
        model = getattr(wake, "model", None) or agent.model
        if model is None:
            if default_budget_usd is None:
                raise LookupError("the run config names no model on a model provider")
            return _usd(default_budget_usd, whole=True) if key == "budget_usd" else NO_MODEL_PRICES
        host = getattr(wake, "route_host", None) or agent.route_host
        route = (next((r for r in world.routes if r.id == agent.route), None) if agent.route is not None else
                 next((r for r in world.routes if host is not None and r.hosts[:1] == (host,)), None))
        if route is None:
            raise LookupError(f"{model!r} is on no model provider of the run")
        if key == "budget_usd":
            if route.llm.budget_usd is None:
                raise LookupError(f"provider {route.id!r} has no budget_usd")
            return _usd(route.llm.budget_usd, whole=True)
        row = route.llm.prices.get(model)
        if not row and route.llm.unpriced == "allow":
            return UNPRICED_PRICES
        if not row or row.get("input") is None or row.get("output") is None:
            raise LookupError(f"{model!r} has no input and output price on provider {route.id!r}")
        return price_text(row)

    def fill(mt: re.Match) -> str:
        if not placed and mt.group(1) in ("budget_usd", "prices"):
            return mt.group(0)
        try:
            return value(mt.group(1))
        except LookupError as err:
            e.add(where, f"{mt.group(0)}: {err}")
            return mt.group(0)
    text = RE_PLACEHOLDER.sub(fill, text)
    _warn_near_misses(text, where, e, WINDOW_PLACEHOLDERS + PLACEHOLDERS)
    return text


def _near_miss(word: str, names: Iterable[str]) -> str | None:
    """The name a braced word was probably meant to be: one of `names` in another case or with another
    separator ({{RUN}}, {{budget-usd}}, {{window_start}}), or a letter or two off ({{price}}, {{runs}}); None
    when it resembles none of them."""
    def norm(x: str) -> str:
        return re.sub(r"[^a-z0-9]", "", x.lower())
    by_norm = {norm(n): n for n in names}
    w = norm(word)
    if w in by_norm:
        return by_norm[w]
    close = difflib.get_close_matches(w, list(by_norm), n=1, cutoff=0.8)
    return by_norm[close[0]] if close else None


def _warn_near_misses(text: str | None, where: str, e: _Errors, names: tuple[str, ...]) -> None:
    """A warning for each `{{word}}` left in a rendered text that looks like one of `names`: it reaches the
    agent as written. A name itself and an unknown `{{window.…}}` are not looked at: where one of them is
    still in the text, an error has said why."""
    for mt in RE_BRACED_WORD.finditer(text or ""):
        word = mt.group(1)
        if word in names or word.startswith("window."):
            continue
        name = _near_miss(word, names)
        if name is not None:
            e.warn(where, f"{mt.group(0)} is left as written: it is not a placeholder (did you mean "
                          f"{{{{{name}}}}}?)")


def _usd(v: float | int, *, whole: bool = False) -> str:
    """Dollars as an instruction states them: `$20` for a whole amount when `whole`, else two decimals or as many
    as the value has (up to six): $20.50, $1.00, $0.075."""
    v = float(v)
    if whole and v.is_integer():
        return f"${int(v)}"
    s = f"{v:.2f}"
    if float(s) != v:
        s = f"{v:.6f}".rstrip("0")
    return f"${s}"


def price_text(row: Mapping[str, Any]) -> str:
    """{{prices}} of one price row (USD per 10^6 tokens): input, cached input (when priced) and output, then the
    cache writes of a model priced with them (an anthropic route's cache_write_5m, cache_write_1h; an openai
    route's cache_write), then the prices of a long request (long_context)."""
    parts = [f"input {_usd(row['input'])}"]
    if row.get("cached_input") is not None:
        parts.append(f"cached input {_usd(row['cached_input'])}")
    parts.append(f"output {_usd(row['output'])}")
    text = ", ".join(parts) + " per million tokens"
    writes = [f"{_usd(row[k])} ({label})" for k, label in (("cache_write_5m", "5-minute"), ("cache_write_1h", "1-hour"))
              if row.get(k) is not None]
    if row.get("cache_write") is not None:
        writes = [_usd(row["cache_write"])]
    text += ", cache writes " + " / ".join(writes) if writes else ""
    if (long := row.get("long_context")) is not None:
        text += f"; for a request of more than {int(long['above']):,} input tokens, {price_text(long)}"
    return text


# ------------------------------------------------------------ data artifacts

def _var_part(s: str) -> str:
    return s.upper().replace("-", "_")


def data_var(env: str, name: str) -> str:
    """The driver-side variable holding a data artifact's host directory: RGYM_DATA_<ENV>_<NAME>, upper
    case with `-` as `_` (RGYM_DATA_NEWSWIRE_INDEX). Read from the driver's environment or .env."""
    return f"RGYM_DATA_{_var_part(env)}_{_var_part(name)}"


def data_mount_var(name: str) -> str:
    """The container-side variable holding the artifact's mount: RGYM_DATA_<NAME> (the environment module
    needs no path constant)."""
    return f"RGYM_DATA_{_var_part(name)}"


def data_days_var(name: str) -> str:
    """The container-side variable, beside data_mount_var's, that holds the days a run gives the entry:
    RGYM_DATA_<NAME>_DAYS, a JSON object {<part>: {"first": "YYYY-MM-DD", "last": "YYYY-MM-DD"}} with both days
    included and only the parts that are on. It is not set when the entry is given whole. An env.yaml may not name
    an entry `<x>_days` or `<x>-days` beside an entry `<x>`, whose days variable that name would be."""
    return f"{data_mount_var(name)}_DAYS"


# ----------------------------------------------------------------- run file

def run_file_payload(exp: Experiment) -> dict | None:
    """The JSON the driver writes at the world's `agent.run_file` (its own seed tree, runs/<episode>/
    seed-run/), or None when the world declares none. The agent's id, the window (RFC 3339 UTC, `Z`, whole
    seconds; null when the clock has none, as `start` in real mode without clock.start), then each config key's
    value from its environment's effective config, as is. Neither the mode nor the episode id: the agent container
    is the same in both modes but for time values and the world's bytes, and twins differ in their ids."""
    rf = exp.world.agent.run_file
    if rf is None:
        return None

    def iso(dt: datetime | None) -> str | None:
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if dt is not None else None
    out: dict[str, Any] = {"agent": exp.agent.id,
                           "window": {"start": iso(exp.clock.start), "end": iso(exp.clock.end)}}
    for key, target in rf.config:
        out[key] = json.loads(json.dumps(_config_at(exp.world.environments, target)))    # a copy, never the spec
    return out


# ---------------------------------------------------------------- clock env

_PRESET_RATES = {"skip-idle": ((1, 1), (1, 1)), "instant-model-call": ((1, 1), CREEP), "frozen": (CREEP, CREEP)}


def clock_rates(clock: Clock) -> tuple[tuple[int, int], tuple[int, int]]:
    """(rate_tools, rate_model) per preset, in simulated seconds per wall second [num, den]:
        skip-idle             1 and 1: programs and model calls both take their real duration
        instant-model-call    1 and CREEP: a model call takes almost no time
        frozen                CREEP and CREEP
        scaled                k and k
    An explicit clock.rate_tools / clock.rate_model replaces the preset's."""
    if clock.preset == "scaled":
        if clock.k is None:
            raise ManifestError("clock.k: is required when preset is scaled")
        tools = model = clock.k
    elif clock.preset in _PRESET_RATES:
        tools, model = _PRESET_RATES[clock.preset]
    else:
        raise ManifestError(f"clock.preset: {clock.preset!r} is not one of {' | '.join(PRESETS)}")
    return clock.rate_tools or tools, clock.rate_model or model


def clock_env(exp: Experiment) -> dict[str, str]:
    """The clock service's environment, in a fixed order."""
    env = {"RGYM_MODE": exp.mode}
    if exp.mode == "sim" and exp.clock.start is not None:
        env["RGYM_START"] = format_time(exp.clock.start)
    if exp.clock.end is not None:
        env["RGYM_END"] = format_time(exp.clock.end)
    clock = exp.clock
    if exp.mode == "real" and clock.preset == "scaled" and clock.k is None:
        # the preset is ignored in real (the clock service runs at wall speed whatever rates it is handed):
        # render a pair that needs no k
        clock = replace(clock, preset="instant-model-call")
    tools, model = clock_rates(clock)
    env["RGYM_RATE_TOOLS_NUM"], env["RGYM_RATE_TOOLS_DEN"] = str(tools[0]), str(tools[1])
    env["RGYM_RATE_MODEL_NUM"], env["RGYM_RATE_MODEL_DEN"] = str(model[0]), str(model[1])
    env["RGYM_SHORT_WAIT_MS"] = str(exp.clock.short_wait_ms)
    if exp.clock.coalesce_short_ms:                # absent when off, so the other runs' environments are unchanged
        env["RGYM_COALESCE_SHORT_MS"] = str(exp.clock.coalesce_short_ms)
    # the clock proxies the environments' /rgym/health and /rgym/snapshot
    env["RGYM_ENVS"] = json.dumps({x.name: f"http://{x.name}:{SERVICE_PORT}" for x in exp.world.environments},
                                separators=(",", ":"))
    return env


# ------------------------------------------------------------------ subnets

def agent_subnet(x: int) -> str:
    return f"10.88.{x}.0/28"


def world_subnet(x: int) -> str:
    return f"10.89.{x}.0/26"


def world_dynamic_range(x: int) -> str:
    return f"10.89.{x}.48/28"


def egress_subnet(x: int) -> str:
    return f"10.90.{x}.0/29"


def ctl_subnet(x: int) -> str:
    return f"10.91.{x}.0/29"


def episode_subnets(x: int) -> tuple[str, str, str, str]:
    """The four subnets of the episode with index `x` (the agent's, worldnet /26, egress, control)."""
    return agent_subnet(x), world_subnet(x), egress_subnet(x), ctl_subnet(x)


def gate_agent_ip(x: int) -> str:
    return f"10.88.{x}.2"


def gate_world_ip(x: int) -> str:
    return f"10.89.{x}.2"


def member_ips(world: World, x: int) -> dict[str, str]:
    """Static worldnet addresses from .16 upward: environments, then services."""
    return {name: f"10.89.{x}.{FIRST_STATIC + i}" for i, name in enumerate(world.members)}


def free_subnet_xs(existing: Iterable[str], start: int = 0) -> list[int]:
    """Every X in start..255 none of whose four subnets (`episode_subnets`)
    overlaps a subnet in `existing` (CIDR strings of the Docker networks
    that exist; non-IPv4 and unparsable entries are ignored), ascending."""
    nets = []
    for s in existing:
        try:
            n = ipaddress.ip_network(s, strict=False)
        except ValueError:
            continue
        if n.version == 4:
            nets.append(n)
    out = []
    for x in range(max(start, 0), 256):
        mine = [ipaddress.ip_network(c) for c in episode_subnets(x)]
        if not any(a.overlaps(n) for a in mine for n in nets):
            out.append(x)
    return out


def pick_subnet_x(existing: Iterable[str], start: int = 0, choose=None) -> int:
    """An X in start..255 whose four subnets are free: the smallest, or
    `choose(free)` when given (`up()` retries with a random one so that
    episodes started together do not all move to the same X)."""
    free = free_subnet_xs(existing, start)
    if not free:
        raise ManifestError("no free 10.88.X.0/28 + 10.89.X.0/26 + 10.90.X.0/29 + 10.91.X.0/29 set: every X in "
                            f"{max(start, 0)}..255 overlaps an existing Docker network")
    return free[0] if choose is None else choose(free)


# ----------------------------------------------------------- YAML emission

_RE_PLAIN = re.compile(r"^[A-Za-z0-9_/][A-Za-z0-9_./-]*$")
_RE_PLAIN_BLOCK = re.compile(r"^[A-Za-z0-9_/][A-Za-z0-9_./:@-]*$")
_ESCAPE = {'"': '\\"', "\\": "\\\\", "\n": "\\n", "\r": "\\r", "\t": "\\t"}
_YAML_WORDS = ("y", "n", "yes", "no", "on", "off", "true", "false", "null", "~")


def yaml_quote(s: str) -> str:
    """A YAML double-quoted scalar (one line, every non-printable escaped)."""
    out = []
    for ch in s:
        o = ord(ch)
        if ch in _ESCAPE:
            out.append(_ESCAPE[ch])
        elif o < 0x20 or 0x7f <= o <= 0xa0 or o in (0x2028, 0x2029, 0xfeff) or 0xd800 <= o <= 0xdfff:
            out.append(f"\\x{o:02x}" if o <= 0xff else f"\\u{o:04x}")
        elif o > 0xffff:
            out.append(f"\\U{o:08x}")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def _numeric(s: str) -> bool:
    for conv in (float, lambda t: int(t, 0)):
        try:
            conv(s)
            return True
        except ValueError:
            pass
    return s[:1].isdigit() and not any(c.isalpha() for c in s) and s.count(".") < 2


def yaml_str(s: str, block: bool = False) -> str:
    """A string scalar: plain when YAML 1.1 and 1.2 readers both give the
    same string back, double-quoted otherwise. `block=True` (a value on its
    own `key: value` line) also allows `:` and `@` inside a plain scalar."""
    if (_RE_PLAIN_BLOCK if block else _RE_PLAIN).match(s) and s[-1] not in "-.:" \
            and s.lower() not in _YAML_WORDS and not _numeric(s):
        try:
            if yaml.safe_load(s) == s:
                return s
        except yaml.YAMLError:
            pass
    return yaml_quote(s)


def yaml_flow(v: Any) -> str:
    """Flow-style YAML for scalars, lists and mappings (the style of the rendered gate.yaml)."""
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        s = repr(v)
        if "e" in s and "." not in s:               # YAML 1.1 floats need the dot
            mant, exp = s.split("e")
            s = f"{mant}.0e{exp}"
        return s
    if isinstance(v, str):
        return yaml_str(v)
    if isinstance(v, Mapping):
        return "{" + ", ".join(f"{yaml_str(str(k))}: {yaml_flow(x)}" for k, x in v.items()) + "}"
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(yaml_flow(x) for x in v) + "]"
    raise TypeError(f"cannot render {type(v).__name__} as YAML")


# ------------------------------------------------------------- gate.yaml

def gate_key_envs(gate: Any) -> tuple[str, ...]:
    """The key variables a rendered gate.yaml names (`gate`: the file as parsed), in Experiment.key_envs' order:
    each model route's `key_env` and further key headers, then the environments' credentials. This is how a
    run directory says which variables its gate needs, whatever they are called."""
    if not isinstance(gate, Mapping):
        return ()
    seen: list[str] = []
    for r in gate.get("routes") or ():
        if isinstance(r, Mapping):
            for k in [r.get("key_env"), *(h.get("key_env") for h in r.get("key_headers") or ()
                                          if isinstance(h, Mapping))]:
                if isinstance(k, str) and k and k not in seen:
                    seen.append(k)
    for x in gate.get("environments") or ():
        if isinstance(x, Mapping):
            for c in x.get("credentials") or ():
                k = c.get("key_env") if isinstance(c, Mapping) else None
                if isinstance(k, str) and k and k not in seen:
                    seen.append(k)
    return tuple(seen)


def render_gate_yaml(exp: Experiment, x: int) -> str:
    """gate.yaml version 2: model routes with the CLI profile's
    contributions, and the effective environments with their write
    signatures. The returned text is both runs/<episode>/gate.yaml and (with
    `$` escaped) the `gate_yaml` inline config."""
    w = exp.world
    tool_types, resp_headers = profiles.gate_contributions(exp.agent.profile)
    gw = gate_world_ip(x)
    lines = [
        "version: 2",
        f"episode: {yaml_str(exp.episode)}",
        f"agent: {yaml_str(exp.agent.id)}",
        f"mode: {exp.mode}",
        f"listen: {{agent_ip: {gate_agent_ip(x)}, agent_ports: {yaml_flow(AGENT_PORTS)}, control_ip: {gw}, "
        f"control_port: 7001, world_ip: {gw}, egress_port: {EGRESS_PORT}}}",
        f"dns: {{answer_ipv4: {gate_agent_ip(x)}, ttl: 60, "
        f"resolve_unclaimed: {'true' if exp.mode == 'real' else 'false'}}}",
        "page: /run/vtime/now",
        f"clock_url: {CLOCK_URL}",
        f"detector_url: {DETECTOR_URL}",
        "trust_dir: /run/trust",
        "ca_dir: /var/lib/rgym/ca",
        "leaf_dir: /run/rgym/leaf",
        "ledger_dir: /var/lib/rgym/ledger",
        f"default_server_header: {yaml_str(w.default_server_header)}",
        "limits:",
    ]
    lines += [f"  {k}: {v}" for k, v in GATE_LIMITS]
    lines.append("routes:" if w.routes else "routes: []")
    for r in w.routes:
        l = r.llm
        lines += [
            f"  - id: {yaml_str(r.id)}",
            f"    hosts: {yaml_flow(r.hosts)}",
            f"    server_header: {yaml_str(r.server_header)}",
            f"    store_bodies: {r.store_bodies}",
            "    kind: llm",
            f"    target: {yaml_quote(l.target)}",
            f"    key_env: {l.key_env or 'null'}",
        ]
        if l.target_path or l.strip_prefix or l.key_headers:      # absent unless set
            lines += [
                f"    target_path: {yaml_quote(l.target_path)}",
                f"    strip_prefix: {yaml_quote(l.strip_prefix)}",
                f"    key_headers: {yaml_flow(l.key_headers)}",
            ]
        if l.api != "openai" or l.key_scheme != "bearer":         # an anthropic route; absent otherwise
            lines += [f"    api: {l.api}", f"    key_scheme: {l.key_scheme}"]
        lines += [
            f"    budget_usd: {yaml_flow(l.budget_usd)}",
            f"    budget_usd_per_day: {yaml_flow(l.budget_usd_per_day)}",
            f"    allow: {yaml_flow(l.allow)}",
            f"    tool_types: {yaml_flow(l.tool_types)}",
            f"    profile_tool_types: {yaml_flow(tool_types)}",
            f"    profile_resp_headers: {yaml_flow(resp_headers)}",
            f"    service_tiers: {yaml_flow(l.service_tiers)}",
            f"    unpriced: {l.unpriced}",
            f"    prices: {yaml_flow(l.prices)}",
        ]
    ips = member_ips(w, x)
    lines.append("environments:" if w.environments else "environments: []")
    for env in w.environments:
        lines += [
            f"  - name: {yaml_str(env.name)}",
            f"    target: {yaml_quote(f'http://{env.name}:{SERVICE_PORT}')}",
            f"    ip: {ips[env.name]}",
            f"    claims: {yaml_flow(env.claims)}",
            f"    default: {yaml_flow(env.default)}",
            f"    sources: {yaml_flow(env.sources)}",
            f"    server_header: {yaml_str(env.server_header)}",
            f"    store_bodies: {env.store_bodies}",
            f"    world_frames: {env.world_frames}",
            f"    policy: {env.policy}",
            f"    signatures: {yaml_flow(env.signatures)}",          # every kind, env.yaml order: indices match the runtime's rule ids
            f"    credentials: {yaml_flow(env.credentials)}",
            f"    budget_usd: {yaml_flow(env.budget_usd)}",
        ]
    return "\n".join(lines) + "\n"
