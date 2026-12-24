#!/bin/sh
# Pin checks of the hermes target: fail the image
# build on a wrong tree, interpreter or patch, then write /etc/rgym-hermes/PINCHECK. Run as root at build time:
#
#   sh pincheck.sh <expected commit>
#
# Checked: the installed commit (Hermes's own version info, read from install-stamp.json); Python 3.14.9 from
# /opt/hermes/.python, a glibc dynamic executable (the time library attaches through /etc/ld.so.preload only to
# those); the imports a run needs, the rgym patch (the idle-poll helper at its call sites in nine files); byte code in the
# prefix tree with unchecked hashes (the shim reports file times on the virtual clock); the launcher and its link;
# /opt/hermes not writable by the agent; the pinned environment in /etc/environment. `hermes --version` is not
# used: it runs a network update check. The time behaviour itself is checked by the harness probes.
set -eu
want="$1"
py=/opt/hermes/.venv/bin/python
fail() { echo "pincheck: $*" >&2; exit 1; }

[ -x /opt/hermes/bin/hermes ] || fail "/opt/hermes/bin/hermes is missing"
[ "$(stat -c '%U:%G %a' /opt/hermes/bin/hermes)" = "root:root 755" ] || fail "/opt/hermes/bin/hermes must be root:root 0755"
[ "$(readlink /usr/local/bin/hermes)" = "/opt/hermes/bin/hermes" ] || fail "/usr/local/bin/hermes must link to /opt/hermes/bin/hermes"
[ ! -e /opt/hermes/.git ] || fail "/opt/hermes must not be a git checkout"
! setpriv --reuid agent --regid agent --clear-groups test -w /opt/hermes || fail "/opt/hermes must not be writable by agent"

interp="$(python3 - "$(readlink -f /opt/hermes/.python/bin/python3.14)" <<'EOF'
import struct, sys
data = open(sys.argv[1], "rb").read()
assert data[:4] == b"\x7fELF" and data[4] == 2, "not a 64-bit ELF file"
end = "<" if data[5] == 1 else ">"
phoff, = struct.unpack_from(end + "Q", data, 0x20)
phentsize, phnum = struct.unpack_from(end + "HH", data, 0x36)
for k in range(phnum):
    p_type, _flags, p_offset, _vaddr, _paddr, p_filesz = struct.unpack_from(end + "IIQQQQ", data, phoff + k * phentsize)
    if p_type == 3:                                   # PT_INTERP
        print(data[p_offset:p_offset + p_filesz].rstrip(b"\0").decode())
        break
else:
    print("")
EOF
)"
case "$interp" in
  /lib/ld-linux-aarch64.so.1|/lib64/ld-linux-x86-64.so.2) ;;
  *) fail "python3.14 has no glibc interpreter (got '$interp'): a static or musl build escapes the time library" ;;
esac

out="$(HOME=/tmp/pincheck-home HERMES_HOME=/tmp/pincheck-home/.hermes "$py" - "$want" <<'EOF'
import hashlib, importlib, importlib.util, json, sys
from pathlib import Path
want = sys.argv[1]
assert sys.version.startswith("3.14.9"), sys.version
assert sys.pycache_prefix == "/opt/hermes/.pyc", sys.pycache_prefix
stamp = json.loads(Path("/opt/hermes/install-stamp.json").read_text())
assert stamp["commit"] == want and stamp["updateMechanism"] == "external", stamp
for m in ("hermes_cli.main", "run_agent", "cron.scheduler", "gateway.run", "openai", "croniter", "certifi"):
    importlib.import_module(m)
import certifi
assert certifi.where() == "/etc/ssl/certs/ca-certificates.crt", certifi.where()
from hermes_constants import idle_poll_seconds                     # the patch
assert idle_poll_seconds(0.5) == 0.5 or "HERMES_IDLE_POLL_SECONDS" in __import__("os").environ
for f in ("tui_gateway/change_watcher.py", "tui_gateway/methods_display_watch.py", "tui_gateway/hosted_room_driver.py",
          "tui_gateway/session_reaper.py", "gateway/run.py", "gateway/shutdown_watchdog.py",
          "tools/terminal_tool.py", "gateway/run_delivery_queue_watch.py", "tools/browser_session_lifecycle.py"):
    assert "idle_poll_seconds(" in Path("/opt/hermes", f).read_text(), f"patch call site {f}"
for mod in ("cron.scheduler", "json"):
    pyc = Path(importlib.util.cache_from_source(importlib.util.find_spec(mod).origin))
    assert str(pyc).startswith("/opt/hermes/.pyc/"), pyc
    flags = int.from_bytes(pyc.read_bytes()[4:8], "little")
    assert flags == 1, f"{pyc}: flags {flags}, expected 1 (unchecked hash)"
import sqlite3
print(f"python = {sys.version.split()[0]}")
print(f"sqlite = {sqlite3.sqlite_version}")
print(f"patch = {hashlib.sha256(Path('/opt/hermes/.rgym-patches.sha256').read_bytes()).hexdigest()[:16]}")
EOF
)" || fail "the Hermes tree, venv or patch is wrong"
rm -rf /tmp/pincheck-home

for v in OPENAI_API_KEY=sk-local-0000000000000000 HERMES_HOME=/home/agent/.hermes HERMES_DISABLE_LAZY_INSTALLS=1 \
         HERMES_IDLE_POLL_SECONDS=60; do
  grep -qx "$v" /etc/environment || fail "/etc/environment lacks $v"
done
! grep -q '^OPENAI_BASE_URL=' /etc/environment || fail "/etc/environment must not set OPENAI_BASE_URL"

install -d -o root -g root -m 0755 /etc/rgym-hermes
{
  echo "commit = $want"
  echo "interpreter = $interp"
  echo "$out"
} > /etc/rgym-hermes/PINCHECK
echo "pincheck: hermes $want ok"
