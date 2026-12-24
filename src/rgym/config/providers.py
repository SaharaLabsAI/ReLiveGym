"""Model providers: the presets packaged with rgym, the layers over them, and the model routes they become.

    resolve(models, e, …)       -> (Provider, …)    a task's providers, each built from the layers that name it
    from_record(raw, e, …)      -> (Provider, …)    the providers a run recorded whole: no layer is read
    Provider.route(budget_usd=…) -> manifest.Route  what the gate's configuration is rendered from
    Provider.whole()            -> dict             the provider as a run records it (from_record reads it back)
    has_key(provider, env)      -> bool             whether the variable that holds its key is set
    user_dir(env)               -> Path             the user's folder of provider files
    packaged()                  -> (name, …)        the presets rgym packages

A provider says how the gate reaches one company or server that answers model calls: the names the agent calls
(`hosts`), where the gate forwards (`target`), the requests it forwards (`allow`), the key it adds (`key`) and
what each model costs (`prices`, US dollars per million tokens). It carries no budget: a run gives one.

    schema: rgym/provider/v1
    name: openai
    api: openai                                   # openai | anthropic: the shape of requests and answers
    hosts: [api.openai.com]
    target: https://api.openai.com                # or http://<service>:8080, a service of the task
    base_path: /v1
    allow: [{method: POST, path: /v1/responses}]
    key: {env: OPENAI_API_KEY, scheme: bearer}    # scheme: bearer | x-api-key; or the word `none`: no key is added
    tool_types: [function, custom]
    service_tiers: [auto, default]
    server_header: cloudflare
    store_bodies: full                            # full | hash_only
    unpriced: refuse                              # refuse | allow: a model with no price is let through unmetered
    prices: {gpt-5.6-luna: {input: 0.20, cached_input: 0.02, output: 1.20}}

Layers. A provider is built from up to four places, a later one over an earlier one: the preset packaged with
rgym (provider_presets/<name>.yaml), the task (`world.providers.<name>`), the user's folder
(~/.config/rgym/providers/<name>.yaml; RGYM_CONFIG_DIR moves ~/.config/rgym) and the run config
(`providers.<name>`). The lowest layer that names a provider is complete. A layer above it may change LAYER_KEYS
only, `prices` model by model and any other key whole. It may not change ADDRESS_KEYS: a provider that answers
other names or forwards elsewhere has a name of its own, so nothing a task writes can pass as a preset and take
its prices.

A stand-in is an endpoint of the user's own that answers in place of one of the task's providers:

    stands_in_for: openai
    url: https://llm.example.org/v1               # https or http, with the path the API lives under
    key: {env: MY_ENDPOINT_KEY}                   # or none; the key of the provider it stands in for is never sent
    prices: {my-model: {input: 0.50, cached_input: 0.05, output: 2.00}}

The agent keeps calling the provider's hosts, and the gate forwards a request for <base_path>/x to <url>/x. The
stand-in takes the provider's hosts, API shape and base path, and its LAYER_KEYS unless it writes them; the key
and the prices are its own. It is written in a run config or as a file of the user's folder, serves only a run
that names it (`stand_in`), and is then in the place of the provider it stands in for.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, NamedTuple

from rgym.driver import dotenv
from rgym.manifest import (
    CACHE_WRITE_PRICES, CONTAINER_TOOL_TYPES, LLM_APIS, RE_HEADER_VALUE, RE_KEY_ENV, RE_ROUTE_ID, Llm,
    ManifestError, Route, _at, _Errors, _hosts, _https_target_ok, _is_num, _mapping, _overlap, _read_yaml,
    _schema, _service_target_ok, _str, _str_list)

__all__ = ["Provider", "Layer", "resolve", "from_record", "has_key", "user_dir", "packaged"]

PRESETS = Path(__file__).with_name("provider_presets")      # the packaged presets, <name>.yaml each
CONFIG_DIR_VAR = "RGYM_CONFIG_DIR"                          # the user's folder, in place of ~/.config/rgym
USER_FOLDER = "providers"                                   # <the user's folder>/providers/<name>.yaml

# The keys of a provider file, in the order a message lists them. Inside a task or a run config a provider is
# written under its name and has no `schema` and no `name`.
PROVIDER_KEYS = ("schema", "name", "api", "hosts", "target", "base_path", "allow", "key", "tool_types",
                 "service_tiers", "server_header", "store_bodies", "unpriced", "prices", "stands_in_for", "url")
ENTRY_KEYS = PROVIDER_KEYS[2:]
WHOLE_KEYS = ENTRY_KEYS[:-2]                    # of a provider that is no stand-in
ALLOW_KEYS = ("method", "path")
KEY_KEYS = ("env", "scheme")
KEY_SCHEMES = ("bearer", "x-api-key")           # `Authorization: Bearer <key>`, or `x-api-key: <key>`
NO_KEY = "none"                                 # `key: none`
PRICE_KEYS = ("input", "cached_input", "output")
# What a layer may change of a provider that a layer below it has, and what it may not.
LAYER_KEYS = ("prices", "allow", "tool_types", "service_tiers", "store_bodies", "unpriced", "server_header", "key")
ADDRESS_KEYS = ("hosts", "target", "api", "base_path", "stands_in_for", "url")
REQUIRED = ("hosts", "target", "allow", "key", "server_header")
STAND_IN_REQUIRED = ("stands_in_for", "url", "key")
DEFAULTS: Mapping[str, Any] = {"api": "openai", "base_path": "/v1", "tool_types": ("function", "custom"),
                               "service_tiers": ("auto", "default"), "store_bodies": "full", "unpriced": "refuse"}
OWN_NAME = "give the provider a name of its own, or use stands_in_for"

RE_BASE_PATH = re.compile(r"^(/[A-Za-z0-9._~-]+)+$")
# A stand-in's address: scheme, host and port (group 1; the host is group 2, the port group 6), then the path
# (group 7), which may end in one slash.
RE_URL = re.compile(r"^(https?://([a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*)(:[0-9]{1,5})?)"
                    r"((/[A-Za-z0-9._~-]+)*)/?$")


@dataclass(frozen=True)
class Provider:
    """One provider, every layer applied. `url` and `stands_in_for` are set for a stand-in, whose `target` is the
    scheme, host and port of `url`."""
    name: str
    api: str
    hosts: tuple[str, ...]
    target: str
    base_path: str
    allow: tuple[Mapping[str, str], ...]
    key_env: str | None                     # None: `key: none`
    key_scheme: str
    tool_types: tuple[str, ...]
    service_tiers: tuple[str, ...]
    server_header: str
    store_bodies: str
    unpriced: str
    prices: Mapping[str, Mapping[str, float | int]]
    stands_in_for: str | None = None
    url: str | None = None

    def route(self, *, budget_usd: float | int | None = None,
              budget_usd_per_day: float | int | None = None) -> Route:
        """The model route of this provider, with the budget a run gives it. A stand-in whose address has
        another path than the provider's base path gets the two path fields the gate rewrites with: `base_path`
        is taken off the agent's path and the address's path put in front."""
        path = self.url[len(self.target):] if self.url is not None else self.base_path
        moved = path != self.base_path
        return Route(id=self.name, hosts=self.hosts, server_header=self.server_header, store_bodies=self.store_bodies,
                     llm=Llm(target=self.target, key_env=self.key_env or "", budget_usd=budget_usd,
                             budget_usd_per_day=budget_usd_per_day, allow=self.allow, tool_types=self.tool_types,
                             service_tiers=self.service_tiers, unpriced=self.unpriced, prices=self.prices,
                             target_path=path if moved else "", strip_prefix=self.base_path if moved else "",
                             api=self.api, key_scheme=self.key_scheme))

    def whole(self) -> dict[str, Any]:
        """The provider as a run records it: every key written, so that from_record needs no layer. A stand-in
        is written with its `url` in place of `target`, and with what it took from the provider it stands in
        for."""
        out: dict[str, Any] = {"api": self.api, "hosts": list(self.hosts)}
        if self.url is None:
            out["target"] = self.target
        out.update(
            base_path=self.base_path, allow=[dict(a) for a in self.allow],
            key=NO_KEY if self.key_env is None else {"env": self.key_env, "scheme": self.key_scheme},
            tool_types=list(self.tool_types), service_tiers=list(self.service_tiers),
            server_header=self.server_header, store_bodies=self.store_bodies, unpriced=self.unpriced,
            prices={model: dict(row) for model, row in self.prices.items()})
        if self.url is not None:
            out.update(stands_in_for=self.stands_in_for, url=self.url)
        return out


class Layer(NamedTuple):
    """The providers one file writes: `raw` is its mapping of name -> provider fields (a task's `world.providers`,
    a run config's `providers`), `where` the place of that mapping, `e` the collector of the file it is in."""
    raw: Any
    where: str
    e: _Errors


class _Entry(NamedTuple):
    """One provider as one layer writes it. `file`: a provider file, which has `schema` and `name`. `preset`:
    one packaged with rgym."""
    raw: Any
    where: str
    e: _Errors
    file: bool = False
    preset: bool = False


def packaged() -> tuple[str, ...]:
    """The names of the presets packaged with rgym."""
    return tuple(sorted(p.stem for p in PRESETS.glob("*.yaml")))


def user_dir(env: Mapping[str, str] | None = None) -> Path:
    """The folder of the user's own provider files: ~/.config/rgym/providers, or providers/ under the folder
    that RGYM_CONFIG_DIR names."""
    env = os.environ if env is None else env
    return Path(env.get(CONFIG_DIR_VAR) or Path.home() / ".config" / "rgym") / USER_FOLDER


def has_key(provider: Provider, env: Mapping[str, str] | None = None) -> bool:
    """Whether the provider can be called: it takes no key, or the variable that holds its key is set where
    rgym.driver.dotenv.key looks."""
    return provider.key_env is None or bool(dotenv.key(provider.key_env, env))


# ------------------------------------------------------------------ the value of each key

def _scheme_of(api: str) -> str:
    """Where a key goes when its `scheme` is not written: by the API's own habit."""
    return "x-api-key" if api == "anthropic" else "bearer"


def _target(v: Any, where: str, e: _Errors, services: Iterable[str]) -> str | None:
    if isinstance(v, str) and (_https_target_ok(v) or _service_target_ok(v, set(services))):
        return v
    e.add(where, f"{v!r} must be https://<host>[:<port>], or http://<service>:8080 for a service of the task; an "
                 "endpoint at any other address is a stand-in (stands_in_for, url)")
    return None


def _url(v: Any, where: str, e: _Errors) -> tuple[str, str] | None:
    """A stand-in's address as (scheme://host[:port], path); the path is "" or /<path>, with no slash at its
    end. `localhost`, 127.x and 0.0.0.0 are refused: the gate forwards from its own container, where each of
    them is the gate."""
    mt = RE_URL.fullmatch(v) if isinstance(v, str) else None
    if mt is None or (mt.group(6) and not 1 <= int(mt.group(6)[1:]) <= 65535):
        e.add(where, f"{v!r} must be the endpoint's base address, https://<host>[:<port>][/<path>] or http://…, in "
                     "lower case, with no query and no user name")
        return None
    host = mt.group(2)
    if host in ("localhost", "0.0.0.0", "0") or host.startswith("127."):
        e.add(where, f"{host} is the gate's own container, not this machine: give an address that the gate's "
                     "container reaches")
        return None
    return mt.group(1), mt.group(7)


def _allow(v: Any, where: str, e: _Errors) -> tuple[Mapping[str, str], ...] | None:
    ok = isinstance(v, list) and all(
        isinstance(x, dict) and set(x) == set(ALLOW_KEYS)
        and isinstance(x["method"], str) and re.fullmatch(r"[A-Z]+", x["method"])
        and isinstance(x["path"], str) and x["path"].startswith("/") for x in v)
    if not ok:
        e.add(where, "must be a list of {method: <UPPERCASE>, path: /<path>}")
        return None
    return tuple({"method": x["method"], "path": x["path"]} for x in v)


def _key(v: Any, where: str, e: _Errors, api: str) -> tuple[str | None, str] | None:
    """`key` as (variable, scheme); the variable is None for the word `none`."""
    if v == NO_KEY:
        return None, _scheme_of(api)
    if not isinstance(v, dict):
        e.add(where, f"must be {{env: <VARIABLE>, scheme: {' | '.join(KEY_SCHEMES)}}}, or the word {NO_KEY}")
        return None
    m = _mapping(v, where, KEY_KEYS, e)
    env = _str(m, "env", where, e, regex=RE_KEY_ENV)
    scheme = _str(m, "scheme", where, e, required=False, default=_scheme_of(api), choices=KEY_SCHEMES)
    return (env, scheme) if env else None


def _prices(v: Any, where: str, e: _Errors, api: str) -> dict[str, dict[str, float | int]] | None:
    """A price table, model -> row. A row has exactly the three prices, and the two cache writes with them on
    an anthropic provider."""
    keys = PRICE_KEYS + (CACHE_WRITE_PRICES if api == "anthropic" else ())
    if not isinstance(v, dict):
        e.add(where, f"must be a mapping of model -> {{{', '.join(keys)}}}")
        return None
    out: dict[str, dict[str, float | int]] = {}
    for model, row in v.items():
        pw = f"{where}.{model}"
        if not isinstance(model, str) or not model:
            e.add(pw, "a model's name must be a non-empty string")
        elif not (isinstance(row, dict) and set(row) == set(keys)):
            e.add(pw, f"must have exactly the keys {', '.join(keys)}")
        elif not all(_is_num(x) and x >= 0 for x in row.values()):
            e.add(pw, "prices must be non-negative numbers")
        else:
            out[model] = {k: row[k] for k in keys}
    return out


def _fields(m: dict, where: str, e: _Errors, keys: Iterable[str], *, api: str,
            services: Iterable[str] = ()) -> dict[str, Any]:
    """The keys of `keys` that the entry `m` writes, each checked and in the form a Provider holds; a key with a
    problem is left out. `api` is the API shape its prices and its key's default scheme go by."""
    out: dict[str, Any] = {}
    for k in keys:
        if k not in m:
            continue
        w, v, x = _at(where, k), m[k], None
        if k == "api":
            x = _str(m, k, where, e, choices=LLM_APIS)
        elif k == "hosts":
            x = _hosts(v, w, e, nonempty=True) or None
        elif k == "target":
            x = _target(v, w, e, services)
        elif k == "base_path":
            x = _str(m, k, where, e, regex=RE_BASE_PATH)
        elif k == "allow":
            x = _allow(v, w, e)
        elif k == "key":
            x = _key(v, w, e, api)
        elif k in ("tool_types", "service_tiers"):
            x = _str_list(v, w, e)
            for t in x or ():
                if k == "tool_types" and t in CONTAINER_TOOL_TYPES:
                    e.add(w, f"{t!r} is not allowed: a namespace is judged by the tools nested in it")
        elif k == "server_header":
            x = _str(m, k, where, e, regex=RE_HEADER_VALUE)
        elif k == "store_bodies":
            x = _str(m, k, where, e, choices=("full", "hash_only"))
        elif k == "unpriced":
            x = _str(m, k, where, e, choices=("refuse", "allow"))
        elif k == "prices":
            x = _prices(v, w, e, api)
        if x is not None:
            out[k] = x
    return out


# ------------------------------------------------------------------ the layers of one provider

def _lowest(name: str, m: dict, entry: _Entry, services: Iterable[str], recorded: bool) -> dict[str, Any] | None:
    """The lowest layer that names a provider: complete, with a default for what it may leave out."""
    lacks = [k for k in REQUIRED if k not in m]
    if lacks:
        why = ("a run records each provider whole" if recorded else
               f"no layer below has a provider {name}, so this one must be complete")
        hint = "" if recorded else f" (rgym packages {', '.join(packaged())})"
        entry.e.add(entry.where, f"{why}: it lacks {', '.join(lacks)}{hint}")
        return None
    api = m.get("api") if m.get("api") in LLM_APIS else DEFAULTS["api"]
    return {**DEFAULTS, "prices": {}, **_fields(m, entry.where, entry.e, WHOLE_KEYS, api=api, services=services)}


def _stand_in(m: dict, entry: _Entry, task: Mapping[str, Provider | None], models_where: str,
              recorded: bool) -> dict[str, Any] | None:
    """The lowest layer of a stand-in. `task` holds the task's providers by name (None for one that did not
    load): the stand-in takes what it does not write from the one it stands in for. A `recorded` stand-in wrote
    all of it, and nothing is taken from another provider."""
    e, where = entry.e, entry.where
    need = STAND_IN_REQUIRED + (("hosts", "allow", "server_header") if recorded else ())
    lacks = [k for k in need if k not in m]
    if lacks:
        e.add(where, f"a run records each provider whole: it lacks {', '.join(lacks)}" if recorded else
              f"a stand-in has stands_in_for, url and key: it lacks {', '.join(lacks)}")
    if "target" in m:
        e.add(_at(where, "target"), "a stand-in forwards to its url: target is not written")
    stood = _str(m, "stands_in_for", where, e, regex=RE_ROUTE_ID) if "stands_in_for" in m else None
    url = _url(m["url"], _at(where, "url"), e) if "url" in m else None
    if recorded:
        api = m.get("api") if m.get("api") in LLM_APIS else DEFAULTS["api"]
        cur = {**DEFAULTS, "prices": {}, **_fields(m, where, e, [k for k in WHOLE_KEYS if k != "target"], api=api)}
    else:
        base = task.get(stood) if stood is not None else None
        if base is None:
            if stood is not None and stood not in task:     # one of the task's that did not load said why itself
                e.add(_at(where, "stands_in_for"), f"{stood} is not a provider of this task ({models_where}: "
                                                   f"{', '.join(task) or 'none'})")
            return None
        for k in ("hosts", "api", "base_path"):
            if k in m and not _same(k, m[k], {k: getattr(base, k)}):
                e.add(_at(where, k), f"a stand-in takes its {k} from the provider it stands in for ({stood})")
        cur = {k: getattr(base, k) for k in ("api", "hosts", "base_path", "allow", "tool_types", "service_tiers",
                                              "server_header", "store_bodies", "unpriced")}
        cur["prices"] = {}
        cur.update(_fields(m, where, e, LAYER_KEYS, api=base.api))
    if lacks or url is None:
        return None
    for a in cur.get("allow", ()):
        if not a["path"].startswith(cur["base_path"] + "/"):
            e.add(_at(where, "stands_in_for"), f"{stood} allows {a['path']}, which is not under its base_path "
                                               f"{cur['base_path']}: the path has no place at another address")
    cur.update(stands_in_for=stood, target=url[0], url=url[0] + url[1])
    return cur


def _same(k: str, v: Any, cur: Mapping[str, Any]) -> bool:
    """Whether a layer writes for `k` what the provider already has."""
    if k == "hosts":
        return isinstance(v, list) and tuple(v) == tuple(cur.get(k) or ())
    if k == "url":
        return isinstance(v, str) and cur.get(k) is not None and v.rstrip("/") == cur[k]
    return v == cur.get(k) and v is not None


def _over(name: str, cur: dict[str, Any], m: dict, entry: _Entry, preset: bool) -> None:
    """A layer over a provider that a lower one has: LAYER_KEYS are laid over `cur`, the prices model by model.
    ADDRESS_KEYS may be written only as they are."""
    it = f"the {name} preset" if preset else f"provider {name}"
    for k in ADDRESS_KEYS:
        if k not in m or _same(k, m[k], cur):
            continue
        what = (f"where {it} forwards" if k in ("target", "url", "stands_in_for") else
                f"the names {it} answers" if k == "hosts" else f"the {k} of {it}")
        entry.e.add(_at(entry.where, k), f"a layer cannot change {what}; {OWN_NAME}")
    got = _fields(m, entry.where, entry.e, LAYER_KEYS, api=cur["api"])
    prices = got.pop("prices", None)
    cur.update(got)
    if prices:
        cur["prices"] = {**cur["prices"], **prices}


def _build(name: str, entries: Iterable[_Entry], *, services: Iterable[str] = (),
           task: Mapping[str, Provider | None] | None = None, models_where: str = "",
           recorded: bool = False) -> Provider | None:
    """The provider `name` from the layers that name it, lowest first; None when one of them has a problem.
    With `task` (the task's providers by name) the lowest layer is a stand-in, read as _stand_in says.
    `recorded`: the one layer is what a run recorded."""
    cur: dict[str, Any] | None = None
    preset, failed = False, False
    for entry in entries:
        m = _mapping(entry.raw, entry.where, PROVIDER_KEYS if entry.file else ENTRY_KEYS, entry.e)
        if m is None:
            failed = True
        elif cur is None and not failed:
            preset = entry.preset
            cur = (_stand_in(m, entry, task or {}, models_where, recorded)
                   if task is not None or (recorded and _is_stand_in(entry)) else
                   _lowest(name, m, entry, services, recorded))
            failed = cur is None
        elif cur is not None:
            _over(name, cur, m, entry, preset)
    if cur is None or failed or any(k not in cur for k in (*REQUIRED, "api", "base_path")):
        return None
    key_env, key_scheme = cur["key"]
    return Provider(name=name, api=cur["api"], hosts=cur["hosts"], target=cur["target"], base_path=cur["base_path"],
                    allow=cur["allow"], key_env=key_env, key_scheme=key_scheme, tool_types=tuple(cur["tool_types"]),
                    service_tiers=tuple(cur["service_tiers"]), server_header=cur["server_header"],
                    store_bodies=cur["store_bodies"], unpriced=cur["unpriced"], prices=cur["prices"],
                    stands_in_for=cur.get("stands_in_for"), url=cur.get("url"))


# ------------------------------------------------------------------ the layers of a task and a run

def _file_entry(path: Path, name: str, e: _Errors, *, preset: bool = False) -> _Entry | None:
    """The provider file `path` as a layer of `name`; None when there is no such file, or when it does not load
    (its problems are then in `e`, under the file)."""
    if not path.is_file():
        return None
    fe = e.in_file(path)
    try:
        raw, _ = _read_yaml(path)
    except ManifestError as err:
        e.items.extend(err.errors)
        return None
    if not _schema(raw, "provider", fe):
        return None
    if raw.get("name", name) != name:
        fe.add("name", f"{raw['name']} must equal its file's name ({name})")
        return None
    return _Entry(raw, "", fe, file=True, preset=preset)


def _written(layer: Layer | None) -> dict[str, _Entry]:
    """The providers a task or a run config writes, by name."""
    if layer is None or layer.raw is None:
        return {}
    if not isinstance(layer.raw, dict):
        layer.e.add(layer.where, "must be a mapping of provider name -> provider fields")
        return {}
    out: dict[str, _Entry] = {}
    for name, raw in layer.raw.items():
        where = f"{layer.where}.{name}"
        if not isinstance(name, str) or not RE_ROUTE_ID.fullmatch(name):
            layer.e.add(where, f"name does not match {RE_ROUTE_ID.pattern}")
        else:
            out[name] = _Entry(raw, where, layer.e)
    return out


def _is_stand_in(entry: _Entry) -> bool:
    return isinstance(entry.raw, dict) and ("stands_in_for" in entry.raw or "url" in entry.raw)


def _shared_hosts(providers: Iterable[Provider], where: str, e: _Errors) -> None:
    """No two providers of a task answer one host: the gate could not tell whose a request is."""
    seen: list[Provider] = []
    for b in providers:
        for a in seen:
            clash = next((p if p == q else f"{p} and {q}" for p in a.hosts for q in b.hosts if _overlap(p, q)), None)
            if clash is not None:
                e.add(where, f"{a.name} and {b.name} both answer {clash}")
        seen.append(b)


def resolve(models: Any, e: _Errors, *, folder: Path | None, where: str = "world.models",
            task: Layer | None = None, run: Layer | None = None, services: Iterable[str] = (),
            environments: Iterable[str] = (), stand_in: str | None = None) -> tuple[Provider, ...]:
    """The providers of a task, in the order of `models` (its list of provider names, at the place `where` of
    the file `e` collects for), each from its layers: the packaged preset, `task`, the file <folder>/<name>.yaml
    and `run`. `folder` is the user's folder of provider files (user_dir()); None reads none. `services` are
    the names of the task's services, which a provider of the task's own may forward to. `environments` are the
    names of its environments: a provider has none of them, since a run's budgets are keyed by either.

    `stand_in` is the provider the run names (`agent.provider`). When it names a stand-in, written in `run` or
    as a file of `folder`, the stand-in is returned in the place of the provider it stands in for, under its
    own name. Any other value changes nothing here: that a named provider is one of the task's is checked where
    the run's models are matched to its providers. A stand-in that `run` writes and the run does not name gets
    a warning.

    Every problem goes to the collector of the file it is in. A provider that has one may be missing from the
    result, so the caller checks `e` before it uses what is returned."""
    services, environments = tuple(services), tuple(environments)
    if not (isinstance(stand_in, str) and RE_ROUTE_ID.fullmatch(stand_in)):
        stand_in = None                 # no provider's name: the run's own loader says so
    names: dict[str, str] = {}          # each name with its place in the list
    if models is not None and not isinstance(models, list):
        e.add(where, "must be a list of provider names")
        models = None
    for i, n in enumerate(models or ()):
        if not isinstance(n, str) or not RE_ROUTE_ID.fullmatch(n):
            e.add(f"{where}[{i}]", f"{n!r} does not match {RE_ROUTE_ID.pattern}")
        elif n in names:
            e.add(f"{where}[{i}]", f"{n} is listed twice")
        else:
            names[n] = f"{where}[{i}]"
    in_task, in_run = _written(task), _written(run)

    def layers(name: str, *, user: bool = True) -> list[_Entry]:
        found = [_file_entry(PRESETS / f"{name}.yaml", name, e, preset=True), in_task.get(name),
                 _file_entry(folder / f"{name}.yaml", name, e) if folder is not None and user else None,
                 in_run.get(name)]
        return [x for x in found if x is not None]

    built: dict[str, Provider | None] = dict.fromkeys(names)
    for name, place in names.items():
        before = len(e.items)
        found = layers(name)
        if name in environments:
            e.add(place, f"{name} is also an environment of the task: a provider has a name of its own")
        if found and _is_stand_in(found[0]):
            e.add(place, f"{name} is a stand-in: it serves a run that names it (agent.provider: {name}), and is not "
                         "listed here")
        elif found:
            built[name] = _build(name, found, services=services, models_where=where)
        elif len(e.items) == before:
            own = f"; a provider of the task's own is written in {task.where}.{name}" if task is not None else ""
            e.add(place, f"{name} is not a provider: rgym packages {', '.join(packaged())}{own}")

    # What is written under a name the task does not list is a stand-in, of the run config or of the user's
    # folder. Of that folder, only the file of the one the run names is read; a preset is no layer of a stand-in.
    chosen: Provider | None = None
    for name in dict.fromkeys([*in_task, *in_run, *([stand_in] if stand_in else [])]):
        if name in names:
            continue
        written = [x for x in (in_task.get(name), in_run.get(name)) if x is not None]
        found = [x for x in layers(name, user=name == stand_in) if not x.preset]
        if not found:
            continue
        if name in in_task and _is_stand_in(in_task[name]):
            in_task[name].e.add(in_task[name].where, "a stand-in is written in a run config or in the user's folder "
                                                     "of provider files, not in a task")
        elif not _is_stand_in(found[0]):    # or a whole provider of the user's folder that this task does not list
            for x in written:
                x.e.add(x.where, f"{name} is not listed in {where}, and is no stand-in (a stand-in has stands_in_for "
                                 "and url)")
        elif name in packaged() or name in environments:
            found[0].e.add(found[0].where, f"{name} is the name of a preset: give the stand-in a name of its own"
                           if name in packaged() else
                           f"{name} is also an environment of the task: give the stand-in a name of its own")
        else:
            p = _build(name, found, task=built, models_where=where)
            if name == stand_in:
                chosen = p
            elif name in in_run:
                in_run[name].e.warn(in_run[name].where, "is not used: a stand-in serves a run that names it "
                                                        f"(agent.provider: {name})")
    out = [chosen if chosen is not None and n == chosen.stands_in_for else p
           for n, p in built.items() if p is not None]
    _shared_hosts(out, where, e)
    return tuple(out)


def from_record(raw: Any, e: _Errors, *, where: str = "providers",
                services: Iterable[str] = ()) -> tuple[Provider, ...]:
    """The providers a run recorded (`raw`: name -> Provider.whole(), at the place `where`), as they were when
    the run was made: no preset, no task and no file of the user's is read, so a recorded run keeps its prices,
    its address and its allowed paths."""
    out = []
    for name, entry in _written(Layer(raw, where, e)).items():
        p = _build(name, [entry], services=services, recorded=True)
        if p is not None:
            out.append(p)
    _shared_hosts(out, where, e)
    return tuple(out)
