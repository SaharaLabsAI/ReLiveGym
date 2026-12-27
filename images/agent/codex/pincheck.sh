#!/bin/sh
# pincheck.sh <dir> <version> — build-time pin checks of the `codex` target.
#
# <dir> holds feature_keys.txt and requirements.toml, <version> is the Codex the
# image was built for. Fails the build unless
#   1. `codex --version` prints <version>,
#   2. `ldd /usr/local/bin/codex` lists libc.so.6 (a glibc-dynamic binary),
#   3. every key of feature_keys.txt appears in `codex features list`. For another
#      version than TESTED, the one rgym is tested with, a key that is gone is a
#      WARN line instead: Codex drops a switch when a feature is removed or settled.
# Then installs /etc/codex/requirements.toml when the binary knows
# `allowed_web_search_modes`, and writes the outcome of every step to
# /etc/codex/PINCHECK.
set -u
DIR="${1:?usage: pincheck.sh <dir> <version>}"
WANT="${2:?usage: pincheck.sh <dir> <version>}"
TESTED=0.180.0
CODEX=/usr/local/bin/codex
OUT=/etc/codex/PINCHECK
fail=0

mkdir -p /etc/codex
: > "$OUT"
note() { printf '%s\n' "$*" | tee -a "$OUT"; }

# Every codex run here uses a scratch CODEX_HOME: as root it would otherwise
# leave root-owned files in /home/agent/.codex (the image's CODEX_HOME).
# (Not under /tmp: codex refuses to put its helper links in a temporary dir.)
scratch="/var/lib/pincheck-codex-home.$$"
mkdir -p "$scratch"
run_codex() { CODEX_HOME="$scratch" HOME="$scratch" "$CODEX" "$@"; }

# 1. version
ver="$(run_codex --version 2>/dev/null)" || true
case "$ver" in
    *" $WANT"|"$WANT") note "version: ok ($ver)" ;;
    *) note "version: FAIL (want $WANT, got: $ver)"; fail=1 ;;
esac

# 2. glibc-dynamic
if ldd "$CODEX" 2>/dev/null | grep -q 'libc\.so\.6'; then
    note "libc: ok (libc.so.6)"
else
    note "libc: FAIL (ldd does not list libc.so.6)"; fail=1
fi

# 3. feature keys
features="$(run_codex features list 2>/dev/null)" || true
rm -rf "$scratch"
while IFS= read -r key || [ -n "$key" ]; do
    key="$(printf '%s' "${key%%#*}" | tr -d '[:space:]')"
    [ -n "$key" ] || continue
    if printf '%s\n' "$features" | awk '{print $1}' | grep -qx -- "$key"; then
        note "feature $key: ok"
    elif [ "$WANT" != "$TESTED" ]; then
        note "feature $key: WARN (this Codex has no such switch; rgym turns it off in $TESTED)"
    else
        note "feature $key: FAIL (not in 'codex features list'; remove it from feature_keys.txt and requirements.toml)"
        fail=1
    fi
done < "$DIR/feature_keys.txt"

# requirements.toml only when the tag supports it
n="$(grep -a -c allowed_web_search_modes "$CODEX")" || true
if [ "${n:-0}" -gt 0 ]; then
    install -o root -g root -m 0644 "$DIR/requirements.toml" /etc/codex/requirements.toml
    note "requirements: installed (/etc/codex/requirements.toml)"
else
    note "requirements: not supported by this binary, not installed"
fi

if [ -x /usr/local/bin/codex-code-mode-host ]; then
    note "code_mode_host: present"
else
    note "code_mode_host: absent"
fi

chmod 0644 "$OUT"
if [ "$fail" -ne 0 ]; then
    note "result: FAIL"
    echo "pincheck: failed" >&2
    exit 1
fi
note "result: ok"
