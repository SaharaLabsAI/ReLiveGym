# Group clock_faults (faults of a real-mode run over weeks): what the library and the
# clock do when the clock stops reading, leaves its page mid-write, or is
# killed and restarted under live processes. The restart cases need the rgym
# clock (adoption of the page in place is its behaviour), whatever CLOCK_IMPL says.
. "$VT_TESTS/lib/lib.sh"
rc=0
fail() { echo "FAIL clock_faults: $*"; rc=1; }
ok() { echo "ok   $*"; }
ms_since() { echo $(( ($(date +%s%N) - $1) / 1000000 )); }
near() { awk -v a="$1" -v b="$2" -v d="$3" 'BEGIN { exit !((a - b <= d) && (b - a <= d)) }'; }
state() { python3 -c 'import json, sys; from rgym import ctl
s, b = ctl.request("GET", "http://127.0.0.1:7000/state", None, 5)
v = json.loads(b)
for k in sys.argv[1].split("."): v = v[k]
print(json.dumps(v))' "$1"; }
clock_pid() { cat "$VT_CLOCK_PIDFILE"; }
page_seq() { python3 -c 'import struct; print(struct.unpack_from("<I", open("/run/vtime/now", "rb").read(16), 8)[0])'; }
page_set_seq() { python3 -c 'import mmap, os, struct, sys
fd = os.open("/run/vtime/now", os.O_RDWR); m = mmap.mmap(fd, 128); struct.pack_into("<I", m, 8, int(sys.argv[1]))' "$1"; }
# stop the clock outside a write section; prints the even seq it left
freeze() {
    local pid s i
    pid=$(clock_pid)
    for i in $(seq 20); do
        kill -STOP "$pid"
        for _ in $(seq 200); do grep -q '^State:.*T' "/proc/$pid/status" && break; sleep 0.005; done
        s=$(page_seq)
        [ $((s % 2)) = 0 ] && { echo "$s"; return 0; }
        kill -CONT "$pid"; sleep 0.005
    done
    return 1
}

# ---- a clock that is alive but does not read ----
clock_start --mode real || exit 1
shim "$VT_GROUP_BUILD/a_hung" || rc=1

# ---- a page left mid-write: readers latch; a new process waits for repair, then runs on the wall clock ----
CLOCK_IMPL=rgym clock_start || exit 1             # sim: virtual time is far from the wall clock
shim "$VT_GROUP_BUILD/b_stuck" || rc=1
seq0=$(freeze) || { fail "cannot stop the clock outside a write section"; exit 1; }
page_set_seq $((seq0 + 1))                      # as a clock killed inside its write section leaves it
r0=$(date +%s%N)
got=$(shim date +%s); st=$?
el=$(ms_since "$r0")
if [ "$st" = 0 ] && [ "$el" -ge 4900 ] && [ "$el" -le $((6000 + 2000 * RGYM_TEST_SLACK)) ] && near "$got" "$(date +%s)" 3; then
    ok "a process started on a stuck page waits ${el} ms, then runs on the wall clock"
else
    fail "process on a stuck page: exit $st after $el ms, date $got, wall $(date +%s)"
fi
kill -9 "$(clock_pid)"                          # the clock dies with its page mid-write
CLOCK_IMPL=rgym clock_start --keep || exit 1       # the restarted clock repairs it in place
s=$(page_seq)
start=$(date -u -d "$VT_START" +%s)
got=$(shim date +%s)
if [ $((s % 2)) = 0 ] && [ "$(state page.repaired)" = true ] && near "$got" "$start" 60; then
    ok "a restarted clock repairs the page (seq $s, date $got)"
else
    fail "repair: seq $s, repaired $(state page.repaired), date $got, start $start"
fi

# ---- restart under live processes, real mode ----
CLOCK_IMPL=rgym clock_start --mode real || exit 1
ino0=$(stat -c %i "$VT_DIR/now"); sino0=$(stat -c %i "$VT_DIR/segments")
rm -f /tmp/vt_restart.ready /tmp/vt_restart.go
shim "$VT_GROUP_BUILD/c_restart" /tmp/vt_restart.ready /tmp/vt_restart.go &
cpid=$!
for _ in $(seq $(slack 500)); do [ -e /tmp/vt_restart.ready ] && break; sleep 0.01; done
kill -9 "$(clock_pid)"
CLOCK_IMPL=rgym clock_start --mode real --keep || exit 1
touch /tmp/vt_restart.go
wait "$cpid"; st=$?
[ "$st" = 0 ] || fail "c_restart exit $st"
if [ "$(stat -c %i "$VT_DIR/now")" = "$ino0" ] && [ "$(stat -c %i "$VT_DIR/segments")" = "$sino0" ]; then
    ok "page and segment file keep their inodes"
else
    fail "inodes changed: now $ino0 -> $(stat -c %i "$VT_DIR/now"), segments $sino0 -> $(stat -c %i "$VT_DIR/segments")"
fi
adopted=$(state page.segments_adopted)
if [ "$(state page.adopted)" = true ] && [ "$adopted" -ge 1 ]; then ok "the restarted clock adopted the table ($adopted records)"; else fail "adopted $(state page.adopted), segments_adopted $adopted"; fi
if python3 - "$VT_TEST_LOG" <<'EOF'
import json, sys
rows = [json.loads(line) for line in open(sys.argv[1])]
seqs = [r["seq"] for r in rows]
starts = [r for r in rows if r["ev"] == "start"]
assert seqs == list(range(1, len(seqs) + 1)), seqs[:20]
assert len(starts) == 2 and not starts[0]["page_adopted"] and starts[1]["page_adopted"], starts
EOF
then ok "the clock log is appended across the restart, seq gap-free"; else fail "clock log across the restart"; fi
rm -f /tmp/vt_restart.ready /tmp/vt_restart.go
clock_stop
exit $rc
