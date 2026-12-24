"""The agent container's seccomp profile.

    derive(base, enosys) -> dict     Docker's default profile with each named syscall answered ENOSYS
    base_profile(root)   -> dict     the vendored default, images/agent/seccomp/moby-default.json

A CLI profile that declares SECCOMP_ENOSYS (a runtime that issues `epoll_pwait2` raw, past the time shim,
falls back to libc's epoll_pwait on ENOSYS, which the shim serves) gets Docker's default profile with each
name taken out of every allow rule and refused by one errno rule. The rule is an errno, never a kill or a trap,
and it is the same in both modes, real and sim. Episode._render writes the result next to the compose file; a profile
without names leaves `main` on Docker's own default.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

__all__ = ["ENOSYS", "BASE_PROFILE", "derive", "base_profile"]

ENOSYS = 38                                 # Linux errno: the kernel has no such call
BASE_PROFILE = "images/agent/seccomp/moby-default.json"     # vendored, unmodified (its README)


def derive(base: Mapping[str, Any], enosys: Sequence[str]) -> dict:
    """`base` with each name of `enosys` removed from the `names` of every SCMP_ACT_ALLOW rule (a rule left
    with no names is dropped, as libseccomp takes none) and refused by one appended rule
    {"names": [...], "action": "SCMP_ACT_ERRNO", "errnoRet": 38}. `base` is not changed; no names: a copy."""
    out = copy.deepcopy(dict(base))
    names = list(dict.fromkeys(enosys))
    if not names:
        return out
    rules = []
    for rule in out.get("syscalls") or []:
        if rule.get("action") == "SCMP_ACT_ALLOW" and any(n in rule.get("names", ()) for n in names):
            rule["names"] = [n for n in rule["names"] if n not in names]
            if not rule["names"]:
                continue
        rules.append(rule)
    rules.append({"names": names, "action": "SCMP_ACT_ERRNO", "errnoRet": ENOSYS})
    out["syscalls"] = rules
    return out


def base_profile(root: Path) -> dict:
    """The vendored default profile under the tree `root`."""
    return json.loads((Path(root) / BASE_PROFILE).read_text(encoding="utf-8"))
