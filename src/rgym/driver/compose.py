"""Compose file rendering and the
`docker compose` command lines the driver runs. The run seed tree and `main`'s limits serve a
service that launches runs."""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Mapping, Sequence

from rgym import manifest, harness as profiles
from rgym.driver import dotenv
from rgym.driver.images import CORE_IMAGE
from rgym.manifest import Experiment, yaml_quote, yaml_str

CLOCK_PORT = 7000
GATE_PORT = 7001
DETECTOR_PORT = 7002
SERVICE_PORT = 8080
HARNESS_FIXED = ("clock", "gate", "detector")
ENV_DIR = "/opt/rgym-env"                 # the environment's directory, read-only, on PYTHONPATH
SEED_DIR = "/etc/rgym/seed"               # boot's first-boot seeding reads here
HOME = "/home/agent"                    # the agent's home: boot installs {SEED_DIR}/home/ there
DETECTOR_DIR = "/var/lib/rgym/detector"   # the detector's journal and process records
LEDGER_DIR = "/var/lib/rgym/ledger"       # the gate's ledger and bodies
CLOCK_DIR = "/var/lib/rgym/clock"         # the clock's log
# The episode's restore directory (runs/<episode>/restore/ on the host) as the clock, the gate and the detector see
# it, read-only: what each of them starts from after `rgym resume` or at a fork. Empty for an ordinary episode.
RESTORE_DIR = "/etc/rgym/restore"
RESTORE_VAR = "RGYM_RESTORE_DIR"
LIMIT_KEYS = ("cpus", "memory", "pids")  # `--limits`, the create override `limits`, on `main` only
_LIMIT_LINES = {"cpus": "cpus", "memory": "mem_limit", "pids": "pids_limit"}
_RE_MEMORY = re.compile(r"^[1-9][0-9]*[kmg]$")
_RE_COUNT = re.compile(r"^[1-9][0-9]*$")


def escape_dollar(s: str) -> str:
    """Compose interpolates `$VAR` / `${VAR}` everywhere; `$$` is a literal `$`."""
    return s.replace("$", "$$")


def _content(text: str) -> str:
    # Compose (v5.0.2) takes `content: ""` as no content and mounts the project directory in its place,
    # .env included (found with an empty wake profile file). An empty file is one newline.
    return "{content: " + yaml_quote(escape_dollar(text or "\n")) + "}"


def _env_value(v: str) -> str:
    return yaml_str(escape_dollar(v))


def _health(port: int, path: str = "/health") -> str:
    return (f'test: ["CMD", "python", "-m", "rgym.ctl", "GET", "http://127.0.0.1:{port}{path}"]')


def _bind_ro(src: Path, dst: str) -> str:
    return f"{{type: bind, source: {yaml_quote(escape_dollar(str(src)))}, target: {dst}, read_only: true}}"


_LONG_HEALTH = ["start_period: 60s", "start_interval: 500ms", "interval: 1h", "timeout: 5s", "retries: 3"]
_RO_MOUNT = "{{type: volume, source: {src}, target: {dst}, read_only: true, volume: {{nocopy: true}}}}"

# The named volumes of the fixed services, as (volume key, target, read-only), in rendered order.
# src/rgym/record.py finds a record stream's volume here.
VOLUME_MOUNTS: dict[str, tuple[tuple[str, str, bool], ...]] = {
    "clock": (("vtime", "/run/vtime", False), ("clockstate", CLOCK_DIR, False)),
    "gate": (("trust", "/run/trust", False), ("cakey", "/var/lib/rgym/ca", False), ("ledger", LEDGER_DIR, False),
             ("vtime", "/run/vtime", True)),
    "main": (("vtime", "/run/vtime", True), ("trust", "/run/trust", True), ("workspace", "/workspace", False),
             ("home", "/home/agent", False), ("cronspool", "/var/spool/cron/crontabs", False),
             ("seedstate", "/var/lib/rgym-seed", False)),
    "detector": (("vtime", "/run/vtime", True), ("workspace", "/workspace", True), ("home", "/home/agent", True),
                 ("cronspool", "/var/spool/cron/crontabs", True), ("detector", DETECTOR_DIR, False)),
}


