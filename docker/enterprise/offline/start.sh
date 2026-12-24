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
if [[ ! -L $prefix/current && ! -f $prefix/.site-dir ]]; then
  source "$base/local_start.sh"
  envfile=$(runtime_env_file "$prefix")
  if grep -qsx 'LOCAL_CONFIG=1' "$envfile" ||
     [[ ! -e $envfile && ( -f $prefix/secrets/local.json || -e $prefix/.installed ||
        ( ! -e $prefix/installed.json && ( -f $prefix/config/site.env.template || -f $prefix/config/site.env ) ) ) ]]; then
    site=$prefix
    require_installed_version
    exec "$base/deploy.sh" local-start --install-dir "$prefix" "$@"
  fi
fi
lifecycle_main start "$@"
