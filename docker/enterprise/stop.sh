#!/usr/bin/env bash
set -euo pipefail

case "$0" in
  */*) script_dir=${0%/*} ;;
  *) script_dir=. ;;
esac
script_dir=$(CDPATH='' cd -- "$script_dir" && pwd)
compose_dir=$script_dir
if [ -f "$script_dir/current/compose.release.yml" ]; then
  compose_dir=$(CDPATH='' cd -P -- "$script_dir/current" && pwd -P)
fi
env_file=$script_dir/.env
[ -f "$env_file" ] || env_file=$script_dir/deployment.env
[ -f "$env_file" ] || { echo "Missing environment file: $env_file" >&2; exit 1; }
set -a
# shellcheck disable=SC1090
. "$env_file"
set +a
compose=(docker compose --project-name "${MOSSWORK_PROJECT_NAME:-moss-server}"
  --env-file "$env_file" --file "$compose_dir/compose.release.yml")
if [ -f "$compose_dir/.monitoring-enabled" ]; then
  compose+=(--file "$compose_dir/compose.monitoring.yml" --file "$compose_dir/compose.monitoring-release.yml")
fi
exec "${compose[@]}" down "$@"
