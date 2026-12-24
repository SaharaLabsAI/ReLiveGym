"""main's seccomp profile: Docker's default, vendored, with a
CLI profile's SECCOMP_ENOSYS names answered ENOSYS, written by Episode._render and named by the compose file."""

import copy
import json
from pathlib import Path

import yaml

from rgym.driver import compose as compose_mod
from rgym.driver import seccomp
from rgym.harness import codex

ROOT = Path(__file__).resolve().parents[3]


def test_the_vendored_default_answers_epoll_pwait2_with_enosys():
    base = seccomp.base_profile(ROOT)
    before = copy.deepcopy(base)
    out = seccomp.derive(base, ["epoll_pwait2"])
    assert base == before                                               # the base is not changed
    allow = [r for r in out["syscalls"] if r["action"] == "SCMP_ACT_ALLOW"]
    assert not any("epoll_pwait2" in r["names"] for r in allow) and any("epoll_pwait" in r["names"] for r in allow)
    assert out["syscalls"][-1] == {"names": ["epoll_pwait2"], "action": "SCMP_ACT_ERRNO", "errnoRet": 38}
    # nothing else moved: every other rule and key is the default's
    assert {k: v for k, v in out.items() if k != "syscalls"} == {k: v for k, v in base.items() if k != "syscalls"}
    assert out["syscalls"][:-1] == [{**r, "names": [n for n in r["names"] if n != "epoll_pwait2"]}
                                    for r in base["syscalls"]]


def test_no_names_is_a_copy_and_an_emptied_rule_is_dropped():
    base = {"defaultAction": "SCMP_ACT_ERRNO",
            "syscalls": [{"names": ["a"], "action": "SCMP_ACT_ALLOW"},
                         {"names": ["a", "b"], "action": "SCMP_ACT_ALLOW", "args": [{"index": 0}]},
                         {"names": ["a"], "action": "SCMP_ACT_ERRNO", "errnoRet": 1}]}
    assert seccomp.derive(base, []) == base and seccomp.derive(base, []) is not base
    assert seccomp.derive(base, ["a", "a"])["syscalls"] == [
        {"names": ["b"], "action": "SCMP_ACT_ALLOW", "args": [{"index": 0}]},
        {"names": ["a"], "action": "SCMP_ACT_ERRNO", "errnoRet": 1},
        {"names": ["a"], "action": "SCMP_ACT_ERRNO", "errnoRet": 38}]


def test_render_writes_the_profile_and_main_names_it(smoke, tmp_path, monkeypatch):
    """A harness with SECCOMP_ENOSYS gets runs/<run>/seccomp.json and `security_opt` on main only; one without
    renders as before (no file, no key)."""
    monkeypatch.setattr(compose_mod, "docker_subnets", lambda: [])
    cfg = smoke.codex("sim")
    plain = smoke.create(cfg, tmp_path / "runs")
    assert not (plain.dir / "seccomp.json").exists()
    assert "security_opt" not in yaml.safe_load((plain.dir / "docker-compose.yaml").read_text())["services"]["main"]
    monkeypatch.setattr(codex, "SECCOMP_ENOSYS", ("epoll_pwait2",))
    cfg["name"] = "smoke-sim-002"
    ep = smoke.create(cfg, tmp_path / "runs")
    path = (ep.dir / "seccomp.json").resolve()
    assert json.loads(path.read_text()) == seccomp.derive(seccomp.base_profile(ROOT), ["epoll_pwait2"])
    services = yaml.safe_load((ep.dir / "docker-compose.yaml").read_text())["services"]
    assert services["main"]["security_opt"] == [f"seccomp={path}"]
    assert not any("security_opt" in s for name, s in services.items() if name != "main")