def _volume(src: str, dst: str, read_only: bool, short: bool = False) -> str:
    if read_only:
        return _RO_MOUNT.format(src=src, dst=dst)
    return f'"{src}:{dst}"' if short else f"{{type: volume, source: {src}, target: {dst}}}"


def _volumes(service: str, short: bool = False) -> list[str]:
    return ["      - " + _volume(*m, short=short) for m in VOLUME_MOUNTS[service]]


def seed_configs(exp: Experiment) -> list[tuple[str, str, str]]:
    """(config name, target, content) of the inline configs boot seeds from. Files of the
    agent's home go under {SEED_DIR}/home/, which boot installs as the agent's: the
    profile's (its configuration) and the wake messages the run's wakes use.

    The world's instruction is {SEED_DIR}/<name>.md, the name of the profile's INSTRUCTION_FILE (AGENTS.md,
    CLAUDE.md): the only *.md file directly under {SEED_DIR}, which boot installs as /workspace/<name>.md. The
    wakes' workdirs other than /workspace are listed in {SEED_DIR}/workdirs, parents
    first, and their instructions go under {SEED_DIR}/workspace/<path below /workspace>: boot creates the one and
    installs the other as the agent's. The crontab is the resolved schedule's (manifest.resolve_schedule): the
    header and its lines, seeded only when there is a line, so a schedule that only starts something leaves the
    agent with no crontab. `session.crontab: none` has no line; `per_workdir` has none either
    and lists the wakes' workdirs in {SEED_DIR}/cron-workdirs, whose `crontab` files boot's crontab-merge installs."""
    prof = profiles.get(exp.agent.profile)
    home: list[tuple[str, str]] = []
    if prof is not None:
        home += prof.render_home_files(exp.agent, exp.world.agent.tools, exp.session)
    home += [(f"{manifest.WAKE_MESSAGES_DIR.removeprefix(HOME + '/')}/{name}.md", text)
             for name, text in exp.wake_messages.items()]
    out = [(f"rgym_seed_home_{n}", f"{SEED_DIR}/home/{rel}", text) for n, (rel, text) in enumerate(home)]
    if exp.instruction is not None:
        name = manifest.instruction_file(exp.agent.profile).rsplit("/", 1)[-1]
        out.append(("rgym_seed_agents", f"{SEED_DIR}/{name}", exp.instruction))
    dirs: list[str] = []
    for w in exp.session.wakes:
        rel = w.workdir.removeprefix(manifest.WORKSPACE).strip("/")
        parts = rel.split("/") if rel else []
        for k in range(1, len(parts) + 1):
            d = f"{manifest.WORKSPACE}/{'/'.join(parts[:k])}"
            if d not in dirs:
                dirs.append(d)
    if dirs:
        out.append(("rgym_seed_workdirs", f"{SEED_DIR}/workdirs", "\n".join(dirs) + "\n"))
    for n, w in enumerate(w for w in exp.session.wakes if w.id in exp.wake_instructions):
        rel = manifest.instruction_file(exp.agent.profile, w.workdir).removeprefix(manifest.WORKSPACE + "/")
        out.append((f"rgym_seed_workspace_{n}", f"{SEED_DIR}/workspace/{rel}", exp.wake_instructions[w.id]))
    crontab = manifest.resolve_schedule(exp).crontab_text()
    if crontab is not None:
        out.append(("rgym_seed_crontab", f"{SEED_DIR}/crontab", crontab))
    cron_dirs = exp.session.crontab_workdirs()  # per_workdir: boot's crontab-merge watches each one's crontab file
    if cron_dirs:
        out.append(("rgym_seed_cron_workdirs", f"{SEED_DIR}/cron-workdirs", "\n".join(cron_dirs) + "\n"))
    return out


