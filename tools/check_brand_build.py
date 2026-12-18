"""Check the generated dashboard and the native inputs for one distribution."""

import argparse
import json
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]


def verify(brand: str) -> None:
    output = ROOT / "src/octop/dashboard"
    public = ROOT / "dashboard/public"
    overrides = ROOT / "brands/shubao/public"
    assert json.loads((output / "brand.json").read_bytes()) == {"brand": brand}
    precache = (output / "sw.js").read_text()
    for asset in overrides.iterdir():
        reference = asset if brand == "shubao" else public / asset.name
        delivered = output / asset.name
        if reference.exists():
            assert delivered.read_bytes() == reference.read_bytes(), asset.name
        else:
            assert not delivered.exists(), asset.name
    assert ("brand-login.png" in precache) == (brand == "shubao")
    for size in (192, 512):
        with Image.open(output / f"pwa-{size}.png") as icon:
            assert icon.size == (size, size)
    native = ROOT / "desktop/src"
    for name, folder, size in (
        ("appicon.png", "build", 512),
        ("appicon-macos.png", "build", 1024),
        ("tray-icon.png", "assets", 96),
        ("tray-icon-template.png", "assets", 88),
    ):
        assets = ROOT / "brands/shubao/native" if brand == "shubao" else native / folder
        with Image.open(assets / name) as icon:
            icon.verify()
            assert icon.size == (size, size), name


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("brand", choices=("mosswork", "shubao"))
    verify(parser.parse_args().brand)
