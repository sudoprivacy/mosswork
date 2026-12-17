#!/usr/bin/env bash
set -euo pipefail

tag=${1:?expected a version tag}
clients=${2:?expected the client build directory}
output=${3:?expected the deployment asset directory}
installers=("mosswork-company-windows-amd64-${tag#v}.exe" "mosswork-company-macos-arm64-${tag#v}.dmg")
for installer in "${installers[@]}"; do
  [[ -s "$clients/$installer" ]] || { echo "Missing or empty installer: $installer" >&2; exit 1; }
done
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
mkdir -p "$stage/moss-server/desktop-clients"
for installer in "${installers[@]}"; do
  python3 "$(dirname -- "$0")/../src/octop/infra/setup/installer_brand.py" "${MOSSWORK_BUILD_BRAND:-mosswork}" "${tag#v}" "$clients/$installer"
  ln "$clients/$installer" "$stage/moss-server/desktop-clients/$installer" 2>/dev/null ||
    cp "$clients/$installer" "$stage/moss-server/desktop-clients/$installer"
  record="$installer.brand.json"
  if [[ -f "$clients/$record" ]]; then
    cp "$clients/$record" "$stage/moss-server/desktop-clients/$record"
  fi
done
tar -C "$stage" -cf - moss-server/desktop-clients | gzip -1 > "$output/mosswork-client-updates-$tag.tar.gz"
