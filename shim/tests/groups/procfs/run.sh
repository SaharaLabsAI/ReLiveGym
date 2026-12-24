# Group procfs: process times in /proc
# follow the virtual clock.
#
#   /proc/stat btime, /proc/uptime, field 22 of /proc/<pid>/stat and of
#   /proc/<pid>/task/<tid>/stat, sysinfo()
#
# Three clocks:
#   1. sim, rate 1/1    the instant-model-call shape: time flows while programs run and
#                       a sleep ends by a jump. `ps`, `uptime`, Python and the C
#                       programs agree with `date` before and after `sleep 7200`.
#   1b. sim, rate 1/1e6 the frozen shape: the same in short.
#   3. real             identity clock: what a program reads under the shim is
#                       what the kernel says.
# Under each of them d_views compares the uptime, the start ticks and btime in
# whole ticks, at many instants.
# Between them the build switch (a library built with VT_PROCFS=0 interposes
# none of this); at the end two measurements: open() of a non-/proc file, and
# `ps aux` over 200 processes.
#
# The background processes are `sleep infinity`: an untimed wait, so the test
# clock (registered-only) does not jump to their deadline.
. "$VT_TESTS/lib/lib.sh"
rc=0
B=$VT_GROUP_BUILD
G=$PWD
export TZ=UTC

ok() { echo "ok   $1"; }
bad() { echo "FAIL $1"; rc=1; }
eq() { if [ "$2" = "$3" ]; then ok "$1"; else bad "$1: got '$2', wanted '$3'"; fi; }
# in_range NAME VALUE LO HI (numbers, decimals allowed)
in_range() {
    if awk -v v="$2" -v lo="$3" -v hi="$4" 'BEGIN { exit !(v != "" && v + 0 >= lo + 0 && v + 0 <= hi + 0) }'; then
        ok "$1 ($2)"
    else
        bad "$1: '$2' not in [$3, $4]"
    fi
}
vdate() { shim date +%s; }                                      # virtual now, seconds
btime_of() { awk '/^btime / { print $2 }' /proc/stat; }         # run it bare or under `shim`
up_of() { cut -d' ' -f1 /proc/uptime; }
secs() { date -u -d "$1" +%s; }                                 # a date string as seconds (pure conversion)
# [[dd-]hh:]mm:ss -> seconds
etime_s() { echo "$1" | awk '{ n = split($1, a, /[-:]/); s = 0; m[1] = 1; m[2] = 60; m[3] = 3600; m[4] = 86400
                              for (i = n; i >= 1; i--) s += a[i] * m[n - i + 1]; print s }'; }
# "up 1 day, 2 hours, 21 minutes" -> minutes
pretty_min() { echo "$1" | awk '{ t = 0; for (i = 2; i < NF; i += 2) { u = $(i + 1); v = $i
                                  if (u ~ /^minute/) t += v; else if (u ~ /^hour/) t += 60 * v
                                  else if (u ~ /^day/) t += 1440 * v; else if (u ~ /^week/) t += 10080 * v
                                  else if (u ~ /^year/) t += 525600 * v; else if (u ~ /^decade/) t += 5256000 * v }
                                  print t }'; }
# ps etimes of a pid. procps before 4.0.5 takes the ticks since boot as `uptime * 100` in double precision, cut
# to an integer: one tick short for about one uptime value in six while the seconds lie in [2^n, 1.28 * 2^n), for
# none elsewhere. A process as old as the tick it is asked in then has an age of -1 tick, which procps holds
# unsigned, and ps converts a double of 2^64 / 100 s to 32 bits. That is out of range, so the processor decides:
# aarch64 saturates (4294967295), x86-64 keeps the low half of its 64-bit conversion (4123168608). This happens on
# any Linux at such an uptime, with the shim or without it, and either reading is an age of 0. (d_views compares
# the files themselves, in whole ticks.)
age0() { case $1 in 4294967295|4123168608) echo 0 ;; *) echo "$1" ;; esac; }
etimes_of() { age0 "$(shim ps -o etimes= -p "$1" | tr -d ' ')"; }
bg_start() { LD_PRELOAD="$VT_SHIM" sleep infinity & bg=$!; sleep 0.2; }      # real 0.2 s: the child has exec'ed
bg_stop() { kill "$bg" 2>/dev/null; wait "$bg" 2>/dev/null; }

