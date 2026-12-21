#!/usr/bin/env bash
set -euo pipefail
die() { echo "$*" >&2; exit 1; }
usage() { echo 'Usage: bash fetch-bundle.sh --tag TAG [--output DIR] [--from-dir RELEASE_ASSETS]' >&2; exit 2; }
asset_prefix=""
tag='' output=. source_dir=''
while (($#)); do
  (( $# >= 2 )) && [[ -n $2 ]] || usage
  case $1 in
    --tag) tag=$2 ;;
    --output) output=$2 ;;
    --from-dir) source_dir=$(cd -- "$2" && pwd -P) ;;
    *) usage ;;
  esac
  shift 2
done
[[ $tag =~ ^v[0-9A-Za-z._-]+([+]worker[.][0-9a-f]{7,64})?$ ]] || usage
name=moss-server-$tag-linux-amd64.tar.gz
origin=${MOSSWORK_RELEASE_BASE:-https://github.com/sudoprivacy/mosswork/releases/download/$tag}
mkdir -p -- "$output"
cd -- "$output"
[[ ! -d $name && ! -d $name.sha256 ]] || die "Expected regular output files for $name in $PWD"
stage=$(mktemp -d .fetch.XXXXXX)
trap 'rm -rf -- "$stage"' EXIT

free_bytes() {
  local kib
  kib=$(df -Pk . | awk 'END {print $4}')
  [[ $kib =~ ^[0-9]+$ && $kib != 0 ]] || die "Insufficient or unknown disk space in $PWD"
  echo "$((kib * 1024))"
}

# Only a missing optional index selects the single-file release format.
download() {
  local asset=${asset_prefix}$1 target=$2 optional=${3:-false} status rc available bytes
  if [[ -n $source_dir ]]; then
    if [[ $optional == true && ! -e $source_dir/$asset ]]; then return 44; fi
    bytes=$(wc -c < "$source_dir/$asset") || return 1
    available=$(free_bytes) || return 1
    ((available >= bytes)) || die "Insufficient space to copy $asset: need $bytes bytes, available $available"
    cp "$source_dir/$asset" "$target" || return 1
  else
    available=$(free_bytes) || return 1
    if status=$(curl --silent --show-error --fail --location --retry 3 --connect-timeout 15 \
        --max-filesize "$available" --output "$target" --write-out '%{http_code}' "${origin%/}/$asset" 2>"$stage/curl-error"); then
      return 0
    else
      rc=$?
      if [[ $optional == true && $rc == 22 && $status == 404 ]]; then return 44; fi
      if [[ $optional == true && $origin == file://* && $rc == 37 ]]; then return 44; fi
      cat "$stage/curl-error" >&2
      echo "Cannot fetch $asset (curl $rc, HTTP $status)" >&2
      return 1
    fi
  fi
}

matches() {
  local actual
  [[ -f $1 ]] || return 1
  actual=$(sha256sum < "$1") || return 1
  [[ ${actual%% *} == "$2" ]]
}

download "$name.sha256" "$stage/checksum"
whole=''
while read -r digest file extra || [[ -n $digest$file$extra ]]; do
  [[ -z $whole && $digest =~ ^[0-9a-f]{64}$ && $file == "$name" && -z $extra ]] ||
    die "Invalid checksum for $name"
  whole=$digest
done < "$stage/checksum"
[[ -n $whole ]] || die "Empty checksum for $name"
if ! matches "$name" "$whole"; then
  if download "$name.parts.sha256" "$stage/index" true; then
    parts=() digests=() count=0
    while read -r digest file extra || [[ -n $digest$file$extra ]]; do
      printf -v expected '%s.part%03d' "$name" "$count"
      [[ $count -lt 1000 && $digest =~ ^[0-9a-f]{64}$ && $file == "$expected" && -z $extra ]] ||
        die "Invalid part index; expected $expected"
      parts+=("$file")
      digests+=("$digest")
      count=$((count + 1))
    done < "$stage/index"
    ((count > 0)) || die 'Empty part index'

    total=0
    for i in "${!parts[@]}"; do
      file=${parts[i]}
      if [[ -n $source_dir ]]; then
        parts[i]=$source_dir/${asset_prefix}$file
        matches "${parts[i]}" "${digests[i]}" || die "Missing or corrupt part: $file"
      elif ! matches "$file" "${digests[i]}"; then
        download "$file" "$stage/part"
        matches "$stage/part" "${digests[i]}" || die "Corrupt part: $file"
        mv -f "$stage/part" "$file"
      fi
      bytes=$(wc -c < "${parts[i]}")
      total=$((total + bytes))
    done
    available=$(free_bytes)
    ((available >= total)) || die "Insufficient space to assemble $name: need $total bytes, available $available"
    cat "${parts[@]}" > "$stage/archive"
  else
    rc=$?
    ((rc == 44)) || exit "$rc"
    download "$name" "$stage/archive"
  fi
  matches "$stage/archive" "$whole" || die "Whole archive checksum mismatch: $name"
  mv -f "$stage/archive" "$name"
fi
mv -f "$stage/checksum" "$name.sha256"
echo "Verified $PWD/$name"
