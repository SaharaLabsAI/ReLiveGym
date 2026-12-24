import copy

import pytest

from rgym.gate.routes import ConfigError, EnvRoute, Route, RouteTable, load_config, norm

BASE = {
    "version": 2, "episode": "e", "agent": "a0", "mode": "real",
    "listen": {"agent_ip": "10.88.0.2", "control_ip": "10.89.0.2", "control_port": 7001,
               "agent_ports": [80, 443, 8443, 9443], "world_ip": "10.89.0.2", "egress_port": 7003},
    "dns": {"answer_ipv4": "10.88.0.2", "ttl": 60, "resolve_unclaimed": True}, "page": "/run/vtime/now",
    "clock_url": "http://clock:7000", "trust_dir": "/run/trust", "ca_dir": "/var/lib/rgym/ca", "leaf_dir": "/run/rgym/leaf",
    "ledger_dir": "/var/lib/rgym/ledger", "default_server_header": "nginx", "limits": {"connect_timeout_s": 3},
    "routes": [{"id": "openai", "hosts": ["api.openai.com"], "server_header": "cloudflare", "kind": "llm",
                "target": "http://mockllm:8080", "key_env": "K", "budget_usd_per_day": 5.0,
                "profile_tool_types": ["tool_search"], "profile_resp_headers": ["X-Codex-Turn-State"]}],
    "environments": [
        {"name": "search", "target": "http://search:8080", "ip": "10.89.0.17", "claims": ["duckduckgo.com"],
         "default": False, "sources": [], "server_header": "nginx", "store_bodies": "full",
         "world_frames": "headers", "policy": "refuse", "signatures": []},
        {"name": "web", "target": "http://web:8080", "ip": "10.89.0.18", "claims": [], "default": True,
         "sources": [], "server_header": "nginx", "store_bodies": "full", "world_frames": "headers",
         "policy": "refuse", "signatures": [{"kind": "write", "jsonrpc": ["eth_sendRawTransaction"],
                                             "always_refuse": True}]},
    ],
}


def _table() -> RouteTable:
    model = Route(id="openai", hosts=("api.openai.com", "*.models.example"), server_header="cf", target="http://x")
    env = lambda name, claims, default=False: EnvRoute(name=name, target="http://x", ip="10.0.0.1",
                                                       claims=tuple(claims), default=default)
    return RouteTable([model], [env("exact", ["echo.example", "a.b.echo.example"]), env("wild", ["*.echo.example"]),
                                env("deep", ["*.b.echo.example"]), env("web", [], default=True)])


@pytest.mark.parametrize("raw, route", [
    ("api.openai.com", "openai"),             # model route first
    ("x.models.example", "openai"),
    ("echo.example", "exact"),                # exact claim
    ("ECHO.Example.", "exact"),               # case and one trailing dot
    ("echo.example:8443", "exact"),           # port
    ("x.y.echo.example", "wild"),             # wildcard, several extra labels
    ("x.b.echo.example", "deep"),             # the longest suffix wins
    ("a.b.echo.example", "exact"),            # exact beats any wildcard
    ("b.echo.example", "wild"),               # the apex of *.b.echo.example is not covered by it
    ("other.example", "web"), ("notecho.example", "web"), ("models.example", "web"),   # the default environment
    ("example", None), ("devbox", None),      # single labels
    ("10.88.0.2", None), ("10.88.0.2:443", None), ("[::1]:443", None), ("::1", None), ("", None),   # IP literals
])
def test_match_model_route_then_claims_then_default(raw, route):
    got = _table().match(norm(raw))
    assert (got.id if got else None) == route


def test_config_v2_loads_with_defaults():
    cfg = load_config(BASE, env={"K": "secret"})
    r, (search, web) = cfg.routes[0], cfg.environments
    assert (cfg.agent_ports, cfg.plain_ports, cfg.world_ip, cfg.egress_port) == ((80, 443, 8443, 9443), {80},
                                                                                  "10.89.0.2", 7003)
    assert cfg.resolve_unclaimed is True and cfg.limits.env_idle_timeout_s == 300 and cfg.limits.connect_timeout_s == 3
    assert r.allowed_tool_types == {"function", "custom", "tool_search"} and r.budget_usd_per_day == 5.0
    assert r.profile_resp_headers == {"x-codex-turn-state"} and r.unpriced == "refuse" and cfg.secrets == ("secret",)
    assert web.default and not search.default and web.guard[0] == (0,) and web.guard[1][0].always_refuse
    assert cfg.table.match("anything.example") is web and cfg.table.match("duckduckgo.com") is search


