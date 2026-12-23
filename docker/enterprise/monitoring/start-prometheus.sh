#!/bin/sh
set -eu
set -o pipefail

credential=/home/monitoring_token
if [ ! -s "$credential" ]; then
  umask 077
  temporary=$(mktemp /home/.monitoring_token.XXXXXX)
  trap 'rm -f "$temporary"' EXIT
  od -An -N32 -tx1 /dev/urandom | tr -d '[:space:]' > "$temporary"
  test "$(wc -c < "$temporary")" -eq 64
  chmod 0444 "$temporary"
  ln "$temporary" "$credential" 2>/dev/null || test -s "$credential"
  rm -f "$temporary"
  trap - EXIT
fi

exec /bin/prometheus "$@"
