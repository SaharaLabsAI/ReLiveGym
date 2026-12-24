# Shell helpers of the shim test suite. Sourced by run.sh (inside
# the test image) and by a group's own run.sh:
#
#     . "$VT_TESTS/lib/lib.sh"
#
#   shim CMD...            run CMD under the shim (LD_PRELOAD)
#   clock_start [--mode sim|real] [--rate N/D] [--start ISO] [--short-wait-ms N]
#               [--flow-hold-ms N] [--held] [--keep] [--stale-wake] [--drop-first-wait]
#               [--late-flow-wake-ms N]
#                          start a fresh clock of $CLOCK_IMPL (mini | rgym) and,
#                          unless --held, release its initial hold
#                          (--keep: a restart, after the test killed the clock:
#                          the page, segments and log stay where they are)
#                          (--stale-wake, --drop-first-wait, --late-flow-wake-ms:
#                          miniclock only, see miniclock.py; a group that needs
#                          one calls `CLOCK_IMPL=mini clock_start ...`)
#   clock_stop             stop it and remove the page, segments and socket
#   clockctl hold|release NAME
#   slack N                N x $RGYM_TEST_SLACK (integer)
#
# Nothing here runs under the shim: the clock and these helpers use real time.

: "${VT_TESTS:=/src/shim/tests}"
: "${VT_SHIM:=/src/shim/build/libvtime.so}"
: "${VT_TEST_LOG:=/tmp/clock.jsonl}"
: "${VT_DIR:=/run/vtime}"
: "${CLOCK_IMPL:=mini}"
: "${RGYM_TEST_SLACK:=1}"
: "${VT_START:=2026-04-01T09:00:00Z}"
export VT_TESTS VT_SHIM VT_TEST_LOG VT_DIR CLOCK_IMPL RGYM_TEST_SLACK VT_START
VT_CLOCK_PIDFILE=/tmp/vt_clock.pid
VT_CLOCK_OUT=/tmp/clock.out

slack() { echo $(( $1 * RGYM_TEST_SLACK )); }

shim() { LD_PRELOAD="$VT_SHIM" "$@"; }

clockctl() { "$VT_TESTS/clockctl" "$@"; }

clock_stop() {
    if [ -f "$VT_CLOCK_PIDFILE" ]; then
        local pid
        pid=$(cat "$VT_CLOCK_PIDFILE")
        kill "$pid" 2>/dev/null
        for _ in $(seq 100); do kill -0 "$pid" 2>/dev/null || break; sleep 0.02; done
        kill -9 "$pid" 2>/dev/null
        rm -f "$VT_CLOCK_PIDFILE"
    fi
    rm -f "$VT_DIR/now" "$VT_DIR/now.tmp" "$VT_DIR/segments" "$VT_DIR/sock" /tmp/miniclock.pid
}

clock_start() {
    local mode=sim rate=1/1000000 start=$VT_START short=100 hold_ms=250 held=0 keep=0 extra=()
    while [ $# -gt 0 ]; do
        case $1 in
            --mode) mode=$2; shift 2 ;;
            --rate) rate=$2; shift 2 ;;
            --start) start=$2; shift 2 ;;
            --short-wait-ms) short=$2; shift 2 ;;
            --flow-hold-ms) hold_ms=$2; shift 2 ;;
            --held) held=1; shift ;;
            --keep) keep=1; shift ;;
            --stale-wake|--drop-first-wait) extra+=("$1"); shift ;;
            --late-flow-wake-ms) extra+=("$1" "$2"); shift 2 ;;
            *) echo "clock_start: unknown argument $1" >&2; return 2 ;;
        esac
    done
    if [ "$keep" = 1 ]; then
        rm -f "$VT_CLOCK_PIDFILE"
    else
        clock_stop
        rm -f "$VT_TEST_LOG"
    fi
    mkdir -p "$VT_DIR"
    chmod 0755 "$VT_DIR"
    local num=${rate%/*} den=${rate#*/} ready=0
    if [ "$CLOCK_IMPL" = rgym ]; then
        (
            export RGYM_MODE=$mode RGYM_RATE_TOOLS_NUM=$num RGYM_RATE_TOOLS_DEN=$den RGYM_RATE_MODEL_NUM=$num \
                   RGYM_RATE_MODEL_DEN=$den RGYM_QUIESCENCE=registered-only RGYM_CLOCK_LOG=$VT_TEST_LOG \
                   RGYM_SHORT_WAIT_MS=$short RGYM_FLOW_HOLD_MS=$hold_ms RGYM_VTIME_DIR=$VT_DIR
            [ "$mode" = sim ] && export RGYM_START=$start
            exec python -m rgym.clock
        ) >"$VT_CLOCK_OUT" 2>&1 &
        echo $! >"$VT_CLOCK_PIDFILE"
        disown $! 2>/dev/null
        for _ in $(seq $(slack 200)); do
            if python -m rgym.ctl GET http://127.0.0.1:7000/health >/dev/null 2>&1; then ready=1; break; fi
            kill -0 "$(cat "$VT_CLOCK_PIDFILE")" 2>/dev/null || break
            sleep 0.05
        done
    else
        local args=(--dir "$VT_DIR" --mode "$mode" --rate "$rate" --short-wait-ms "$short"
                    --flow-hold-ms "$hold_ms" --log "$VT_TEST_LOG" --pidfile /tmp/miniclock.pid)
        [ "$mode" = sim ] && args+=(--start "$start")
        args+=("${extra[@]}")
        python3 "$VT_TESTS/miniclock.py" "${args[@]}" >"$VT_CLOCK_OUT" 2>&1 &
        echo $! >"$VT_CLOCK_PIDFILE"
        disown $! 2>/dev/null
        for _ in $(seq $(slack 500)); do
            if [ -f /tmp/miniclock.pid ]; then ready=1; break; fi
            kill -0 "$(cat "$VT_CLOCK_PIDFILE")" 2>/dev/null || break
            sleep 0.02
        done
    fi
    if [ "$ready" != 1 ]; then
        echo "clock_start: the $CLOCK_IMPL clock did not come up" >&2
        cat "$VT_CLOCK_OUT" >&2
        return 1
    fi
    [ "$held" = 1 ] || clockctl release boot
}
