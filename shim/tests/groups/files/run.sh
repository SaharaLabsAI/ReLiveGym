# Group files: file times read through the stat family are
# virtual, and (when the library is built with VT_P2B=1) explicit times set
# with the utime family read back exactly.
#
# Four clocks:
#   1. sim, rate 1/1     virtual time flows: "the mtime of a new file is now"
#                        is a real statement here. C, Python, Node.
#   2. real              identity parameters: what is on disk is what is read.
#   3. sim, rate 1/1e6   every sleep ends by a jump: coreutils, find, make
#                        across jumps; with VT_P2B=1 touch -d, cp -p, tar.
#   4. sim, start 2031   virtual start after the real date (D < 0).
#   5. sim, from a state the clock of a resumed or forked episode: started from the
#                        time state an earlier clock gave (CLOCK_IMPL=rgym only).
#
# Nothing waits for the clock's segment table after a clock start: a stamp
# newer than the last table record maps through the page record,
# whatever the clock has appended so far.
. "$VT_TESTS/lib/lib.sh"
rc=0
B=$VT_GROUP_BUILD
G=$PWD
W=/tmp/vt_files_work
MS=1000000
S=1000000000

ok() { echo "ok   $1"; }
bad() { echo "FAIL $1"; rc=1; }
eq() { if [ "$2" = "$3" ]; then ok "$1"; else bad "$1: got '$2', wanted '$3'"; fi; }
# near NAME A B TOL: |A - B| <= TOL (integers, ns)
near() {
    local d=$(( $2 - $3 ))
    [ "$d" -lt 0 ] && d=$(( -d ))
    if [ "$d" -le "$4" ]; then ok "$1"; else bad "$1: $2 vs $3 (off by $d ns, allowed $4)"; fi
}
fresh() { rm -rf "$W"; mkdir -p "$W"; cd "$W" || exit 1; }
vnow() { shim date +%s%N; }                          # virtual now, ns
mt() { local x; x=$(shim stat -c %.9Y "$1"); echo "${x/./}"; }      # virtual mtime, ns
at() { local x; x=$(shim stat -c %.9X "$1"); echo "${x/./}"; }      # virtual atime, ns
disk_mt() { local x; x=$(stat -c %.9Y "$1"); echo "${x/./}"; }      # mtime on disk, ns (no shim)
iso() { date -u -d "$1" +%s%N; }                     # pure conversion of a date string
# D = real_start_0 - virt_start_0 of the running clock
seg_d() { python3 -c "import struct; r, v = struct.unpack('<qq', open('$VT_DIR/segments', 'rb').read(16)); print(r - v)"; }
progs() {   # the C, Python and Node checks against the running clock; $1 = label, $2 = `real` or empty
    shim "$B/a_stat_family" "$W" $2 || rc=1
    if shim python3 "$G/files.py" "$W" $p2b_arg; then ok "python ($1)"; else bad "python ($1)"; fi
    if shim node "$G/files.js" "$W" $p2b_arg; then ok "node ($1)"; else bad "node ($1)"; fi
    shim "$B/b_explicit" "$W" || rc=1
}

# ---- 1. flowing virtual time ---------------------------------------------------------
clock_start --rate 1/1 || exit 1
p2b=$(shim "$B/b_explicit" --probe)
p2b_arg=; [ "$p2b" = 1 ] && p2b_arg=p2b
echo "files: p2b=$p2b"
# the library under test must be the build the runner asked for (VT_P2B, default 1): a silent
# VT_P2B=0 build would skip the explicit-time half of this group
eq "the library is built with VT_P2B=${VT_P2B:-1}" "$p2b" "${VT_P2B:-1}"
fresh
progs "sim 1/1"

# ---- 2. real mode ------------------------------------------------------------------------
clock_start --mode real || exit 1
fresh
progs real real
shim touch r_new
eq "real mode: stat shows what is on disk" "$(mt r_new)" "$(disk_mt r_new)"

