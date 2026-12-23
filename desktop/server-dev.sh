#!/usr/bin/env bash
# Start the source mosswork server for desktop development.
# This script does not start the Wails client.
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOST="${MOSSWORK_BIND_HOST:-127.0.0.1}"
PORT="${MOSSWORK_PORT:-8088}"
URL="http://${HOST}:${PORT}"
HEALTH="${URL}/api/health"
export MOSSWORK_HOME="${MOSSWORK_HOME:-${HOME}/.mosswork-local-server}"
export MOSSWORK_DATABASE_DRIVER="${MOSSWORK_DATABASE_DRIVER:-sqlite}"
export MOSSWORK_DATABASE_SQLITE_PATH="${MOSSWORK_DATABASE_SQLITE_PATH:-mosswork.db}"
export MOSSWORK_ADMIN_USERNAME="${MOSSWORK_ADMIN_USERNAME:-admin}"
export MOSSWORK_ADMIN_PASSWORD="${MOSSWORK_ADMIN_PASSWORD:-MossworkDev2026!}"

missing=0
for dependency in uv python3 curl; do
  if ! command -v "$dependency" >/dev/null 2>&1; then
    missing=1
    echo "${dependency} is required; see desktop/README.md (Development build)." >&2
  fi
done
if [[ "$missing" -eq 1 ]]; then
  exit 1
fi

if curl -sf -o /dev/null --max-time 1 "$HEALTH"; then
  echo "mosswork already listening at ${URL}; stop it first so this script can own the process." >&2
  exit 1
fi

# Install the locked workspace before starting the source server.
(cd "$REPO" && uv sync --locked)

if [[ ! -f "$MOSSWORK_HOME/mosswork.db" ]]; then
  echo "initializing local SQLite server at ${MOSSWORK_HOME}"
  (cd "$REPO" && uv run --locked mosswork init --yes)
fi

mosswork_pid=""
cleaned=0

cleanup() {
  [[ "$cleaned" -eq 1 ]] && return
  cleaned=1
  trap '' INT TERM
  if [[ -n "$mosswork_pid" ]] && kill -0 "$mosswork_pid" 2>/dev/null; then
    kill -TERM "$mosswork_pid" 2>/dev/null || true
  fi
  if [[ -n "$mosswork_pid" ]]; then
    wait "$mosswork_pid" 2>/dev/null || true
  fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

echo "starting mosswork with Python source reload at ${URL}"
(
  cd "$REPO"
  exec env MOSSWORK_DESKTOP=1 \
    MOSSWORK_BIND_HOST="$HOST" MOSSWORK_PORT="$PORT" \
    MOSSWORK_DEVICE_CHANNEL_ENABLED="${MOSSWORK_DEVICE_CHANNEL_ENABLED:-1}" \
    MOSSWORK_COMPANY_RUNTIME_ENABLED="${MOSSWORK_COMPANY_RUNTIME_ENABLED:-1}" \
    uv run --locked watchfiles --filter python --target-type command \
    "mosswork run" "$REPO/src/octop"
) &
mosswork_pid=$!

for _ in $(seq 1 60); do
  if curl -sf -o /dev/null --max-time 1 "$HEALTH"; then
    echo "mosswork is ready at ${URL}"
    wait "$mosswork_pid"
    exit $?
  fi
  if ! kill -0 "$mosswork_pid" 2>/dev/null; then
    echo "mosswork 进程在就绪前退出了，请查看上方日志。" >&2
    exit 1
  fi
  sleep 0.5
done

echo "mosswork 未在 30 秒内就绪（${URL}）。" >&2
echo "请查看上方 mosswork run 的输出；常见原因：端口被占用、依赖缺失，或服务启动失败。" >&2
exit 1
