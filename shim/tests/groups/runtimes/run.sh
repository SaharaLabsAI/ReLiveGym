# Group runtimes: the wrappers as real programs use them. bash sleep / date /
# read -t, Python time.sleep / asyncio.sleep / subprocess timeout, Node
# setTimeout / Date.now. Rate 1/1000000: every wait ends by a jump, so the
# virtual durations are exact and the real ones short.
. "$VT_TESTS/lib/lib.sh"
rc=0
# in_range NAME VALUE LO HI
in_range() {
    if awk -v v="$2" -v lo="$3" -v hi="$4" 'BEGIN { exit !(v >= lo && v <= hi) }'; then
        echo "ok   $1 ($2)"
    else
        echo "FAIL $1: $2 not in [$3, $4]"; rc=1
    fi
}
real_s() { date +%s.%N; }       # this script is not under the shim
real_limit=$(slack 3)

# ---- bash: sleep and date -------------------------------------------------
r0=$(real_s)
out=$(shim bash -c 'S=$(date +%s.%N); sleep 3600; E=$(date +%s.%N); echo "$S $E"')
r1=$(real_s)
in_range "bash sleep 3600: virtual seconds" "$(echo "$out" | awk '{ printf "%.6f", $2 - $1 }')" 3600 3600.05
in_range "bash sleep 3600: real seconds" "$(awk -v a="$r0" -v b="$r1" 'BEGIN { printf "%.3f", b - a }')" 0 "$real_limit"
in_range "date shows the virtual day" "$(shim date -u +%Y%m%d)" 20260401 20260402

# ---- bash: read -t ---------------------------------------------------------
rm -f /tmp/vt_fifo
out=$(shim bash -c 'mkfifo /tmp/vt_fifo; exec 3<>/tmp/vt_fifo; S=$(date +%s.%N); read -t 5 -u 3 x; rc=$?; E=$(date +%s.%N); echo "$S $E $rc"')
in_range "bash read -t 5: virtual seconds" "$(echo "$out" | awk '{ printf "%.6f", $2 - $1 }')" 5 5.05
in_range "bash read -t 5: exit status" "$(echo "$out" | awk '{ print $3 }')" 129 255
rm -f /tmp/vt_fifo

# ---- python -------------------------------------------------------------------
if shim python3 runtimes.py; then echo "ok   python"; else echo "FAIL python"; rc=1; fi

# ---- node -----------------------------------------------------------------------
if shim node runtimes.js; then echo "ok   node"; else echo "FAIL node"; rc=1; fi

exit $rc