# ---- 3. jumps, with the tools an agent uses -------------------------------------------------
clock_start --rate 1/1000000 || exit 1
fresh
D=$(seg_d)
tol=$(( 20 * MS ))

v0=$(vnow); shim touch before; m0=$(mt before)
near "touch: mtime is the date read before the write" "$m0" "$v0" "$tol"
eq "a file of the image keeps its age" "$(mt /bin/ls)" "$(( $(disk_mt /bin/ls) - D ))"
# record 0 is laid so that D is a whole number of seconds: an older file keeps its nanoseconds
eq "the real-to-virtual offset is a whole number of seconds" "$(( D % S ))" 0
x=$(mt /bin/ls); y=$(disk_mt /bin/ls)
eq "a file of the image keeps its nanoseconds" "${x: -9}" "${y: -9}"
# a row of sub-second sleeps, a file after each: stamped with the date read just before the write
for i in 1 2 3 4 5; do
    shim sleep 0.3
    v=$(vnow); shim touch "sub$i"
    near "touch after sleep 0.3 (round $i): mtime is the date read before the write" "$(mt "sub$i")" "$v" "$tol"
done
v0=$(vnow); shim touch before; m0=$(mt before)
printf 'out: in\n\tcp in out\n' > Makefile
shim touch in
shim make -s || bad "make (first build)"
shim make -q; eq "make: up to date after the build" $? 0

sleep 0.05                                           # the writes and the jump must not share a coarse-clock tick
shim sleep 3600                                      # the clock jumps one hour
v1=$(vnow)
near "date after sleep 3600" "$v1" "$(( v0 + 3600 * S ))" "$(( 200 * MS ))"
eq "a file from before the jump keeps its mtime" "$(mt before)" "$m0"
x=$(VTIME_BYPASS=1 shim stat -c %.9Y before)        # root only: the stamp on disk
eq "VTIME_BYPASS=1: no mapping" "${x/./}" "$(disk_mt before)"
shim touch after; m1=$(mt after)
near "a file created after the jump: mtime is the new date" "$m1" "$v1" "$tol"

want="$(date -u -d "@${m0:0:10}" '+%Y-%m-%d %H:%M:%S').${m0:10} +0000"
line=$(TZ=UTC shim ls -l --time-style=full-iso before)
case "$line" in *"$want"*) ok "ls -l --time-style=full-iso" ;; *) bad "ls -l --time-style=full-iso: '$line' lacks '$want'" ;; esac
eq "find -newer (old file as reference)" "$(shim find . -type f -newer before -name 'a*')" "./after"
eq "find -newer (new file as reference)" "$(shim find . -type f -newer after)" ""
eq "find -mmin +59 (an hour old by the virtual clock)" "$(shim find before after -mmin +59)" "before"
eq "find -mmin -1" "$(shim find before after -mmin -1)" "after"
if shim bash -c '[ after -nt before ] && [ before -ot after ]'; then ok "bash -nt / -ot"; else bad "bash -nt / -ot"; fi

shim make -q; eq "make: still up to date after the jump" $? 0
shim touch in
shim make -q; eq "make: prerequisite touched after the jump" $? 1
out=$(shim make 2>&1) || bad "make (rebuild)"
case "$out" in *[Ss]kew*|*future*) bad "make complains about the clock: $out" ;; *) ok "make: rebuild without clock warnings" ;; esac
shim make -q; eq "make: up to date after the rebuild" $? 0

