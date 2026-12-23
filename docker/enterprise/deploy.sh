#!/usr/bin/env bash
set -euo pipefail
umask 077

usage() {
  cat >&2 <<'USAGE'
Usage: deploy.sh --version vX.Y.Z [--install-dir PATH] [--bind IPV4]
                 [--port PORT] [--socket PATH] [--upgrade]
USAGE
  exit 2
}

version=
install_dir=/opt/moss-server
socket=
bind=
port=
upgrade=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    --version) [ "$#" -ge 2 ] || usage; version=$2; shift 2 ;;
    --install-dir) [ "$#" -ge 2 ] || usage; install_dir=$2; shift 2 ;;
    --socket) [ "$#" -ge 2 ] || usage; socket=$2; shift 2 ;;
    --bind) [ "$#" -ge 2 ] || usage; bind=$2; shift 2 ;;
    --port) [ "$#" -ge 2 ] || usage; port=$2; shift 2 ;;
    --upgrade) upgrade=1; shift ;;
    --with-monitoring) shift ;; # Compatibility with existing install commands.
    --help|-h) usage ;;
    *) echo "Unknown option: $1" >&2; usage ;;
  esac
done
if [[ ! "$version" =~ ^v[0-9]+\.[0-9]+\.[0-9]+[A-Za-z0-9._-]*$ ]]; then
  echo 'Use a release tag such as v0.0.7' >&2
  exit 1
fi

