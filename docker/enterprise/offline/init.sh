#!/usr/bin/env bash
set -euo pipefail
base=$(dirname -- "$(realpath -- "$0")")
if [[ -f $base/config/site.env.template && ( $# == 0 || ( $# == 2 && $1 == --install-dir ) ) ]]; then
  root=${2:-$base}
  if [[ ! -e $root/config/site.env && ! -L $root/config/site.env ]]; then
    mkdir -p -- "$root/config"
    install -m 0600 "$base/config/site.env.template" "$root/config/site.env"
  fi
  echo '本机配置已保留。请编辑 config/site.env 后执行 sudo ./start.sh'
  exit
fi
exec "$base/deploy.sh" init "$@"
