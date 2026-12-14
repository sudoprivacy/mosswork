#!/usr/bin/env bash
set -euo pipefail

release_tag="${MOSSWORK_RELEASE_TAG:-@@MOSSWORK_RELEASE_TAG@@}"
offline_dir=
mode=full
arguments=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --version)
      [[ $# -ge 2 ]] || { echo '--version requires a tag' >&2; exit 1; }
      release_tag="$2"; shift 2 ;;
    --service-only|--clients-only)
      [ "$mode" = full ] || { echo 'Choose one component mode.' >&2; exit 1; }
      mode=${1#--}; arguments+=("$1"); shift ;;
    --offline)
      offline_dir=.; shift ;;
    --offline-dir|--local-dir)
      [[ $# -ge 2 && -n "$2" ]] || { echo "$1 requires a directory" >&2; exit 1; }
      offline_dir="$2"; shift 2 ;;
    --help|-h)
      cat <<'USAGE'
Usage: install-moss-server.sh [--version vX.Y.Z] [options]
Requires Linux, Bash, tar, sha256sum and Docker Engine + Compose v2.
Online installation also requires curl.
No Python, Node or package manager is needed on the deployment host.
  --install-dir PATH   Persistent installation root (default: /opt/moss-server)
  --bind ADDRESS       Listen address (new installation: 0.0.0.0)
  --port PORT          Published port (new installation: 8088)
  --socket PATH        Local Docker socket (default: /var/run/docker.sock)
  --upgrade            Upgrade an existing installation; retain data and keys
  --service-only       Deploy services without desktop clients
  --clients-only       Publish clients to an existing installation without restarting services
  --offline            Use release files from the current directory
  --offline-dir PATH    Use release files from PATH; --local-dir is an alias
                        Put the deployment archive and SHA256SUMS.txt there.
                        Include the client update archive when listed in SHA256SUMS.txt.
                        The image archive is optional when images are already loaded.
Initial credentials are stored in <install-dir>/initial-admin.json (mode 0600).
USAGE
      exit 0 ;;
    *) arguments+=("$1"); shift ;;
  esac
done

[[ "$(uname -s)" == Linux && "$(id -u)" == 0 ]] || {
  echo 'Run on the Linux Docker host with sudo bash.' >&2; exit 1;
}
required=(tar sha256sum)
[ "$mode" = clients-only ] || required+=(docker)
for tool in "${required[@]}"; do
  command -v "$tool" >/dev/null || { echo "Missing required tool: $tool" >&2; exit 1; }
done
if [ -z "$offline_dir" ]; then
  command -v curl >/dev/null || { echo 'Missing required tool: curl' >&2; exit 1; }
else
  [ -d "$offline_dir" ] || { echo "Offline directory does not exist: $offline_dir" >&2; exit 1; }
  offline_dir=$(CDPATH='' cd -- "$offline_dir" && pwd)
fi
if [ "$mode" != clients-only ]; then
  docker info >/dev/null
  docker compose version >/dev/null
fi

case "$(uname -m)" in
  x86_64|amd64) image_arch=amd64 ;;
  *) echo 'Only Linux amd64 is supported.' >&2; exit 1 ;;
esac

