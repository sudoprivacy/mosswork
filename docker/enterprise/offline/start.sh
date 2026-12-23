#!/usr/bin/env bash
set -euo pipefail
base=$(dirname -- "$(realpath -- "$0")")
source "$base/lifecycle.sh"
for arg in "$@"; do
  if [[ $arg == --help || $arg == -h ]]; then
    source "$base/usage.sh"; offline_help start; exit
  fi
done
prefix=$base
args=("$@")
for ((i=0; i<${#args[@]}; i++)); do
  if [[ ${args[i]} == --install-dir ]]; then prefix=${args[i+1]:?缺少安装目录}; fi
done
if [[ ! -L $prefix/current && ! -f $prefix/.site-dir ]] &&
   { [[ -f $prefix/secrets/local.json || -e $prefix/.installed ]] ||
     [[ -f $prefix/config/site.env.template && ! -e $prefix/.env && ! -e $prefix/installed.json ]] ||
     grep -qsx 'LOCAL_CONFIG=1' "$prefix/.env"; }; then
  site=$prefix
  source "$base/local_start.sh"
  require_installed_version
  exec "$base/deploy.sh" local-start --install-dir "$prefix" "$@"
fi
lifecycle_main start "$@"
