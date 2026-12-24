#!/usr/bin/env bash
# The libvtime test suite.
#
#   shim/tests/run.sh [GROUP...]
#
# On the host: builds the throw-away image from shim/tests/Dockerfile (build
# context rgym/) and runs this same script inside it. Inside the
# image: for every group directory shim/tests/groups/<name>/ (or only the
# groups named on the command line) it compiles the group's C files, starts
# one clock with the rate the group asks for, runs the group and stops the
# clock. Exit status is non-zero if any group fails.
#
#   CLOCK_IMPL      mini (default) | rgym         which clock is started
#   PLATFORM        e.g. linux/amd64            docker build/run --platform (default: the host's)
#   RGYM_TEST_SLACK   multiplier on every real-time bound (default 1; 10 under emulation)
#   VT_P2B          1 (default) | 0             build the library with explicit file times (shim/src/files.c)
#   VT_IMAGE        image tag to build (default rgym-a-shimtest:<arch>); the image is kept
#                   as a build cache, `docker rmi` it when done
#   VT_CONTAINER    name of the container of this run (default rgym-a-shimtest-<pid>)
#
# Inside the image (or any Linux box with the build tools) the same script can
# be pointed at another build: VT_SHIM=/path/libvtime.so shim/tests/run.sh sleeps
#
# A group is a directory under shim/tests/groups/:
#   *.c          one test program each, compiled with
#                  gcc -O2 -g -Wall -pthread -I shim/tests/lib -I shim/src
#                a line `// CFLAGS: ...` adds flags, `// LIBS: ...` adds libraries
#   group.conf   optional shell fragment: RATE=N/D (default 1/1000000), MODE=sim|real,
#                START=<iso>, CLOCK=none (the group starts its own clocks), TIMEOUT=<s> (default 120)
#   run.sh       optional. Without it every compiled program is run under the shim,
#                in name order, and must exit 0. With it, `bash run.sh` is run
#                in the group directory; it sees $VT_GROUP_BUILD (the compiled
#                programs), $VT_SHIM, $VT_TEST_LOG, $CLOCK_IMPL, $RGYM_TEST_SLACK and
#                may source $VT_TESTS/lib/lib.sh (shim, clock_start, clock_stop, clockctl).
set -u

here=$(cd "$(dirname "$0")" && pwd)

