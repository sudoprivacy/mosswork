#!/usr/bin/env python3
"""Build offline company clients with architecture-matched tools.

Requires Go, the project's pinned wails3 CLI, NSIS, and Apple's command-line tools.
Windows installers include Microsoft architecture-matched offline WebView2 installers.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import platform
import plistlib
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from email.parser import Parser
from pathlib import Path
from urllib.parse import urlsplit

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from desktop.macos_distribution import notarize, notarize_app, verify_distribution
from desktop.macos_runtime_signing import sign_bootstrap_python, sign_runtime_tree
from desktop.private_payload import copy_private_bundle


def run(
    *args: str | Path, cwd: Path, env: dict[str, str] | None = None, capture_output: bool = False
) -> str:
    result = subprocess.run(
        [str(a) for a in args],
        cwd=cwd,
        env=env,
        check=True,
        capture_output=capture_output,
        text=True,
    )
    return result.stdout if capture_output else ""


def host_target() -> tuple[str | None, str | None]:
    """Describe the host which can actually execute a just-built client."""
    host_arch = {
        "AMD64": "amd64",
        "amd64": "amd64",
        "x86_64": "amd64",
        "arm64": "arm64",
        "aarch64": "arm64",
    }.get(platform.machine())
    return {"darwin": "darwin", "win32": "windows"}.get(sys.platform), host_arch


LOCAL_COMPONENTS = ("moss-harness", "moss-memory", "moss-browser", "moss-gateway")


RUNTIME_MODULES = ("openpyxl", "docx", "pptx", "pypdf", "PIL", "pandas")


def python_source_digest(package: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(package.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        digest.update(path.relative_to(package).as_posix().encode() + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def protocol_version(path: Path) -> int:
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "PROTOCOL_VERSION"
            for target in node.targets
        ):
            return int(ast.literal_eval(node.value))
    raise ValueError(f"Protocol version missing: {path}")


def release_identity() -> dict:
    root = Path(__file__).resolve().parent.parent
    package = root / "src/octop"
    manifest = root / "PUBLIC_SOURCE.json"
    if manifest.is_file():
        exported = json.loads(manifest.read_text())
        commit = exported["source_commit"]
        dirty = exported["source_worktree_dirty"]
    else:
        commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
        dirty = bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=root))
    return {
        "mosswork_version": tomllib.loads((root / "pyproject.toml").read_text())["project"][
            "version"
        ],
        "source_commit": commit,
        "source_dirty": dirty,
        "python_source_sha256": python_source_digest(package),
        "device_protocol_version": protocol_version(package / "infra/devices/protocol.py"),
        "company_protocol_version": protocol_version(package / "infra/company_runtime/__init__.py"),
    }


def native_binary_target(path: Path) -> tuple[str, str]:
    with path.open("rb") as stream:
        header = stream.read(64)
        if header[:4] == b"\xcf\xfa\xed\xfe":
            cpu = struct.unpack("<I", header[4:8])[0]
            return "darwin", {0x100000C: "arm64", 0x1000007: "amd64"}.get(cpu, "unknown")
        if header[:2] == b"MZ" and len(header) == 64:
            stream.seek(struct.unpack("<I", header[60:64])[0])
            pe = stream.read(6)
            if pe[:4] == b"PE\0\0":
                return "windows", {0xAA64: "arm64", 0x8664: "amd64"}.get(
                    struct.unpack("<H", pe[4:])[0], "unknown"
                )
    raise ValueError(f"Not a supported native executable: {path}")


def runtime_manifest(source: Path, platform: str, arch: str) -> dict:
    """Validate a supplied offline payload and freeze its complete file manifest.

    No pip, download or ambient interpreter fallback is permitted during install.
    Target smoke tests are optional during cross-packaging and remain explicitly unverified.
    """
    source = source.resolve()
    release = release_identity()
    distributions = list((source / "packages").glob("mosswork-*.dist-info/METADATA"))
    if (
        len(distributions) != 1
        or Parser().parsestr(distributions[0].read_text()).get("Version")
        != release["mosswork_version"]
    ):
        raise ValueError("Offline mosswork version must match the shell release version")
    if python_source_digest(source / "packages/octop") != release["python_source_sha256"]:
        raise ValueError("Offline mosswork source differs from the current release source")
    suffix = ".exe" if platform == "windows" else ""
    required = [
        "launch.py",
        "packages/octop/company_runtime.py",
        "packages/moss_harness/__init__.py",
        "runtime/python.exe" if platform == "windows" else "runtime/bin/python3",
        "tools/ffmpeg" + suffix,
        "tools/ffprobe" + suffix,
    ]
    required += [f"packages/{module}/__init__.py" for module in RUNTIME_MODULES]
    required += [f"packages/{name.replace('-', '_')}/__init__.py" for name in LOCAL_COMPONENTS]
    for relative in required:
        if not (source / relative).is_file():
            raise ValueError(f"Missing offline runtime dependency: {source / relative}")
    for binary in (required[3], "tools/ffmpeg" + suffix, "tools/ffprobe" + suffix):
        if native_binary_target(source / binary) != (platform, arch):
            raise ValueError(
                f"Runtime native binary has a different platform or architecture: {binary}"
            )
    component_versions = {}
    for name in LOCAL_COMPONENTS:
        module = name.replace("-", "_")
        records = list((source / "packages").glob(f"{module}-*.dist-info/METADATA"))
        if (
            len(records) != 1
            or Parser().parsestr(records[0].read_text()).get("Version")
            != release["mosswork_version"]
        ):
            raise ValueError(f"Runtime requires {name} {release['mosswork_version']}")
        if (source / "packages" / module.replace("moss_", "octop_", 1)).exists():
            raise ValueError(f"Runtime contains upstream replacement for {name}")
        component_versions[name] = release["mosswork_version"]
    attestation_file = source / "company-runtime-build.json"
    attestation = json.loads(attestation_file.read_text()) if attestation_file.is_file() else {}
    if attestation:
        if attestation.get("mosswork_version") != release["mosswork_version"]:
            raise ValueError("Runtime smoke-test record has a different mosswork version")
        if (
            attestation.get("platform"),
            attestation.get("arch"),
            attestation.get("protocol_version"),
        ) != (platform, arch, 1):
            raise ValueError(
                "Runtime smoke-test record has a different platform, architecture or protocol"
            )
        if (
            attestation.get("component_versions") != component_versions
            or attestation.get("harness_version") != component_versions["moss-harness"]
            or attestation.get("smoke_test_passed") is not True
        ):
            raise ValueError("Invalid optional runtime smoke-test record")
    if "company-runtime" not in (source / "launch.py").read_text():
        raise ValueError("Portable launcher does not implement the company-runtime entry point")
    files: dict[str, str] = {}
    for item in sorted(source.rglob("*")):
        if item.is_symlink() and item.is_dir():
            raise ValueError(f"Materialize directory symlinks before packaging: {item}")
        if not item.is_file():
            continue
        if not item.resolve().is_relative_to(source):
            raise ValueError(f"Runtime symlink escapes package: {item}")
        relative = item.relative_to(source).as_posix()
        if relative == "company-runtime-manifest.json" or "__pycache__" in item.parts:
            continue
        with item.open("rb") as stream:
            files[relative] = hashlib.file_digest(stream, "sha256").hexdigest()
    if attestation and attestation.get("file_hashes") != {
        key: value for key, value in files.items() if key != "company-runtime-build.json"
    }:
        raise ValueError(
            "Runtime payload changed after its target smoke test; run verify_company_runtime.py again"
        )
    return {
        **release,
        "shell_version": release["mosswork_version"],
        "protocol_version": release["company_protocol_version"],
        "platform": platform,
        "arch": arch,
        "harness_version": component_versions["moss-harness"],
        "component_versions": component_versions,
        "target_smoke_verified": bool(attestation),
        "files": files,
    }


def package_runtime(source: Path, destination: Path, platform: str, arch: str) -> Path:
    manifest = runtime_manifest(source, platform, arch)
    destination.parent.mkdir(parents=True, exist_ok=True)
    prefix = f"mosswork-company-{platform}-{arch}"
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for relative in manifest["files"]:
            # ZipFile.write follows file symlinks: installed packages have no links.
            archive.write(source / relative, f"{prefix}/{relative}")
        archive.writestr(
            f"{prefix}/company-runtime-manifest.json", json.dumps(manifest, sort_keys=True)
        )
    return destination


def package_signed_runtime(
    source: Path, destination: Path, arch: str, identity: str, team: str
) -> Path:
    original = runtime_manifest(source, "darwin", arch)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
        staged = Path(temporary)
        # Materialize the same regular files as the ZIP, including any interpreter aliases.
        for name, expected in original["files"].items():
            target = staged / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source / name, target)
            with target.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                    raise ValueError(f"Runtime changed while staging: {name}")
        sign_runtime_tree(staged, identity, team)
        # An attestation for unsigned input cannot attest to the modified files.
        (staged / "company-runtime-build.json").unlink(missing_ok=True)
        if host_target() == ("darwin", arch):
            subprocess.run(
                [
                    staged / "runtime/bin/python3",
                    Path(__file__).parent / "portable/verify_company_runtime.py",
                    staged,
                ],
                check=True,
                stdout=subprocess.DEVNULL,
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            )
        return package_runtime(staged, destination, "darwin", arch)


def company_origin(value: str) -> str:
    """Accept one public origin suitable for the Go linker and the desktop client."""
    if re.fullmatch(r"https?://(?:[A-Za-z0-9._-]+|\[[0-9a-fA-F:.]+\])(?::[0-9]+)?/?", value):
        try:
            parsed = urlsplit(value)
            if parsed.hostname and parsed.port != 0:
                return value.rstrip("/")
        except ValueError:
            pass
    raise argparse.ArgumentTypeError("Expected a company HTTP(S) origin, without a path or credentials")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--brand", choices=("mosswork", "shubao"), default="mosswork")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--webview2-dir", type=Path)
    parser.add_argument(
        "--runtime-dir",
        type=Path,
        help="Offline payloads: darwin-arm64/, darwin-amd64/, windows-amd64/, windows-arm64/",
    )
    parser.add_argument(
        "--legacy-shell-only",
        action="store_true",
        help="Build an explicitly incomplete legacy shell without local task execution",
    )
    parser.add_argument("--wails", default="wails3")
    parser.add_argument("--company-url", type=company_origin, help="Initial company server for a fresh install")
    parser.add_argument(
        "--bootstrap-bundle",
        type=Path,
        help="Add a Stack-produced SudoCode/Nexus deployment component to the company client",
    )
    parser.add_argument("--sign-identity", help="Optional Developer ID Application identity")
    parser.add_argument(
        "--notary-profile",
        help="Existing notarytool Keychain profile; require accepted notarization",
    )
    parser.add_argument(
        "--team-id", help="Expected Developer ID team for notarized macOS artifacts"
    )
    parser.add_argument("--platform", choices=("all", "darwin", "windows"), default="all")
    parser.add_argument("--arch", choices=("all", "arm64", "amd64"), default="all")
    args = parser.parse_args()
    if args.bootstrap_bundle and (
        args.platform != "darwin" or args.arch == "all" or args.legacy_shell_only
    ):
        parser.error("Bootstrap integration requires a complete, single-architecture macOS client")
    if args.notary_profile and (
        not args.sign_identity
        or not args.team_id
        or args.platform == "windows"
        or args.legacy_shell_only
    ):
        parser.error(
            "Notarization requires --sign-identity, --team-id and a complete macOS package"
        )
    if args.team_id and not args.notary_profile:
        parser.error("--team-id requires --notary-profile")
    arches = ("arm64", "amd64") if args.arch == "all" else (args.arch,)
    if args.platform in ("all", "windows") and args.webview2_dir is None:
        parser.error("Windows installers require --webview2-dir")
    if not args.legacy_shell_only and not args.runtime_dir:
        parser.error(
            "Complete company packages require --runtime-dir; --legacy-shell-only produces an incomplete client"
        )
    root = Path(__file__).resolve().parent.parent
    version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
    version_flags = f"-X main.desktopVersion={version}"
    version_flags += f" -X mosswork.desktop/internal/desktopupdate.buildBrand={args.brand}"
    if args.company_url:
        version_flags += f" -X main.companyDefaultURL={args.company_url}"

    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    stage = output.parent / "build-company"
    if stage.exists():
        raise SystemExit(f"Build staging already exists: {stage}; use a fresh output parent")
    payloads: dict[tuple[str, str], Path] = {}
    private_payload = None
    if not args.legacy_shell_only:
        for target_platform in ("darwin", "windows"):
            if args.platform not in ("all", target_platform):
                continue
            for arch in arches:
                runtime = args.runtime_dir / f"{target_platform}-{arch}"
                if not runtime.is_dir():
                    runtime = args.runtime_dir / f"mosswork-{target_platform}-{arch}"
                archive = stage / "payloads" / f"mosswork-{target_platform}-{arch}.zip"
                if target_platform == "darwin" and args.notary_profile:
                    payloads[target_platform, arch] = package_signed_runtime(
                        runtime, archive, arch, args.sign_identity, args.team_id
                    )
                else:
                    payloads[target_platform, arch] = package_runtime(
                        runtime, archive, target_platform, arch
                    )
    source = stage / "src"
    shutil.copytree(
        root / "desktop/src",
        source,
        ignore=shutil.ignore_patterns("bin", "bundled", "*.syso", ".DS_Store"),
    )
    assets = source / "assets"
    if args.brand == "shubao":
        brand = root / "brands" / args.brand
        for name in ("appicon.png", "appicon-macos.png"):
            shutil.copyfile(brand / "native" / name, source / "build" / name)
        for name in ("tray-icon.png", "tray-icon-template.png"):
            shutil.copyfile(brand / "native" / name, assets / name)
        shutil.copyfile(brand / "native/appicon.png", assets / "mosswork-icon.png")
        for name in (
            "brand-login.png",
            "logo_vertical_dark.svg",
            "mosswork-mascot-peek.webp",
            "mosswork-mascot-type.webp",
        ):
            shutil.copyfile(brand / "public" / name, assets / name)
    run(
        "node", root / "desktop/login/build.mjs", assets,
        cwd=root, env=dict(os.environ, MOSSWORK_BUILD_BRAND=args.brand),
    )
    run(
        sys.executable, root / "desktop/build-dashboard.py", "--brand", args.brand,
        "--output", assets / "company-dashboard.zip", cwd=root,
    )
    if args.bootstrap_bundle:
        # Stage and validate before compiling. Runtime trust comes from pins in
        # the desktop executable, never from a manifest beside mutable scripts.
        bootstrap = stage / "private-bootstrap"
        private_payload = copy_private_bundle(args.bootstrap_bundle, bootstrap, args.arch)
        if args.notary_profile:
            private_payload.update(
                sign_bootstrap_python(
                    bootstrap,
                    args.sign_identity,
                    args.team_id,
                    native=host_target() == ("darwin", args.arch),
                )
            )
    build = source / "build"
    stamp = build / "stamp_version.py"
    run(
        args.wails,
        "generate",
        "icons",
        "-input",
        build / "appicon.png",
        "-windowsfilename",
        build / "windows/icon.ico",
        "-macfilename",
        build / "darwin/icons.icns",
        cwd=source,
    )
    run(
        args.wails,
        "generate",
        "icons",
        "-input",
        build / "appicon-macos.png",
        "-windowsfilename",
        stage / "mac-unused.ico",
        "-macfilename",
        build / "darwin/icons.icns",
        cwd=source,
    )
    tags = "production,company" if args.legacy_shell_only else "production,company,company_embedded"
    common = ["go", "build", "-tags", tags, "-trimpath", "-buildvcs=false"]
    artifacts: list[Path] = []
    native_update_checks: dict[str, bool] = {}
    native_private_checks: dict[str, bool] = {}
    macos_distribution = None

    def verify_native_client(binary: Path, target: str, arch: str) -> None:
        host_platform, host_arch = host_target()
        is_native = target == host_platform
        if args.bootstrap_bundle and is_native and arch == host_arch:
            output = run(binary, "--verify-private-payload", cwd=source, capture_output=True)
            if json.loads(output) != {
                "client_version": version,
                "platform": target,
                "arch": arch,
                "payload_verified": True,
            }:
                raise ValueError("Actual native Private payload differs from this candidate")
            native_private_checks[f"{target}-{arch}"] = True
        if not args.legacy_shell_only and is_native and arch == host_arch:
            output = run(
                binary,
                "--verify-update-payload",
                cwd=source,
                capture_output=True,
                env={
                    **os.environ,
                    "MOSSWORK_HOME": str(stage / "native-verification" / f"{target}-{arch}"),
                },
            )
            if json.loads(output) != {
                "client_version": version,
                "runtime_version": version,
                "platform": target,
                "arch": arch,
            }:
                raise ValueError(
                    "Actual native client/runtime verification identity differs from this release"
                )
            native_update_checks[f"{target}-{arch}"] = True

    if args.platform in ("all", "darwin"):
        ldflags = f"-w -s {version_flags}"
        if private_payload:
            ldflags += (
                f" -X main.privateManifestSHA256={private_payload['manifest_sha256']}"
                f" -X main.privateChecksumsSHA256={private_payload['checksums_sha256']}"
            )
        for arch in arches:
            env = dict(
                os.environ,
                GOOS="darwin",
                GOARCH=arch,
                CGO_ENABLED="1",
                CGO_CFLAGS="-mmacosx-version-min=13.0",
                CGO_LDFLAGS="-mmacosx-version-min=13.0",
            )
            run(
                *common,
                f"-ldflags={ldflags}",
                "-o",
                stage / f"mosswork-{arch}",
                cwd=source,
                env=env,
            )
        dmgroot = stage / "dmg"
        app = dmgroot / "mosswork.app"
        macos = app / "Contents/MacOS"
        resources = app / "Contents/Resources"
        macos.mkdir(parents=True)
        resources.mkdir()
        for arch in arches:
            if ("darwin", arch) in payloads:
                shutil.copy2(payloads["darwin", arch], resources / f"mosswork-darwin-{arch}.zip")
        if len(arches) == 1:
            shutil.copy2(stage / f"mosswork-{arches[0]}", macos / "mosswork")
        else:
            run(
                "lipo",
                "-create",
                *(stage / f"mosswork-{arch}" for arch in arches),
                "-output",
                macos / "mosswork",
                cwd=source,
            )
        info = plistlib.loads((build / "darwin/Info.plist").read_bytes())
        info.update(
            CFBundleVersion=version,
            CFBundleShortVersionString=version,
            LSMinimumSystemVersion="13.0",
            CFBundleGetInfoString="mosswork company client",
        )
        (app / "Contents/Info.plist").write_bytes(plistlib.dumps(info))
        shutil.copy2(build / "darwin/icons.icns", resources / "icons.icns")
        if args.bootstrap_bundle:
            copied_payload = copy_private_bundle(
                stage / "private-bootstrap", resources / "private-bootstrap", args.arch
            )
            if copied_payload != private_payload:
                raise ValueError("Private bundle changed after desktop compilation")
        if args.sign_identity:
            run(
                "codesign",
                "--force",
                "--options",
                "runtime",
                "--timestamp",
                "--sign",
                args.sign_identity,
                app,
                cwd=source,
            )
            run("codesign", "--verify", "--deep", "--strict", "--verbose=2", app, cwd=source)
        else:
            run("codesign", "--force", "--sign", "-", app, cwd=source)
        mac_arch = "universal" if len(arches) == 2 else arches[0]
        for arch in arches:
            verify_native_client(macos / "mosswork", "darwin", arch)
        expected_arches = ["x86_64" if arch == "amd64" else arch for arch in arches]
        if args.notary_profile:
            # Staple the application BEFORE freezing either delivery artifact.
            notarize_app(
                app,
                stage,
                args.notary_profile,
                args.team_id,
                info["CFBundleIdentifier"],
                expected_arches,
                version,
            )
        dmg = (
            output
            / f"mosswork-company{'-legacy-shell' if args.legacy_shell_only else ''}-macos-{mac_arch}-{version}.dmg"
        )
        installer_app = stage / "安装 mosswork.app"
        run(
            sys.executable, root / "desktop/macos-installer/build.py", installer_app,
            version, resources / "icons.icns",
            *(["--identity", args.sign_identity] if args.sign_identity else []), cwd=source,
        )
        run(
            "uvx", "--from", "dmgbuild==1.6.7", "dmgbuild",
            "-s", build / "darwin/company-dmg.py", "-D", f"app={app}",
            "-D", f"installer={installer_app}", "-D", f"background={build}/darwin/company-install.png",
            "mosswork Company", dmg, cwd=source,
        )
        if args.sign_identity:
            run("codesign", "--timestamp", "--sign", args.sign_identity, dmg, cwd=source)
        run("hdiutil", "verify", dmg, cwd=source)
        artifacts.append(dmg)
        if not args.legacy_shell_only:
            update = output / f"mosswork-company-macos-{mac_arch}-{version}-update.zip"
            # Archive exactly the signed .app used in the DMG, including its
            # matching runtime. The updater replaces the whole application.
            run("ditto", "-c", "-k", "--norsrc", "--keepParent", app, update, cwd=source)
            artifacts.append(update)
            if args.notary_profile:
                notarize(dmg, args.notary_profile, stage / "notary-dmg.json")
                run("xcrun", "stapler", "staple", dmg, cwd=source)
                macos_distribution = verify_distribution(
                    dmg, update, args.team_id, info["CFBundleIdentifier"], expected_arches, version
                )
    if args.platform in ("all", "windows"):
        nsis = build / "windows/nsis"
        run(
            sys.executable, stamp, "nsis-defines", version, nsis / "version_defines.nsh", cwd=source
        )
        run(
            sys.executable,
            stamp,
            "json",
            build / "windows/info.json",
            build / "windows/info.generated.json",
            version,
            cwd=source,
        )
        run(
            sys.executable,
            stamp,
            "manifest",
            build / "windows/wails.exe.manifest",
            build / "windows/wails.exe.generated.manifest",
            version,
            cwd=source,
        )
        for arch, suffix in (("amd64", "X64"), ("arm64", "ARM64")):
            if arch not in arches:
                continue
            webview = (
                args.webview2_dir.resolve() / f"MicrosoftEdgeWebView2RuntimeInstaller{suffix}.exe"
            )
            if not webview.is_file() or webview.stat().st_size < 50_000_000:
                raise SystemExit(f"Missing full offline WebView2 installer: {webview}")
            syso = source / f"wails_windows_{arch}.syso"
            run(
                args.wails,
                "generate",
                "syso",
                "-arch",
                arch,
                "-icon",
                build / "windows/icon.ico",
                "-info",
                build / "windows/info.generated.json",
                "-manifest",
                build / "windows/wails.exe.generated.manifest",
                "-out",
                syso,
                cwd=source,
            )
            binary = stage / f"mosswork-windows-{arch}.exe"
            env = dict(os.environ, GOOS="windows", GOARCH=arch, CGO_ENABLED="0")
            if not args.legacy_shell_only:
                bundled = source / "bundled"
                bundled.mkdir(exist_ok=True)
                shutil.copy2(payloads["windows", arch], bundled / "portable.zip")
            try:
                run(
                    *common,
                    f"-ldflags=-w -s -H windowsgui {version_flags}",
                    "-o",
                    binary,
                    cwd=source,
                    env=env,
                )
            finally:
                syso.unlink(missing_ok=True)
            verify_native_client(binary, "windows", arch)
            installer = (
                output
                / f"mosswork-company{'-legacy-shell' if args.legacy_shell_only else ''}-windows-{arch}-{version}.exe"
            )
            runtime_args = []
            nsis_args = [
                "-V2",
                *runtime_args,
                f"-DARG_WAILS_{arch.upper()}_BINARY={binary}",
                "-DWAILS_INSTALL_SCOPE=user",
                "-DMOSSWORK_COMPANY_OFFLINE",
                f"-DMOSSWORK_WEBVIEW2_OFFLINE_INSTALLER={webview}",
                f"-DINSTALLER_OUTFILE={installer}",
                "project.nsi",
            ]
            if os.name == "nt":
                nsis_args = ["/" + arg[1:] if arg.startswith("-") else arg for arg in nsis_args]
            run("makensis", *nsis_args, cwd=nsis)
            artifacts.append(installer)
            if not args.legacy_shell_only:
                update = output / f"mosswork-company-windows-{arch}-{version}-update.exe"
                shutil.copy2(binary, update)
                artifacts.append(update)
    checksums = []
    for artifact in artifacts:
        with artifact.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        checksums.append(f"{digest}  {artifact.name}\n")
        if artifact.suffix in (".exe", ".dmg") and not artifact.name.endswith("-update.exe"):
            record = {
                "brand": args.brand,
                "version": version,
                "installer": artifact.name,
                "sha256": digest,
            }
            artifact.with_name(artifact.name + ".brand.json").write_text(json.dumps(record) + "\n")
    (output / "SHA256SUMS.txt").write_text("".join(checksums))
    (output / "company-package-status.json").write_text(
        json.dumps(
            {
                **release_identity(),
                "brand": args.brand,
                "version": version,
                "native_update_payload_checks": native_update_checks,
                "protocol_version": 1,
                "local_runtime_included": not args.legacy_shell_only,
                "company_runtime_included": not args.legacy_shell_only,
                "native_private_payload_verified": native_private_checks,
                "dashboard_included": True,
                "dashboard_zip_sha256": hashlib.sha256(
                    (assets / "company-dashboard.zip").read_bytes()
                ).hexdigest(),
                "built": True,
                "deployed": False,
                "real_device_verified": False,
                "signing": "developer-id" if args.sign_identity else "unsigned (macOS ad-hoc)",
                "macos_distribution": macos_distribution,
                "private_bootstrap": private_payload,
                "payloads": [
                    {
                        "platform": key[0],
                        "arch": key[1],
                        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    }
                    for key, path in payloads.items()
                ],
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    )
    for artifact in artifacts:
        print(artifact, flush=True)


if __name__ == "__main__":
    main()
