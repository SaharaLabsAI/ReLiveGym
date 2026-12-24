#!/bin/sh
# measure.sh <label> <stats-file> <command...>
#
# Runs <command...>, and appends one block to <stats-file> with the wall time
# and the memory high-water marks observed while it ran. Used only inside the
# Codex build stage (images/agent/codex.Dockerfile); it never touches the
# Codex source or the produced binary.
#
# Memory is sampled every 2 s from two places, because a BuildKit RUN step may
# or may not see its own cgroup:
#   - /sys/fs/cgroup/memory.current and the "anon" line of memory.stat
#     (this step only; "current" includes page cache, "anon" does not);
#   - /proc/meminfo MemTotal - MemAvailable (the whole Docker VM, so it also
#     counts whatever else is running in the VM at the time).
# The exit status is the command's exit status.
set -u
label="$1"; stats="$2"; shift 2

cg=/sys/fs/cgroup
samples="$(mktemp)"
(
  while :; do
    cur=0; anon=0; used=0
    [ -r "$cg/memory.current" ] && cur="$(cat "$cg/memory.current" 2>/dev/null || echo 0)"
    [ -r "$cg/memory.stat" ] && anon="$(awk '$1=="anon"{print $2}' "$cg/memory.stat" 2>/dev/null || echo 0)"
    used="$(awk '/^MemTotal:/{t=$2} /^MemAvailable:/{a=$2} END{print (t-a)*1024}' /proc/meminfo 2>/dev/null || echo 0)"
    echo "${cur:-0} ${anon:-0} ${used:-0}" >> "$samples"
    sleep 2
  done
) &
sampler=$!

start="$(date +%s)"
"$@"
status=$?
end="$(date +%s)"

kill "$sampler" 2>/dev/null
wait "$sampler" 2>/dev/null

peak="n/a"
[ -r "$cg/memory.peak" ] && peak="$(cat "$cg/memory.peak" 2>/dev/null || echo n/a)"
mkdir -p "$(dirname "$stats")"
awk -v label="$label" -v wall="$((end - start))" -v status="$status" -v peak="$peak" '
  { if ($1 > c) c = $1; if ($2 > a) a = $2; if ($3 > u) u = $3 }
  END {
    printf "[%s]\n", label
    printf "exit_status = %d\n", status
    printf "wall_seconds = %d\n", wall
    printf "samples = %d\n", NR
    printf "cgroup_memory_current_max_mib = %.0f\n", c / 1048576
    printf "cgroup_anon_max_mib = %.0f\n", a / 1048576
    printf "cgroup_memory_peak_bytes = %s\n", peak
    printf "vm_used_max_mib = %.0f\n", u / 1048576
    printf "\n"
  }' "$samples" >> "$stats"
rm -f "$samples"
exit "$status"