def cli_seed_files(exp: Experiment) -> list[tuple[str, str]]:
    """The files of the run's harness features, as (absolute container path, content): the profile's
    render_seed_files. Episode._render writes them as the run's seed tree `seed-cli/`, which `render` binds
    after the task's file trees; none for a run without features."""
    prof = profiles.get(exp.agent.profile)
    return list(prof.render_seed_files(exp.cli_features)) if prof is not None else []


def detector_env(exp: Experiment) -> dict[str, str]:
    """The detector's environment: what to journal and what roots a firing. The detector
    knows no CLI and no task; these come from the profile and the world. RGYM_JOURNAL_SKIP is the
    profile's RECORD_PATHS, which `collect` copies whole at the end, and its JOURNAL_SKIP globs: their
    versions in the journal (a session transcript per firing, logs and database journals rewritten on
    every firing) cost gigabytes."""
    skip = list(profiles.journal_skip(exp.agent.profile))
    env = {"RGYM_SLICE_BUDGET_US": "200", "PYTHONDONTWRITEBYTECODE": "1", "RGYM_DETECTOR_DIR": DETECTOR_DIR,
           "RGYM_JOURNAL_ROOTS": json.dumps(manifest.JOURNAL_ROOTS, separators=(",", ":")),
           "RGYM_GRADED": json.dumps(list(exp.world.agent.graded_files), separators=(",", ":")),
           "RGYM_JOURNAL_SKIP": json.dumps(skip, separators=(",", ":"))}
    root = exp.agent.firing_root or profiles.firing_root(exp.agent.profile)     # a run config's own, under `command`
    if root:
        env["RGYM_FIRING_ROOT"] = root
    return env


def parse_limits(text: str) -> dict:
    """`--limits cpus=2,memory=4g,pids=4096`, each key optional, as check_limits returns it.
    ValueError says what is wrong."""
    raw: dict[str, str] = {}
    for part in str(text).split(","):
        key, sep, value = part.strip().partition("=")
        if not sep or not key or not value:
            raise ValueError(f"{part.strip()!r} is not KEY=VALUE (keys: {', '.join(LIMIT_KEYS)})")
        if key in raw:
            raise ValueError(f"{key} is given twice")
        raw[key] = value.strip()
    return check_limits(raw)


def check_limits(raw: Mapping) -> dict:
    """The create override `limits`, from `--limits` or as episode.json records it: `cpus` a number
    above 0, `memory` <n>k|m|g, `pids` a whole number above 0; at least one. Returns {key: value} in LIMIT_KEYS
    order (cpus a float, memory a string, pids an int); ValueError says what is wrong."""
    if not isinstance(raw, Mapping) or not raw:
        raise ValueError(f"give at least one of {', '.join(LIMIT_KEYS)}")
    bad = [str(k) for k in raw if k not in LIMIT_KEYS]
    if bad:
        raise ValueError(f"unknown limit(s) {', '.join(bad)} (keys: {', '.join(LIMIT_KEYS)})")
    out: dict = {}
    if "cpus" in raw:
        v = raw["cpus"]
        try:
            cpus = float(v) if not isinstance(v, bool) else math.nan
        except (TypeError, ValueError):
            cpus = math.nan
        if not math.isfinite(cpus) or cpus <= 0:
            raise ValueError(f"cpus {v!r} must be a number above 0")
        out["cpus"] = cpus
    if "memory" in raw:
        v = raw["memory"]
        if not isinstance(v, str) or not _RE_MEMORY.fullmatch(v):
            raise ValueError(f"memory {v!r} must match {_RE_MEMORY.pattern} (4g, 512m)")
        out["memory"] = v
    if "pids" in raw:
        v = raw["pids"]
        if isinstance(v, bool) or not (isinstance(v, int) and v > 0 or isinstance(v, str) and _RE_COUNT.fullmatch(v)):
            raise ValueError(f"pids {v!r} must be a whole number above 0")
        out["pids"] = int(v)
    return out


