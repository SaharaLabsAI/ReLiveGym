"""A run's checks, one case per rule, on the time-smoke probe's run configs; preset -> rates; the subnet picker;
the environments of a task's world."""

import json
from pathlib import Path
from datetime import datetime, timedelta, timezone

import pytest
import yaml

from rgym import manifest
from rgym.manifest import ManifestError

SMOKE_TASK = Path(__file__).resolve().parents[3] / "tasks" / "probes" / "time-smoke"


def _set(d, path, value):
    *head, last = path.split(".")
    for k in head:
        d = d[int(k)] if isinstance(d, list) else d.setdefault(k, {})
    if isinstance(d, list):
        d[int(last)] = value
    else:
        d[last] = value


def _drop(d, path):
    *head, last = path.split(".")
    for k in head:
        d = d[int(k)] if isinstance(d, list) else d[k]
    del d[last]


def _errors(load, cfg, **kw):
    with pytest.raises(ManifestError) as e:
        load(cfg, **kw)
    return e.value.errors


# ---------------------------------------------------------------- valid

def test_the_smoke_configs_load_from_their_files():
    sim = manifest.load_run(SMOKE_TASK / "tests/configs/sim.yaml", env={})
    real = manifest.load_run(SMOKE_TASK / "tests/configs/real.yaml", env={})
    assert (sim.episode, sim.mode, real.episode, real.mode) == ("time-smoke", "sim", "time-smoke", "real")
    assert [x.name for x in sim.world.environments] == ["echo", "web"] and sim.world.default_env.name == "web"
    assert [s.name for s in sim.world.services] == ["mockllm"] and sim.agent.profile == "command"
    # the service's file and ./envs/echo are read against task.yaml
    f = sim.world.services[0].files[0]
    assert f.target == "/etc/rgym/script.json" and "sleep 3600" in f.content
    assert sim.world.environments[0].dir == SMOKE_TASK / "envs/echo"
    assert sim.key_envs == () and [r.id for r in sim.world.routes] == ["mock"]      # the mock provider takes no key
    assert (sim.clock.start, sim.clock.end) == (datetime(2026, 4, 1, 9, tzinfo=timezone.utc),
                                                datetime(2026, 4, 1, 12, tzinfo=timezone.utc))
    assert real.clock.start is None and real.clock.end is None
    assert yaml.safe_load(sim.source_text) == sim.run_config


def test_what_a_run_takes_when_it_says_nothing(smoke, load):
    cfg = {"schema": "rgym/run/v1", "task_path": str(smoke.dir), "mode": "real", "window": {"end": None},
           "agent": {"harness": "command"}}
    e = load(cfg)
    # the task's default preset; the cron service runs unless the run config says otherwise
    assert (e.clock.preset, e.clock.short_wait_ms, e.clock.end, e.clock.k) == ("instant-model-call", 100, None, None)
    assert (e.agent.cron, e.agent.hostname, e.agent.model, e.agent.reasoning_effort) == (True, "devbox", None, None)
    assert (e.session.policy, e.variant, e.writes, e.checkpoints) == ("none", "default", {}, None)
    assert e.budgets == {"mock": {"budget_usd": 5.0, "budget_usd_per_day": None}}
    route = e.world.routes[0]
    assert route.store_bodies == "full" and route.llm.unpriced == "refuse" and route.llm.budget_usd_per_day is None
    web = e.world.default_env
    assert (web.store_bodies, web.world_frames, web.policy) == ("full", "headers", "refuse")


# ------------------------------------------------------- one case per rule

def _task(path, value=None, drop=False):
    def edit(cfg, task):
        (_drop if drop else _set)(task, path, *(() if drop else (value,)))
    return edit


def _run(path, value=None, drop=False):
    def edit(cfg, task):
        (_drop if drop else _set)(cfg, path, *(() if drop else (value,)))
    return edit


