. "$VT_TESTS/lib/lib.sh"
rc=0
for t in a_timeouts b_ready_signal c_epoll d_fortify e_select_nfds; do
    shim "$VT_GROUP_BUILD/$t" || rc=1
done
# the fortified build must really go through the _chk entry points
for sym in __poll_chk __ppoll_chk; do
    nm -D "$VT_GROUP_BUILD/d_fortify" | grep -qw "$sym" || { echo "FAIL d_fortify does not reference $sym"; rc=1; }
done
exit $rc
