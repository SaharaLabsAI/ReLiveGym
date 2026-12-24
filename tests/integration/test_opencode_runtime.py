"""OpenCode's Bun runtime under the time library (the runtime probe): the binary of rgym-agent-opencode:dev, run with
`BUN_BE_BUN=1` in the shim's test image under its mini clock (rate 1/1000000: a wait the shim sees ends by a
jump, one it does not see runs in real time into the 30 s cap), with the seccomp profile compose gives OpenCode's
`main` (Docker's default plus `epoll_pwait2` -> ENOSYS). Every row must print `ok`.

Opt-in: pytest -m docker tests/integration/test_opencode_runtime.py. Needs rgym-agent-opencode:dev
(`rgym build --harness opencode`) and the shim test image of the Docker host's architecture, rgym-a-shimtest:<arch> with
<arch> arm64 or amd64 (`docker build -f shim/tests/Dockerfile -t rgym-a-shimtest:<arch> .`, which shim/tests/run.sh
also builds). Takes about a minute.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.docker

ROOT = Path(__file__).resolve().parents[2]
CHECKS = ("date", "settimeout", "setinterval", "bunsleep", "monotonic", "child", "mtime")

# The probe script: one check per run, `ok  <check> …` or `FAIL <check> …`
PROBE_JS = r"""const { spawnSync, execSync } = require('child_process'); const fs = require('fs');
const name = process.argv[2];
const out = (ok, msg) => { console.log(`${ok ? 'ok  ' : 'FAIL'} ${name} ${msg}`); process.exit(ok ? 0 : 1); };
const inr = (v, lo, hi) => v >= lo && v <= hi;
const d0 = Date.now(), p0 = performance.now();
switch (name) {
  case 'date': out(new Date(d0).toISOString().startsWith('2026-04'), new Date(d0).toISOString()); break;
  case 'settimeout': setTimeout(() => { const dd = Date.now() - d0, dp = performance.now() - p0;
      out(inr(dd, 3600e3 - 2, 3600e3 + 50) && inr(dp, 3600e3 - 2, 3600e3 + 50), `Date ${dd} perf ${dp.toFixed(1)} ms`); }, 3600e3); break;
  case 'setinterval': { let t = 0; const iv = setInterval(() => { if (++t < 3) return; clearInterval(iv);
      out(inr(Date.now() - d0, 180e3 - 2, 180e3 + 100), `Date ${Date.now() - d0} ms`); }, 60e3); break; }
  case 'bunsleep': (async () => { await Bun.sleep(600e3); out(inr(Date.now() - d0, 600e3 - 2, 600e3 + 50), `Date ${Date.now() - d0} ms`); })(); break;
  case 'monotonic': { spawnSync('sleep', ['300']); const dd = Date.now() - d0, dp = performance.now() - p0;
      out(inr(dd, 300e3, 300e3 + 500) && inr(dp, 300e3, 300e3 + 500), `Date ${dd} perf ${dp.toFixed(1)} ms`); break; }
  case 'child': { const s = execSync('date -u +%Y-%m-%dT%H:%MZ').toString().trim(); out(s.startsWith('2026-04'), s); break; }
  case 'mtime': { fs.writeFileSync('/tmp/bp.txt', 'x'); const st = fs.statSync('/tmp/bp.txt');
      out(Math.abs(st.mtimeMs - Date.now()) < 60e3, `mtime ${st.mtime.toISOString()} vs now ${new Date().toISOString()}`); break; }
}
"""

# The runner, with the binary at /oc/opencode: a fresh mini clock per check, 30 real s each at most
RUN_SH = f""". /src/shim/tests/lib/lib.sh
for c in {' '.join(CHECKS)}; do
  clock_start
  res=$(timeout 30 env BUN_BE_BUN=1 LD_PRELOAD="$VT_SHIM" /oc/opencode /probe/bunprobe.js "$c" 2>&1)
  [ $? = 124 ] && res="FAIL $c: still waiting after 30 real seconds"
  echo "$res"; clock_stop
done
"""


def _docker(*args: str, timeout: float = 120) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)


def test_bun_timers_run_on_virtual_time_with_the_seccomp_rule(require_image, shim_image, tmp_path):
    from rgym import harness as profiles
    from rgym.driver import seccomp
    from rgym.harness import opencode
    require_image(opencode.IMAGE)
    require_image(shim_image)

    oc, probe = tmp_path / "oc", tmp_path / "probe"
    oc.mkdir()
    probe.mkdir()
    made = _docker("create", opencode.IMAGE)
    assert made.returncode == 0, made.stderr
    cid = made.stdout.strip()
    try:
        cp = _docker("cp", f"{cid}:/usr/local/bin/opencode", str(oc / "opencode"))
        assert cp.returncode == 0, cp.stderr
    finally:
        _docker("rm", "-f", cid)
    (probe / "bunprobe.js").write_text(PROBE_JS)
    (probe / "run.sh").write_text(RUN_SH)
    profile = tmp_path / "seccomp.json"            # what Episode._render writes for an OpenCode run
    profile.write_text(json.dumps(seccomp.derive(seccomp.base_profile(ROOT), profiles.seccomp_enosys("opencode"))))

    r = _docker("run", "--rm", "--init", "--network", "none", "--security-opt", f"seccomp={profile}",
                "-v", f"{oc}:/oc:ro", "-v", f"{probe}:/probe:ro", shim_image, "bash", "/probe/run.sh",
                timeout=len(CHECKS) * 40 + 60)
    rows = [line for line in r.stdout.splitlines() if line.startswith(("ok ", "FAIL "))]
    print(r.stdout)
    assert r.returncode == 0, r.stderr[-2000:]
    assert [row.split()[1].rstrip(":") for row in rows] == list(CHECKS), r.stdout
    assert all(row.startswith("ok ") for row in rows), "\n".join(rows)