CASES = [
    # (rule, mutation of the run config and the task, the place the problem is reported at)
    ("a variant's window has a start", lambda cfg, task: task["variants"]["default"]["window"].pop("start"),
     "variants.default.window.start"),
    ("an unknown clock key", _run("clock.speed", 2), "clock"),
    ("an unknown key of a provider", _task("world.providers.mock.retries", 2), "world.providers.mock"),
    ("a wrong type", _run("agent.cron", "yes"), "agent.cron"),
    ("the run's name", _run("name", "Smoke_1"), "name"),
    ("agent.id", _run("agent.id", "A0"), "agent.id"),
    ("a harness rgym does not have", _run("agent.harness", "no-such-cli"), "agent.harness"),
    ("the mode", _run("mode", "replay"), "mode"),
    ("a naive time", _run("window.start", "2026-04-01T09:00:00"), "window.start"),
    ("the end after the start", _run("window.end", "2026-04-01T09:00:00Z"), "window.end"),
    ("a preset rgym does not have", _run("clock.preset", "warp"), "clock.preset"),
    ("scaled needs k", _run("clock.preset", "scaled"), "clock.k"),
    ("k only with scaled", _run("clock.k", [2, 1]), "clock.k"),
    ("a rate's numerator >= 1", _run("clock.rate_tools", [0, 1]), "clock.rate_tools"),
    ("a rate's denominator < 2^32", _run("clock.rate_model", [1, 2**32]), "clock.rate_model"),
    ("a rate >= 1e-9", _run("clock.rate_model", [1, 1_000_000_001]), "clock.rate_model"),
    ("a rate's shape", _run("clock.rate_tools", [1.5, 1]), "clock.rate_tools"),
    ("short_wait_ms's range", _run("clock.short_wait_ms", 1001), "clock.short_wait_ms"),
    ("coalesce_short_ms's range", _run("clock.coalesce_short_ms", 60001), "clock.coalesce_short_ms"),
    ("a hostname with no dot", _run("agent.hostname", "dev.box"), "agent.hostname"),
    ("default_server_header", _task("world.default_server_header", ""), "world.default_server_header"),
    ("a service's name", _task("world.services.Echo2", {"module": "rgym.services.echo"}), "world.services.Echo2"),
    ("a reserved service name", _task("world.services.gate", {"module": "rgym.services.echo"}),
     "world.services.gate"),
    ("a service's file exists", _task("world.services.mockllm.files", {"scripts/nosuch.json": "/etc/x"}),
     "world.services.mockllm.files"),
    ("environments and services share one namespace", _task("world.services.web", {"module": "rgym.services.echo"}),
     "world.services.web"),
    ("at most 30 environments plus services",
     lambda cfg, task: [_set(task, f"world.services.s{i}", {"module": "rgym.services.echo"}) for i in range(28)],
     "world"),
    ("a provider's host is lower case", _task("world.providers.mock.hosts", ["Api.openai.com"]),
     "world.providers.mock.hosts"),
    ("a provider's host has two labels", _task("world.providers.mock.hosts", ["localhost"]),
     "world.providers.mock.hosts"),
    ("a provider needs its server header", _task("world.providers.mock.server_header", drop=True),
     "world.providers.mock"),
    ("a provider's target", _task("world.providers.mock.target", "http://api.openai.com/v1"),
     "world.providers.mock.target"),
    ("a provider's key variable", _task("world.providers.mock.key", {"env": "openai_api_key"}),
     "world.providers.mock.key.env"),
    ("a key variable is none of rgym's own", _task("world.providers.mock.key", {"env": "RGYM_GATE_CONFIG"}),
     "world.providers.mock.key.env"),
    ("unpriced's value", _task("world.providers.mock.unpriced", "meter"), "world.providers.mock.unpriced"),
    ("prices are not negative", _task("world.providers.mock.prices.rgym-mock.output", -10.0),
     "world.providers.mock.prices.rgym-mock"),
    ("store_bodies's value", _task("world.providers.mock.store_bodies", "none"), "world.providers.mock.store_bodies"),
    ("namespace is not a tool type", _task("world.providers.mock.tool_types", ["function", "namespace"]),
     "world.providers.mock.tool_types"),
    ("an environment entry needs use", _task("world.environments.echo.use", drop=True),
     "world.environments.echo.use"),
    ("an unknown key of an environment entry", _task("world.environments.echo.policy", "forward"),
     "world.environments.echo"),
    ("an environment no place has", _task("world.environments.echo.use", "nosuch"), "world.environments.echo.use"),
    ("capture's value", _task("world.environments.echo.capture", {"store_bodies": "none"}),
     "world.environments.echo.capture.store_bodies"),
    ("a run's writes: the default environment only", _run("writes", {"echo": "forward"}), "writes.echo"),
    ("a run's writes: refuse or forward", _run("writes", {"web": "overlay"}), "writes.web"),
    ("a variant the task does not have", _run("variant", "nosuch"), "variant"),
    ("budgets name a provider or an environment", _run("budgets", {"other": {"budget_usd": 1}}), "budgets.other"),
    ("a budget's keys", _run("budgets", {"mock": {"usd": 1}}), "budgets.mock"),
    ("the command harness takes no wakes", _run("agent.schedule", {"wakes": [{"id": "a", "limit": "1h"}]}),
     "agent.schedule.wakes"),
    ("a relative window end is +<n><m|h|d>", _run("window.end", "+3w"), "window.end"),
    ("checkpoints every", _run("checkpoints", {"every": "daily"}), "checkpoints.every"),
    # trailing newlines, times outside the clock's range
    ("a trailing newline is not part of a name: the run's", _run("name", "ep\n"), "name"),
    ("a trailing newline: agent.id", _run("agent.id", "a0\n"), "agent.id"),
    ("a trailing newline: hostname", _run("agent.hostname", "devbox\n"), "agent.hostname"),
    ("a trailing newline: default_server_header", _task("world.default_server_header", "nginx\n"),
     "world.default_server_header"),
    ("a trailing newline: a service's name", _task("world.services.echo\n", {"module": "rgym.services.echo"}),
     "world.services.echo\n"),
    ("a trailing newline: module", _task("world.services.mockllm.module", "rgym.services.mockllm\n"),
     "world.services.mockllm.module"),
    ("a trailing newline: a variable's name", _task("world.services.mockllm.env", {"A\n": "1"}),
     "world.services.mockllm.env"),
    ("a trailing newline: a provider's host", _task("world.providers.mock.hosts", ["api.openai.com\n"]),
     "world.providers.mock.hosts"),
    ("a trailing newline: a provider's server header", _task("world.providers.mock.server_header", "nginx\n"),
     "world.providers.mock.server_header"),
    ("a trailing newline: a provider's target", _task("world.providers.mock.target", "http://mockllm:8080\n"),
     "world.providers.mock.target"),
    ("a trailing newline: an https target", _task("world.providers.mock.target", "https://api.openai.com\n"),
     "world.providers.mock.target"),
    ("a trailing newline: an environment's name", _task("world.environments.web\n", {"use": "web"}),
     "world.environments.web\n"),
    ("a start before the clock's range", _run("window.start", "0001-01-01T00:00:00+14:00"), "window.start"),
    ("a start after the clock's range", _run("window.start", "2300-01-01T00:00:00Z"), "window.start"),
    ("an end after the clock's range", _run("window.end", "9999-12-31T23:59:59-14:00"), "window.end"),
]


