#!/usr/bin/env bash
set -euo pipefail
[[ $# == 5 || $# == 6 ]] || { echo 'Usage: package_offline_compose.sh TAG COMMIT SOURCE_SHA256 IMAGE_CACHE OUTPUT_DIR [CLIENT_DIR (default IMAGE_CACHE/desktop-clients)]' >&2; exit 2; }
version=$1 revision=$2 digest=$3
[[ $version =~ ^v[0-9A-Za-z._-]+([+]worker[.][0-9a-f]{7,64})?$ && $revision =~ ^[0-9a-f]{40}$ && $digest =~ ^[0-9a-f]{64}$ ]] || {
  echo 'Expected a release tag, a full Git commit and a source archive SHA-256' >&2
  exit 2
}
cache=$(cd -- "$4" && pwd -P)
clients=$(cd -- "${6:-$cache/desktop-clients}" && pwd -P)
mkdir -p -- "$5"
output=$(cd -- "$5" && pwd -P)
source_dir=$(cd -- "$(dirname -- "$0")/../docker/enterprise" && pwd -P)
name=moss-server-$version-linux-amd64
scratch=$(mktemp -d "$output/.pack.XXXXXX")
trap 'rm -rf -- "$scratch"' EXIT
dest=$scratch/$name
mkdir -p "$dest"/{images,compose,config,desktop-clients}
for script in "$source_dir/offline/"*.sh; do
  [[ ${script##*/} == init-databases.sh ]] || cp "$script" "$dest/"
done
cp "$source_dir/offline/"{README-运维.md,架构说明.md,旧版签发运维.md} "$dest/"
cp "$source_dir/offline/config/"{site.env.example,customer-pg.json.example} "$dest/config/"
cp "$source_dir/offline/config/site.env.template" "$dest/config/"
mkdir -p "$dest/plugin-catalog/plugins"
for manifest in "$source_dir"/../../src/octop/infra/agents/plugins/bundled/*/plugin.yaml; do
  cp -R "$(dirname -- "$manifest")" "$dest/plugin-catalog/plugins/"
done
find "$dest/plugin-catalog" -type d -name __pycache__ -prune -exec rm -rf -- {} +
cp "$source_dir/offline/"*.py "$source_dir/offline/init-databases.sh" "$dest/compose/"
cp "$source_dir/offline/"{migrate_resources.md,site_backup.md} "$dest/compose/"
CGO_ENABLED=0 GOOS=linux GOARCH=amd64 go build -trimpath -ldflags='-s -w' \
  -o "$dest/compose/image-check" "$source_dir/offline/image_check.go"
chmod 755 "$dest/compose/image-check"
# These public helpers are bind-mounted into containers running as an unprivileged UID.
chmod 644 "$dest/compose/"*.py "$dest/compose/"*.md
chmod 755 "$dest/"*.sh "$dest/compose/init-databases.sh"
for helper in start.sh local_start.sh usage.sh upgrade.sh lifecycle.sh site_upgrade.sh upgrade_files.sh verify.sh \
    compose/{initialize.py,render.py,local_config.py,legacy_config.py,worker_join.py,image-check,site_migration.py,migrate_resources.py,site_backup.py,upgrade_database.py,upgrade_sync.py,upgrade_host.py}; do
  [[ -s "$dest/$helper" ]] || { echo "Missing or empty site upgrade tool: $helper" >&2; exit 1; }
  if [[ $helper == *.sh ]]; then bash -n "$dest/$helper"; fi
done
printf '%s\n' "$version" > "$dest/VERSION"
cp "$cache/images.tsv" "$dest/"
# Stage large inputs by reference even when the cache and output are on different filesystems.
# Build metadata names an independent server directory. The installers retain the product version.
client_version=${version%%+*}
client_version=${client_version#v}
installers=("mosswork-company-macos-arm64-${client_version}.dmg" "mosswork-company-windows-amd64-${client_version}.exe")
checksum_files=("${installers[@]}")
for installer in "${installers[@]}"; do
  [[ -f "$clients/$installer" && -s "$clients/$installer" ]] || { echo "Missing or empty desktop installer: $clients/$installer" >&2; exit 1; }
  python3 "$(dirname -- "$0")/../src/octop/infra/setup/installer_brand.py" "${MOSSWORK_BUILD_BRAND:-mosswork}" "$client_version" "$clients/$installer"
  ln -s "$clients/$installer" "$dest/desktop-clients/$installer"
  if [[ -f "$clients/$installer.brand.json" ]]; then
    cp "$clients/$installer.brand.json" "$dest/desktop-clients/"
    checksum_files+=("$installer.brand.json")
  fi
done
(cd "$dest/desktop-clients" && sha256sum "${checksum_files[@]}") > "$dest/clients.sha256"
for role in app im pg edge; do
  ln -s "$cache/$role.tar.gz" "$dest/images/$role.tar.gz"
done

python3 - "$dest" "$version" "$revision" "$digest" "$source_dir/../../services/communication/migrations" <<'PY'
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tarfile

root = Path(sys.argv[1])
version, revision, digest, migration_dir = sys.argv[2:]
versions = []
for migration in sorted(Path(migration_dir).glob("*.sql")):
    match = re.fullmatch(r"([0-9]{4})_.+\.sql", migration.name)
    if not match or not migration.is_file() or not migration.stat().st_size:
        sys.exit(f"Invalid communication migration: {migration.name}")
    versions.append(int(match[1]))
if not versions or len(set(versions)) != len(versions):
    sys.exit("Missing or duplicate communication migration versions")
im_index = root / "compose/im-migrations.json"
im_index.write_text(json.dumps(versions) + "\n")
im_index.chmod(0o644)
roles = {"app", "im", "pg", "edge"}
catalog = root / "plugin-catalog"
with (catalog / "CATALOG.md").open("w", encoding="utf-8") as index:
    for directory in sorted((catalog / "plugins").iterdir()):
        files = {p.relative_to(directory).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in directory.rglob("*") if p.is_file()}
        encoded = (json.dumps(files, sort_keys=True, separators=(",", ":")) + "\n").encode()
        print(f"## {directory.name}\n\nSHA-256 `{hashlib.sha256(encoded).hexdigest()}`\n", file=index)
        for filename in ("plugin.yaml", "requirements.txt"):
            if filename in files:
                print(f"{filename}\n\n```\n{(directory / filename).read_text().rstrip()}\n```\n", file=index)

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

class CountingReader:
    def __init__(self, stream):
        self.stream = stream
        self.count = 0

    def read(self, size=-1):
        chunk = self.stream.read(size)
        self.count += len(chunk)
        return chunk

sizes = {}
for role, image in images.items():
    archive = root / "images" / f"{role}.tar.gz"
    config_id = image["id"].split(":", 1)[1]
    config_names = {f"{config_id}.json", f"blobs/sha256/{config_id}"}
    metadata = {}
    members = set()
    try:
        with gzip.open(archive, "rb") as raw:
            stream = CountingReader(raw)
            with tarfile.open(fileobj=stream, mode="r|") as saved:
                for member in saved:
                    path = member.name[2:] if member.name.startswith("./") else member.name
                    if member.isfile():
                        members.add(path)
                        if path == "manifest.json" or path in config_names:
                            metadata[path] = saved.extractfile(member).read()
            while stream.read(1024**2):  # Consume the gzip trailer and validate its CRC.
                pass
            sizes[role] = stream.count
        entries = json.loads(metadata["manifest.json"])
        candidates = [
            entry for entry in entries
            if any(tag.removeprefix("docker.io/") == image["ref"].removeprefix("docker.io/")
                   for tag in (entry.get("RepoTags") or []))
        ]
        if len(candidates) != 1:
            raise ValueError("archive does not contain exactly one matching image tag")
        entry = candidates[0]
        config_name = entry["Config"]
        if config_name not in metadata:
            with gzip.open(archive, "rb") as stream:
                with tarfile.open(fileobj=stream, mode="r|") as saved:
                    for member in saved:
                        path = member.name[2:] if member.name.startswith("./") else member.name
                        if path == config_name and member.isfile():
                            metadata[path] = saved.extractfile(member).read()
                            break
        config = metadata[config_name]
        platform = json.loads(config)
        if (config_name not in config_names or hashlib.sha256(config).hexdigest() != config_id
                or not set(entry["Layers"]) <= members
                or (platform["os"], platform["architecture"]) != ("linux", "amd64")):
            raise ValueError("tag, image ID, layers or platform mismatch")
    except (OSError, EOFError, ValueError, KeyError, TypeError, tarfile.TarError) as exc:
        sys.exit(f"Invalid docker save archive for {role} ({archive.name}): {exc}")

manifest = dict(brand=os.environ.get("MOSSWORK_BUILD_BRAND", "mosswork"), version=version, revision=revision, source_sha256=digest,
                platform="linux/amd64", images=images, im_migrations="compose/im-migrations.json")
(root / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
# Uncompressed archive sizes measured while validating each stream; the
# installers read them instead of trusting `gzip -l` (wrong above 4 GiB before
# gzip 1.12) or decompressing the archives again.
(root / "images" / "sizes.tsv").write_text("".join(f"{role} {sizes[role]}\n" for role in sorted(sizes)))
PY
(cd "$dest" && find -L . -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum) > "$scratch/SHA256SUMS"
mv "$scratch/SHA256SUMS" "$dest/"
# Never ship the live config path. Extracting an archive must not replace it.
archive=$name.tar.gz
owner=(--owner=0 --group=0 --numeric-owner)
if [[ $(tar --version) == *bsdtar* ]]; then owner=(--uid 0 --gid 0 --numeric-owner); fi
COPYFILE_DISABLE=1 tar "${owner[@]}" -C "$scratch" -chf - "$name" | gzip -1 > "$scratch/$archive"
(cd "$scratch" && sha256sum "$archive" > "$archive.sha256")
mv -f "$scratch/$archive" "$output/$archive"
mv -f "$scratch/$archive.sha256" "$output/$archive.sha256"
