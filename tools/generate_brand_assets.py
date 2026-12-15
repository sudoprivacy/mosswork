# /// script
# requires-python = ">=3.12"
# dependencies = ["pillow==12.3.0", "resvg-py==0.5.0"]
# ///
"""Generate all application marks from the Shubao logo shown on the claim page."""

from __future__ import annotations

import base64
import io
import shutil
from pathlib import Path

import resvg_py
from PIL import Image, ImageDraw, ImageOps

ROOT = Path(__file__).resolve().parents[1]
PUBLIC = ROOT / "dashboard/public"
DESKTOP = ROOT / "desktop/src/assets"
CONSOLE = ROOT / "services/enterprise/enterprise/static"
SOURCE = PUBLIC / "shubao-logo.jpg"


def app_icon(glyph: Image.Image, size: int, plate: float = 0.98) -> Image.Image:
    # Work on a large canvas so small favicons also have antialiased corners.
    canvas = Image.new("RGBA", (1024, 1024))
    side = round(1024 * plate)
    inset = (1024 - side) // 2
    ImageDraw.Draw(canvas).rounded_rectangle(
        (inset, inset, inset + side - 1, inset + side - 1), radius=side // 5, fill="white"
    )
    width = round(side * 0.90)
    artwork = glyph.resize(
        (width, round(width * glyph.height / glyph.width)), Image.Resampling.LANCZOS
    )
    canvas.paste(artwork, ((1024 - width) // 2, (1024 - artwork.height) // 2))
    return canvas.resize((size, size), Image.Resampling.LANCZOS)


def main() -> None:
    # The upper portion is the blue symbol. The name below is used at login sizes.
    with Image.open(SOURCE) as original:
        glyph = original.convert("RGB").crop((34, 18, 329, 116))
    glyph.save(ROOT / "dashboard/src/assets/shubao-mark.png")
    for directory in (DESKTOP, CONSOLE):
        shutil.copyfile(SOURCE, directory / SOURCE.name)

    icon = app_icon(glyph, 256)
    buffer = io.BytesIO()
    icon.save(buffer, format="PNG")
    data = base64.b64encode(buffer.getvalue()).decode("ascii")
    image = f'<image width="256" height="256" href="data:image/png;base64,{data}"/>'
    mark = f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256">{image}</svg>\n'
    for path in (
        PUBLIC / "logo_vertical_dark.svg",
        PUBLIC / "logo_vertical_white.svg",
        PUBLIC / "favico.svg",
        DESKTOP / "logo_vertical_dark.svg",
        ROOT / "docs/assets/brand-mark.svg",
    ):
        path.write_text(mark, encoding="utf-8")
    for name in ("mosswork", "moss-server"):
        for dark, suffix in ((False, "dark"), (True, "white")):
            color = "#ffffff" if dark else "#111827"
            svg = (
                '<svg xmlns="http://www.w3.org/2000/svg" width="753" height="289">'
                f'<g transform="translate(24 42) scale(.80)">{image}</g>'
                f'<text x="247" y="174" font-family="Arial, sans-serif" font-weight="700" '
                f'font-size="74" fill="{color}">{name}</text></svg>\n'
            )
            png = resvg_py.svg_to_bytes(svg_string=svg)
            (PUBLIC / f"{name}_logo_{suffix}.png").write_bytes(png)
            if name == "moss-server":
                (PUBLIC / f"logo_horizontal_{suffix}.png").write_bytes(png)
            elif not dark:
                (ROOT / "docs/assets/mosswork-logo.svg").write_text(svg, encoding="utf-8")

    favicon = PUBLIC / "shubao-favicon.ico"
    icon.save(favicon, sizes=[(s, s) for s in (16, 20, 24, 32, 40, 48, 64, 128, 256)])
    shutil.copyfile(favicon, CONSOLE / favicon.name)
    shutil.copyfile(favicon, PUBLIC / "favicon.ico")
    for name, size in (("pwa-192.png", 192), ("pwa-512.png", 512), ("apple-touch-icon.png", 180)):
        # The maskable PWA image and Apple home-screen icons require opaque backgrounds.
        square = Image.new("RGB", (size, size), "white")
        tile = app_icon(glyph, size, plate=0.75)
        square.paste(tile, mask=tile.getchannel("A"))
        square.save(PUBLIC / name)
    icon.save(CONSOLE / "shubao-icon.png")
    build = ROOT / "desktop/src/build"
    app_icon(glyph, 512).save(build / "appicon.png")
    app_icon(glyph, 1024, plate=0.805).save(build / "appicon-macos.png")
    shutil.copyfile(build / "appicon.png", DESKTOP / "mosswork-icon.png")
    app_icon(glyph, 96).save(DESKTOP / "tray-icon.png")
    # AppKit tints template images by alpha. Keep only the ink, with no white plate.
    ink = ImageOps.invert(glyph.getchannel("R")).point(lambda v: min(255, max(0, (v - 8) * 1.18)))
    ink.thumbnail((78, 78), Image.Resampling.LANCZOS)
    template = Image.new("RGBA", (88, 88))
    template.paste(
        (0, 0, 0, 255),
        (
            (88 - ink.width) // 2,
            (88 - ink.height) // 2,
            (88 + ink.width) // 2,
            (88 + ink.height) // 2,
        ),
        ink,
    )
    template.save(DESKTOP / "tray-icon-template.png")

    for name, dimensions in (
        ("mosswork-mascot-peek.webp", (352, 320)),
        ("mosswork-mascot-type.webp", (856, 812)),
        ("mosswork-mascot-empty.png", (2048, 2048)),
        ("mosswork-mascot-tasks.png", (600, 600)),
    ):
        side = min(dimensions)
        canvas = Image.new("RGBA", dimensions)
        canvas.alpha_composite(app_icon(glyph, side, plate=0.72), ((dimensions[0] - side) // 2, 0))
        options = {"lossless": True} if name.endswith("webp") else {}
        canvas.save(PUBLIC / name, **options)
        if (DESKTOP / name).exists():
            shutil.copyfile(PUBLIC / name, DESKTOP / name)


if __name__ == "__main__":
    main()