@pytest.mark.parametrize("rule,mutate,where", CASES, ids=[c[0] for c in CASES])
def test_each_rule_is_enforced(smoke, load, rule, mutate, where):
    cfg = smoke("sim")
    load(cfg)                                   # the unmodified run is valid
    mutate(cfg, smoke.task)
    errors = _errors(load, cfg)
    assert any(e.startswith(where + ":") or e.startswith(where + ".") or e.startswith(where + "[")
               or e.startswith(where + "(") for e in errors), errors


def test_file_rules(smoke, load):
    smoke.file("big.json", "x" * ((1 << 20) + 1))
    smoke.world["services"]["mockllm"]["files"] = {"big.json": "/etc/rgym/script.json"}
    assert any("1 MiB" in e for e in _errors(load, smoke("sim")))
    smoke.file("ok.json", "[]")
    smoke.world["services"]["mockllm"]["files"] = {"ok.json": "etc/script.json"}     # container path not absolute
    assert _errors(load, smoke("sim"))


def test_real_mode_rules(smoke, load):
    cfg = smoke("real")
    cfg["window"]["end"] = "2026-10-03T11:59:59Z"       # not later than the wall clock at create
    assert any(e.startswith("window.end") for e in _errors(lambda x: load(x, for_create=True), cfg))
    assert load(cfg).clock.end is not None              # opening a run that exists: no check
    cfg["window"]["end"] = "2026-10-03T14:00:00+02:00"  # 12:00 UTC == now: still not later
    assert _errors(lambda x: load(x, for_create=True), cfg)
    cfg["window"]["end"] = "2026-10-03T12:00:01Z"
    assert load(cfg, for_create=True).clock.end is not None
    # the key variable of a provider that takes one must be non-empty where rgym looks for it
    smoke.world["providers"]["mock"]["key"] = {"env": "OPENAI_API_KEY"}
    assert load(cfg).key_envs == ("OPENAI_API_KEY",)
    assert any("OPENAI_API_KEY is not set" in e for e in _errors(lambda c: load(c, env={"OPENAI_API_KEY": ""}), cfg))


