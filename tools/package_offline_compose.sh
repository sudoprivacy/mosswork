#!/usr/bin/env bash
set -euo pipefail
[[ $# == 5 ]] || { echo 'Usage: package_offline_compose.sh TAG COMMIT SOURCE_SHA256 IMAGE_CACHE OUTPUT_DIR' >&2; exit 2; }
version=$1 revision=$2 digest=$3
[[ $version =~ ^v[0-9A-Za-z._-]+$ && $revision =~ ^[0-9a-f]{40}$ && $digest =~ ^[0-9a-f]{64}$ ]] || {
  echo 'Expected a release tag, a full Git commit and a source archive SHA-256' >&2
  exit 2
}
cache=$(cd -- "$4" && pwd -P)
mkdir -p -- "$5"
output=$(cd -- "$5" && pwd -P)
source_dir=$(cd -- "$(dirname -- "$0")/../docker/enterprise" && pwd -P)
name=moss-server-$version-linux-amd64
scratch=$(mktemp -d "$output/.pack.XXXXXX")
trap 'rm -rf -- "$scratch"' EXIT
dest=$scratch/$name
mkdir -p "$dest"/{images,compose,config}
cp "$source_dir/offline/"{deploy.sh,init.sh,README-运维.md,架构说明.md} "$dest/"
cp "$source_dir/offline/config/site.env.example" "$dest/config/"
cp "$source_dir/offline/"*.py "$source_dir/init-databases.sh" "$dest/compose/"
chmod 755 "$dest/"*.sh "$dest/compose/init-databases.sh"
printf '%s\n' "$version" > "$dest/VERSION"
cp "$cache/images.tsv" "$dest/"
# Only these four input links are staged. Dereference them when writing the tar,
# including when the image cache and output live on different filesystems.
for role in app im pg edge; do
  ln -s "$cache/$role.tar.gz" "$dest/images/$role.tar.gz"
done

python3 - "$dest" "$version" "$revision" "$digest" <<'PY'
import gzip
import hashlib
import json
from pathlib import Path
import re
import shutil
import sys
import tarfile

root = Path(sys.argv[1])
version, revision, digest = sys.argv[2:]
roles = {"app", "im", "pg", "edge"}
images = {}
for line in (root / "images.tsv").read_text().splitlines():
    fields = line.split()
    if len(fields) != 3:
        sys.exit("Invalid images.tsv row")
    role, ref, identity = fields
    if role not in roles or role in images or not re.fullmatch(r"sha256:[0-9a-f]{64}", identity):
        sys.exit(f"Invalid role or image ID in images.tsv: {role}")
    images[role] = {"ref": ref, "id": identity}
if images.keys() != roles:
    sys.exit("Expected app, im, pg and edge in images.tsv")

# Allow for tar headers and gzip overhead on already compressed images.
payload_bytes = sum(path.stat().st_size for path in root.rglob("*") if path.is_file())
required = payload_bytes + payload_bytes // 100 + 1024**2
free = shutil.disk_usage(root).free
if free < required:
    sys.exit(f"Insufficient space in {root.parent.parent}: need {required} bytes, available {free}")

for role, image in images.items():
    archive = root / "images" / f"{role}.tar.gz"
    config_id = image["id"].split(":", 1)[1]
    config_names = {f"{config_id}.json", f"blobs/sha256/{config_id}"}
    metadata = {}
    members = set()
    try:
        with gzip.open(archive, "rb") as stream:
            with tarfile.open(fileobj=stream, mode="r|") as saved:
                for member in saved:
                    path = member.name[2:] if member.name.startswith("./") else member.name
                    if member.isfile():
                        members.add(path)
                        if path == "manifest.json" or path in config_names:
                            metadata[path] = saved.extractfile(member).read()
            while stream.read(1024**2):  # Consume the gzip trailer and validate its CRC.
                pass
        entry, = json.loads(metadata["manifest.json"])
        config_name = entry["Config"]
        config = metadata[config_name]
        platform = json.loads(config)
        if (config_name not in config_names or hashlib.sha256(config).hexdigest() != config_id
                or entry["RepoTags"] != [image["ref"]] or not set(entry["Layers"]) <= members
                or (platform["os"], platform["architecture"]) != ("linux", "amd64")):
            raise ValueError("tag, image ID, layers or platform mismatch")
    except (OSError, EOFError, ValueError, KeyError, TypeError, tarfile.TarError) as exc:
        sys.exit(f"Invalid docker save archive for {role} ({archive.name}): {exc}")

manifest = dict(version=version, revision=revision, source_sha256=digest,
                platform="linux/amd64", images=images)
(root / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
PY
(cd "$dest" && find -L . -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum) > "$scratch/SHA256SUMS"
mv "$scratch/SHA256SUMS" "$dest/"
archive=$name.tar.gz
COPYFILE_DISABLE=1 tar -C "$scratch" -chf - "$name" | gzip -1 > "$scratch/$archive"
(cd "$scratch" && sha256sum "$archive" > "$archive.sha256")
mv -f "$scratch/$archive" "$output/$archive"
mv -f "$scratch/$archive.sha256" "$output/$archive.sha256"