# ---- the tools ----------------------------------------------------------------------------
if ! command -v ps >/dev/null 2>&1 || ! command -v uptime >/dev/null 2>&1; then
    echo "     ps or uptime is not in this image (shim/tests/Dockerfile lists procps): installing it for this run"
    if ! (apt-get update -qq && apt-get install -y -qq --no-install-recommends procps) >/tmp/pfs_apt.log 2>&1; then
        tail -5 /tmp/pfs_apt.log
        bad "ps and uptime are missing and procps could not be installed"
        exit 1
    fi
fi

# ---- is the feature in the library under test ------------------------------------------------
if nm -D "$VT_SHIM" | grep -q ' T open$'; then built=1; else built=0; fi
eq "the library is built with VT_PROCFS=${VT_PROCFS:-1}" "$built" "${VT_PROCFS:-1}"
raw_bt=$(btime_of)

clock_start --rate 1/1 || exit 1
if [ "$built" = 0 ]; then
    eq "VT_PROCFS=0: btime under the shim is the kernel's" "$(shim awk '/^btime / { print $2 }' /proc/stat)" "$raw_bt"
    clock_stop
    exit $rc
fi

# ---- 1. sim: before and after a virtual sleep of two hours -------------------------------------
t_launch=$(vdate)
bg_start
v0=$(vdate)
ls0=$(shim ps -o lstart= -p "$bg")
e0=$(etimes_of "$bg")
up0=$(shim cut -d' ' -f1 /proc/uptime)
us0=$(shim uptime -s)
pm0=$(pretty_min "$(shim uptime -p)")
bt0=$(shim awk '/^btime / { print $2 }' /proc/stat)

in_range "date is the virtual day" "$(shim date +%Y%m%d)" 20260401 20260401
# ps computes btime + ticks / HZ in whole seconds: up to a second early, never late
in_range "ps lstart of a background process is the date it was started at" "$(secs "$ls0")" $(( t_launch - 1 )) $(( t_launch + 1 ))
in_range "ps etimes of a process that just started" "$e0" 0 2
table=$(shim ps -o pid,lstart,etime,cmd)
row=$(echo "$table" | awk -v p="$bg" '$1 == p')
eq "ps -o pid,lstart,etime,cmd: the lstart column" "$(echo "$row" | awk '{ print $2, $3, $4, $5, $6 }')" "$(echo $ls0)"
in_range "ps -o pid,lstart,etime,cmd: the etime column" "$(etime_s "$(echo "$row" | awk '{ print $7 }')")" 0 2
late=0; now=$(vdate)
while read -r line; do [ -n "$line" ] && [ "$(secs "$line")" -gt "$now" ] && late=$(( late + 1 )); done <<EOF
$(shim ps -e -o lstart=)
EOF
eq "no process started later than date says it is" "$late" 0
in_range "/proc/stat btime is not the real one" "$(( raw_bt - bt0 ))" 86400 99999999999
in_range "uptime -s is the boot time of /proc/stat" "$(secs "$us0")" $(( bt0 - 1 )) $(( bt0 + 1 ))
in_range "date - /proc/uptime is the boot time" "$(awk -v n="$v0" -v u="$up0" 'BEGIN { printf "%d", n - u }')" $(( bt0 - 1 )) $(( bt0 + 1 ))
in_range "uptime prints the virtual time of day" "$(secs "$(shim date +%F) $(shim uptime | awk '{ print $1 }')")" "$v0" $(( v0 + 2 ))