case "$0" in
  */*) source_dir=${0%/*} ;;
  *) source_dir=. ;;
esac
source_dir=$(CDPATH='' cd -- "$source_dir" && pwd)
mkdir -p "$install_dir"
install_dir=$(CDPATH='' cd -- "$install_dir" && pwd)
config=$install_dir/.env
# Keep the private configuration of installations made before the shell installer.
if [ ! -f "$config" ] && [ -f "$install_dir/deployment.env" ]; then
  cp "$install_dir/deployment.env" "$config"
fi
if [ ! -f "$config" ] && [ -f "$source_dir/.env" ]; then
  cp "$source_dir/.env" "$config"
fi
if [ -f "$config" ]; then
  set -a
  # shellcheck disable=SC1090
  . "$config"
  set +a
fi

bind=${bind:-${MOSSWORK_BIND_ADDRESS:-0.0.0.0}}
port=${port:-${MOSSWORK_PORT:-8088}}
socket=${socket:-${MOSSWORK_DOCKER_SOCKET:-/var/run/docker.sock}}
case "$port" in *[!0-9]*|'') echo '--port must be numeric' >&2; exit 1 ;; esac
if [ "$port" -lt 1 ] || [ "$port" -gt 65535 ]; then
  echo '--port out of range' >&2; exit 1
fi
if [[ ! "$bind" =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]]; then
  echo '--bind requires an IPv4 address' >&2; exit 1
fi
IFS=. read -r ip1 ip2 ip3 ip4 <<< "$bind"
for octet in "$ip1" "$ip2" "$ip3" "$ip4"; do
  [ "$((10#$octet))" -le 255 ] || { echo '--bind requires an IPv4 address' >&2; exit 1; }
done
command -v docker >/dev/null 2>&1 || { echo 'docker is required' >&2; exit 1; }
docker info >/dev/null
docker compose version >/dev/null

fresh=0
image_suffix=""
if [[ -f "$source_dir/BUILD_BRAND" ]]; then
  [[ "$(cat "$source_dir/BUILD_BRAND")" == shubao ]] || { echo "Invalid deployment brand" >&2; exit 1; }
  image_suffix="-shubao"
fi
image="moss-server:${version#v}$image_suffix"
im_image="moss-server-im:${version#v}"
runtime_config=$install_dir/.deployment-runtime.env
trap 'rm -f "$runtime_config" "$runtime_config.next"' EXIT
if [ -z "${MOSSWORK_PG_BOOTSTRAP_PASSWORD:-}" ]; then
  [ "$upgrade" -eq 0 ] || { echo '--upgrade requires an existing installation' >&2; exit 1; }
  fresh=1
  data=${MOSSWORK_DATA_ROOT:-"$install_dir/data"}
  # A relative data directory always belongs to this deployment directory.
  case "$data" in /*) ;; *) data=$install_dir/$data ;; esac
  bash "$source_dir/prepare.sh" --data "$data" --env "$runtime_config" --socket "$socket"
else
  if [ "${MOSSWORK_APP_IMAGE:-}" != "$image" ] && [ "$upgrade" -eq 0 ]; then
    echo 'Existing deployment found; use --upgrade after taking a backup.' >&2
    exit 1
  fi
  cp "$config" "$runtime_config"
fi
chmod 600 "$runtime_config"

set_env() {
  local key=$1 value=$2 file=$3 line found=0
  local next_file="$file.next"
  : > "$next_file"
  chmod 600 "$next_file"
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in
      "$key"=*) printf '%s=%s\n' "$key" "$value" >> "$next_file"; found=1 ;;
      *) printf '%s\n' "$line" >> "$next_file" ;;
    esac
  done < "$file"
  [ "$found" -eq 1 ] || printf '%s=%s\n' "$key" "$value" >> "$next_file"
  mv "$next_file" "$file"
}
# Persist newly introduced keys before starting any container that may encrypt data.
# Existing installations retain each populated value, including after a failed upgrade.
if [ "$fresh" -eq 0 ]; then
  for key in MOSSWORK_ENTERPRISE_SESSION_SECRET MOSSWORK_ENTERPRISE_OAUTH_SECRET MOSSWORK_ENTERPRISE_RUNTIME_SECRET; do
    if [ -z "${!key:-}" ]; then
      value=$(od -An -N32 -tx1 /dev/urandom | tr -d '[:space:]')
      set_env "$key" "$value" "$config"
      set_env "$key" "$value" "$runtime_config"
    fi
  done
else
  # A private listen IP is usable as the browser host for both services.
  # Wildcard and public binds need an explicitly configured browser origin.
  if [ -z "${MOSSWORK_ENTERPRISE_LAN_HOST:-}" ] && [[ ${MOSSWORK_COMPANY_URL:-} != https://* ]]; then
    case "$((10#$ip1)).$((10#$ip2))" in
      10.*|172.1[6-9]|172.2[0-9]|172.3[01]|192.168)
        MOSSWORK_ENTERPRISE_LAN_HOST=$bind
        ;;
    esac
  fi
  # Retain the operator's public origins and port from the release template.
  for key in MOSSWORK_ENTERPRISE_ORIGIN MOSSWORK_ENTERPRISE_PORT MOSSWORK_ENTERPRISE_PUBLIC_PORT MOSSWORK_ENTERPRISE_CALLBACK MOSSWORK_ENTERPRISE_LAN_HOST; do
    if [ -n "${!key:-}" ]; then
      [[ "${!key}" =~ ^[a-zA-Z0-9.:/_-]+$ ]] || { echo "Invalid value for $key" >&2; exit 1; }
      set_env "$key" "${!key}" "$runtime_config"
    fi
  done
fi
set_env MOSSWORK_ENTERPRISE_IMAGE "moss-enterprise:${version#v}$image_suffix" "$runtime_config"
set_env MOSSWORK_RELEASE_TAG "$version" "$runtime_config"
set_env MOSSWORK_APP_IMAGE "$image" "$runtime_config"
set_env MOSSWORK_IM_IMAGE "$im_image" "$runtime_config"
set_env MOSSWORK_BIND_ADDRESS "$bind" "$runtime_config"
set_env MOSSWORK_PORT "$port" "$runtime_config"
# Interrupted first installs retain their generated passwords and keys.
if [ "$fresh" -eq 1 ]; then
  cp "$runtime_config" "$config"
  chmod 600 "$config"
fi
set -a
# shellcheck disable=SC1090
. "$runtime_config"
set +a

# Versioned filenames allow old and new servers to read their own installers
# throughout an upgrade. Stage each copy before exposing it to readers.
client_source=$source_dir/desktop-clients
client_target=$MOSSWORK_DATA_ROOT/desktop-clients
mkdir -p "$client_target"
chmod 755 "$client_target"
client_version=${version#v}
client_files=("mosswork-company-windows-amd64-$client_version.exe" "mosswork-company-macos-arm64-$client_version.dmg")
for name in "${client_files[@]}"; do
  if [[ -f "$client_source/$name.brand.json" || -n "$image_suffix" ]]; then
    client_files+=("$name.brand.json")
  fi
done
feed="desktop-update-$client_version.json"
if [ -e "$client_source/$feed" ] || [ -e "$client_target/$feed" ]; then
  client_files+=("mosswork-company-windows-amd64-$client_version-update.exe"
    "mosswork-company-macos-arm64-$client_version-update.zip" "$feed")
fi
for installer in "${client_files[@]}"; do
  if [ -s "$client_source/$installer" ]; then
    staged=$(mktemp "$client_target/.installer.XXXXXX")
    if ! install -m 644 "$client_source/$installer" "$staged" || ! mv -f "$staged" "$client_target/$installer"; then
      rm -f "$staged"
      exit 1
    fi
    if [[ -z "$image_suffix" && "$installer" =~ \.(exe|dmg)$ && ! -f "$client_source/$installer.brand.json" ]]; then
      rm -f "$client_target/$installer.brand.json"
    fi
  elif [ ! -s "$client_target/$installer" ]; then
    echo "Missing matching client installer: $client_source/$installer" >&2
    exit 1
  fi
done

release_dir=$install_dir/releases/$version
mkdir -p "$release_dir"
for file in compose.release.yml init-databases.sh prepare.sh deploy.sh start.sh stop.sh; do
  if [ "$source_dir/$file" != "$release_dir/$file" ]; then
    cp "$source_dir/$file" "$release_dir/$file"
  fi
done
monitoring_files=(compose.monitoring.yml compose.monitoring-release.yml
  monitoring/prometheus.yml monitoring/start-prometheus.sh)
mkdir -p "$release_dir/monitoring"
for file in "${monitoring_files[@]}"; do
  [ -f "$source_dir/$file" ] || { echo "Missing monitoring deployment file: $file" >&2; exit 1; }
  if [ "$source_dir/$file" != "$release_dir/$file" ]; then
    cp "$source_dir/$file" "$release_dir/$file"
  fi
done
if [[ -n "$image_suffix" ]]; then
  printf '%s\n' shubao > "$release_dir/BUILD_BRAND"
else
  rm -f "$release_dir/BUILD_BRAND"
fi
chmod 755 "$release_dir"/*.sh "$release_dir"/monitoring/*.sh
compose=(docker compose --project-name "${MOSSWORK_PROJECT_NAME:-moss-server}" --env-file "$runtime_config"
  -f "$release_dir/compose.release.yml" -f "$release_dir/compose.monitoring.yml"
  -f "$release_dir/compose.monitoring-release.yml")
"${compose[@]}" config --quiet
images=$("${compose[@]}" config --images)
while IFS= read -r image_name; do
  [ -n "$image_name" ] || continue
  docker image inspect "$image_name" >/dev/null || {
    echo "Docker image is not loaded: $image_name" >&2; exit 1
  }
done <<< "$images"

if [ "$upgrade" -eq 1 ]; then
  "${compose[@]}" stop enterprise moss-server communication
fi
"${compose[@]}" up -d --no-build --wait --wait-timeout 180 postgres
"${compose[@]}" run --rm -T --no-deps communication --migrate

query() {
  "${compose[@]}" exec -T postgres psql -U mosswork_app -d mosswork -Atc "$1"
}
# Check the database itself: a local marker may be absent after an upgrade or restore.
has_users=$(query "SELECT to_regclass('public.users') IS NOT NULL")
if [ "$has_users" != t ] || [ "$(query 'SELECT count(*) FROM users')" = 0 ]; then
  credentials=$install_dir/initial-admin.json
  if [ -f "$credentials" ]; then
    admin_username=$(sed -n 's/.*"username"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$credentials")
    admin_password=$(sed -n 's/.*"password"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$credentials")
  else
    admin_username='admin'
    admin_password="$(od -An -N24 -tx1 /dev/urandom | tr -d '[:space:]')aA1!"
    printf '{"username":"%s","password":"%s"}\n' "$admin_username" "$admin_password" > "$credentials"
  fi
  if [ -z "$admin_username" ] || [ -z "$admin_password" ]; then
    echo 'Initial admin credentials are incomplete' >&2; exit 1
  fi
  chmod 600 "$credentials"
  export MOSSWORK_ADMIN_USERNAME="$admin_username" MOSSWORK_ADMIN_PASSWORD="$admin_password"
  "${compose[@]}" run --rm -T --no-deps -e MOSSWORK_ADMIN_USERNAME -e MOSSWORK_ADMIN_PASSWORD \
    moss-server moss-server init --yes
fi
"${compose[@]}" up -d --no-build --wait --wait-timeout 1200
cp "$runtime_config" "$config"
chmod 600 "$config"

# Relative links keep a copied installation self-contained.
if [ -e "$install_dir/current" ] && [ ! -L "$install_dir/current" ]; then
  echo 'current must be a symlink' >&2; exit 1
fi
touch "$release_dir/.monitoring-enabled"
ln -sfn "releases/$version" "$install_dir/current"
for file in compose.release.yml init-databases.sh prepare.sh deploy.sh start.sh stop.sh; do
  cp "$release_dir/$file" "$install_dir/$file"
done
mkdir -p "$install_dir/monitoring"
for file in "${monitoring_files[@]}"; do
  cp "$release_dir/$file" "$install_dir/$file"
done
if [[ -n "$image_suffix" ]]; then
  cp "$release_dir/BUILD_BRAND" "$install_dir/BUILD_BRAND"
else
  rm -f "$install_dir/BUILD_BRAND"
fi
chmod 755 "$install_dir"/*.sh "$install_dir"/monitoring/*.sh
ln -sfn compose.release.yml "$install_dir/docker-compose.yml"
# Existing operational commands can continue using deployment.env.
if [ ! -L "$install_dir/deployment.env" ] && [ -f "$install_dir/deployment.env" ]; then
  mv "$install_dir/deployment.env" "$install_dir/deployment.env.previous"
fi
ln -sfn .env "$install_dir/deployment.env"
echo "moss-server $version ready on $bind:$port"
echo "Configuration: $config"
if [ -f "$install_dir/initial-admin.json" ]; then
  echo "Initial credentials: $install_dir/initial-admin.json"
fi