if [[ "$release_tag" == @* && -n "$offline_dir" ]]; then
  offline_deploy_candidates=("$offline_dir"/moss-server-deploy-v*.tar.gz)
  if [ "${#offline_deploy_candidates[@]}" -eq 1 ] && [ -f "${offline_deploy_candidates[0]}" ]; then
    offline_name=${offline_deploy_candidates[0]##*/}
    release_tag=${offline_name#moss-server-deploy-}
    release_tag=${release_tag%.tar.gz}
  else
    echo 'Offline installation needs --version when the deployment archive is not uniquely named.' >&2
    exit 1
  fi
fi
if [[ "$release_tag" == @* ]]; then
  latest_url="$(curl --fail --silent --show-error --location \
    --write-out '%{url_effective}' --output /dev/null \
    https://github.com/sudoprivacy/mosswork/releases/latest)"
  release_tag="${latest_url##*/}"
fi
[[ "$release_tag" =~ ^v[0-9]+\.[0-9]+\.[0-9]+[A-Za-z0-9._-]*$ ]] || {
  echo 'Invalid release tag' >&2; exit 1;
}

download_dir="$(mktemp -d)"
trap 'rm -rf "$download_dir"' EXIT
asset="moss-server-deploy-${release_tag}.tar.gz"
images="moss-server-images-${release_tag}-linux-${image_arch}.tar.gz"
database_image="moss-server-postgres-${release_tag}-linux-${image_arch}.tar.gz"
client_updates="mosswork-client-updates-${release_tag}.tar.gz"
asset_dir=$download_dir
if [ -n "$offline_dir" ]; then
  asset_dir=$offline_dir
  for name in "$asset" SHA256SUMS.txt; do
    [ -f "$asset_dir/$name" ] || {
      echo "Offline file is missing: $asset_dir/$name" >&2
      exit 1
    }
  done
  if [ "$mode" != clients-only ] && [ ! -f "$asset_dir/$images" ] && [ ! -f "$asset_dir/$images.parts" ]; then
    echo "Offline image archive not found; using already-loaded Docker images: $images" >&2
  fi
else
  base="https://github.com/sudoprivacy/mosswork/releases/download/${release_tag}"
  for name in "$asset" SHA256SUMS.txt; do
    curl --fail --silent --show-error --location --retry 3 "$base/$name" -o "$download_dir/$name"
  done
fi

expected_checksum() {
  awk -v target="$1" '$2 == target || $2 == "*" target {print $1; exit}' \
    "$asset_dir/SHA256SUMS.txt"
}
verify_checksum() {
  local name=$1 expected actual
  expected=$(expected_checksum "$name")
  actual=$(sha256sum "$asset_dir/$name" | cut -d ' ' -f 1)
  if [ -z "$expected" ] || [ "$expected" != "$actual" ]; then
    echo "Download checksum mismatch: $name" >&2
    exit 1
  fi
}
if [ "$mode" != clients-only ] && [ -z "$offline_dir" ] && [ -z "$(expected_checksum "$images.parts")" ]; then
  curl --fail --silent --show-error --location --retry 3 "$base/$images" -o "$asset_dir/$images"
fi
verify_checksum "$asset"
if [ "$mode" != service-only ] && { [ "$mode" = clients-only ] || [ -n "$(expected_checksum "$client_updates")" ]; }; then
  if [ -z "$offline_dir" ]; then
    curl --fail --silent --show-error --location --retry 3 "$base/$client_updates" \
      -o "$download_dir/$client_updates"
  elif [ ! -f "$asset_dir/$client_updates" ]; then
    echo "Offline file is missing: $asset_dir/$client_updates" >&2
    exit 1
  fi
fi
if [ "$mode" != service-only ] && [ -f "$asset_dir/$client_updates" ]; then
  verify_checksum "$client_updates"
fi
tar -xzf "$asset_dir/$asset" -C "$download_dir"
if [ -n "$(expected_checksum CLIENT-SHA256.txt)" ]; then
  verify_checksum CLIENT-SHA256.txt
  export MOSSWORK_INSTALL_CLIENT_CHECKSUMS="$asset_dir/CLIENT-SHA256.txt"
else
  unset MOSSWORK_INSTALL_CLIENT_CHECKSUMS
fi
if [ "$mode" = clients-only ]; then
  tar -xzf "$asset_dir/$client_updates" -C "$download_dir"
  bash "$download_dir/moss-server/deploy.sh" --version "$release_tag" "${arguments[@]}"
  exit
fi
if [ -n "$(expected_checksum "$images.parts")" ] && { [ -z "$offline_dir" ] || compgen -G "$asset_dir/$images.part*" >/dev/null; }; then
  if [ -z "$offline_dir" ]; then
    curl --fail --silent --show-error --location --retry 3 "$base/$images.parts" -o "$asset_dir/$images.parts"
  fi
  verify_checksum "$images.parts"
  read -r count < "$asset_dir/$images.parts"
  [[ "$count" =~ ^[1-9][0-9]{0,2}$ ]] || { echo 'Invalid image part count' >&2; exit 1; }
  for ((index=0; index<count; index++)); do
    printf -v part '%s.part%03d' "$images" "$index"
    if [ -z "$offline_dir" ]; then
      curl --fail --silent --show-error --location --retry 3 "$base/$part" -o "$asset_dir/$part"
    fi
    verify_checksum "$part"
    cat "$asset_dir/$part" >> "$download_dir/joined-images.tar.gz"
  done
elif [ -f "$asset_dir/$images" ]; then
  verify_checksum "$images"
fi
if [ -n "$(expected_checksum "$database_image")" ]; then
  if [ -z "$offline_dir" ]; then
    curl --fail --silent --show-error --location --retry 3 "$base/$database_image" -o "$asset_dir/$database_image"
  fi
fi
if [ -f "$asset_dir/$database_image" ]; then
  verify_checksum "$database_image"
fi
if [ -n "$(expected_checksum IMAGE-IDS.txt)" ]; then
  verify_checksum IMAGE-IDS.txt
  while read -r ref expected; do
    if [[ "$ref" == postgres:* ]]; then
      [ ! -f "$asset_dir/$database_image" ] || continue
    elif [ -f "$download_dir/joined-images.tar.gz" ] || [ -f "$asset_dir/$images" ]; then
      continue
    fi
    actual=$(docker image inspect --format '{{.Id}}' "$ref" 2>/dev/null || true)
    [ "$actual" = "$expected" ] || { echo "Missing or mismatched Docker image: $ref ($expected)" >&2; exit 1; }
  done < "$asset_dir/IMAGE-IDS.txt"
fi
if [ -f "$asset_dir/$database_image" ]; then
  docker image load --input "$asset_dir/$database_image"
fi
if [ -f "$download_dir/joined-images.tar.gz" ]; then
  docker image load --input "$download_dir/joined-images.tar.gz"
elif [ -f "$asset_dir/$images" ]; then
  docker image load --input "$asset_dir/$images"
fi
if [ -n "$(expected_checksum IMAGE-IDS.txt)" ]; then
  verify_checksum IMAGE-IDS.txt
  while read -r ref expected; do
    actual=$(docker image inspect --format '{{.Id}}' "$ref" 2>/dev/null || true)
    [ "$actual" = "$expected" ] || { echo "Missing or mismatched Docker image: $ref ($expected)" >&2; exit 1; }
  done < "$asset_dir/IMAGE-IDS.txt"
fi
if [ "$mode" != service-only ] && [ -f "$asset_dir/$client_updates" ]; then
  tar -xzf "$asset_dir/$client_updates" -C "$download_dir"
fi
bash "$download_dir/moss-server/deploy.sh" --version "$release_tag" "${arguments[@]+"${arguments[@]}"}"