sleep 0.05                                           # (real) the reads above and the jump: not in one clock tick
shim sleep 7200
v1=$(vdate)
in_range "date after sleep 7200" $(( v1 - v0 )) 7200 7202
eq "ps lstart of the background process did not move" "$(shim ps -o lstart= -p "$bg")" "$ls0"
e1=$(etimes_of "$bg")
in_range "ps etimes of the background process grew by the sleep" $(( e1 - e0 )) 7199 7202
row=$(shim ps -o pid,lstart,etime,cmd | awk -v p="$bg" '$1 == p')
in_range "ps -o pid,lstart,etime,cmd: etime after the sleep" "$(etime_s "$(echo "$row" | awk '{ print $7 }')")" 7200 7203
up1=$(shim cut -d' ' -f1 /proc/uptime)
in_range "/proc/uptime grew by the sleep" "$(awk -v a="$up0" -v b="$up1" 'BEGIN { printf "%.2f", b - a }')" 7200 7202.5
in_range "uptime -p grew by two hours" $(( $(pretty_min "$(shim uptime -p)") - pm0 )) 120 121
eq "/proc/stat btime did not move" "$(shim awk '/^btime / { print $2 }' /proc/stat)" "$bt0"
# uptime -s is time() - uptime, rounded: one second of play, as on any Linux
in_range "uptime -s did not move" "$(secs "$(shim uptime -s)")" $(( $(secs "$us0") - 1 )) $(( $(secs "$us0") + 1 ))
in_range "uptime prints the new time of day" "$(secs "$(shim date +%F) $(shim uptime | awk '{ print $1 }')")" "$v1" $(( v1 + 2 ))

# A process forked right after a jump (`ps` itself, a moment after the sleep ended) is new; the
# shell that slept is as old as the sleep (the echo keeps bash from exec'ing ps in its own place).
# By the cut described at etimes_of, `ps` may show itself with a wrapped age and 600.00 s as 599.
wrong=0; wrapped=0
for i in 1 2 3 4 5 6 7 8; do
    out=$(shim bash -c 'sleep 600; ps -o etimes=,pid=,comm=; echo "shell $$"')
    sh_pid=$(echo "$out" | awk '$1 == "shell" { print $2 }')
    shown=$(echo "$out" | awk '$3 == "ps" { print $1 }')
    e_sh=$(echo "$out" | awk -v p="$sh_pid" '$2 == p && $1 != "shell" { print $1 }')
    e_ps=$(age0 "$shown")
    [ "$e_ps" = "$shown" ] || { wrapped=$(( wrapped + 1 )); wrapped_as=$shown; }
    if ! [ "$e_ps" -le 1 ] 2>/dev/null || ! [ "$e_sh" -ge 599 ] 2>/dev/null || ! [ "$e_sh" -le 601 ] 2>/dev/null; then
        wrong=$(( wrong + 1 )); echo "     round $i: ps is '$e_ps' s old, the shell '$e_sh' s"
    fi
done
[ "$wrapped" = 0 ] || echo "     in $wrapped of the 8 rounds ps showed itself with a wrapped age ($wrapped_as)"
eq "8 rounds of 'sleep 600; ps': ps is new, the shell is 600 s old" "$wrong" 0

shim "$B/d_views" || rc=1
shim "$B/a_paths" || rc=1
shim "$B/b_fd" || rc=1
if shim python3 "$G/procfs.py"; then ok "python"; else bad "python"; fi

x=$(VTIME_BYPASS=1 shim awk '/^btime / { print $2 }' /proc/stat)          # root only
eq "VTIME_BYPASS=1: /proc/stat is the kernel's" "$x" "$raw_bt"
bg_stop

# ---- 1b. the same under a creeping clock (the `frozen` shape: time moves by jumps only) ---------------
clock_start --rate 1/1000000 || exit 1
t_launch=$(vdate)
bg_start
ls0=$(shim ps -o lstart= -p "$bg")
e0=$(etimes_of "$bg")
up0=$(shim cut -d' ' -f1 /proc/uptime)
in_range "creep: ps lstart of a background process is the date it was started at" "$(secs "$ls0")" $(( t_launch - 1 )) $(( t_launch + 1 ))
sleep 0.05
shim sleep 7200
eq "creep: ps lstart did not move" "$(shim ps -o lstart= -p "$bg")" "$ls0"
e1=$(etimes_of "$bg")
in_range "creep: ps etimes grew by the sleep" $(( e1 - e0 )) 7199 7201
in_range "creep: /proc/uptime grew by the sleep" "$(awk -v a="$up0" -v b="$(shim cut -d' ' -f1 /proc/uptime)" 'BEGIN { printf "%.2f", b - a }')" 7200 7200.5
shim "$B/a_paths" || rc=1
shim "$B/d_views" || rc=1
# Under this clock `ps` reads the uptime in the tick the clock landed in. On an uptime that reads one tick short
# (see etimes_of) it then shows itself with the wrapped age of this processor: on every run, not one run in a few.
if tick=$(shim "$B/d_views" land-short); then
    out=$(shim bash -c 'ps -o etimes=,comm=; echo "shell $$"')
    e_ps=$(echo "$out" | awk '$2 == "ps" { print $1 }')
    eq "creep: an uptime that reads one tick short (tick $tick): ps is 0 s old, shown as $e_ps" "$(age0 "$e_ps")" 0
