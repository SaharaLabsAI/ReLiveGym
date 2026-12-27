"""Gate configuration v2 and the one host-matching function.

``RouteTable.match`` is called by DNS, the SNI callback, the HTTP handler and the
egress ownership check, so they can never disagree about who serves a host:
the model route, else the claiming environment, else the default environment.

An environment's ``sources`` may hold ``*`` (``ANY_SOURCE``): any host that no environment claims
and no model route lists or targets, for an environment that is itself a product service fetching what its
users name (a news service's live article pages). ``RouteTable.any_source`` answers it. A ``*.suffix``
claim also keeps its bare name (``venue.example`` for ``*.venue.example``) out of ``*``'s reach: whoever
claims every subdomain of a name is taken to own the name too. The gate honours ``*`` in real mode only and
for GET and HEAD only (``ANY_SOURCE_METHODS``; no WebSocket upgrade), and the world loader refuses it on a
``money: true`` environment.
"""
from __future__ import annotations

import hashlib
import ipaddress
import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping, Union
from urllib.parse import urlsplit

import yaml

from rgym.env.signatures import Signature, SignatureError, host_matches, parse_all

_WILDCARD_ADDRS = {"0.0.0.0", "::", "", "*"}
_HOST_RE = re.compile(r"^(\*\.)?([a-z0-9_]([a-z0-9_-]*[a-z0-9_])?\.)+[a-z0-9]([a-z0-9-]*[a-z0-9])?$")
_ENV_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,19}$")
_TARGET_RE = re.compile(r"^https?://[^/\s?#]+/?$")
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+.^_`|~0-9a-z-]+$")
_PRICE_KEYS = ("input", "cached_input", "output")
_CACHE_WRITE_KEYS = ("cache_write_5m", "cache_write_1h")     # an anthropic route's cache writes (anthropic.py)
APIS = ("openai", "anthropic")          # a route's request and response shape: Responses/Chat Completions, Messages
KEY_SCHEMES = ("bearer", "x-api-key")   # where the key goes: `Authorization: Bearer <key>`, or `x-api-key: <key>`
# an environment's `sources` entry for any host that no environment claims and no model route lists:
# honoured in real mode only, for reads only (the world loader refuses it on a money environment)
ANY_SOURCE = "*"
ANY_SOURCE_METHODS = frozenset({"GET", "HEAD"})


class ConfigError(ValueError):
    """Raised with every violation found, one per line."""


def norm(h: str) -> str:
    """Lowercase, strip ``:port``, strip one trailing dot. A-labels stay as received."""
    h = h.strip().lower()
    if h.startswith("["):                     # bracketed IPv6 literal, with or without a port
        end = h.find("]")
        return h[1:end] if end > 0 else h
    if h.count(":") == 1:
        h = h.split(":", 1)[0]
    if h.endswith("."):
        h = h[:-1]
    return h


def _is_ip(h: str) -> bool:
    try:
        ipaddress.ip_address(h)
        return True
    except ValueError:
        return False


def routable(host: str) -> bool:
    """A name the gate can route: not empty, not a single label, not an IP literal."""
    return bool(host) and "." in host and ":" not in host and not _is_ip(host)


def valid_pattern(h: Any) -> bool:
    return isinstance(h, str) and h == h.lower() and bool(_HOST_RE.match(h)) and not _is_ip(h)


@dataclass(frozen=True)
class Limits:
    max_request_body: int = 67_108_864
    connect_timeout_s: float = 10
    handshake_timeout_s: float = 10
    header_timeout_s: float = 30
    body_timeout_s: float = 60
    service_total_timeout_s: float = 60       # an older key: accepted, unused (environment routes have no total)
    llm_idle_timeout_s: float = 300
    env_idle_timeout_s: float = 300           # between chunks and frames on environment routes and the world leg
    # a synced stream: the longest a
    # sync waits for the environment's frames, an agent frame stays in hand unreported, a write to an agent that
    # stopped reading may block, and bytes waiting for that agent count as in flight; wall seconds
    stream_sync_timeout_s: float = 2.0


@dataclass(frozen=True)
class Route:
    """A model route (``kind: llm``): key injection, allowlist, body policy, metering and budgets."""
    id: str
    hosts: tuple[str, ...]
    server_header: str
    target: str                               # no trailing slash
    kind: str = "llm"
    store_bodies: str = "full"                # "full" | "hash_only"
    key_env: str | None = None                # None: the upstream takes no key, and none is added
    # the upstream's path: ``strip_prefix`` taken off the agent's path, then ``target_path`` put in front
    # (a backend that serves the API under another path: /v1/responses goes on as <target_path>/responses)
    target_path: str = ""
    strip_prefix: str = ""
    key_headers: tuple[tuple[str, str], ...] = ()     # (header, key_env): set like the key, from the gate's env
    # `anthropic`: Anthropic Messages (metering, tool rule, refusal shape and headers of src/rgym/gate/anthropic.py)
    api: str = "openai"
    key_scheme: str = "bearer"                # "x-api-key": the key goes in x-api-key, with no Authorization
    budget_usd: float | None = None
    budget_usd_per_day: float | None = None   # UTC days on the page clock
    allow: frozenset[tuple[str, str]] = frozenset({("POST", "/v1/responses")})
    tool_types: frozenset[str] = frozenset({"function", "custom"})
    profile_tool_types: frozenset[str] = frozenset()      # from the CLI profile (Codex: tool_search)
    profile_resp_headers: frozenset[str] = frozenset()    # lower case (Codex: x-codex-turn-state)
    service_tiers: frozenset[str] = frozenset({"auto", "default"})
    unpriced: str = "refuse"                  # "refuse" | "allow"
    prices: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)   # model -> USD per 10^6 tokens

    @property
    def is_llm(self) -> bool:
        return True

    @property
    def env(self) -> None:
        return None

    @property
    def allowed_tool_types(self) -> frozenset[str]:
        return self.tool_types | self.profile_tool_types

    def upstream_path(self, path: str) -> str:
        """The raw path (with query) as sent to ``target``."""
        if self.strip_prefix and (path == self.strip_prefix or path.startswith(self.strip_prefix + "/")
                                  or path.startswith(self.strip_prefix + "?")):
            path = path[len(self.strip_prefix):]
        return self.target_path + path

    def upstream_host(self, agent_host: str) -> str | None:
        """The Host to send instead of the agent's, or None to keep it: an https target on another name gets its
        own (a backend behind a CDN refuses another site's Host with a bare 403), and so does an http target
        named by a domain name (a server that serves several names, or checks the one it is called by). A
        service target (http://mockllm:8080) and an http target given as an address keep the agent's Host."""
        scheme, _, authority = self.target.partition("://")
        name = authority.rsplit(":", 1)[0] if authority.rsplit(":", 1)[-1].isdigit() else authority
        if scheme != "https" and ("." not in name or _is_ip(name)):
            return None
        return None if name == agent_host else authority


@dataclass(frozen=True)
class Credential:
    """A header the gate sets on the environment's world-leg requests to ``host``: the value of
    ``key_env`` in the gate's environment, replacing whatever the agent's client sent."""
    host: str                                 # a host pattern
    header: str
    key_env: str
    usd_per_request: float | None = None      # the provider's price; None: counted, not priced


@dataclass(frozen=True)
class EnvRoute:
    """An environment (``environments[]`` of gate.yaml v2)."""
    name: str
    target: str                               # http://<env>:8080, no trailing slash
    ip: str                                   # its static worldnet address: the egress identity
    claims: tuple[str, ...] = ()
    default: bool = False
    sources: tuple[str, ...] = ()
    server_header: str = "nginx"              # only on responses the gate builds (transport failures)
    store_bodies: str = "full"
    world_frames: str = "headers"             # "full" | "headers"
    policy: str = "refuse"                    # "refuse" | "forward"
    signatures: tuple[Signature, ...] = ()
    credentials: tuple[Credential, ...] = ()
    budget_usd: float | None = None           # the episode's cap on credentialed requests

    kind = "env"

    @property
    def id(self) -> str:
        return self.name

    @property
    def env(self) -> str:
        return self.name

    @property
    def is_llm(self) -> bool:
        return False

    @property
    def guard(self) -> tuple[tuple[int, ...], tuple[Signature, ...]]:
        """The write signatures with their indices in ``signatures`` (the guard ignores reads)."""
        idx = tuple(i for i, s in enumerate(self.signatures) if s.kind == "write")
        return idx, tuple(self.signatures[i] for i in idx)


AnyRoute = Union[Route, EnvRoute]


class _Patterns:
    def __init__(self) -> None:
        self.exact: dict[str, Any] = {}
        self.suffix: dict[str, Any] = {}      # "example.com" for the pattern "*.example.com"

    def add(self, pattern: str, value: Any) -> None:
        if pattern.startswith("*."):
            self.suffix[pattern[2:]] = value
        else:
            self.exact[pattern] = value

    def get(self, host: str) -> Any:
        r = self.exact.get(host)
        if r is not None:
            return r
        rest = host
        while "." in rest:                    # longest suffix first; the apex itself never matches
            rest = rest.split(".", 1)[1]
            r = self.suffix.get(rest)
            if r is not None:
                return r
        return None


class RouteTable:
    def __init__(self, routes: tuple[Route, ...] | list[Route] = (),
                 envs: tuple[EnvRoute, ...] | list[EnvRoute] = ()) -> None:
        self.routes = tuple(routes)
        self.envs = tuple(envs)
        self._model = _Patterns()
        self._claims = _Patterns()
        for r in self.routes:
            for h in r.hosts:
                self._model.add(h, r)
        for e in self.envs:
            for h in e.claims:
                self._claims.add(h, e)
        self.default = next((e for e in self.envs if e.default), None)
        # the names model routes forward to: never reachable through `*`
        self._targets = frozenset(n for n in (urlsplit(r.target).hostname for r in self.routes) if n)

    def lookup(self, host: str) -> tuple[AnyRoute | None, bool]:
        """``(route, claimed)``; ``claimed`` is False when the default environment serves the name.
        ``host`` must already be ``norm``-ed."""
        if not routable(host):
            return None, False                # single label, IP literal
        r = self._model.get(host) or self._claims.get(host)
        if r is not None:
            return r, True
        return self.default, False

    def match(self, host: str) -> AnyRoute | None:
        return self.lookup(host)[0]

    def owns(self, env: EnvRoute, host: str) -> bool:
        """Egress ownership: its claims, its ``sources``, or (default env) a name nobody else serves. The ``*``
        source is not ownership: see ``any_source``."""
        if not routable(host):
            return False
        if self.match(host) is env:
            return True
        return any(host_matches(p, host) for p in env.sources)

    def any_source(self, env: EnvRoute, host: str) -> bool:
        """``env`` declares the ``*`` source and ``host`` is a name no environment claims, no model route lists
        or targets, and that is not the bare name of a ``*.suffix`` claim or route host. The gate
        honours it in real mode only, for ``ANY_SOURCE_METHODS``."""
        if ANY_SOURCE not in env.sources or not routable(host) or self.lookup(host)[1]:
            return False
        return host not in self._claims.suffix and host not in self._model.suffix and host not in self._targets


@dataclass(frozen=True)
class GateConfig:
    episode: str
    agent: str
    mode: str
    agent_ip: str
    control_ip: str
    control_port: int
    dns_port: int
    agent_ports: tuple[int, ...]
    plain_ports: frozenset[int]
    world_ip: str
    egress_port: int
    answer_ipv4: str
    ttl: int
    resolve_unclaimed: bool
    page: str
    clock_url: str
    trust_dir: str
    ca_dir: str
    leaf_dir: str
    ledger_dir: str
    default_server_header: str
    limits: Limits
    routes: tuple[Route, ...]
    environments: tuple[EnvRoute, ...]
    # The three fields that hold key values stay out of the repr: no message that shows a config can show a key.
    # `secrets`: the values of the key_env variables, with those a reload replaced (`rekey`); never written
    # anywhere. `keys`: route id -> key value. `env_keys`: the key_env of an environment credential or of a
    # route's key_headers entry -> its value.
    secrets: tuple[str, ...] = field(repr=False)
    keys: Mapping[str, str] = field(repr=False)
    env_keys: Mapping[str, str] = field(repr=False)
    sha256: str                               # of the config text, for the gate_start row
    detector_url: str | None = None           # connection notices go to <detector_url>/conn; None: off

    @property
    def table(self) -> RouteTable:
        return RouteTable(self.routes, self.environments)


def rekey(cfg: GateConfig, values: Mapping[str, str]) -> tuple[GateConfig, list[str], list[str]]:
    """A key reload (src/rgym/gate/keys.py): ``(config, updated, unknown)``,
    where ``config`` is ``cfg`` with the value of every variable of ``values`` that this gate uses replaced
    wherever the config holds it, ``updated`` the names it uses and ``unknown`` the others (both sorted).

    A variable is used when a model route names it as its ``key_env`` (``keys``), or when a route's
    ``key_headers`` entry or an environment's credential names it (``env_keys``); one variable may be all
    three. ``secrets``, the values the ledger redacts, gains the new values and keeps the replaced ones: an
    exchange that went out with the old key may still be answered, and an old key is no less a secret.
    ``values`` must have been checked as ``load_config`` checks the environment (non-empty, no line break):
    ``rgym.gate.keys.parse`` does."""
    keys, env_keys = dict(cfg.keys), dict(cfg.env_keys)
    updated: set[str] = set()
    for r in cfg.routes:
        if r.key_env is not None and r.key_env in values:
            keys[r.id] = values[r.key_env]
            updated.add(r.key_env)
    for name in cfg.env_keys:
        if name in values:
            env_keys[name] = values[name]
            updated.add(name)
    secrets = tuple(sorted({*cfg.secrets, *keys.values(), *env_keys.values()}))
    return (replace(cfg, keys=keys, env_keys=env_keys, secrets=secrets), sorted(updated),
            sorted(set(values) - updated))


_TOP = {"version", "episode", "agent", "mode", "listen", "dns", "page", "clock_url", "trust_dir", "ca_dir",
        "leaf_dir", "ledger_dir", "default_server_header", "limits", "routes", "environments", "detector_url"}
_LISTEN = {"agent_ip", "control_ip", "control_port", "dns_port", "agent_ports", "plain_ports", "world_ip",
           "egress_port"}
_DNS = {"answer_ipv4", "ttl", "resolve_unclaimed"}
_ROUTE = {"id", "hosts", "server_header", "store_bodies", "kind", "target", "key_env", "target_path",
          "strip_prefix", "key_headers", "api", "key_scheme", "budget_usd",
          "budget_usd_per_day", "allow", "tool_types", "profile_tool_types", "profile_resp_headers",
          "service_tiers", "unpriced", "prices"}
_ENV = {"name", "target", "ip", "claims", "default", "sources", "server_header", "store_bodies", "world_frames",
        "policy", "signatures", "credentials", "budget_usd"}
_LIMIT_KEYS = set(Limits.__dataclass_fields__)


def price_row_error(row: Any, api: str | None) -> str | None:
    """Why a model's price row is not one of a route of ``api`` (None: either kind), or None when it is.

        input, cached_input, output       US dollars per 10^6 tokens, always
        cache_write_5m, cache_write_1h    an anthropic route's, both required there
        cache_write                       an openai route's, optional: input tokens written to the prompt cache
        long_context                      an openai route's, optional: {above, input, cached_input, output} and
                                          cache_write when the row has one: the prices of a request with more than
                                          `above` input tokens"""
    def numbers(m: Mapping) -> bool:
        return all(isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0 for v in m.values())

    if not isinstance(row, Mapping):
        return f"must be a mapping with {', '.join(_PRICE_KEYS)}"
    flat = {k: v for k, v in row.items() if k != "long_context"}
    base = set(_PRICE_KEYS)
    kinds = {"anthropic": [base | set(_CACHE_WRITE_KEYS)], "openai": [base, base | {"cache_write"}]}
    if set(flat) not in (kinds[api] if api is not None else [base, *kinds["anthropic"], *kinds["openai"]]):
        need = _PRICE_KEYS + (_CACHE_WRITE_KEYS if api == "anthropic" else ())
        return (f"must have exactly the keys {', '.join(need)}"
                + ("" if api == "anthropic" else " (and, optional, cache_write, long_context)"))
    if not numbers(flat):
        return "prices must be non-negative numbers"
    if "long_context" in row:
        long = row["long_context"]
        if api == "anthropic" or "cache_write_5m" in flat:
            return "long_context is a price of an openai route"
        if not isinstance(long, Mapping) or set(long) != set(flat) | {"above"} or not numbers(long):
            return f"long_context must have exactly the keys above, {', '.join(flat)}, non-negative numbers"
    return None


def _price_table(raw: Any, where: str, errs: list[str]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if raw is None:
        return out
    if not isinstance(raw, dict):
        errs.append(f"{where}: must be a mapping")
        return out
    for slug, row in raw.items():
        if (bad := price_row_error(row, None)) is not None:
            errs.append(f"{where}.{slug}: {bad}")
            continue
        out[str(slug)] = {k: ({n: float(x) for n, x in v.items()} if isinstance(v, Mapping) else float(v))
                          for k, v in row.items()}
    return out


def _port(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= 65535


def load_config(src: str | os.PathLike | Mapping[str, Any], env: Mapping[str, str] | None = None) -> GateConfig:
    """Load and validate a rendered gate.yaml v2 (a path, or a mapping)."""
    env = os.environ if env is None else env
    if isinstance(src, Mapping):
        text = yaml.safe_dump(dict(src), sort_keys=True)
        raw: Any = src
    else:
        text = Path(src).read_text()
        raw = yaml.safe_load(text)
    errs: list[str] = []
    if not isinstance(raw, Mapping):
        raise ConfigError("gate config must be a mapping")
    if raw.get("version") == 1:
        raise ConfigError("version: gate.yaml version 1 is refused; render version 2")

    def unknown(d: Mapping, known: set[str], where: str) -> None:
        for k in d:
            if k not in known:
                errs.append(f"{where}: unknown key {k!r}")

    def need(d: Mapping, key: str, typ: type | tuple, where: str, default: Any = None) -> Any:
        v = d.get(key, default)
        if v is None or not isinstance(v, typ) or isinstance(v, bool):
            errs.append(f"{where}{key}: missing or not a {getattr(typ, '__name__', typ)}")
            return default if default is not None else (typ[0] if isinstance(typ, tuple) else typ)()
        return v

    def str_list(d: Mapping, key: str, where: str, default: list) -> list:
        v = d.get(key, default)
        if v is None:
            v = default
        if not isinstance(v, list) or not all(isinstance(s, str) for s in v):
            errs.append(f"{where}.{key}: must be a list of strings")
            return list(default)
        return v

    def patterns(d: Mapping, key: str, where: str, *, any_ok: bool = False) -> tuple[str, ...]:
        out = []
        for h in str_list(d, key, where, []):
            if any_ok and h == ANY_SOURCE:
                out.append(h)
            elif not valid_pattern(h):
                errs.append(f"{where}.{key}: {h!r} is not a lowercase host name or *.suffix pattern")
            else:
                out.append(h)
        return tuple(out)

    unknown(raw, _TOP, "top level")
    if raw.get("version") != 2:
        errs.append("version: must be 2")
    mode = raw.get("mode")
    if mode not in ("real", "sim"):
        errs.append("mode: must be real or sim")

    # listen
    listen = raw.get("listen") if isinstance(raw.get("listen"), Mapping) else {}
    unknown(listen, _LISTEN, "listen")
    agent_ip = need(listen, "agent_ip", str, "listen.")
    control_ip = need(listen, "control_ip", str, "listen.")
    world_ip = listen.get("world_ip", control_ip)
    if not isinstance(world_ip, str):
        errs.append("listen.world_ip: not a string")
        world_ip = control_ip
    for name, addr in (("agent_ip", agent_ip), ("control_ip", control_ip), ("world_ip", world_ip)):
        if addr in _WILDCARD_ADDRS:
            errs.append(f"listen.{name}: wildcard listener address {addr!r} refused")
        elif not _is_ip(addr):
            errs.append(f"listen.{name}: {addr!r} is not an IP address")
    ports = {}
    for name, default in (("control_port", 7001), ("dns_port", 53), ("egress_port", 7003)):
        p = listen.get(name, default)
        if not _port(p):
            errs.append(f"listen.{name}: not a port")
            p = default
        ports[name] = p
    agent_ports = listen.get("agent_ports", [80, 443])
    if not isinstance(agent_ports, list) or not agent_ports or not all(_port(p) and p for p in agent_ports):
        errs.append("listen.agent_ports: must be a non-empty list of ports (1-65535)")
        agent_ports = [80, 443]
    elif len(set(agent_ports)) != len(agent_ports):
        errs.append("listen.agent_ports: duplicate port")
    plain_ports = listen.get("plain_ports", [80])
    if not isinstance(plain_ports, list) or not all(_port(p) for p in plain_ports):
        errs.append("listen.plain_ports: must be a list of ports")
        plain_ports = [80]
    plain = frozenset(p for p in plain_ports if p in agent_ports)

    # dns
    dns = raw.get("dns") if isinstance(raw.get("dns"), Mapping) else {}
    unknown(dns, _DNS, "dns")
    answer_ipv4 = need(dns, "answer_ipv4", str, "dns.")
    try:
        ipaddress.IPv4Address(answer_ipv4)
    except ValueError:
        errs.append("dns.answer_ipv4: not an IPv4 address")
    ttl = dns.get("ttl", 60)
    if not isinstance(ttl, int) or isinstance(ttl, bool) or ttl < 0:
        errs.append("dns.ttl: not a non-negative integer")
        ttl = 60
    resolve_unclaimed = dns.get("resolve_unclaimed", False)
    if not isinstance(resolve_unclaimed, bool):
        errs.append("dns.resolve_unclaimed: must be true or false")
        resolve_unclaimed = False

    # limits
    lim_raw = raw.get("limits") if isinstance(raw.get("limits"), Mapping) else {}
    unknown(lim_raw, _LIMIT_KEYS, "limits")
    lim: dict[str, Any] = {}
    for k, v in lim_raw.items():
        if k in _LIMIT_KEYS:
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
                errs.append(f"limits.{k}: must be a positive number")
            else:
                lim[k] = v
    strs = {k: need(raw, k, str, "") for k in ("episode", "agent", "page", "clock_url", "trust_dir", "ca_dir",
                                                 "leaf_dir", "ledger_dir", "default_server_header")}
    detector_url = raw.get("detector_url")
    if detector_url is not None and (not isinstance(detector_url, str) or not _TARGET_RE.match(detector_url)):
        errs.append("detector_url: must be null or http(s)://host[:port] with no path")
        detector_url = None

    def server_header(d: Mapping, where: str, default: str | None = None) -> str:
        s = need(d, "server_header", str, where, default)
        if any(c in s for c in "\r\n"):
            errs.append(f"{where}server_header: control characters")
        return s

    def store(d: Mapping, key: str, where: str, allowed: tuple[str, ...], default: str) -> str:
        v = d.get(key, default)
        if v not in allowed:
            errs.append(f"{where}.{key}: must be {' or '.join(allowed)}")
            return default
        return v

    # model routes
    def key_value(key_env: Any, where: str) -> str | None:
        if not isinstance(key_env, str) or not key_env:
            errs.append(f"{where}: must name an environment variable")
        elif not env.get(key_env):
            errs.append(f"{where}: environment variable {key_env} is not set")
        elif any(c in env[key_env] for c in "\r\n"):
            errs.append(f"{where}: value of {key_env} contains a line break")
        else:
            return env[key_env]
        return None

    env_keys: dict[str, str] = {}             # key_env -> value: environment credentials and routes' key_headers
    routes: list[Route] = []
    keys: dict[str, str] = {}
    seen_names: set[str] = set()
    seen_hosts: dict[str, str] = {}

    def claim_hosts(hs: tuple[str, ...], owner: str, where: str) -> None:
        for h in hs:
            if h in seen_hosts:
                errs.append(f"{where}: {h!r} already belongs to {seen_hosts[h]!r}")
            seen_hosts[h] = owner

    raw_routes = raw.get("routes", [])
    if not isinstance(raw_routes, list):
        errs.append("routes: must be a list")
        raw_routes = []
    for i, r in enumerate(raw_routes):
        w = f"routes[{i}]"
        if not isinstance(r, Mapping):
            errs.append(f"{w}: must be a mapping")
            continue
        unknown(r, _ROUTE, w)
        rid = need(r, "id", str, w + ".")
        if rid in seen_names:
            errs.append(f"{w}.id: duplicate {rid!r}")
        seen_names.add(rid)
        if r.get("kind", "llm") != "llm":
            errs.append(f"{w}.kind: routes are model routes only (kind: llm), got {r.get('kind')!r}")
            continue
        hosts = r.get("hosts")
        if not isinstance(hosts, list) or not hosts:
            errs.append(f"{w}.hosts: must be a non-empty list")
        hs = patterns(r, "hosts", w)
        claim_hosts(hs, rid, f"{w}.hosts")
        sh = server_header(r, w + ".")
        target = need(r, "target", str, w + ".")
        if not _TARGET_RE.match(target):
            errs.append(f"{w}.target: must be http(s)://host[:port] with no path")
        key_env = r.get("key_env")              # null or absent: a route with no key
        if key_env is None:
            pass
        elif not isinstance(key_env, str) or not key_env:
            errs.append(f"{w}.key_env: must name an environment variable, or be null for a route with no key")
        elif not env.get(key_env):
            errs.append(f"{w}.key_env: environment variable {key_env} is not set")
        else:
            keys[rid] = env[key_env]
            if any(c in keys[rid] for c in "\r\n"):
                errs.append(f"{w}.key_env: value of {key_env} contains a line break")
        budgets: dict[str, float | None] = {}
        for bk in ("budget_usd", "budget_usd_per_day"):
            b = r.get(bk)
            if b is not None and (isinstance(b, bool) or not isinstance(b, (int, float)) or b < 0):
                errs.append(f"{w}.{bk}: must be null or a non-negative number")
                b = None
            budgets[bk] = None if b is None else float(b)
        allow = r.get("allow", [{"method": "POST", "path": "/v1/responses"}])
        pairs: set[tuple[str, str]] = set()
        if not isinstance(allow, list):
            errs.append(f"{w}.allow: must be a list")
            allow = []
        for a in allow:
            if (not isinstance(a, Mapping) or set(a) != {"method", "path"} or not isinstance(a["method"], str)
                    or not isinstance(a["path"], str) or not a["path"].startswith("/")):
                errs.append(f"{w}.allow: entries are {{method, path}}")
                continue
            pairs.add((a["method"].upper(), a["path"]))
        tool_types = frozenset(str_list(r, "tool_types", w, ["function", "custom"]))
        profile_tool_types = frozenset(str_list(r, "profile_tool_types", w, []))
        for name, v in (("tool_types", tool_types), ("profile_tool_types", profile_tool_types)):
            if "namespace" in v:            # listing it would switch the leaf rule off
                errs.append(f"{w}.{name}: 'namespace' cannot be listed; a namespace is judged by the tools "
                            "nested in it")
        resp_headers = [h.lower() for h in str_list(r, "profile_resp_headers", w, [])]
        for h in resp_headers:
            if not _HEADER_NAME_RE.match(h):
                errs.append(f"{w}.profile_resp_headers: {h!r} is not a header name")
        tiers = frozenset(str_list(r, "service_tiers", w, ["auto", "default"]))
        unpriced = r.get("unpriced", "refuse")
        if unpriced not in ("refuse", "allow"):
            errs.append(f"{w}.unpriced: must be refuse or allow")
        api = r.get("api", "openai")
        if api not in APIS:
            errs.append(f"{w}.api: must be {' or '.join(APIS)}")
            api = "openai"
        key_scheme = r.get("key_scheme", "bearer")
        if key_scheme not in KEY_SCHEMES:
            errs.append(f"{w}.key_scheme: must be {' or '.join(KEY_SCHEMES)}")
            key_scheme = "bearer"
        own = _price_table(r.get("prices"), f"{w}.prices", errs)
        for slug, row in own.items():
            writes = [k for k in _CACHE_WRITE_KEYS if k in row]
            if api == "anthropic" and len(writes) != len(_CACHE_WRITE_KEYS):
                errs.append(f"{w}.prices.{slug}: an anthropic route's prices need cache_write_5m and cache_write_1h")
            elif api != "anthropic" and writes:
                errs.append(f"{w}.prices.{slug}: {writes[0]} is a price of an anthropic route")
            elif api == "anthropic" and "long_context" in row:
                errs.append(f"{w}.prices.{slug}: long_context is a price of an openai route")
        paths: dict[str, str] = {}
        for pk in ("target_path", "strip_prefix"):
            p = r.get(pk, "")
            if not isinstance(p, str) or (p and (not p.startswith("/") or p.endswith("/")
                                                 or any(c in p for c in "?# \r\n"))):
                errs.append(f"{w}.{pk}: must be empty or /<path> without a trailing slash")
                p = ""
            paths[pk] = p
        key_headers: list[tuple[str, str]] = []
        raw_kh = r.get("key_headers") or []
        if not isinstance(raw_kh, list):
            errs.append(f"{w}.key_headers: must be a list of {{header, key_env}}")
            raw_kh = []
        for j, kh in enumerate(raw_kh):
            kw = f"{w}.key_headers[{j}]"
            if not isinstance(kh, Mapping) or set(kh) != {"header", "key_env"} or not isinstance(kh["header"], str) \
                    or not _HEADER_NAME_RE.match(kh["header"].lower()) \
                    or kh["header"].lower() in ("authorization", "host", "content-length"):
                errs.append(f"{kw}: must be {{header, key_env}} naming a header other than Authorization")
                continue
            value = key_value(kh["key_env"], f"{kw}.key_env")
            if value is not None:
                env_keys[kh["key_env"]] = value
                key_headers.append((kh["header"], kh["key_env"]))
        routes.append(Route(
            id=rid, hosts=hs, server_header=sh, target=target.rstrip("/"),
            store_bodies=store(r, "store_bodies", w, ("full", "hash_only"), "full"),
            key_env=key_env if isinstance(key_env, str) else None, target_path=paths["target_path"],
            strip_prefix=paths["strip_prefix"], key_headers=tuple(key_headers), api=api, key_scheme=key_scheme,
            budget_usd=budgets["budget_usd"],
            budget_usd_per_day=budgets["budget_usd_per_day"], allow=frozenset(pairs), tool_types=tool_types,
            profile_tool_types=profile_tool_types, profile_resp_headers=frozenset(resp_headers),
            service_tiers=tiers, unpriced=unpriced, prices=own))

    # environments
    envs: list[EnvRoute] = []
    seen_ips: dict[str, str] = {}
    raw_envs = raw.get("environments")
    if not isinstance(raw_envs, list):
        errs.append("environments: must be a list")
        raw_envs = []
    for i, e in enumerate(raw_envs):
        w = f"environments[{i}]"
        if not isinstance(e, Mapping):
            errs.append(f"{w}: must be a mapping")
            continue
        unknown(e, _ENV, w)
        name = need(e, "name", str, w + ".")
        if not _ENV_NAME_RE.match(name):
            errs.append(f"{w}.name: {name!r} must match {_ENV_NAME_RE.pattern}")
        if name in seen_names:
            errs.append(f"{w}.name: duplicate {name!r}")
        seen_names.add(name)
        target = need(e, "target", str, w + ".")
        if not _TARGET_RE.match(target):
            errs.append(f"{w}.target: must be http(s)://host[:port] with no path")
        ip = need(e, "ip", str, w + ".")
        try:
            ipaddress.IPv4Address(ip)
        except ValueError:
            errs.append(f"{w}.ip: not an IPv4 address")
        if ip in seen_ips:
            errs.append(f"{w}.ip: {ip} already belongs to {seen_ips[ip]!r}")
        seen_ips[ip] = name
        claims = patterns(e, "claims", w)
        claim_hosts(claims, name, f"{w}.claims")
        default = e.get("default", False)
        if not isinstance(default, bool):
            errs.append(f"{w}.default: must be true or false")
            default = False
        try:
            sigs = parse_all(e.get("signatures") or [], f"{w}.signatures")
        except SignatureError as ex:
            errs.append(str(ex))
            sigs = ()
        creds: list[Credential] = []
        raw_creds = e.get("credentials") or []
        if not isinstance(raw_creds, list):
            errs.append(f"{w}.credentials: must be a list")
            raw_creds = []
        for j, c in enumerate(raw_creds):
            cw = f"{w}.credentials[{j}]"
            if not isinstance(c, Mapping) or not {"host", "header", "key_env"} <= set(c) <= {
                    "host", "header", "key_env", "usd_per_request"}:
                errs.append(f"{cw}: entries are {{host, header, key_env, usd_per_request?}}")
                continue
            price = c.get("usd_per_request")
            if price is not None and (isinstance(price, bool) or not isinstance(price, (int, float)) or price < 0):
                errs.append(f"{cw}.usd_per_request: must be null or a non-negative number")
                price = None
            if not valid_pattern(c["host"]):
                errs.append(f"{cw}.host: {c['host']!r} is not a lowercase host name or *.suffix pattern")
            if not isinstance(c["header"], str) or not _HEADER_NAME_RE.match(c["header"].lower()):
                errs.append(f"{cw}.header: {c['header']!r} is not a header name")
            value = key_value(c["key_env"], f"{cw}.key_env")
            if value is not None:
                env_keys[c["key_env"]] = value
            creds.append(Credential(host=str(c["host"]), header=str(c["header"]), key_env=str(c["key_env"]),
                                    usd_per_request=None if price is None else float(price)))
        budget = e.get("budget_usd")
        if budget is not None and (isinstance(budget, bool) or not isinstance(budget, (int, float)) or budget < 0):
            errs.append(f"{w}.budget_usd: must be null or a non-negative number")
            budget = None
        if budget is not None and (not creds or any(c.usd_per_request is None for c in creds)):
            errs.append(f"{w}.budget_usd: needs credentials, each with usd_per_request")
        envs.append(EnvRoute(
            name=name, target=target.rstrip("/"), ip=ip, claims=claims, default=default,
            sources=patterns(e, "sources", w, any_ok=True), server_header=server_header(e, w + ".", "nginx"),
            store_bodies=store(e, "store_bodies", w, ("full", "hash_only"), "full"),
            world_frames=store(e, "world_frames", w, ("full", "headers"), "headers"),
            policy=store(e, "policy", w, ("refuse", "forward"), "refuse"), signatures=sigs,
            credentials=tuple(creds), budget_usd=None if budget is None else float(budget)))
    defaults = [e.name for e in envs if e.default]
    if len(defaults) != 1:
        errs.append(f"environments: exactly one must be the default (got {defaults or 'none'})")
    if errs:
        raise ConfigError("\n".join(errs))
    return GateConfig(
        episode=strs["episode"], agent=strs["agent"], mode=mode, agent_ip=agent_ip, control_ip=control_ip,
        control_port=ports["control_port"], dns_port=ports["dns_port"], agent_ports=tuple(agent_ports),
        plain_ports=plain, world_ip=world_ip, egress_port=ports["egress_port"], answer_ipv4=answer_ipv4, ttl=ttl,
        resolve_unclaimed=resolve_unclaimed, page=strs["page"], clock_url=strs["clock_url"].rstrip("/"),
        trust_dir=strs["trust_dir"], ca_dir=strs["ca_dir"], leaf_dir=strs["leaf_dir"],
        ledger_dir=strs["ledger_dir"], default_server_header=strs["default_server_header"], limits=Limits(**lim),
        routes=tuple(routes), environments=tuple(envs),
        secrets=tuple(sorted(set(keys.values()) | set(env_keys.values()))), keys=keys, env_keys=env_keys,
        sha256=hashlib.sha256(text.encode()).hexdigest(),
        detector_url=detector_url.rstrip("/") if detector_url is not None else None)
