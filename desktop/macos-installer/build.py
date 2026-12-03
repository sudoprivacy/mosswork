"""Build the native entry point that provisions the client from its DMG filename."""
import argparse
import plistlib
import shutil
import subprocess
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("app", type=Path)
parser.add_argument("version")
parser.add_argument("icon", type=Path)
parser.add_argument("--identity")
args = parser.parse_args()
contents = args.app / "Contents"
(contents / "MacOS").mkdir(parents=True)
(contents / "Resources").mkdir()
shutil.copyfile(args.icon, contents / "Resources/icons.icns")
(contents / "Info.plist").write_bytes(plistlib.dumps({
    "CFBundleIdentifier": "io.github.sudoprivacy.mosswork.installer",
    "CFBundleName": "安装 mosswork",
    "CFBundleExecutable": "install",
    "CFBundleIconFile": "icons",
    "CFBundlePackageType": "APPL",
    "CFBundleShortVersionString": args.version,
    "CFBundleVersion": args.version,
    "LSMinimumSystemVersion": "13.0",
}))
subprocess.run(["swiftc", "-O", "-target", "arm64-apple-macos13", Path(__file__).with_name("main.swift"),
                "-o", contents / "MacOS/install"], check=True)
if args.identity:
    subprocess.run(["codesign", "--options", "runtime", "--timestamp", "--sign", args.identity, args.app], check=True)