def test_every_violation_is_listed(smoke, load):
    cfg = smoke("sim")
    cfg["name"] = "BAD"
    cfg["clock"]["short_wait_ms"] = -1
    cfg["agent"]["hostname"] = "a.b"
    cfg["writes"] = {"echo": "forward"}
    errors = _errors(load, cfg)
    assert len(errors) == 4
    assert {e.split(":")[0] for e in errors} == {"name", "clock.short_wait_ms", "agent.hostname", "writes.echo"}


def test_times_accept_any_offset(smoke, load):
    cfg = smoke("sim")
    cfg["window"] = {"start": "2026-04-01T11:00:00+02:00", "end": "2026-04-01T12:00:00.5Z"}
    env = manifest.clock_env(load(cfg))
    assert env["RGYM_START"] == "2026-04-01T09:00:00Z"
    assert env["RGYM_END"] == "2026-04-01T12:00:00.500000Z"


def test_coalesce_short_ms_reaches_the_clock_only_when_set(smoke, load):
    cfg = smoke("sim")
    assert load(cfg).clock.coalesce_short_ms == 0 and "RGYM_COALESCE_SHORT_MS" not in manifest.clock_env(load(cfg))
    cfg["clock"]["coalesce_short_ms"] = 5000
    e = load(cfg)
    assert e.clock.coalesce_short_ms == 5000 and manifest.clock_env(e)["RGYM_COALESCE_SHORT_MS"] == "5000"


# ------------------------------------------------------ preset -> rates

@pytest.mark.parametrize("clock,tools,model", [
    ({}, (1, 1), (1, 1_000_000)),                                # the task's default: instant-model-call
    ({"preset": "instant-model-call"}, (1, 1), (1, 1_000_000)),
    ({"preset": "skip-idle"}, (1, 1), (1, 1)),
    ({"preset": "frozen"}, (1, 1_000_000), (1, 1_000_000)),
    ({"preset": "scaled", "k": [60, 1]}, (60, 1), (60, 1)),
    ({"preset": "frozen", "rate_tools": [1, 2]}, (1, 2), (1, 1_000_000)),
    ({"preset": "scaled", "k": [3, 2], "rate_model": [1, 1000]}, (3, 2), (1, 1000)),
])
def test_preset_to_rates(smoke, load, clock, tools, model):
    cfg = smoke("sim")
    cfg["clock"] = clock
    e = load(cfg)
    assert e.clock.preset == (clock.get("preset") or "instant-model-call")
    assert manifest.clock_rates(e.clock) == (tools, model)
    env = manifest.clock_env(e)
    assert (env["RGYM_RATE_TOOLS_NUM"], env["RGYM_RATE_TOOLS_DEN"]) == (str(tools[0]), str(tools[1]))
    assert (env["RGYM_RATE_MODEL_NUM"], env["RGYM_RATE_MODEL_DEN"]) == (str(model[0]), str(model[1]))
    assert env["RGYM_MODE"] == "sim" and env["RGYM_SHORT_WAIT_MS"] == "100"


def test_the_default_preset_and_the_preset_names():
    """A clock that says nothing runs under skip-idle; a name that is no preset is refused."""
    assert manifest.Clock().preset == "skip-idle" and manifest.PRESETS[0] == "skip-idle"
    assert manifest.clock_rates(manifest.Clock()) == ((1, 1), (1, 1))
    e = manifest._Errors()
    assert manifest._clock({"at_end": "end"}, "real", e, None).preset == "skip-idle" and not e.items
    assert manifest._clock({"preset": "instant-model-call"}, "real", e, None).preset == "instant-model-call"
    manifest._clock({"preset": "tool-time"}, "real", e, None)
    assert len(e.items) == 1 and e.items[0].startswith("clock.preset")
    with pytest.raises(ManifestError):
        manifest.clock_rates(manifest.Clock(preset="tool-time"))