if [ "$p2b" = 1 ]; then
    G_NS=$(( 3155760000 * S ))
    # the virtual clock reads about 2026-04-01 10:00; it started at 09:00 and skipped to 10:00
    past='2026-03-01 12:00:00.123456789 UTC'; gap='2026-04-01 09:30:00 UTC'; future='2026-04-08 00:00:00.5 UTC'
    shim touch -d "$past" p_past
    shim touch -d "$gap" p_gap
    shim touch -d "$future" p_future
    shim touch -d '2300-01-01 00:00:00 UTC' p_far
    eq "touch -d into the past" "$(mt p_past)" "$(iso "$past")"
    eq "touch -d inside the skipped hour" "$(mt p_gap)" "$(iso "$gap")"
    eq "touch -d into the future" "$(mt p_future)" "$(iso "$future")"
    eq "touch -d after 2262" "$(shim stat -c %Y p_far)" "$(date -u -d '2300-01-01 00:00:00 UTC' +%s)"
    v=$(vnow); shim touch -d tomorrow p_tomorrow
    near "touch -d tomorrow" "$(mt p_tomorrow)" "$(( v + 86400 * S ))" "$S"
    eq "on disk: a past time is stored as v + D" "$(disk_mt p_past)" "$(( $(iso "$past") + D ))"
    eq "on disk: a later time is stored 100 years ahead" "$(disk_mt p_gap)" "$(( $(iso "$gap") + D + G_NS ))"
    shim touch -r p_gap p_ref
    eq "touch -r" "$(mt p_ref)" "$(mt p_gap)"
    shim find . -newer p_gap -name p_future | grep -q p_future && [ -z "$(shim find . -newer p_future -name 'p_gap')" ] \
        && ok "find -newer between explicit times" || bad "find -newer between explicit times"

    list="before after p_past p_gap p_future"
    for f in $list; do shim cp -p "$f" "c_$f"; done
    mkdir x_pax x_gnu
    shim tar --format=posix -cf pax.tar $list && (cd x_pax && shim tar -xf ../pax.tar 2>/dev/null) || bad "tar (posix format)"
    shim tar -cf gnu.tar $list && (cd x_gnu && shim tar -xf ../gnu.tar 2>/dev/null) || bad "tar (default format)"
    for f in $list; do
        eq "cp -p $f: mtime" "$(mt "c_$f")" "$(mt "$f")"
        eq "tar x (posix) $f: mtime" "$(mt "x_pax/$f")" "$(mt "$f")"
        eq "tar x (default, whole seconds) $f: mtime" "$(shim stat -c %Y "x_gnu/$f")" "$(shim stat -c %Y "$f")"
    done
    eq "cp -p: atime" "$(at c_p_past)" "$(iso "$past")"         # (reading p_past has since moved its own atime)

    all="$list p_far p_tomorrow p_ref"
    for f in $list; do all="$all c_$f x_pax/$f x_gnu/$f"; done
    snap() { local f; for f in $all; do echo "$f $(mt "$f")"; done; }
    s1=$(snap)
    sleep 0.05
    shim sleep 7200                                  # a further jump, to about 12:00
    eq "explicit, copied and extracted times after a further jump" "$(snap)" "$s1"
    gap2='2026-04-01 11:15:00.000000001 UTC'
    shim touch -d "$gap2" p_gap2
    eq "touch -d inside the newly skipped gap" "$(mt p_gap2)" "$(iso "$gap2")"
    shim cp -p p_gap2 c_p_gap2 && mkdir x2 && shim tar --format=posix -cf two.tar p_gap2 after && (cd x2 && shim tar -xf ../two.tar)
    eq "cp -p after the further jump" "$(mt c_p_gap2)" "$(iso "$gap2")"
    eq "tar x after the further jump" "$(mt x2/p_gap2) $(mt x2/after)" "$(iso "$gap2") $m1"
else
    # neither half: an explicit time goes to disk as given
    gap='2026-04-01 09:30:00 UTC'
    shim touch -d "$gap" p_gap
    eq "without VT_P2B an explicit time is stored unchanged" "$(disk_mt p_gap)" "$(iso "$gap")"
    sleep 0.05
    shim sleep 7200
    eq "a file from before two jumps keeps its mtime" "$(mt before) $(mt after)" "$m0 $m1"
