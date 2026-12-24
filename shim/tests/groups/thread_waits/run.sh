# Group thread_waits: cond, sem and raw futex waits in C, then the
# runtimes that depend on them: multi-threaded CPython and Node's Atomics.wait.
# The group's clock runs at rate 1/1000000 (the default): long waits end by a
# jump, short ones by near-deadline flow. A second clock in real mode follows.
. "$VT_TESTS/lib/lib.sh"
rc=0
for t in a_cond b_sem c_futex d_lost_wake e_nested h_pshared; do
    shim "$VT_GROUP_BUILD/$t" || { echo "FAIL thread_waits/$t"; rc=1; }
    clockctl release tw              # a failed subtest may have left its hold behind
done

# which real primitive a sliced sem wait runs on: a counting library preloaded after libvtime
LD_PRELOAD="$VT_SHIM $VT_GROUP_BUILD/g_semspy" "$VT_GROUP_BUILD/g_sem_clock" || { echo "FAIL thread_waits/g_sem_clock"; rc=1; }
clockctl release tw

real_s() { date +%s.%N; }           # this script is not under the shim
# bounded NAME T0 LIMIT_S: the real time since T0
bounded() {
    local el
    el=$(awk -v a="$2" -v b="$(real_s)" 'BEGIN { printf "%.1f", b - a }')
    if awk -v v="$el" -v hi="$3" 'BEGIN { exit !(v <= hi) }'; then
        echo "ok   $1 ($el s of real time)"
    else
        echo "FAIL $1: $el s of real time, limit $3"; rc=1
    fi
}

r0=$(real_s)
if shim python3 threads.py; then bounded "python threads" "$r0" "$(slack 20)"; else echo "FAIL python threads"; rc=1; fi

# Node: which kind of registered wait ended the worker's Atomics.wait?
mark=$(stat -c %s "$VT_TEST_LOG" 2>/dev/null || echo 0)
r0=$(real_s)
if shim node atomics.js; then bounded "node Atomics.wait" "$r0" "$(slack 10)"; else echo "FAIL node Atomics.wait"; rc=1; fi
kinds=$(tail -c +"$((mark + 1))" "$VT_TEST_LOG" | python3 -c '
import json, sys
kinds = set()
for line in sys.stdin:
    try:
        row = json.loads(line)
    except ValueError:
        continue
    kinds.update(w["kind"] for w in row.get("woken", []))
print(" ".join(sorted(kinds)))')
echo "     node: kinds of the waits the clock woke: ${kinds:-none}"
case " $kinds " in
    *" cond "*) ;;
    *) echo "FAIL node: Atomics.wait was not woken as a cond wait"; rc=1 ;;
esac

# real mode: the same code path with an identity page
clock_start --mode real || exit 1
for t in f_real_mode d_lost_wake; do
    shim "$VT_GROUP_BUILD/$t" || { echo "FAIL thread_waits/$t (real mode)"; rc=1; }
done
shim "$VT_GROUP_BUILD/h_pshared" real || { echo "FAIL thread_waits/h_pshared (real mode)"; rc=1; }
exit $rc