# ---------------------------------------------------------------- host side
if [ -z "${VT_IN_TEST_IMAGE:-}" ]; then
    set -e
    root=$(cd "$here/../.." && pwd)
    host_arch=$(docker version --format '{{.Server.Arch}}')
    platform=${PLATFORM:-linux/$host_arch}
    arch=${platform##*/}
    tag=${VT_IMAGE:-rgym-a-shimtest:$arch}
    if [ "$arch" != "$host_arch" ]; then : "${RGYM_TEST_SLACK:=10}"; fi
    iidfile=$(mktemp)
    trap 'rm -f "$iidfile"' EXIT
    old=$(docker image inspect -f '{{.Id}}' "$tag" 2>/dev/null || true)
    docker build --platform "$platform" -f "$root/shim/tests/Dockerfile" \
        --build-arg VT_P2B="${VT_P2B:-1}" -t "$tag" --iidfile "$iidfile" "$root"
    image=$(cat "$iidfile")
    # the image this tag pointed at before is ours and now unnamed: drop it (it stays if a run still uses it)
    if [ -n "$old" ] && [ "$old" != "$image" ]; then docker rmi "$old" >/dev/null 2>&1 || true; fi
    rc=0
    # run by id, so a concurrent build that moves the tag cannot change what this run tests
    docker run --rm --init --platform "$platform" --name "${VT_CONTAINER:-rgym-a-shimtest-$$}" \
        -e CLOCK_IMPL="${CLOCK_IMPL:-mini}" -e RGYM_TEST_SLACK="${RGYM_TEST_SLACK:-1}" -e VT_P2B="${VT_P2B:-1}" \
        "$image" /src/shim/tests/run.sh "$@" || rc=$?
    exit "$rc"
fi

# ---------------------------------------------------------------- inside the image
VT_TESTS=$here
. "$here/lib/lib.sh"
: "${VT_P2B:=1}"                # what the library is expected to be built with (vectors, files)
export VT_P2B
VT_SRC=$(cd "$here/../src" && pwd)
VT_BUILD_ROOT=${VT_BUILD_ROOT:-/tmp/vt-build}

if [ ! -f "$VT_SHIM" ]; then
    echo "run.sh: $VT_SHIM is missing (make -C shim)" >&2
    exit 2
fi

if [ $# -gt 0 ]; then
    groups=("$@")
else
    groups=()
    for d in "$here"/groups/*/; do [ -d "$d" ] && groups+=("$(basename "$d")"); done
fi

run_group() {
    local g=$1 dir=$here/groups/$1 build=$VT_BUILD_ROOT/$1
    local RATE=1/1000000 MODE=sim START=$VT_START CLOCK=auto TIMEOUT=120
    if [ ! -d "$dir" ]; then echo "no such group: $g" >&2; return 1; fi
    # shellcheck disable=SC1091
    [ -f "$dir/group.conf" ] && . "$dir/group.conf"

    rm -rf "$build"
    mkdir -p "$build"
    local src name extra libs
    for src in "$dir"/*.c; do
        [ -e "$src" ] || continue
        name=$(basename "$src" .c)
        extra=$(sed -n 's|^// *CFLAGS: *||p' "$src" | head -1)
        libs=$(sed -n 's|^// *LIBS: *||p' "$src" | head -1)
        # shellcheck disable=SC2086
        if ! gcc -O2 -g -Wall -pthread -I "$here/lib" -I "$VT_SRC" $extra -o "$build/$name" "$src" $libs; then
            echo "compile failed: $g/$name.c"
            return 1
        fi
    done

    if [ "$CLOCK" != none ]; then
        clock_start --mode "$MODE" --rate "$RATE" --start "$START" || return 1
    fi
    local rc=0
    export VT_GROUP_BUILD=$build VT_GROUP=$g
    if [ -f "$dir/run.sh" ]; then
        ( cd "$dir" && timeout -k 5 "$(slack "$TIMEOUT")" bash ./run.sh ) || rc=$?
    else
        local bin
        for bin in "$build"/*; do
            [ -x "$bin" ] || continue
            # timeout(1) itself stays outside the shim: its timer must be a real one (the library virtualises
            # kernel timers)
            timeout -k 5 "$(slack "$TIMEOUT")" env LD_PRELOAD="$VT_SHIM" "$bin" || { rc=$?; echo "FAIL $g/$(basename "$bin") (exit $rc)"; }
        done
    fi
    if [ "$rc" != 0 ] && [ -s "$VT_CLOCK_OUT" ]; then
        echo "--- clock output ---"; tail -20 "$VT_CLOCK_OUT"
    fi
    clock_stop
    return "$rc"
}

echo "libvtime tests: clock=$CLOCK_IMPL arch=$(uname -m) slack=$RGYM_TEST_SLACK p2b=$VT_P2B glibc=$(getconf GNU_LIBC_VERSION 2>/dev/null | cut -d' ' -f2)"
failed=()
for g in "${groups[@]}"; do
    echo "== group $g"
    t0=$(date +%s.%N)
    if run_group "$g"; then res=ok; else res=FAIL; failed+=("$g"); fi
    echo "== group $g: $res ($(awk -v a="$t0" -v b="$(date +%s.%N)" 'BEGIN { printf "%.1f", b - a }') s)"
done
clock_stop

if [ ${#failed[@]} -gt 0 ]; then
    echo "FAILED groups: ${failed[*]}"
    exit 1
fi
echo "all ${#groups[@]} groups passed"
