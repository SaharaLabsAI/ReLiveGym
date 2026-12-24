. "$VT_TESTS/lib/lib.sh"
rc=0
clock_start || exit 1
for t in a_protocol b_fork c_threads d_close_range e_nested i_fdtable; do
    shim "$VT_GROUP_BUILD/$t" || rc=1
done

# a wait left by longjmp from a signal handler: the three names, and the fortified build (__longjmp_chk)
mark=$(wc -c <"$VT_TEST_LOG")
for mode in sig plain under; do
    shim "$VT_GROUP_BUILD/g_longjmp" $mode || rc=1
    shim "$VT_GROUP_BUILD/g_longjmp_chk" $mode || rc=1
done
nm -D "$VT_GROUP_BUILD/g_longjmp_chk" | grep -qw __longjmp_chk || { echo "FAIL g_longjmp_chk does not reference __longjmp_chk"; rc=1; }
for sym in longjmp _longjmp siglongjmp; do
    nm -D "$VT_GROUP_BUILD/g_longjmp" | grep -qw "$sym" || { echo "FAIL g_longjmp does not reference $sym"; rc=1; }
done
# a handler that sleeps while its thread opens its connection
shim "$VT_GROUP_BUILD/h_handler_open" || rc=1
# neither may leave the clock waiting for an acknowledgement nobody will send (the real clock logs that)
n=$(tail -c +"$((mark + 1))" "$VT_TEST_LOG" | grep -c '"ack_timeout"')
if [ "$n" != 0 ]; then echo "FAIL lifecycle: $n ack_timeout rows in the clock log"; rc=1; fi

# only miniclock can be told to misbehave on the wire: these two always run against it
CLOCK_IMPL=mini clock_start --stale-wake || exit 1
CLOCK_IMPL=mini shim "$VT_GROUP_BUILD/a_protocol" inject || rc=1
CLOCK_IMPL=mini clock_start --drop-first-wait || exit 1
CLOCK_IMPL=mini shim "$VT_GROUP_BUILD/a_protocol" drop || rc=1

clock_start || exit 1                           # back to $CLOCK_IMPL
shim "$VT_GROUP_BUILD/f_clock_killed" || rc=1
clock_stop
exit $rc