def test_real_mode_ignores_the_preset_through_to_the_clock_environment(smoke, load):
    """A regression: `real` + `scaled` without `k` validated and then failed in clock_env."""
    cfg = smoke("real")
    cfg["clock"] = {"preset": "scaled"}
    e = load(cfg)
    assert (e.clock.preset, e.clock.k) == ("scaled", None)
    env = manifest.clock_env(e)
    assert (env["RGYM_MODE"], env["RGYM_RATE_TOOLS_NUM"], env["RGYM_RATE_MODEL_DEN"]) == ("real", "1", "1000000")
    assert env == manifest.clock_env(load(smoke("real")))               # what the default preset renders
    cfg["clock"] = {"preset": "scaled", "k": [3, 2]}                    # with k: rendered as given
    assert manifest.clock_env(load(cfg))["RGYM_RATE_TOOLS_NUM"] == "3"
    with pytest.raises(ManifestError):                                  # the guard stays for sim and for
        manifest.clock_rates(manifest.Clock(preset="scaled"))           # Clock objects built by hand
    sim = smoke("sim")
    sim["clock"]["preset"] = "scaled"
    with pytest.raises(ManifestError):
        load(sim)


def test_times_within_the_clocks_range_are_accepted(smoke, load):
    cfg = smoke("sim")
    cfg["window"] = {"start": "1960-01-01T00:00:00Z", "end": "2116-01-01T00:00:00Z"}
    assert load(cfg).clock.start.year == 1960


def test_real_clock_env_has_no_start(smoke, load):
    env = manifest.clock_env(load(smoke("real")))
    assert env["RGYM_MODE"] == "real" and "RGYM_START" not in env and "RGYM_END" not in env
    assert env["RGYM_RATE_MODEL_DEN"] == "1000000"


# --------------------------------------------------------- subnet picker

def test_subnet_picker_on_a_fake_network_list():
    pick = manifest.pick_subnet_x
    assert pick([]) == 0
    assert pick(["172.17.0.0/16", "192.168.65.0/24", "fd00::/64", "not-a-subnet"]) == 0
    assert pick(["10.88.0.0/28"]) == 1                      # agentnet of X=0 is taken
    assert pick(["10.89.0.0/28", "10.88.1.0/28"]) == 2      # either network blocks its X
    assert pick(["10.89.0.48/28"]) == 1                     # worldnet is a /26
    assert pick(["10.88.0.0/22"]) == 4                      # a wider network covers X = 0..3
    assert pick(["10.88.0.16/28"]) == 0                     # same /24, different /28: no overlap
    assert pick([], start=7) == 7
    assert pick(["10.88.7.0/28"], start=7) == 8
    with pytest.raises(ManifestError):
        pick(["10.0.0.0/8"])
    # `egress` (10.90.X.0/29) and `ctl` (10.91.X.0/29) belong to the episode's X too
    assert pick(["10.90.0.0/29"]) == 1 and pick(["10.91.0.0/29", "10.90.1.0/24"]) == 2
    assert pick(["10.90.0.8/29"]) == 0                      # same /24, another /29: no overlap
    assert manifest.episode_subnets(7) == ("10.88.7.0/28", "10.89.7.0/26", "10.90.7.0/29", "10.91.7.0/29")
    assert manifest.free_subnet_xs(["10.88.0.0/23", "10.91.3.0/29"], start=0)[:3] == [2, 4, 5]
    assert pick(["10.88.0.0/28"], choose=lambda free: free[-1]) == 255


# ------------------------------------------------------- a task's environments

def _env_dir(tmp_path, name, **spec):
    d = tmp_path / "envs" / name
    d.mkdir(parents=True)
    body = {"schema": "rgym/env/v1", "name": name, "modes": {"real": "pass-through", "sim": "refuse"}, **spec}
    (d / "env.yaml").write_text(yaml.safe_dump(body))
    return str(d)


def _with_envs(smoke, tmp_path, mode="sim", **envs):
    """A run config of the smoke task, whose world has the extra environments {name: env.yaml keys}."""
    for name, spec in envs.items():
        smoke.world["environments"][name] = {"use": _env_dir(tmp_path, name, **spec)}
    return smoke(mode)


