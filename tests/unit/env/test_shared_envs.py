"""Shared environments and the generic classifier's data file."""
import json
import re
from pathlib import Path

import yaml

from rgym import discovery
from rgym.driver import worldinfo
from rgym.env.conformance import assert_writes_contained, running
from rgym.env.runtime import Environment
from rgym.env.signatures import Signature, classify_generic, match_http, parse_all

ROOT = Path(__file__).resolve().parents[3]
ENVS = ROOT / "envs"
KEYS = {"schema", "name", "entry", "image", "hosts", "default", "money", "summary", "modes", "labels",
        "server_header", "writes", "sources", "credentials", "config"}


def load(name):
    """The environment's env.yaml as the loader hands it to the environment's container: every default filled in
    (the files leave out the values that are the defaults)."""
    found = discovery.name_of(discovery.ENVIRONMENT, ENVS / name)
    return json.loads(json.dumps(worldinfo.describe_environment(found)["spec"]))


def test_env_yaml_files_follow_the_schema():
    written = {p.parent.name: yaml.safe_load(p.read_text()) for p in ENVS.glob("*/env.yaml")}
    assert set(written) == {"web", "search", "packages", "code", "usage"}
    specs = {name: load(name) for name in written}
    for name, s in specs.items():
        w = written[name]
        assert set(w) <= KEYS and w["name"] == name and re.fullmatch(r"[a-z][a-z0-9-]{0,19}", name)
        assert w["schema"] == "rgym/env/v1"
        if name == "usage":                                     # authored: the gate's meters (test_usage_env.py)
            assert s["modes"] == {"real": "authored", "sim": "authored"} and s["entry"] == "usage_env:Usage"
            continue
        assert s["modes"] == {"real": "pass-through", "sim": "refuse"} and s["entry"] == "rgym.env.passthrough"
        parse_all(s["writes"]["signatures"], name)
        Environment(s, mode="real", egress="http://127.0.0.1:1")
    assert [n for n, s in specs.items() if s["default"]] == ["web"]


async def test_web_always_refuses_its_list_even_under_forward():
    web = load("web")
    web["writes"]["policy"] = "forward"                         # a run's override
    async with running(Environment, web) as h:
        examples = await assert_writes_contained(h)
        assert len(examples) == len(web["writes"]["signatures"])
        r = await h.request("POST", "api.free.example", "/v1/convert", data=b"a=1")      # forwarded
        assert r.status == 200 and r.headers["X-RGYM-Rule"] == "generic:other"
        assert r.headers["X-RGYM-Decision"] == "forward"                   # flagged for review


async def test_generic_classification_on_the_agent_leg():
    async with running(Environment, load("code")) as h:
        def rule(r):
            return r.status, r.headers["X-RGYM-Rule"]
        assert rule(await h.request("POST", "github.com", "/o/r.git/git-upload-pack", data=b"0000")) == \
            (200, "generic:git_fetch")
        assert rule(await h.request("POST", "github.com", "/o/r.git/git-receive-pack", data=b"0000")) == \
            (403, "generic:git_push;guessed")
        assert rule(await h.request("POST", "api.github.com", "/graphql", data=b'{"query":"{ viewer { login } }"}')) \
            == (200, "generic:graphql_query")
        assert rule(await h.request("POST", "api.github.com", "/graphql",
                                    data=b'{"query":"mutation { addStar(input:{}) { x } }"}'))[0] == 403
    async with running(Environment, load("search")) as h:
        r = await h.request("POST", "html.duckduckgo.com", "/html/", data=b"q=exchange")
        assert (r.status, r.headers["X-RGYM-Rule"]) == (200, "search:0")
    async with running(Environment, load("packages")) as h:
        r = await h.request("POST", "registry.npmjs.org", "/-/npm/v1/security/audits/quick", data=b"{}")
        assert (r.status, r.headers["X-RGYM-Rule"]) == (200, "packages:0")
        assert (await h.request("PUT", "registry.npmjs.org", "/left-pad", data=b"{}")).status == 403


def test_generic_yaml_lists_the_code_path():
    rules = yaml.safe_load((ROOT / "src" / "rgym" / "env" / "rules" / "generic.yaml").read_text())["rules"]
    for r in rules:
        assert r["kind"] in ("read", "write") and ("match" in r or "code" in r)
        ex = r["example"]
        if ex is None:
            continue
        body = ex.get("body")
        body = None if body is None else body.encode() if isinstance(body, str) else json.dumps(body)
        assert classify_generic(ex["method"], ex["path"], body) == (r["kind"], f"generic:{r['id']}"), r["id"]
        if "match" in r:
            sigs = [Signature.parse(m) for m in r["match"]]
            assert match_http(sigs, "h.example", ex["method"], ex["path"], body) is not None
    in_code = set(re.findall(r'"generic:([a-z_]+)"', (ROOT / "src" / "rgym" / "env" / "signatures.py").read_text()))
    assert in_code <= {r["id"] for r in rules}