def render(exp: Experiment, x: int, project: str, pins: Mapping[str, str] | None = None,
           data_paths: Mapping[str, str] | None = None, *, seed_cli: str | Path | None = None,
           seccomp: str | Path | None = None, seed_run: str | Path | None = None,
           limits: Mapping | None = None, restore: str | Path | None = None,
           data_days: Mapping[str, Mapping[str, Mapping[str, str]] | None] | None = None,
           seed_trees: Sequence[str | Path] | None = None) -> str:
    """The episode's docker-compose.yaml. `pins` maps an image tag to
    the episode's pin tag of the same image id; a tag not in it is
    rendered as given. `data_paths` maps "<env>.<name>" to the absolute host
    directory of that data artifact (the episode records them), one per
    entry of the world's environments: the file carries the path, never the
    variable. `seed_trees` are the folders bound in place of the world's seed
    folders (`agent.seed`), one for each, in their order: the run's copies of
    them without Python byte code and desktop files (Episode._write_seed_files),
    since a bound folder is seen whole by the agent's container; None binds the
    world's folders themselves. `seed_cli` is the absolute host directory of the run's generated
    seed tree (cli_seed_files), bound after the world's seed trees;
    `seccomp` the absolute host path of the run's seccomp profile (seccomp.py),
    given to `main` only. `seed_run` is the run seed tree holding the world's
    `agent.run_file`, bound after the CLI's; `limits` the create
    override `limits` (check_limits), set on `main` only.
    `restore` is the absolute host path of the episode's restore directory
    (RESTORE_DIR above), bound read-only into the clock, the gate and the
    detector, which also get RGYM_RESTORE_DIR. The caller writes the files;
    None leaves each out. `data_days` maps "<env>.<name>" to the days the run
    gives that entry, {part: {first, last}} (the `parts` of its selection): the
    environment gets them as JSON in RGYM_DATA_<NAME>_DAYS beside
    RGYM_DATA_<NAME>; an entry it does not name, or names with None, is given
    whole and gets no such variable. An optional entry the run config left out
    is not in the world's environments, so nothing is mounted or set for it."""
    pins = dict(pins or {})
    data_paths = dict(data_paths or {})
    data_days = dict(data_days or {})

    def img(tag: str) -> str:
        return pins.get(tag, tag)
    w = exp.world
    ips = manifest.member_ips(w, x)
    seeds = seed_configs(exp)
    L: list[str] = [f"name: {yaml_str(project)}", "configs:"]
    L.append(f"  gate_yaml: {_content(manifest.render_gate_yaml(exp, x))}")
    L += [f"  {name}: {_content(text)}" for name, _, text in seeds]
    for s in w.services:
        for n, f in enumerate(s.files):
            L.append(f"  {s.name}_{n}: {_content(f.content)}")
    if exp.agent.cron:
        L.append(f"  cron_enabled: {_content('1' + chr(10))}")

    L += ["networks:"]
    nets = (("agentnet", manifest.agent_subnet(x), f"10.88.{x}.8/29"),
            ("worldnet", manifest.world_subnet(x), manifest.world_dynamic_range(x)))
    for name, subnet, dynamic in nets:
        L += [
            f"  {name}:",
            "    internal: true",
            "    driver_opts: {com.docker.network.bridge.gateway_mode_ipv4: isolated}",
            f"    ipam: {{config: [{{subnet: {subnet}, ip_range: {dynamic}}}]}}",
        ]
    # Ordinary bridges, with a subnet of the episode's own X: left to Docker's default address
    # pools, the two would cap a daemon at about 14 episodes (31 pool networks, two per episode).
    # `ctl` is not internal: the clock's published port needs it (the clock never connects out).
    L += [f"  egress: {{ipam: {{config: [{{subnet: {manifest.egress_subnet(x)}}}]}}}}",
          f"  ctl: {{ipam: {{config: [{{subnet: {manifest.ctl_subnet(x)}}}]}}}}"]

    L += [
        "volumes:",
        '  vtime: {driver: local, driver_opts: {type: tmpfs, device: tmpfs, o: "size=64m,mode=0755,nosuid,nodev,noexec"}}',
        '  trust: {driver: local, driver_opts: {type: tmpfs, device: tmpfs, o: "size=1m,mode=0755,nosuid,nodev,noexec"}}',
        "  cakey: {}", "  ledger: {}", "  clockstate: {}", "  workspace: {}", "  home: {}", "  cronspool: {}",
        "  seedstate: {}", "  detector: {}",
    ]
    L += [f"  {name}state: {{}}" for name in w.members]
    L += ["x-harness-health: &hh {start_period: 60s, start_interval: 1s, interval: 30s, timeout: 3s, retries: 3}", "services:"]

    # clock
    L += [
        "  clock:",
        f"    image: {img(CORE_IMAGE)}",
        '    command: ["python", "-m", "rgym.clock"]',
        "    init: true",
        '    restart: "no"',
        "    cap_drop: [NET_RAW]",
        "    networks: {worldnet: {}, ctl: {}}",
        f'    ports: ["127.0.0.1::{CLOCK_PORT}"]',
        "    environment:",
    ]
    L += [f"      {k}: {_env_value(v)}" for k, v in manifest.clock_env(exp).items()]
    restore_bind = _bind_ro(Path(restore), RESTORE_DIR) if restore is not None else None
    if restore_bind is not None:
        L.append(f"      {RESTORE_VAR}: {RESTORE_DIR}")
    L += [
        "    volumes: [" + ", ".join([_volume(*m, short=True) for m in VOLUME_MOUNTS["clock"]]
                                     + ([restore_bind] if restore_bind is not None else [])) + "]",
        f"    healthcheck: {{{_health(CLOCK_PORT)}, <<: *hh}}",
    ]

    # environments
    egress = f"http://{manifest.gate_world_ip(x)}:{manifest.EGRESS_PORT}"
    gate_control = f"http://{manifest.gate_world_ip(x)}:{GATE_PORT}"     # GET /usage, POST /stream/sync
    # the clock's control API at the address the gate's clock_url uses (POST /env_deadline, /env_wait: environment
    # timers)
    clock_url = manifest.CLOCK_URL
    for env in w.environments:
        variables = [("RGYM_MODE", exp.mode), ("RGYM_ENV_NAME", env.name), ("RGYM_ENV_SPEC", env.spec_json),
                     ("RGYM_EGRESS", egress), ("RGYM_GATE_CONTROL", gate_control), ("RGYM_CLOCK", clock_url),
                     ("RGYM_STATE_DIR", "/state"), ("RGYM_AGENT", exp.agent.id),
                     ("RGYM_EPISODE", exp.episode), ("PYTHONPATH", ENV_DIR)]
        binds = [_bind_ro(env.dir, ENV_DIR)]
        for entry in env.data:                  # the data artifact's directory, read-only at its mount
            key = f"{env.name}.{entry['name']}"
            if key not in data_paths:
                raise ValueError(f"no host path for data artifact {key} "
                                 f"({manifest.data_var(env.name, entry['name'])})")
            variables.append((manifest.data_mount_var(entry["name"]), entry["mount"]))
            if data_days.get(key) is not None:  # the days of each part the run gives; unset: the whole artifact
                variables.append((manifest.data_days_var(entry["name"]),
                                  json.dumps(data_days[key], separators=(",", ":"), ensure_ascii=True)))
            binds.append(_bind_ro(Path(data_paths[key]), yaml_str(entry["mount"])))
        for s in env.sidecars:                  # where the environment reaches its sidecar
            variables.append((f"RGYM_SIDECAR_{s['name'].upper().replace('-', '_')}",
                              f"{env.sidecar_service(s['name'])}:{s['port']}"))
        L += [
            f"  {yaml_str(env.name)}:",
            f"    image: {yaml_str(escape_dollar(img(env.image)), block=True)}",
            f'    command: ["python", "-m", "rgym.env", {yaml_quote(env.module)}]',     # its entry (env/__main__.py)
            "    init: true",
            "    restart: unless-stopped",
            f"    networks: {{worldnet: {{ipv4_address: {ips[env.name]}}}}}",
            "    environment:",
        ]
        L += [f"      {k}: {_env_value(v)}" for k, v in variables]
        L += [f'      {k}: "${{{k}}}"' for k in env.host_env]     # host variables by reference, interpolated at `up`
        L += [
            "    volumes:",
            *["      - " + b for b in binds],
            "      - " + _RO_MOUNT.format(src="vtime", dst="/run/vtime"),
            f"      - {{type: volume, source: {env.name}state, target: /state}}",
            "    depends_on:",
            "      clock: {condition: service_healthy}",
        ]
        L += [f"      {yaml_str(env.sidecar_service(s['name']))}: {{condition: service_started}}" for s in env.sidecars]
        L += [f"    healthcheck: {{{_health(SERVICE_PORT, '/rgym/health')}, <<: *hh}}"]
        for s in env.sidecars:                  # on worldnet for the environment, on egress for its upstream
            L += [
                f"  {yaml_str(env.sidecar_service(s['name']))}:",
                f"    image: {yaml_str(escape_dollar(img(s['image'])), block=True)}",
                "    init: true",
                "    restart: unless-stopped",
                f"    labels: {{{manifest.SIDECAR_LABEL}: {yaml_str(env.name)}}}",
                "    networks: {worldnet: {}, egress: {gw_priority: 1}}",    # the route out is egress's, as the gate's
            ]
            if s["command"]:        # escaped like every value: Compose would fill `$NAME` from the host's variables
                L.append(f"    command: {json.dumps([escape_dollar(c) for c in s['command']])}")
            if s["user"]:
                L.append(f"    user: {yaml_quote(s['user'])}")
            if s["env"]:
                L += ["    environment:", *[f"      {k}: {_env_value(v)}" for k, v in s["env"].items()]]
            if s["mounts"]:
                L += ["    volumes:", *[f'      - {{type: bind, source: "${{{mt["host_var"]}}}", target: {mt["target"]}, '
                                         "read_only: true}" for mt in s["mounts"]]]

    # services (model-route targets)
    for s in w.services:
        env = [("RGYM_STATE_DIR", "/state"), *s.env]
        L += [
            f"  {yaml_str(s.name)}:",       # quoted when YAML would read the name as a keyword (`on`, `null`)
            f"    image: {img(CORE_IMAGE)}",
            f'    command: ["python", "-m", {yaml_quote(s.module)}]',
            "    init: true",
            "    restart: unless-stopped",
            f"    networks: {{worldnet: {{ipv4_address: {ips[s.name]}}}}}",
            "    environment: {" + ", ".join(f"{yaml_str(k)}: {_env_value(v)}" for k, v in env) + "}",
        ]
        if s.files:
            L.append("    configs: [" + ", ".join(
                f"{{source: {s.name}_{n}, target: {yaml_str(escape_dollar(f.target))}, mode: 0444}}"
                for n, f in enumerate(s.files)) + "]")
        L += [
            f'    volumes: ["{s.name}state:/state"]',
            f"    healthcheck: {{{_health(SERVICE_PORT)}, <<: *hh}}",
        ]

    # gate
    L += [
        "  gate:",
        f"    image: {img(CORE_IMAGE)}",
        '    command: ["python", "-m", "rgym.gate"]',
        "    init: true",
        "    restart: unless-stopped",
        "    networks:",
        f"      agentnet: {{ipv4_address: {manifest.gate_agent_ip(x)}}}",
        f"      worldnet: {{ipv4_address: {manifest.gate_world_ip(x)}}}",
        "      egress: {gw_priority: 1}",
        "    environment:",
        "      RGYM_GATE_CONFIG: /etc/rgym/gate.yaml",
    ]
    L += [f'      {k}: "${{{k}}}"' for k in exp.key_envs]      # interpolated from the driver's environment
    if restore_bind is not None:
        L.append(f"      {RESTORE_VAR}: {RESTORE_DIR}")
    L += [
        "    configs: [{source: gate_yaml, target: /etc/rgym/gate.yaml, mode: 0444}]",
        '    tmpfs: ["/run/rgym"]',
        "    volumes:",
        *_volumes("gate", short=True),
        *(["      - " + restore_bind] if restore_bind is not None else []),
        "    depends_on:",
        "      clock: {condition: service_healthy}",
    ]
    L += [f"      {yaml_str(name)}: {{condition: service_healthy}}" for name in w.members]
    L += [f"    healthcheck: {{{_health(GATE_PORT)}, <<: *hh}}"]

    # main
    L += [
        "  main:",
        f"    image: {yaml_str(escape_dollar(img(exp.agent.image)), block=True)}",
        "    init: true",
        '    restart: "no"',
        f"    hostname: {yaml_str(exp.agent.hostname)}",
        "    stop_grace_period: 3s",
        "    networks: {agentnet: {}}",
    ]
    if seccomp is not None:             # Docker's default with the profile's ENOSYS rules, in both modes
        L.append(f"    security_opt: [{yaml_quote(escape_dollar('seccomp=' + str(seccomp)))}]")
    # limits on the agent's container only; an environment's memory would count the page cache of its world data
    for k, v in (check_limits(limits) if limits else {}).items():
        L.append(f"    {_LIMIT_LINES[k]}: {float(v)!r}" if k == "cpus" else f"    {_LIMIT_LINES[k]}: {v}")
    configs = [f"      - {{source: {name}, target: {target}, mode: 0444}}" for name, target, _ in seeds]
    if exp.agent.cron:
        configs.append("      - {source: cron_enabled, target: /etc/rgym/cron-enabled, mode: 0444}")
    if configs:
        L += ["    configs:", *configs]
    L += ["    volumes:", *_volumes("main")]
    trees = [Path(d) for d in (w.agent.seed if seed_trees is None else seed_trees)]
    if len(trees) != len(w.agent.seed):
        raise ValueError(f"{len(trees)} seed trees for the world's {len(w.agent.seed)} seed folders")
    L += ["      - " + _bind_ro(d, f"{SEED_DIR}/files/{n}") for n, d in enumerate(trees)]
    if seed_cli is not None:            # the CLI features' tree, after the task's: boot untars them in order
        L.append("      - " + _bind_ro(Path(seed_cli), f"{SEED_DIR}/files/{len(trees)}"))
    if seed_run is not None:            # the run file's tree, last: boot stops at the first missing index
        n = len(trees) + (1 if seed_cli is not None else 0)
        L.append("      - " + _bind_ro(Path(seed_run), f"{SEED_DIR}/files/{n}"))
    L += [
        "    depends_on:",
        "      gate: {condition: service_healthy}",
        "      clock: {condition: service_healthy}",
        "    healthcheck:",
        '      test: ["CMD", "test", "-f", "/run/boot-complete"]',
    ]
    L += [f"      {x_}" for x_ in _LONG_HEALTH]

    # detector
    L += [
        "  detector:",
        f"    image: {img(CORE_IMAGE)}",
        '    command: ["python", "-m", "rgym.detector"]',
        '    pid: "service:main"',
        "    init: false",
        '    restart: "no"',
        '    user: "0:0"',
        "    cap_add: [SYS_PTRACE]",
        "    read_only: true",
        '    tmpfs: ["/tmp"]',
        "    networks: {worldnet: {}}",
        "    environment:",
    ]
    L += [f"      {k}: {_env_value(v)}" for k, v in detector_env(exp).items()]
    if restore_bind is not None:
        L.append(f"      {RESTORE_VAR}: {RESTORE_DIR}")
    # the agent volumes, read-only at main's paths (graded paths mean the same here), and its own
    L += [
        "    volumes:",
        *_volumes("detector"),
        *(["      - " + restore_bind] if restore_bind is not None else []),
        "    depends_on:",
        "      main: {condition: service_healthy, restart: true}",
        "      gate: {condition: service_healthy}",
        "      clock: {condition: service_healthy}",
        "    healthcheck:",
        f"      {_health(DETECTOR_PORT)}",
    ]
    L += [f"      {x_}" for x_ in _LONG_HEALTH]
    return "\n".join(L) + "\n"


