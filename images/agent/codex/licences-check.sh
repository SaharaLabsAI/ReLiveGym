#!/bin/sh
# Whether a Codex build image's licence folder holds what rgym adds to it.
#
#   sh licences-check.sh ADDED THIRD_PARTY
#
# ADDED is images/agent/codex/licences-added/; THIRD_PARTY is /usr/share/licenses/codex/third-party/ of the build
# image (rgym-codex-glibc). For each crate or checkout folder under ADDED (crates/<name>-<version>/,
# git/<repository>/<revision>/) that THIRD_PARTY also has, every licence text must be in THIRD_PARTY's folder, and a
# MISSING note must have reached THIRD_PARTY/MISSING. A folder THIRD_PARTY lacks is a crate the build did not fetch,
# which licences.py skips too.
#
# Prints each file of ADDED that is not there, one per line, and exits 1 when there is one: the build image was
# made before that file was added, and rebuilding it from images/agent/codex.Dockerfile adds it (the compile is
# cached). Exits 0 when nothing is lacking.
set -eu
added=$1
third_party=$2
case "$third_party" in /*) ;; *) third_party=$PWD/$third_party ;; esac      # the loop below runs in ADDED
[ -d "$added/crates" ] || [ -d "$added/git" ] || { echo "licences-check: nothing under $added" >&2; exit 2; }
# Each file of ADDED that THIRD_PARTY lacks, one per line
lacking() {
  cd "$added"
  find crates git -type f 2>/dev/null | sort | while IFS= read -r f; do
    case "$f" in
      crates/*/*) unit=$(printf '%s\n' "$f" | cut -d/ -f1-2) ;;
      git/*/*/*) unit=$(printf '%s\n' "$f" | cut -d/ -f1-3) ;;
      *) continue ;;
    esac
    [ -d "$third_party/$unit" ] || continue
    if [ "$f" = "$unit/MISSING" ]; then
      grep -qF "$unit: " "$third_party/MISSING" 2>/dev/null || printf '%s\n' "$f"
    elif [ ! -f "$third_party/$f" ]; then
      printf '%s\n' "$f"
    fi
  done
}
found=$(lacking)
[ -z "$found" ] || { printf '%s\n' "$found"; exit 1; }
