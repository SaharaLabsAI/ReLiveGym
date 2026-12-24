#!/bin/sh
# Pin checks of the claude target: fail the image build on a wrong
# binary or a broken pin, then write /etc/claude-code/PINCHECK. Run as root at build time:
#
#   sh pincheck.sh <expected version>
#
# Checked: the version; a dynamically linked glibc executable (the time library attaches through
# /etc/ld.so.preload only to those); the managed settings (/etc/claude-code/managed-settings.json, root-owned,
# 0644, valid JSON with the pins below); the pinned environment in /etc/environment, and no ANTHROPIC_API_KEY there
# (it would outrank the OAuth token the gate swaps). The time behaviour itself (Bun's timers under libvtime and the
# seccomp rule) is checked by tests/integration/test_claude_runtime.py, which needs a clock.
set -eu
want="$1"
bin=/usr/local/bin/claude
managed=/etc/claude-code/managed-settings.json
fail() { echo "pincheck: $*" >&2; exit 1; }

[ -x "$bin" ] || fail "$bin is missing"
[ "$(stat -c '%U:%G %a' "$bin")" = "root:root 755" ] || fail "$bin must be root:root 0755"
got="$(HOME=/tmp/pincheck-home "$bin" --version 2>/dev/null | grep -oE '[0-9]+\.[0-9]+\.[0-9]+' | head -n 1)"
rm -rf /tmp/pincheck-home
[ "$got" = "$want" ] || fail "claude --version is '$got', expected '$want'"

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
assert "WebSearch" in m["permissions"]["deny"], "WebSearch"
for k in ("DISABLE_AUTOUPDATER", "DISABLE_UPDATES", "DISABLE_TELEMETRY", "DISABLE_ERROR_REPORTING",
          "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "CLAUDE_CODE_DISABLE_OFFICIAL_MARKETPLACE_AUTOINSTALL"):
    assert m["env"][k] == "1", k
# The dummy login every claude process reads, whatever its environment: Claude Code leaves CLAUDE_CODE_OAUTH_TOKEN
# out of its tools' commands, so a run a leftover program starts would otherwise be "Not logged in".
assert m["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat01-rgym-local-dummy", "CLAUDE_CODE_OAUTH_TOKEN"
assert m["disableRemoteControl"] is True and m["disableClaudeAiConnectors"] is True, "remote"
assert m["autoUploadSessions"] is False and m["enableArtifact"] is False, "uploads"
assert m["skipWebFetchPreflight"] is True, "skipWebFetchPreflight"
EOF

for v in DISABLE_AUTOUPDATER=1 DISABLE_TELEMETRY=1 DISABLE_ERROR_REPORTING=1 \
         CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1 CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-rgym-local-dummy; do
  grep -qx "$v" /etc/environment || fail "/etc/environment lacks $v"
done
! grep -q '^ANTHROPIC_API_KEY=' /etc/environment || fail "/etc/environment must not set ANTHROPIC_API_KEY"

{
  echo "claude_version = $got"
  echo "interpreter = $interp"
  echo "managed = $managed"
  echo "sha256 = $(sha256sum "$bin" | cut -d ' ' -f 1)"
} > /etc/claude-code/PINCHECK
echo "pincheck: claude $got ok"
