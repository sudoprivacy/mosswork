#!/usr/bin/env bash
set -euo pipefail
base=$(dirname -- "$(realpath -- "$0")")
if [[ $# == 0 || ( $# == 2 && $1 == --install-dir ) ]]; then
  root=${2:-$base}
  if [[ -L $root || -L $root/config || -L $root/config/site.env ||
        ( -e $root/config/site.env && ! -f $root/config/site.env ) ]]; then
    echo '请使用普通文件 config/site.env，安装目录和配置路径不能使用软链接。' >&2
    exit 1
  fi
  if [[ ! -e $root/config/site.env ]]; then
    if [[ -e $root/installed.json || -e $root/.site-dir || -e $root/.active-version ||
          -L $base/config || -L $base/config/site.env.template || ! -f $base/config/site.env.template ]]; then
      echo '请恢复原站点 config/site.env，新站请使用完整的离线包。' >&2
      exit 1
    fi
    mkdir -p -- "$root/config"
    install -m 0600 "$base/config/site.env.template" "$root/config/site.env"
  fi
  echo '本机配置已保留。请编辑 config/site.env 后执行 sudo ./start.sh'
  exit
fi
exec "$base/deploy.sh" init "$@"
