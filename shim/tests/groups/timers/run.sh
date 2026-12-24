# Group timers: POSIX timers, ITIMER_REAL, alarm and ualarm through
# the helper thread. Everything runs twice: against a clock at rate 1/1000000,
# where a timer expires by a jump, and against a clock in real mode (rate 1/1,
# no jumps), where it expires by flow.
. "$VT_TESTS/lib/lib.sh"
rc=0
in_range() {    # NAME VALUE LO HI
    if awk -v v="$2" -v lo="$3" -v hi="$4" 'BEGIN { exit !(v >= lo && v <= hi) }'; then
        echo "ok   $1 ($2)"
    else
        echo "FAIL $1: $2 not in [$3, $4]"; rc=1
    fi
}
real_s() { date +%s.%N; }       # this script is not under the shim

# timeout(1) arms a POSIX timer and waits in sigsuspend: `timeout N sleep 3600`
# exits 124 at +N s. Python's signal.setitimer + signal.pause likewise.
commands() {    # LABEL N VIRTUAL_HI REAL_LO REAL_HI
    local r0 r1 out
    r0=$(real_s)
    out=$(shim bash -c "S=\$(date +%s.%N); timeout $2 sleep 3600; rc=\$?; E=\$(date +%s.%N); echo \"\$S \$E \$rc\"")
    r1=$(real_s)
    in_range "timeout $2 sleep 3600 ($1): exit status" "$(echo "$out" | awk '{ print $3 }')" 124 124
    in_range "timeout $2 sleep 3600 ($1): virtual seconds" "$(echo "$out" | awk '{ printf "%.6f", $2 - $1 }')" "$2" "$3"
    in_range "timeout $2 sleep 3600 ($1): real seconds" "$(awk -v a="$r0" -v b="$r1" 'BEGIN { printf "%.3f", b - a }')" "$4" "$5"
    out=$(shim python3 -c "
import signal, time
fired = []
signal.signal(signal.SIGALRM, lambda *a: fired.append(time.monotonic()))
t0 = time.monotonic()
signal.setitimer(signal.ITIMER_REAL, $2 / 2)
left = signal.getitimer(signal.ITIMER_REAL)[0]
signal.pause()
print('%.6f %.6f %d' % (fired[0] - t0, left, len(fired)))")
    in_range "python setitimer $2/2 ($1): virtual seconds" "$(echo "$out" | awk '{ print $1 }')" "$(awk -v n="$2" 'BEGIN { print n / 2 }')" \
             "$(awk -v n="$2" -v hi="$3" 'BEGIN { print n / 2 + (hi - n) }')"
    in_range "python getitimer ($1): seconds left" "$(echo "$out" | awk '{ print $2 }')" "$(awk -v n="$2" 'BEGIN { print n / 2 - 0.5 }')" \
             "$(awk -v n="$2" 'BEGIN { print n / 2 }')"
}

# A main thread that leaves with pthread_exit: the process ends, with status 0 and its atexit
# handlers run, when its last other thread has gone (the helper thread must not keep it).
# The outer timeout(1) is not under the shim: its SIGTERM is what a hung process would not hear.
pexit() {       # LABEL [flow]
    local mode out st r0 el
    for mode in t1 thrd unwind t2 exists far armed worker late; do
        r0=$(real_s)
        out=$(timeout -k 2 "$(slack 20)" env LD_PRELOAD="$VT_SHIM" "$VT_GROUP_BUILD/f_pexit" $mode $2 2>&1)
        st=$?
        el=$(awk -v a="$r0" -v b="$(real_s)" 'BEGIN { printf "%.2f", b - a }')
        if [ "$mode" = unwind ] && ! { printf '%s\n' "$out" | grep -qx 'cleanup handler ran' && printf '%s\n' "$out" | grep -qx 'cleanup attribute 7'; }; then
            out="FAIL the cleanups of main's frame did not run: $out"
        fi
        if [ "$st" = 0 ] && [ "$(printf '%s\n' "$out" | tail -1)" = atexit ] && ! printf '%s\n' "$out" | grep -q FAIL; then
            echo "ok   pthread_exit in main, $mode ($1): exit 0 after $el s"
        else
            echo "FAIL pthread_exit in main, $mode ($1): exit status $st after $el s, output: $(printf '%s' "$out" | tr '\n' '|')"; rc=1
        fi
    done
}

# the real clock logs a wake-up nobody acknowledged within its ack timeout; none of this group may cause one
no_ack_timeout() {      # LABEL
    if grep -q '"ack_timeout"' "$VT_TEST_LOG"; then echo "FAIL timers ($1): ack_timeout rows in the clock log"; rc=1; fi
}

# ---- by jump ----------------------------------------------------------------
clock_start --rate 1/1000000 || exit 1
for t in a_itimer b_posix c_delete_race d_fork e_longjmp; do
    shim "$VT_GROUP_BUILD/$t" || rc=1
done
commands jump 60 60.05 0 "$(slack 3)"
pexit jump
no_ack_timeout jump

# ---- by flow ------------------------------------------------------------------
clock_start --mode real || exit 1
for t in a_itimer b_posix c_delete_race d_fork e_longjmp; do
    shim "$VT_GROUP_BUILD/$t" flow || rc=1
done
commands flow 1 "$(awk -v s="$RGYM_TEST_SLACK" 'BEGIN { print 1 + 0.1 * s }')" 1 "$(awk -v s="$RGYM_TEST_SLACK" 'BEGIN { print 1 + s }')"
pexit flow flow
no_ack_timeout flow
clock_stop
exit $rc
