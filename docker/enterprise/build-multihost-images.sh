#!/usr/bin/env bash
set -euo pipefail
if [[ $# != 3 || ! $2 =~ ^[0-9a-f]{64}$ ]]; then
  echo 'Usage: bash build-multihost-images.sh SOURCE.tar.gz EXPECTED_SHA256 NEW_DIRECTORY' >&2
  exit 2
fi
source_archive=$1
source_digest=$2
destination=$3
script_dir=$(cd "$(dirname "$0")" && pwd)
umask 077
actual=$(sha256sum < "$source_archive")
[[ ${actual%% *} == "$source_digest" ]] || { echo 'Source archive digest mismatch' >&2; exit 1; }
docker_local=(docker --host unix:///var/run/docker.sock)
unset DOCKER_CONTEXT DOCKER_TLS_VERIFY DOCKER_CERT_PATH
export DOCKER_BUILDKIT=0
args=()
for name in NODE_BUILD_IMAGE PYTHON_BUILD_IMAGE RUNTIME_IMAGE GO_BUILD_IMAGE IM_RUNTIME_IMAGE; do
  ref=${!name:?Set all five local build and runtime image references}
  details=$("${docker_local[@]}" image inspect --format '{{.Os}}/{{.Architecture}} {{.Id}}' "$ref")
  [[ $details == linux/amd64\ sha256:* ]] || { echo "Expected linux/amd64 for $name" >&2; exit 1; }
  args+=(--build-arg "$name=$ref")
done
postgres=postgres:17.11-bookworm
[[ $("${docker_local[@]}" image inspect --format '{{.Os}}/{{.Architecture}}' "$postgres") == linux/amd64 ]]
mkdir -- "$destination"
temporary=$(mktemp -d)
trap 'rm -rf -- "$temporary"' EXIT
tar -xzf "$source_archive" --no-same-owner -C "$temporary"
app="moss-server:src-$source_digest"
im="moss-server-im:src-$source_digest"
for target in server im; do
  tag=$app
  [[ $target == server ]] || tag=$im
  "${docker_local[@]}" build --platform linux/amd64 --pull=false --network=none \
    "${args[@]}" --target "$target" --label "org.mosswork.source-archive-sha256=$source_digest" \
    --tag "$tag" --file - "$temporary" < "$script_dir/Dockerfile.multihost-offline"
done
app_id=$("${docker_local[@]}" image inspect --format '{{.Id}}' "$app")
timezone_result=$("${docker_local[@]}" run --rm -i --pull=never --network=none \
  --user 1000:1000 --entrypoint /app/.venv/bin/python "$app_id" -B - < "$script_dir/verify_image_timezone.py")
printf '%s %s\n' "$app_id" "$timezone_result" | tee "$destination/timezone-check.txt"
"${docker_local[@]}" image save "$app" "$im" "$postgres" | gzip -1 > "$destination/images.tar.gz.partial"
mv "$destination/images.tar.gz.partial" "$destination/images.tar.gz"
(
  cd "$destination"
  sha256sum images.tar.gz > SHA256SUMS
  printf 'MOSSWORK_SOURCE_SHA256=%s\nMOSSWORK_APP_IMAGE=%s\nMOSSWORK_IM_IMAGE=%s\n' "$source_digest" "$app" "$im" > images.env
  "${docker_local[@]}" image inspect --format '{{.Id}} {{json .RepoTags}}' "$app" "$im" "$postgres" > image-ids.txt
)