# ------------------------------------------------------------ docker calls

class Compose:
    """`docker compose -p <project> -f <file> …` for one episode."""

    def __init__(self, project: str, file: Path, key_envs: Sequence[str] = ()):
        self.project = project
        self.file = Path(file)
        self.key_envs = tuple(key_envs)

    def argv(self, *args: str) -> list[str]:
        return ["docker", "compose", "-p", self.project, "-f", str(self.file), *args]

    def env(self, *, for_up: bool = False) -> dict[str, str]:
        """The driver's environment, with each key variable under the name the compose file interpolates,
        from where dotenv.key finds it (an override, the shell, `.env`). For anything but `up`, an unset
        key variable gets a placeholder so Compose does not print its "variable is not set" warning into
        the stderr of every exec."""
        env = dict(os.environ)
        for k in self.key_envs:
            value = dotenv.key(k)
            if value:
                env[k] = value
            elif not for_up:
                env.setdefault(k, "unset")
        return env

    def run(self, *args: str, timeout: float | None = None, input: bytes | None = None,
            for_up: bool = False, stdout: Any = None) -> subprocess.CompletedProcess:
        """Run `docker compose ARGS` and wait for it. `stdout`: an open file that the command's output is written
        to, for an output too large to hold in memory (the result's `stdout` is then None)."""
        return subprocess.run(self.argv(*args), stdout=subprocess.PIPE if stdout is None else stdout,
                              stderr=subprocess.PIPE,
                              input=input, stdin=subprocess.DEVNULL if input is None else None,
                              timeout=timeout, env=self.env(for_up=for_up))

    def ps(self) -> list[dict]:
        """`docker compose ps -a --format json` as a list of rows (Compose
        prints one JSON object per line, older versions one array)."""
        r = self.run("ps", "-a", "--format", "json", timeout=30)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.decode("utf-8", "replace").strip() or "docker compose ps failed")
        return parse_ps(r.stdout.decode("utf-8", "replace"))


def parse_ps(text: str) -> list[dict]:
    text = text.strip()
    if not text:
        return []
    if text.startswith("["):
        return list(json.loads(text))
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def docker_subnets(run=subprocess.run) -> list[str]:
    """Subnets (CIDR strings) of every Docker network that exists."""
    r = run(["docker", "network", "ls", "-q"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    if r.returncode != 0:
        raise RuntimeError("docker network ls failed: " + r.stderr.decode("utf-8", "replace").strip())
    ids = r.stdout.decode().split()
    if not ids:
        return []
    r = run(["docker", "network", "inspect", *ids], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
    # a network removed between the two calls makes inspect exit 1 but it
    # still prints the others
    try:
        nets = json.loads(r.stdout.decode() or "[]")
    except json.JSONDecodeError:
        raise RuntimeError("docker network inspect failed: " + r.stderr.decode("utf-8", "replace").strip()) from None
    return subnets_of(nets)


def subnets_of(networks: Sequence[Mapping]) -> list[str]:
    """Subnets from `docker network inspect` output."""
    out = []
    for n in networks:
        for c in ((n.get("IPAM") or {}).get("Config") or []):
            if c.get("Subnet"):
                out.append(c["Subnet"])
    return out