def test_env_yaml_rules(smoke, load, tmp_path):
    cfg = _with_envs(smoke, tmp_path,
                     a1={"modes": {"real": "replay", "sim": "refuse"}},
                     a2={"modes": {"real": "pass-through", "sim": "pass-through"}},
                     a3={"modes": {"real": "authored", "sim": "refuse"}},
                     a4={"writes": {"signatures": [{"kind": "maybe"}]}},
                     a5={"hosts": ["Bad.Host"], "colour": "red"})
    smoke.world["environments"]["a6"] = {"use": _env_dir(tmp_path, "a6x")}       # name != directory
    with pytest.raises(ManifestError) as err:
        load(cfg)
    found = [(p.file.split("/")[-2] if p.file.endswith("env.yaml") else "task", str(p)) for p in err.value.errors]
    for where in (("a1", "modes.real:"), ("a2", "modes.sim:"), ("a3", "modes:"), ("a4", "writes.signatures[0].kind:"),
                  ("a5", "hosts:"), ("a5", "unknown key colour"), ("task", "world.environments.a6:")):
        assert any(f == where[0] and text.startswith(where[1]) for f, text in found), (where, found)


def test_claims_defaults_sources_and_mode_rules(smoke, load, tmp_path):
    cfg = _with_envs(smoke, tmp_path,
                     dup={"hosts": ["a.echo.example"]},                   # under echo's *.echo.example
                     llm={"hosts": ["*.openai.com"]},                     # a provider's host
                     src={"sources": ["echo.example"]},                   # another environment's claim
                     web2={"default": True},
                     bank={"money": True, "writes": {"policy": "forward"}})
    errors = _errors(load, cfg)
    for where, word in (("dup", "overlaps"), ("llm", "mock"), ("src", "source"), ("bank", "money")):
        assert any(e.startswith(f"world.environments.{where}") and word in e for e in errors), (where, errors)
    assert any(e.startswith("world.environments:") and "default" in e for e in errors)
    # in real, a null sim behaviour is fine and hyphens are fine in names
    for name in ("dup", "llm", "src", "web2", "bank"):
        del smoke.world["environments"][name]
    cfg = _with_envs(smoke, tmp_path / "b", "real", **{"no-sim": {"modes": {"real": "pass-through", "sim": None}}})
    assert [x.name for x in load(cfg).world.environments] == ["echo", "web", "no-sim"]


def test_a_first_party_service_and_the_any_source(smoke, load, tmp_path):
    """A first-party service is {real: authored, sim: replay}, declares `live` among its
    provenance labels and may declare the `*` source; `*` never on a money environment, and authored in one mode
    only is still refused otherwise."""
    spec = {"modes": {"real": "authored", "sim": "replay"}, "labels": ["authored", "live", "archive"],
            "hosts": ["proxy-news.internal"], "sources": ["web.archive.org", "*"]}
    for mode in ("sim", "real"):
        cfg = _with_envs(smoke, tmp_path / mode, mode, news=spec)
        news = next(e for e in load(cfg).world.environments if e.name == "news")
        assert news.behaviour == {"real": "authored", "sim": "replay"} and news.sources == ("web.archive.org", "*")
        assert json.loads(news.spec_json)["labels"] == ["authored", "live", "archive"]
    gate = yaml.safe_load(manifest.render_gate_yaml(load(smoke("sim")), 1))
    assert next(e for e in gate["environments"] if e["name"] == "news")["sources"] == ["web.archive.org", "*"]
    del smoke.world["environments"]["news"]
    cfg = _with_envs(smoke, tmp_path / "bad",
                     bank={"money": True, "sources": ["*"]},
                     half={"modes": {"real": "authored", "sim": "refuse"}},
                     flip={"modes": {"real": "pass-through", "sim": "authored"}},
                     star={"hosts": ["*"]})
    with pytest.raises(ManifestError) as err:
        load(cfg)
    found = [(p.file or "", str(p)) for p in err.value.errors]
    for where, word in (("bank", "money"), ("half", "authored"), ("flip", "authored"), ("star", "hosts")):
        assert any((f"/{where}/" in f or text.startswith(f"world.environments.{where}")) and word in text
                   for f, text in found), (where, found)