def test_config_v2_refuses_v1_and_lists_every_violation():
    with pytest.raises(ConfigError) as e:
        load_config({**BASE, "version": 1}, env={"K": "secret"})
    assert "version 2" in str(e.value)

    bad = copy.deepcopy(BASE)
    bad["extra"] = 1
    bad["listen"]["agent_ip"] = "0.0.0.0"
    bad["routes"].append({"id": "svc", "hosts": ["x.example"], "server_header": "s", "kind": "service",
                          "target": "http://svc:8080"})
    bad["environments"][0].update(default=True, ip="10.89.0.18", claims=["api.openai.com"], color="red",
                                  signatures=[{"kind": "maybe"}])
    with pytest.raises(ConfigError) as e:
        load_config(bad, env={})
    text = str(e.value)
    for needle in ("agent_ip", "'extra'", "K is not set", "model routes only", "exactly one must be the default",
                   "already belongs to", "'color'", "signatures[0].kind"):
        assert needle in text, needle


def test_namespace_cannot_be_listed_as_a_tool_type():
    for key in ("tool_types", "profile_tool_types"):
        cfg = copy.deepcopy(BASE)
        cfg["routes"][0][key] = ["function", "namespace"]
        with pytest.raises(ConfigError) as e:                   # listing it would switch the leaf rule off
            load_config(cfg, env={"K": "secret"})
        assert f"routes[0].{key}" in str(e.value) and "namespace" in str(e.value)
    cfg = copy.deepcopy(BASE)
    cfg["routes"][0]["tool_types"] = ["function", "web_search"]
    assert load_config(cfg, env={"K": "secret"}).routes[0].tool_types == {"function", "web_search"}


def test_ownership():
    t = _table()
    exact = t.match("echo.example")
    web = t.default
    src = EnvRoute(name="src", target="http://x", ip="10.0.0.9", sources=("*.archive.example",))
    assert t.owns(exact, "echo.example") and not t.owns(exact, "x.echo.example")       # claims
    assert t.owns(web, "unclaimed.example") and not t.owns(web, "echo.example")        # default: nobody else's
    assert not t.owns(web, "api.openai.com") and not t.owns(web, "10.1.2.3") and not t.owns(web, "devbox")
    assert t.owns(src, "web.archive.example") and not t.owns(src, "archive.example")   # sources


def test_detector_url_is_optional():
    """Absent or null turns connection notices off."""
    assert load_config(BASE, env={"K": "secret"}).detector_url is None
    assert load_config({**BASE, "detector_url": None}, env={"K": "secret"}).detector_url is None
    cfg = load_config({**BASE, "detector_url": "http://detector:7002/"}, env={"K": "secret"})
    assert cfg.detector_url == "http://detector:7002"
    for bad in ("detector:7002", "http://detector:7002/conn", 7002):
        with pytest.raises(ConfigError):
            load_config({**BASE, "detector_url": bad}, env={"K": "secret"})


def test_the_any_source_is_accepted_in_sources_only_and_matches_unclaimed_names():
    """`*` in an environment's sources is any host no environment claims and no model route lists."""
    raw = copy.deepcopy(BASE)
    raw["environments"][0]["sources"] = ["*", "data.example"]
    cfg = load_config(raw, env={"K": "secret"})
    search = cfg.environments[0]
    assert search.sources == ("*", "data.example") and cfg.limits.stream_sync_timeout_s == 2.0
    t = cfg.table
    assert t.any_source(search, "pages.other.example") and not t.owns(search, "pages.other.example")
    assert not t.any_source(search, "api.openai.com") and not t.any_source(search, "duckduckgo.com")
    assert not t.any_source(cfg.environments[1], "pages.other.example")     # web declares no `*`
    assert not t.any_source(search, "10.0.0.1") and not t.any_source(search, "devbox")
    for env_key, value in (("claims", ["*"]), ("sources", ["*.*"])):
        bad = copy.deepcopy(BASE)
        bad["environments"][0][env_key] = value
        with pytest.raises(ConfigError, match=env_key):
            load_config(bad, env={"K": "secret"})
    bad = copy.deepcopy(BASE)
    bad["limits"] = {"stream_sync_timeout_s": 0}
    with pytest.raises(ConfigError, match="stream_sync_timeout_s"):
        load_config(bad, env={"K": "secret"})
    ok = copy.deepcopy(BASE)
    ok["limits"] = {"stream_sync_timeout_s": 0.5}
    assert load_config(ok, env={"K": "secret"}).limits.stream_sync_timeout_s == 0.5
