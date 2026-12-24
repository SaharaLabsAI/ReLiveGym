. "$VT_TESTS/lib/lib.sh"
rc=0
fail() { echo "FAIL failure: $*"; rc=1; }
ok() { echo "ok   $*"; }

# exits_127 WHAT CMD...: under the shim CMD exits 127 and prints exactly one line "libvtime: ... (errno N)"
exits_127() {
    local what=$1 err st
    shift
    err=$(LD_PRELOAD="$VT_SHIM" "$@" 2>&1 >/dev/null)
    st=$?
    if [ "$st" != 127 ]; then fail "$what: exit $st, wanted 127"; return; fi
    if [ "$(printf '%s\n' "$err" | wc -l)" != 1 ]; then fail "$what: stderr is not one line: $err"; return; fi
    case $err in
        "libvtime: "*" (errno "*")") ok "$what: $err" ;;
        *) fail "$what: unexpected stderr: $err" ;;
    esac
}
# as_agent CMD...: run CMD as uid/gid 1000 with the shim and VTIME_BYPASS=1
as_agent() {
    python3 -c 'import os, sys
os.setgid(1000); os.setuid(1000)
os.environ["VTIME_BYPASS"] = "1"; os.environ["LD_PRELOAD"] = sys.argv[1]
os.execvp(sys.argv[2], sys.argv[2:])' "$VT_SHIM" "$@"
}
near() { awk -v a="$1" -v b="$2" -v d="$3" 'BEGIN { exit !((a - b <= d) && (b - a <= d)) }'; }

# ---- no page: every process exits 127 with one stderr line ----
clock_stop
mkdir -p "$VT_DIR"
exits_127 "page missing (/bin/true)" /bin/true
exits_127 "page missing (sh -c)" sh -c 'echo not reached'
exits_127 "page missing (python3)" python3 -c 'print("not reached")'
exits_127 "page missing (node)" node -e 'console.log("not reached")'

# ---- invalid pages ----
head -c 128 /dev/zero >"$VT_DIR/now"
exits_127 "page with a wrong magic" /bin/true
printf 'OTIM' >"$VT_DIR/now"
exits_127 "page shorter than 128 bytes" /bin/true
rm -f "$VT_DIR/now"

# ---- VTIME_BYPASS=1 as root: real functions, nothing mapped, no page needed ----
real=$(date +%s)
got=$(VTIME_BYPASS=1 LD_PRELOAD="$VT_SHIM" date +%s) || fail "bypass without a page: exit $?"
if near "$got" "$real" 3; then ok "bypass as root without a page shows real time"; else fail "bypass as root: $got vs real $real"; fi
exits_127 "bypass as uid 1000 without a page is ignored" as_agent true

# ---- with a clock: a valid page, then the page without its segment file ----
clock_start || exit 1
start=$(date -u -d "$VT_START" +%s)
virt=$(shim date +%s)
if near "$virt" "$start" 60; then ok "virtual time under the shim ($virt)"; else fail "virtual time $virt, start $start"; fi
real=$(date +%s)
got=$(VTIME_BYPASS=1 shim date +%s)
if near "$got" "$real" 3; then ok "bypass as root shows real time"; else fail "bypass as root with a clock: $got vs real $real"; fi
got=$(as_agent date +%s)
if near "$got" "$start" 60; then ok "bypass as uid 1000 is ignored ($got)"; else fail "bypass as uid 1000: $got, virtual start $start"; fi
got=$(VTIME_BYPASS=0 shim date +%s)
if near "$got" "$start" 60; then ok "VTIME_BYPASS=0 is not a bypass"; else fail "VTIME_BYPASS=0: $got"; fi
# under bypass a sleep is a real sleep and never registers
mark=$(wc -c <"$VT_TEST_LOG")
r0=$(date +%s%N)
VTIME_BYPASS=1 shim sleep 0.3
el=$(( ($(date +%s%N) - r0) / 1000000 ))
if [ "$el" -ge 290 ] && [ "$(wc -c <"$VT_TEST_LOG")" = "$mark" ]; then ok "bypassed sleep is real ($el ms)"; else fail "bypassed sleep: $el ms"; fi

# ---- an address-space limit below the segment reservation (32 MiB counts against RLIMIT_AS) ----
# The program itself fits; the library then maps only the records in use plus a reserve.
# (Under user-mode emulation the emulator's own mappings do not fit such a limit: the rows are
# skipped when the commands do not even run without the shim.)
limited() { bash -c 'ulimit -v "$1" || exit 99; shift; exec env LD_PRELOAD="$VT_SHIM" "$@"' limited "$@"; }
unshimmed() { bash -c 'ulimit -v "$1" || exit 99; shift; exec "$@"' unshimmed "$@"; }
if unshimmed 30000 /bin/ls / >/dev/null 2>&1 && unshimmed 40000 python3 -c 'pass' >/dev/null 2>&1; then
    err=$(limited 30000 /bin/ls / 2>&1 >/dev/null); st=$?
    if [ "$st" = 0 ] && [ -z "$err" ]; then ok "ls under ulimit -v 30000"; else fail "ls under ulimit -v 30000: exit $st, stderr: $err"; fi
    err=$(limited 40000 python3 -c 'pass' 2>&1 >/dev/null); st=$?
    if [ "$st" = 0 ] && [ -z "$err" ]; then ok "python3 under ulimit -v 40000"; else fail "python3 under ulimit -v 40000: exit $st, stderr: $err"; fi
    got=$(limited 30000 date +%s)
    if near "$got" "$start" 60; then ok "virtual time under ulimit -v 30000 ($got)"; else fail "virtual time under ulimit -v 30000: $got, start $start"; fi
    touch /tmp/vt_limited
    want="$(shim stat -c '%.9Y' /bin/ls /tmp/vt_limited)"
    got="$(limited 30000 stat -c '%.9Y' /bin/ls /tmp/vt_limited)"
    if [ -n "$got" ] && [ "$got" = "$want" ]; then ok "file times under ulimit -v 30000"; else fail "file times under ulimit -v 30000: '$got', without the limit '$want'"; fi
    r0=$(date +%s%N)
    limited 30000 sleep 100; st=$?
    el=$(( ($(date +%s%N) - r0) / 1000000 ))
    if [ "$st" = 0 ] && [ "$el" -lt "$(slack 3000)" ]; then ok "sleep 100 under ulimit -v 30000 ($el ms)"; else fail "sleep 100 under ulimit -v 30000: exit $st after $el ms"; fi
    rm -f /tmp/vt_limited
else
    echo "skip failure: ls and python3 do not run under ulimit -v 30000 / 40000 even without the shim (emulation)"
fi

cp "$VT_DIR/now" /tmp/vt_now.copy
clock_stop
cp /tmp/vt_now.copy "$VT_DIR/now"
exits_127 "segments missing" /bin/true
rm -f "$VT_DIR/now" /tmp/vt_now.copy
exit $rc
