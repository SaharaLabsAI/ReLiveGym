"""The runtime's provenance check (src/rgym/env/runtime.py `provenance_issue`): a label must be one the mode may
produce and one env.yaml declares or the runtime sets itself. A mismatch is logged, flagged and counted; the
response is served unchanged."""
import json
import logging

from rgym.env.conformance import assert_provenance_in_mode, running
from rgym.env.runtime import PROVENANCE_CHECK, Environment, context

SPEC = {"name": "news", "hosts": ["news.example"], "default": False, "money": False,
        "modes": {"real": "authored", "sim": "replay"}, "labels": ["archive", "live", "authored", "refused"],
        "server_header": "nginx", "writes": {"classifier": "generic", "policy": "refuse"}}


class FirstParty(Environment):
    """A first-party service: live ingestion in real mode, the archive in sim; `/bug` labels sim data `live`."""

    async def authored(self, req):
        if req.path == "/":
            return self.response(200, "about")                   # its own page: `authored`, set by the runtime
        context(req).provenance = "live"
        return self.response(200, '{"items": []}', content_type="application/json")

    async def replay(self, req):
        ctx = context(req)
        if req.path == "/":
            ctx.provenance = "authored"
        elif req.path == "/bug":
            ctx.provenance = "live"                              # live data in a sim episode
        elif req.path == "/odd":
            ctx.provenance = "history"                           # a sim label env.yaml does not declare
        else:
            ctx.provenance = "archive"
        return self.response(200, '{"items": []}', content_type="application/json")


async def test_a_first_party_service_passes_in_both_modes_and_live_in_sim_is_flagged(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="rgym.env")
    async with running(FirstParty(SPEC, mode="real", state_dir=tmp_path)) as h:
        assert await assert_provenance_in_mode(h, ("GET", "news.example", "/"), ("GET", "news.example", "/v1/news"),
                                               ("POST", "news.example", "/v1/news")) == ["authored", "live", "refused"]
    env = FirstParty(SPEC, mode="sim", state_dir=tmp_path)
    async with running(env) as h:
        assert await assert_provenance_in_mode(h, ("GET", "news.example", "/"),
                                               ("GET", "news.example", "/v1/news")) == ["authored", "archive"]
        for path, issue in (("/bug", "mode"), ("/bug", "mode"), ("/odd", "undeclared")):
            r = await h.request("GET", "news.example", path)
            assert r.status == 200 and r.headers["X-RGYM-Provenance"] in ("live", "history")    # served unchanged
            assert r.headers[PROVENANCE_CHECK] == issue
        assert env.provenance_mismatches == 3
        try:
            await assert_provenance_in_mode(h, ("GET", "news.example", "/bug"))
        except AssertionError as e:
            assert "'live'" in str(e)
        else:
            raise AssertionError("the conformance check let `live` through in sim")
    rows = [json.loads(m) for m in caplog.messages if m.startswith("{")]
    flagged = [r for r in rows if r.get("provenance_check")]
    assert [(r["path"], r["provenance_check"]) for r in flagged][:3] == [("/bug", "mode"), ("/bug", "mode"),
                                                                         ("/odd", "undeclared")]
    warned = [(r["provenance"], r["issue"]) for r in rows if r.get("event") == "provenance_mismatch"]
    assert warned == [("live", "mode"), ("history", "undeclared")]       # the first of each kind only


async def test_runtime_labels_need_no_declaration_and_unknown_labels_are_flagged(tmp_path):
    passthrough = dict(SPEC, name="web", hosts=[], modes={"real": "pass-through", "sim": "refuse"},
                       labels=["refused"])
    async with running(Environment, passthrough, mode="real", state_dir=tmp_path) as h:
        assert await assert_provenance_in_mode(h, ("GET", "pages.example", "/a")) == ["live"]
    async with running(Environment, passthrough, mode="sim", state_dir=tmp_path) as h:
        assert await assert_provenance_in_mode(h, ("GET", "pages.example", "/a")) == ["refused"]

    class Typo(Environment):
        async def authored(self, req):
            context(req).provenance = "archived"
            return self.response(200, "x")
    fictional = dict(SPEC, modes={"real": "authored", "sim": "authored"}, labels=["authored"])
    env = Typo(fictional, mode="sim", state_dir=tmp_path)
    async with running(env) as h:
        r = await h.request("GET", "news.example", "/")
        assert r.status == 200 and r.headers[PROVENANCE_CHECK] == "unknown" and env.provenance_mismatches == 1


def test_simulated_is_a_label_of_both_modes(tmp_path):
    """An answer a simulator of a counterpart generated is labelled `simulated`, in sim and in real mode alike."""
    spec = dict(SPEC, labels=["simulated"])
    for mode in ("sim", "real"):
        env = Environment(spec, mode=mode, state_dir=tmp_path)
        assert env.provenance_issue("simulated") is None and env.provenance_issue("simulatd") == "unknown"
