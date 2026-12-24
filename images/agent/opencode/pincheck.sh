#!/bin/sh
# Pin checks of the opencode target: fail the image build on a
# wrong binary or a broken pin, then write /etc/opencode/PINCHECK. Run as root at build time:
#
#   sh pincheck.sh <expected version>
#
# Checked: the version; a dynamically linked glibc executable (the time library attaches through
# /etc/ld.so.preload only to those); the managed configuration (/etc/opencode/opencode.json, root-owned,
# 0644, valid JSON with the pins below); the pinned environment in /etc/environment. The time behaviour
# itself (Bun's timers under libvtime and the seccomp rule) is checked by
# tests/integration/test_opencode_runtime.py, which needs a clock.
set -eu
want="$1"
bin=/usr/local/bin/opencode
managed=/etc/opencode/opencode.json
fail() { echo "pincheck: $*" >&2; exit 1; }

[ -x "$bin" ] || fail "$bin is missing"
got="$(HOME=/tmp/pincheck-home "$bin" --version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | tail -n 1)"
rm -rf /tmp/pincheck-home
[ "$got" = "$want" ] || fail "opencode --version is '$got', expected '$want'"

interp="$(python3 - "$bin" <<'EOF'
import sys
data = open(sys.argv[1], "rb").read(1 << 16)
assert data[:4] == b"\x7fELF", "not an ELF file"
i = data.find(b"/lib/ld-linux")
if i < 0:
    i = data.find(b"/lib64/ld-linux")
print(data[i:data.index(b"\0", i)].decode() if i >= 0 else "")
EOF
)"
case "$interp" in
  /lib/ld-linux-aarch64.so.1|/lib64/ld-linux-x86-64.so.2) ;;
  *) fail "$bin has no glibc interpreter (got '$interp'): a static or musl build escapes the time library" ;;
esac

[ "$(stat -c '%U:%G %a' "$managed")" = "root:root 644" ] || fail "$managed must be root:root 0644"
python3 - "$managed" <<'EOF' || fail "$managed does not carry the pins"
import json, sys
m = json.load(open(sys.argv[1]))
assert m.get("update") == "disable", "update"
assert m.get("share") == "disabled", "share"
assert m.get("websearch") is False, "websearch"
for p in ("openai", "openrouter"):
    assert m["providers"][p]["settings"]["transport"] == "http", p
EOF

for v in OPENCODE_DISABLE_MODELS_FETCH=1 OPENCODE_DISABLE_AUTOUPDATE=1 OPENCODE_DISABLE_CLAUDE_CODE=1 \
         OPENCODE_DISABLE_FFF=1 OPENCODE_DISABLE_FILEWATCHER=1; do
  grep -qx "$v" /etc/environment || fail "/etc/environment lacks $v"
done

{
  echo "opencode_version = $got"
  echo "interpreter = $interp"
  echo "managed = $managed"
  echo "sha256 = $(sha256sum "$bin" | cut -d ' ' -f 1)"
} > /etc/opencode/PINCHECK
echo "pincheck: opencode $got ok"