else
    echo "     no uptime that reads one tick short within a day of this one: ps is not asked there"
fi
bg_stop

# ---- 2. the build switch ---------------------------------------------------------------------------
clock_start --rate 1/1 || exit 1
family='^(open|open64|openat|openat64|__open_2|__open64_2|__openat_2|__openat64_2|fopen|fopen64|freopen|freopen64|lseek|lseek64|pread|pread64|rewind|fseek|fseeko|fseeko64|fsetpos|fsetpos64|sysinfo)$'
eq "the library interposes the open family, the ways back to offset 0 and sysinfo" \
   "$(nm -D "$VT_SHIM" | awk '$2 == "T" { print $3 }' | grep -cE "$family")" 23
if command -v make >/dev/null 2>&1 && [ -f "$VT_TESTS/../Makefile" ]; then
    off=/tmp/vt-noprocfs
    rm -rf "$off"
    # the Makefile variable, and the macro itself for a Makefile without it
    if make -s -C "$VT_TESTS/.." BUILD="$off" VT_P2B="${VT_P2B:-1}" VT_PROCFS=0 CFLAGS=-DVT_PROCFS=0 >/tmp/pfs_make.log 2>&1; then
        eq "VT_PROCFS=0: none of them is interposed" \
           "$(nm -D "$off/libvtime.so" | awk '$2 == "T" { print $3 }' | grep -E "$family" | tr '\n' ' ')" ""
        eq "VT_PROCFS=0: btime under that library is the kernel's" \
           "$(LD_PRELOAD="$off/libvtime.so" awk '/^btime / { print $2 }' /proc/stat)" "$raw_bt"
        eq "VT_PROCFS=0: the rest of the library works" "$(LD_PRELOAD="$off/libvtime.so" date +%Y%m%d%H)" "$(shim date +%Y%m%d%H)"
    else
        tail -5 /tmp/pfs_make.log
        bad "VT_PROCFS=0 does not build"
    fi
    rm -rf "$off"
else
    echo "     no make or no sources here: the VT_PROCFS=0 build is not tested"
fi

