"""Resolve the release matrix and namespace the additional brand's public assets."""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def matrix(selected: str | None) -> list[dict[str, str]]:
    names = (
        [selected]
        if selected
        else json.loads((Path(__file__).resolve().parents[1] / "brands/release.json").read_text())
    )
    if (
        not isinstance(names, list)
        or not names
        or any(n not in ("mosswork", "shubao") for n in names)
    ):
        raise ValueError("Choose mosswork or shubao in the release brand list")
    if len(set(names)) != len(names) or (not selected and "mosswork" not in names):
        raise ValueError(
            "Release brands must be unique and include the default mosswork distribution"
        )
    return [
        {
            "id": n,
            "prefix": "" if n == "mosswork" else n + "-",
            "suffix": "" if n == "mosswork" else "-" + n,
        }
        for n in names
    ]


def namespace(directory: Path, brand: str) -> None:
    if brand == "mosswork":
        return
    # Source and wheels are identical across brands and published by the default job.
    for path in list(directory.iterdir()):
        if path.suffix == ".whl" or path.name.startswith("mosswork-source-"):
            path.unlink()
            continue
        if path.name in ("install-moss-server.sh", "fetch-bundle.sh"):
            text = path.read_text()
            if text.count('asset_prefix=""') != 1:
                raise ValueError(f"Missing release prefix in {path.name}")
            text = text.replace('asset_prefix=""', f'asset_prefix="{brand}-"')
            path.write_text(text)
        path.rename(path.with_name(f"{brand}-{path.name}"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--brand", choices=("mosswork", "shubao"))
    parser.add_argument("--namespace", type=Path)
    args = parser.parse_args()
    if args.namespace:
        if not args.brand:
            parser.error("--namespace requires --brand")
        namespace(args.namespace, args.brand)
    else:
        print(json.dumps(matrix(args.brand), separators=(",", ":")))
