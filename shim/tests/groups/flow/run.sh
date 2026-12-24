. "$VT_TESTS/lib/lib.sh"
rc=0
clock_start --rate 1/1000000 || exit 1
for t in a_no_spin b_near c_hold; do
    shim "$VT_GROUP_BUILD/$t" || rc=1
done

# Short waits. Near-deadline flow is held for 20 ms only, so that each
# wait of the test starts at the creep again without a quarter of a second in between.
clock_start --rate 1/1000000 --flow-hold-ms 20 || exit 1
shim "$VT_GROUP_BUILD/e_short" || rc=1
# A short wait ends by its own real timeout when the clock's WAKE is late. Only miniclock can be
# told to send that WAKE late, so this always runs against it (300 ms late, times the slack).
late=$(( 300 * RGYM_TEST_SLACK ))
CLOCK_IMPL=mini clock_start --rate 1/1000000 --flow-hold-ms 20 --late-flow-wake-ms "$late" || exit 1
CLOCK_IMPL=mini shim "$VT_GROUP_BUILD/e_short" "$late" || rc=1

clock_start --mode real || exit 1               # back to $CLOCK_IMPL
shim "$VT_GROUP_BUILD/d_real_mode" || rc=1
clock_stop
exit $rc
