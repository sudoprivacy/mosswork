"""Package the current run's branch installer artifacts into a flat offline ZIP."""

import argparse
import hashlib
import re
import tempfile
import zipfile
from pathlib import Path


def package(assets: Path, tag: str, output: Path) -> None:
    if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+[A-Za-z0-9._-]*", tag):
        raise ValueError(f"Invalid version tag: {tag}")
    manifest = (assets / "SHA256SUMS.txt").read_text().splitlines()
    expected = {}
    for line in manifest:
        digest, name = line.split("  ", 1)
        expected[name] = digest

    image = f"moss-server-images-{tag}-linux-amd64.tar.gz"
    names = [
        "install-moss-server.sh",
        f"moss-server-deploy-{tag}.tar.gz",
        image,
        f"moss-server-postgres-{tag}-linux-amd64.tar.gz",
        f"mosswork-client-updates-{tag}.tar.gz",
    ]
    sources = {name: [name] for name in names}
    count_name = f"{image}.parts"
    if count_name in expected:
        data = (assets / count_name).read_bytes()
        if hashlib.sha256(data).hexdigest() != expected[count_name]:
            raise ValueError(f"Checksum mismatch: {count_name}")
        if not re.fullmatch(rb"[1-9][0-9]{0,2}\n?", data):
            raise ValueError(f"Invalid part count: {count_name}")
        sources[image] = [f"{image}.part{i:03d}" for i in range(int(data))]

    with tempfile.TemporaryDirectory(dir=output.parent) as staging:
        temporary = Path(staging) / "installer.zip"
        checksums = []
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_STORED) as bundle:
            for name, files in sources.items():
                digest = hashlib.sha256()
                # Stream even a split image straight into one ZIP64 member.
                with bundle.open(name, "w", force_zip64=True) as member:
                    for filename in files:
                        part = hashlib.sha256() if filename != name else digest
                        with (assets / filename).open("rb") as source:
                            while chunk := source.read(1024 * 1024):
                                member.write(chunk)
                                part.update(chunk)
                                if filename != name:
                                    digest.update(chunk)
                        if part.hexdigest() != expected.get(filename):
                            raise ValueError(f"Checksum mismatch: {filename}")
                checksums.append(f"{digest.hexdigest()}  {name}\n")
            bundle.writestr("SHA256SUMS.txt", "".join(checksums))
        temporary.replace(output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("assets", type=Path)
    parser.add_argument("tag")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    package(args.assets, args.tag, args.output)