# ---- 3. real mode: the kernel's values --------------------------------------------------------------
clock_start --mode real || exit 1
bg_start
eq "real: btime" "$(shim awk '/^btime / { print $2 }' /proc/stat)" "$raw_bt"
eq "real: /proc/<pid>/stat" "$(shim cat "/proc/$bg/stat")" "$(cat "/proc/$bg/stat")"
eq "real: /proc/1/stat field 22" "$(shim cat /proc/1/stat | sed 's/.*) //' | cut -d' ' -f20)" "$(sed 's/.*) //' /proc/1/stat | cut -d' ' -f20)"
eq "real: ps -o pid,lstart,cmd" "$(shim ps -o pid,lstart,cmd -p "1,$bg")" "$(ps -o pid,lstart,cmd -p "1,$bg")"
e_raw=$(ps -o etimes= -p "$bg" | tr -d ' '); e_shim=$(etimes_of "$bg")
in_range "real: ps etimes" $(( e_shim - e_raw )) 0 1
u_raw=$(up_of); u_shim=$(shim cut -d' ' -f1 /proc/uptime)
in_range "real: /proc/uptime" "$(awk -v a="$u_raw" -v b="$u_shim" 'BEGIN { printf "%.2f", b - a }')" -0.01 "$(awk -v s="$RGYM_TEST_SLACK" 'BEGIN { print 0.2 * s }')"
s_raw=$(secs "$(uptime -s)"); s_shim=$(secs "$(shim uptime -s)")
in_range "real: uptime -s" $(( s_shim - s_raw )) -1 1
eq "real: /proc/stat apart from its counters" "$(shim cat /proc/stat | awk '{ print $1 }' | tr '\n' ' ')" "$(awk '{ print $1 }' /proc/stat | tr '\n' ' ')"
shim "$B/a_paths" real || rc=1
shim "$B/b_fd" real || rc=1
shim "$B/d_views" real || rc=1
# procps keeps /proc/stat open between two samples (4.x: fflush + rewind on a stream): with a
# frozen copy vmstat's second line and top's second summary would show an idle machine
( while :; do :; done ) & burn=$!
in_range "real: vmstat 1 2 sees context switches in its interval" "$(shim vmstat 1 2 | tail -1 | awk '{ print $12 }')" 1 100000000
idle=$(shim top -bn2 -d 1 | awk '/^%Cpu/ { for (i = 1; i <= NF; i++) if ($(i + 1) ~ /^id/) v = $i } END { print v }')
in_range "real: top's second sample sees the busy loop (idle below 100 %)" "$idle" 0 99.8
kill "$burn" 2>/dev/null; wait "$burn" 2>/dev/null
bg_stop

# ---- 4. cost ---------------------------------------------------------------------------------------------
# (a) the fast path: 1e6 times open + close of a file outside /proc
plain=$("$B/c_perf" 1000000 /etc/hostname)
under=$(shim "$B/c_perf" 1000000 /etc/hostname)
echo "     open+close of a non-/proc file, 1e6 rounds: $plain ns each without the shim, $under ns under it"
in_range "open() of a non-/proc file costs at most 25 % + 150 ns more under the shim" "$under" 0 \
         "$(awk -v p="$plain" -v s="$RGYM_TEST_SLACK" 'BEGIN { print p * 1.25 + 150 * s }')"
mkdir -p /tmp/pfs_perf && echo x > /tmp/pfs_perf/stat
echo "     a plain file named 'stat' (one fstatfs more): $("$B/c_perf" 200000 /tmp/pfs_perf/stat) ns without, $(shim "$B/c_perf" 200000 /tmp/pfs_perf/stat) ns under the shim"
echo "     /proc/self/stat (rewritten): $("$B/c_perf" 20000 /proc/self/stat) ns without, $(shim "$B/c_perf" 20000 /proc/self/stat) ns under the shim"
echo "     /proc/uptime (rewritten): $("$B/c_perf" 20000 /proc/uptime) ns without, $(shim "$B/c_perf" 20000 /proc/uptime) ns under the shim"
rm -rf /tmp/pfs_perf

# (b) `ps aux` with 200 more processes in the container
pids=
for i in $(seq 200); do sleep infinity & pids="$pids $!"; done
sleep 0.3
res=$(VT_SHIM="$VT_SHIM" python3 - <<'EOF'
import os, subprocess, time
def best(env):
    t = []
    for _ in range(10):
        t0 = time.perf_counter()
        subprocess.run(["ps", "aux"], stdout=subprocess.DEVNULL, env=env, check=True)
        t.append(time.perf_counter() - t0)
    return min(t) * 1000
n = len([d for d in os.listdir("/proc") if d.isdigit()])
plain = best(dict(os.environ))
under = best(dict(os.environ, LD_PRELOAD=os.environ["VT_SHIM"]))
print(f"{n} {plain:.2f} {under:.2f}")
EOF
)
# shellcheck disable=SC2086
kill $pids 2>/dev/null
wait 2>/dev/null
set -- $res
echo "     ps aux over $1 processes: $2 ms without the shim, $3 ms under it"
in_range "ps aux over 200 processes costs at most 3 times + 50 ms more under the shim" "$3" 0 \
         "$(awk -v p="$2" -v s="$RGYM_TEST_SLACK" 'BEGIN { print p * 3 + 50 * s }')"

clock_stop
exit $rc