fi

# ---- 4. virtual start after the real date (D < 0) ------------------------------------------------
clock_start --rate 1/1000000 --start 2031-01-01T00:00:00Z || exit 1
fresh
shim "$B/a_stat_family" "$W" || rc=1
shim "$B/b_explicit" "$W" || rc=1
eq "date shows 2031" "$(shim date -u +%Y)" 2031
eq "a file of the image keeps its age (start in 2031)" "$(mt /bin/ls)" "$(( $(disk_mt /bin/ls) - $(seg_d) ))"
eq "the offset is a whole number of seconds (start in 2031)" "$(( $(seg_d) % S ))" 0

# ---- 5. a clock started from a saved time state (the rgym clock only) ----------------------------------
# A resumed or forked episode gets a new
# clock, started from the state the old one gave (GET /time_state and its segments). Files keep
# the real stamps the kernel gave them, so they must read the virtual times they read before:
# through the saved table, which the new clock writes back, record 0 (the offset D) included.
if [ "$CLOCK_IMPL" = rgym ]; then
    R=/tmp/vt_files_restore
    ct() { local x; x=$(shim stat -c %.9Z "$1"); echo "${x/./}"; }      # virtual ctime, ns
    clock_start --rate 1/1000000 || exit 1
    fresh
    shim touch s_first
    sleep 0.05
    shim sleep 3600                                  # a jump: the two files are an hour apart
    shim touch s_second
    [ "$p2b" = 1 ] && shim touch -d '2026-04-01 09:30:00 UTC' s_explicit
    clockctl hold save                               # the driver saves under a hold
    v_saved=$(vnow); m1=$(mt s_first); m2=$(mt s_second); m_ls=$(mt /bin/ls)
    rm -rf "$R"; mkdir -p "$R/clock"
    python -m rgym.ctl GET http://127.0.0.1:7000/time_state > "$R/clock/state.json" || bad "GET /time_state"
    python -m rgym.ctl GET http://127.0.0.1:7000/time_state/segments > "$R/clock/segments.bin" || bad "GET /time_state/segments"
    clock_stop                                       # the stack is gone: no page, no table
    cp -p s_first r_first                            # no shim: a restore sets the real stamps, before the clock starts
    cp -p s_second r_second
    export RGYM_RESTORE_DIR=$R
    clock_start --rate 1/1000000 --held || exit 1
    unset RGYM_RESTORE_DIR
    eq "a clock started from a time state reads the saved time, held" "$(vnow)" "$v_saved"
    eq "files from before the save keep their mtimes" "$(mt s_first) $(mt s_second)" "$m1 $m2"
    eq "restored copies read the mtimes of their originals" "$(mt r_first) $(mt r_second)" "$m1 $m2"
    eq "a restored copy's change time is the saved instant" "$(ct r_first)" "$v_saved"
    eq "a file of the image keeps its age (record 0 is the saved one)" "$(mt /bin/ls)" "$m_ls"
    [ "$p2b" = 1 ] && eq "an explicit time reads the same" "$(mt s_explicit)" "$(iso '2026-04-01 09:30:00 UTC')"
    clockctl release boot
    v=$(vnow); shim touch s_new
    near "a file created under the new clock: mtime is the date read before the write" "$(mt s_new)" "$v" "$tol"
    sleep 0.05
    shim sleep 600                                   # the new clock jumps
    near "date after sleep 600 under the new clock" "$(vnow)" "$(( v_saved + 600 * S ))" "$(( 200 * MS ))"
    eq "old files keep their mtimes after a jump of the new clock" "$(mt s_first) $(mt s_second) $(mt r_first)" "$m1 $m2 $m1"
    rm -rf "$R"
else
    echo "skip a clock started from a time state (CLOCK_IMPL=rgym only)"
fi

clock_stop
cd /
rm -rf "$W"
exit $rc