def test_settings_merge_into_the_environment_spec(smoke, load, tmp_path):
    cfg = _with_envs(smoke, tmp_path, "real", search={"hosts": ["duckduckgo.com"], "config": {"a": {"b": 1, "c": 2}},
                                                      "writes": {"signatures": [{"kind": "read", "method": "POST",
                                                                                 "path": "/html"}]}})
    smoke.world["environments"]["search"].update(hosts=["html.duckduckgo.com"], config={"a": {"c": 3}, "d": 4},
                                                 writes={"policy": "forward"},
                                                 capture={"store_bodies": "hash_only", "world_frames": "full"})
    cfg["writes"] = {"web": "forward"}
    w = load(cfg).world
    s = w.environments[-1]
    assert s.claims == ("html.duckduckgo.com",) and (s.policy, s.store_bodies, s.world_frames) == (
        "forward", "hash_only", "full")
    spec = json.loads(s.spec_json)
    assert spec["config"] == {"a": {"b": 1, "c": 3}, "d": 4} and spec["hosts"] == ["html.duckduckgo.com"]
    assert spec["writes"]["policy"] == "forward" and spec["capture"]["world_frames"] == "full"
    # the always-refuse list holds in every environment: the default environment's host-free always-refuse entry
    # follows its own; its deny list does not
    assert s.signatures[0]["kind"] == "read" and s.write_signatures[0] in w.default_env.signatures
    assert s.write_signatures[0]["always_refuse"] and "host" not in s.write_signatures[0]
    assert spec["writes"]["signatures"] == list(s.signatures)
    assert w.default_env.policy == "forward"


def test_variants(smoke, load, tmp_path):
    smoke.file("instr.md", "Trade until {{ window.end }}.\n")
    (smoke.dir / "seed").mkdir()
    cfg = _with_envs(smoke, tmp_path, bank={"money": True})
    window = smoke.task["variants"]["default"]["window"]
    smoke.task["variants"] = {
        "A1": {"window": window},
        "A2": {"window": window, "assets": {"instruction": "instr.md", "files": ["seed"],
                                            "tools": {"mcp_servers": {"ddg": {"command": "ddg-server",
                                                                              "env": {"X": 1}}}}},
               "writes": {"web": "forward"}},
    }
    del cfg["variant"]
    assert _errors(load, cfg) == ["variant: task probes/time-smoke has variants A1, A2 and no defaults.variant; "
                                  "name one with --variant"]
    cfg["variant"] = "A1"
    assert load(cfg).world.variant == "A1" and load(cfg).instruction is None
    cfg["variant"] = "A2"
    e = load(cfg)
    assert e.instruction == "Trade until 2026-04-01T12:00:00Z.\n" and e.world.agent.seed == (smoke.dir / "seed",)
    assert e.world.agent.tools == {"mcp_servers": {"ddg": {"command": "ddg-server", "env": {"X": "1"}}}}
    assert e.world.default_env.policy == "forward"
    cfg["writes"] = {"web": "refuse"}                     # set by the variant: the run may not override it
    assert any(x.startswith("writes.web") for x in _errors(load, cfg))
    del cfg["writes"]
    cfg["variant"] = "B9"
    assert any(x.startswith("variant") for x in _errors(load, cfg))
    smoke.task["variants"]["A3"] = {"window": window, "writes": {"bank": "overlay"}}     # not built
    assert _errors(load, cfg) == ["variants.A3.writes.bank: overlay is not built (refuse or forward)"]


def test_instruction_needs_the_window_it_names(smoke, load):
    smoke.task["assets"] = {"instruction": smoke.file("i.md", "From {{window.start}} to {{window.end}}; "
                                                              "{{window.zone}}.\n")}
    cfg = smoke("real")
    errors = _errors(load, cfg)
    assert any("window.start" in x for x in errors) and any("window.zone" in x for x in errors)
    smoke.file("i.md", "Until {{window.end}}.\n")
    cfg["window"]["end"] = "2026-11-02T00:00:00Z"
    assert load(cfg).instruction == "Until 2026-11-02T00:00:00Z.\n"


def test_relative_window_end_resolves_at_create_and_is_kept(smoke, load):
    """Real mode resolves "+72h" against the wall clock at create, rounded down to the
    minute; a later load needs the recorded value; the override `episode` is the run's whole name."""
    cfg = smoke("real")
    cfg["window"] = {"end": "+72h"}
    now = datetime(2026, 10, 3, 12, 0, 42, tzinfo=timezone.utc)
    x = load(cfg, now=now, for_create=True)
    assert x.clock.end == datetime(2026, 10, 6, 12, 0, tzinfo=timezone.utc) and x.clock.end_rel == "+72h"
    with pytest.raises(ManifestError, match="resolved when the run is created"):
        load(cfg)
    again = load(cfg, overrides={"clock_end": manifest.format_time(x.clock.end), "episode": "smoke-real-002"})
    assert (again.clock.end, again.episode) == (x.clock.end, "smoke-real-002")
    sim = smoke("sim")
    sim["window"] = {"end": "+2h"}
    assert load(sim).clock.end == load(sim).clock.start + timedelta(hours=2)
