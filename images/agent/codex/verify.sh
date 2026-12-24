#!/bin/sh
# verify.sh [image] — checks the glibc Codex build image without network.
#
#   images/agent/codex/verify.sh                       # rgym-codex-glibc:0.160.0
#   images/agent/codex/verify.sh rgym-codex-glibc:0.160.0
#
# Prints: BUILD_INFO and build stats, `file`/`ldd` for each binary, the
# imported libc symbols the time shim cares about (present / absent), and
# `codex --version`. `nm` needs binutils, which the runtime image does not
# carry, so the symbol check runs in the Dockerfile's throw-away `inspect`
# stage (served from the build cache; removed again at the end).
set -eu
IMG="${1:-rgym-codex-glibc:0.160.0}"
HERE="$(cd "$(dirname "$0")" && pwd)"
CTX="$(cd "$HERE/../../.." && pwd)"
INSPECT="rgym-codex-inspect:verify-$$"
WITH_HOST=0
docker run --rm --network none "$IMG" test -x /out/codex-code-mode-host && WITH_HOST=1

SYMS="clock_gettime gettimeofday time nanosleep clock_nanosleep usleep sleep \
epoll_wait epoll_pwait epoll_pwait2 poll ppoll select pselect syscall \
pthread_cond_timedwait pthread_cond_clockwait sem_timedwait sem_clockwait \
timerfd_create timerfd_settime timer_settime alarm setitimer \
statx stat fstat lstat fstatat stat64 fstat64 fstatat64 newfstatat \
futimens utimensat clock_getres"

echo "== image: $IMG (code-mode-host: $WITH_HOST)"
docker run --rm --network none "$IMG" sh -c '
  cat /out/BUILD_INFO; echo; cat /out/build-stats.txt; ls -l /out
  for b in /out/codex /out/codex-code-mode-host; do
    [ -x "$b" ] || continue
    echo "== ldd $b"; ldd "$b"
  done
  echo "== codex --version"; /out/codex --version
  if [ -x /out/codex-code-mode-host ]; then
    echo "== codex-code-mode-host --help"; /out/codex-code-mode-host --help 2>&1 | head -n 20
  fi'

docker build -q -f "$CTX/images/agent/codex.Dockerfile" --target inspect \
  --build-arg WITH_CODE_MODE_HOST="$WITH_HOST" -t "$INSPECT" "$CTX" >/dev/null
trap 'docker rmi -f "$INSPECT" >/dev/null 2>&1 || true' EXIT
docker run --rm --network none -e SYMS="$SYMS" "$INSPECT" sh -c '
  for b in /out/codex /out/codex-code-mode-host; do
    [ -x "$b" ] || continue
    echo "== file $b"; file "$b"
    nm -D --undefined-only "$b" | awk "{print \$NF}" | sed "s/@.*//" | sort -u > /tmp/undef
    echo "== $b: $(wc -l < /tmp/undef) undefined dynamic symbols; NEEDED:"
    readelf -d "$b" | grep NEEDED
    echo "== $b: shim-relevant imports"
    for s in $SYMS; do
      if grep -q -x "$s" /tmp/undef; then echo "  present  $s"; else echo "  absent   $s"; fi
    done
  done'
