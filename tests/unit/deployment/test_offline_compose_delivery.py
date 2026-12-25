"""Exercise the release shell steps with local archives and a loopback release server."""

import base64
import functools
import gzip
import hashlib
import http.server
import io
import json
import os
import runpy
import shutil
import subprocess
import sys
import tarfile
import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urljoin

import httpx
import pytest
import yaml

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Release scripts require Bash")
ROOT = Path(__file__).resolve().parents[3]
TAG = "v1.2.3"
DMG = f"mosswork-company-macos-arm64-{TAG[1:]}.dmg"
EXE = f"mosswork-company-windows-amd64-{TAG[1:]}.exe"
NAME = f"moss-server-{TAG}-linux-amd64.tar.gz"
FETCH = ROOT / "tools/fetch-bundle.sh"
JOBS = yaml.safe_load((ROOT / ".github/workflows/mosswork-release.yml").read_bytes())["jobs"]


def run(args, cwd, *, umask=-1, **env):
    return subprocess.run(
        args,
        cwd=cwd,
        env={**os.environ, **env},
        text=True,
        capture_output=True,
        timeout=30,
        umask=umask,
    )


def success(result):
    assert result.returncode == 0, result.stdout + result.stderr


def step(job, name):
    return next(s for s in JOBS[job]["steps"] if s.get("name") == name)


def write_sum(directory, filename, data):
    digest = hashlib.sha256(data).hexdigest()
    (directory / f"{filename}.sha256").write_text(f"{digest}  {filename}\n")


def docker_save(path, ref, arch="amd64", *, oci=True):
    config = json.dumps({"os": "linux", "architecture": arch}).encode()
    ident = hashlib.sha256(config).hexdigest()
    config_name = f"blobs/sha256/{ident}" if oci else f"{ident}.json"
    layer = "layer/layer.tar"
    manifest = [{"Config": config_name, "RepoTags": [ref], "Layers": [layer]}]
    with tarfile.open(path, "w:gz") as archive:
        for name, data in [
            (layer, b"layer data"),
            (config_name, config),
            ("manifest.json", json.dumps(manifest).encode()),
        ]:
            info = tarfile.TarInfo(name if oci else "./" + name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
    return "sha256:" + ident


@pytest.mark.parametrize(
    "fault", ["", "tag", "arch", "crc", "missing", "duplicate", "foreign-version", "empty-exe"]
)
def test_package_contents_identity_and_failure_cleanup(tmp_path, fault):
    cache = tmp_path / "docker saves"
    cache.mkdir()
    clients = cache / "desktop-clients"
    clients.mkdir()
    (clients / DMG.replace("1.2.3", "1.2.2")).write_bytes(b"older installer")
    if fault != "foreign-version":
        (clients / DMG).write_bytes(b"macOS")
    (clients / EXE).write_bytes(b"" if fault == "empty-exe" else b"Windows")
    out = tmp_path / "candidate"
    out.mkdir()
    # A failed candidate refresh must preserve both files from the last success.
    (out / NAME).write_bytes(b"old")
    write_sum(out, NAME, b"old")
    rows = []
    for role in ("app", "im", "pg", "edge"):
        ref = f"moss-offline/{role}:example"
        image = cache / f"{role}.tar.gz"
        arch = "arm64" if fault == "arch" and role == "pg" else "amd64"
        saved_ref = "docker.io/" + ref if role == "pg" else ref
        ident = docker_save(image, saved_ref, arch, oci=role != "app")
        if fault == "tag" and role == "im":
            ref += "-wrong"
        rows.append(f"{role} {ref} {ident}\n")
    image = cache / "edge.tar.gz"
    if fault == "crc":
        image.write_bytes(image.read_bytes()[:-6])
    if fault == "missing":
        image.unlink()
    if fault == "duplicate":
        rows.append(rows[0])
    (cache / "images.tsv").write_text("".join(rows))
    result = run(
        ["bash", ROOT / "tools/package_offline_compose.sh", TAG, "a" * 40, "b" * 64, cache, out],
        tmp_path,
        umask=0o077,
    )
    assert not list(out.glob(".pack.*"))
    if fault:
        assert result.returncode != 0
        assert (out / NAME).read_bytes() == b"old"
    else:
        success(result)
        with tarfile.open(out / NAME) as archive:
            assert all(member.uid == member.gid == 0 for member in archive.getmembers())
            assert f"{NAME.removesuffix('.tar.gz')}/config/site.env" not in archive.getnames()
            for helper in (
                "initialize.py",
                "im-migrations.json",
                "check_customer_pg.py",
                "restore_monolith.py",
                "migrate_resources.py",
                "migrate_resources.md",
                "site_migration.py",
                "site_backup.py",
                "site_backup.md",
                "upgrade_sync.py",
                "upgrade_database.py",
                "upgrade_host.py",
                "legacy_config.py",
            ):
                assert (
                    archive.getmember(f"{NAME.removesuffix('.tar.gz')}/compose/{helper}").mode
                    & 0o004
                )
            archive.extractall(out, filter="data")
        bundle = out / NAME.removesuffix(".tar.gz")
        checker = bundle / "compose/image-check"
        assert os.access(checker, os.X_OK)
        with checker.open("rb") as binary:
            header = binary.read(20)
        assert header.startswith(b"\x7fELF\x02\x01") and header[18:20] == b"\x3e\x00"
        sums = (bundle / "SHA256SUMS").read_text()
        for required in (
            "compose/im-migrations.json",
            "compose/local_config.py",
            "compose/worker_join.py",
            "config/site.env.template",
            "upgrade.sh",
            "site_upgrade.sh",
            "upgrade_files.sh",
            "verify.sh",
            "compose/upgrade_sync.py",
            "compose/upgrade_database.py",
            "compose/upgrade_host.py",
            "compose/legacy_config.py",
            "compose/site_backup.py",
            "compose/migrate_resources.py",
            "compose/site_migration.py",
            "compose/image-check",
        ):
            assert f"  ./{required}\n" in sums
        template = (bundle / "config/site.env.example").read_text()
        assert "RESOURCE_PROFILE=" not in template
        assert "sandbox_cpus" not in template
        assert "sandbox_pids_limit" not in template
        workers = next(line for line in template.splitlines() if line.startswith("WORKERS="))
        (worker,) = json.loads(workers.removeprefix("WORKERS=").strip("'"))
        assert set(worker) == {
            "id",
            "ip",
            "port",
            "sandbox_slots",
            "tasks_per_sandbox",
            "sandbox_memory",
        }
        success(run(["sha256sum", "-c", "SHA256SUMS"], bundle))
        for handbook in ("README-运维.md", "架构说明.md", "旧版签发运维.md"):
            source = ROOT / "docker/enterprise/offline" / handbook
            assert (bundle / handbook).read_bytes() == source.read_bytes()
        guide = (bundle / "README-运维.md").read_text()
        assert "sudo ./start.sh" in guide and "sudo ./deploy.sh join-code" in guide
        assert "](旧版签发运维.md)" in guide
        for obsolete in ("--prepare-site", "enrollment/outbox", "./deploy.sh --role"):
            assert obsolete not in guide
        manifest = json.loads((bundle / "manifest.json").read_bytes())
        assert (manifest["revision"], manifest["source_sha256"]) == ("a" * 40, "b" * 64)
        assert set(manifest["images"]) == {"app", "im", "pg", "edge"}
        sql = (ROOT / "services/communication/migrations").glob("*.sql")
        expected = sorted(int(item.name.split("_", 1)[0]) for item in sql)
        assert json.loads((bundle / manifest["im_migrations"]).read_bytes()) == expected
        sizes = dict(
            line.split() for line in (bundle / "images/sizes.tsv").read_text().splitlines()
        )
        for role in ("app", "im", "pg", "edge"):
            raw = (cache / f"{role}.tar.gz").read_bytes()
            assert int(sizes[role]) == len(gzip.decompress(raw))
        assert (bundle / "images/app.tar.gz").read_bytes() == (cache / "app.tar.gz").read_bytes()
        for script in (ROOT / "docker/enterprise/offline").glob("*.sh"):
            packaged = bundle / script.name
            if script.name == "init-databases.sh":
                assert not packaged.exists()
                packaged = bundle / "compose" / script.name
            assert packaged.stat().st_mode & 0o111
            assert packaged.read_bytes() == script.read_bytes()
        packaged_clients = bundle / "desktop-clients"
        assert {f.name for f in packaged_clients.iterdir()} == {DMG, EXE}
        assert {
            line.split("  ")[1] for line in (bundle / "clients.sha256").read_text().splitlines()
        } == {DMG, EXE}
        success(run(["sha256sum", "-c", "../clients.sha256"], packaged_clients))
        for name in (DMG, EXE):
            assert (packaged_clients / name).read_bytes() == (clients / name).read_bytes()
    success(run(["sha256sum", "-c", NAME + ".sha256"], out))


@pytest.mark.parametrize(
    "helper",
    ["site_migration.py", "local_config.py", "worker_join.py", "initialize.py", "render.py"],
)
def test_packager_requires_runtime_helpers(tmp_path, helper):
    tools = tmp_path / "tools"
    tools.mkdir()
    package = tools / "package_offline_compose.sh"
    shutil.copy(ROOT / "tools" / package.name, package)
    enterprise = tmp_path / "docker/enterprise"
    (enterprise / "offline").mkdir(parents=True)
    shutil.copytree(ROOT / "docker/enterprise/offline", enterprise / "offline", dirs_exist_ok=True)
    shutil.copy(ROOT / "docker/enterprise/init-databases.sh", enterprise)
    (tmp_path / "src").symlink_to(ROOT / "src", target_is_directory=True)
    (enterprise / "offline" / helper).unlink()
    (tmp_path / "desktop-clients").mkdir()
    result = run(["bash", package, TAG, "a" * 40, "b" * 64, tmp_path, tmp_path / "out"], tmp_path)
    assert result.returncode != 0
    assert f"Missing or empty site upgrade tool: compose/{helper}" in result.stderr
    assert not list((tmp_path / "out").iterdir())


def write_installers(clients, version, brand):
    for template in (DMG, EXE):
        name = template.replace(TAG[1:], version)
        payload = name.encode()
        (clients / name).write_bytes(payload)
        (clients / (name + ".brand.json")).write_text(
            json.dumps(
                {
                    "installer": name,
                    "brand": brand,
                    "version": version,
                    "sha256": hashlib.sha256(payload).hexdigest(),
                }
            )
        )


def test_worker_build_uses_a_separate_release_and_base_desktop_clients(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    clients = cache / "desktop-clients"
    clients.mkdir(parents=True)
    write_installers(clients, TAG[1:], "mosswork")
    images = []
    for role in ("app", "im", "pg", "edge"):
        ref = f"moss-offline/{role}:1.2.3-worker.abcdef012345"
        ident = docker_save(cache / f"{role}.tar.gz", ref)
        images.append(f"{role} {ref} {ident}\n")
    (cache / "images.tsv").write_text("".join(images))
    tag = TAG + "+worker.abcdef012345"
    archive = NAME.replace(TAG, tag)
    out = tmp_path / "delivery"
    out.mkdir()
    (out / NAME).write_bytes(b"prior release")
    pack = ROOT / "tools/package_offline_compose.sh"
    success(run(["bash", pack, tag, "a" * 40, "b" * 64, cache, out], tmp_path))
    assert (out / NAME).read_bytes() == b"prior release"
    success(run(["sha256sum", "-c", archive + ".sha256"], out))
    fetched = tmp_path / "fetched"
    success(run(["bash", FETCH, "--tag", tag, "--from-dir", out, "--output", fetched], tmp_path))
    helpers = ROOT / "docker/enterprise/offline"
    lifecycle = runpy.run_path(str(helpers / "lifecycle_package.py"))
    name = lifecycle["unpack"](fetched / archive, tmp_path / "stage")
    assert name == archive.removesuffix(".tar.gz")
    bundle = tmp_path / "stage" / name
    assert lifecycle["verify_bundle"](bundle, TAG) == tag
    assert lifecycle["verify_bundle"](bundle, tag) == tag
    with pytest.raises(ValueError, match="Downgrade"):
        lifecycle["verify_bundle"](bundle, "v1.2.4")
    # Import the real helpers without adding bytecode to the verified release.
    monkeypatch.setattr("sys.dont_write_bytecode", True)
    monkeypatch.syspath_prepend(str(bundle / "compose"))
    manage = runpy.run_path(str(bundle / "compose/manage.py"))
    destination = tmp_path / "installed"
    manage["install_clients"](bundle, bundle / "desktop-clients", destination)
    manage["install_clients"](bundle, tmp_path / "no-source", destination)
    for name in (DMG, EXE):
        assert (destination / name).read_bytes() == name.encode()
    sums = bundle / "SHA256SUMS"
    lines = sums.read_text().splitlines(keepends=True)
    (bundle / "compose/im-migrations.json").unlink()
    sums.write_text(
        "".join(line for line in lines if not line.endswith("./compose/im-migrations.json\n"))
    )
    with pytest.raises(ValueError, match="Incomplete release checksum manifest"):
        lifecycle["verify_bundle"](bundle, tag)
    manifest = bundle / "manifest.json"
    metadata = json.loads(manifest.read_bytes())
    del metadata["im_migrations"]
    manifest.write_text(json.dumps(metadata))

    def refresh_checksum(path):
        suffix = f"  ./{path.relative_to(bundle).as_posix()}\n"
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        sums.write_text(
            "".join(
                digest + suffix if line.endswith(suffix) else line
                for line in sums.read_text().splitlines(keepends=True)
            )
        )

    refresh_checksum(manifest)
    # Dropping both index and declaration must fail even with recomputed checksums.
    with pytest.raises(ValueError, match="im_migrations"):
        lifecycle["verify_bundle"](bundle, tag)
    # Old im-ready only read the DB and did not mount a JSON file.
    initialize = bundle / "compose/initialize.py"
    initialize.write_text('query = "SELECT version FROM public.schema_migrations"\n')
    refresh_checksum(initialize)
    with pytest.raises(ValueError, match="im_migrations"):
        lifecycle["verify_bundle"](bundle, tag, hashes_checked=True)
    render = bundle / "compose/render.py"
    render.write_text('command = ["python", "/initialize.py", "--wait-im"]\n')
    refresh_checksum(render)
    assert lifecycle["verify_bundle"](bundle, tag) == tag
    for suffix in ("+worker.", "+worker.zzzzzzzz", "+worker.a/../b", "+worker.abcdef0+more"):
        assert (
            run(["bash", pack, TAG + suffix, "a" * 40, "b" * 64, cache, out], tmp_path).returncode
            == 2
        )
        with pytest.raises(ValueError, match="Cannot compare"):
            lifecycle["version_key"](TAG + suffix)


@pytest.mark.parametrize("damaged", [False, True])
def test_candidate_requires_official_version_matched_checksums(tmp_path, damaged):
    official = tmp_path / "official"
    official.mkdir()
    for name in (DMG, EXE):
        (official / name).write_bytes(name.encode())
    sums = run(["sha256sum", DMG, EXE], official)
    success(sums)
    (official / "SHA256SUMS.txt").write_text(sums.stdout)
    if damaged:
        (official / DMG).write_bytes(b"modified")
    gh = tmp_path / "gh"
    gh.write_text(
        "#!/bin/bash\nset -eu\n"
        f'[[ "$*" == "release download {TAG} --repo sudoprivacy/mosswork --pattern {DMG} '
        f'--pattern {EXE} --pattern SHA256SUMS.txt" ]]\n'
        'cp "$OFFICIAL"/* .\n'
    )
    gh.chmod(0o755)
    verify = step("bundle", "Verify matching official installers for the offline candidate")
    result = run(
        ["bash", "-c", verify["run"]],
        tmp_path,
        RUNNER_TEMP=str(tmp_path),
        OFFICIAL=str(official),
        RELEASE_TAG=TAG,
        RELEASE_VERSION=TAG[1:],
        PATH=str(tmp_path) + os.pathsep + os.environ["PATH"],
    )
    assert (result.returncode == 0) == (not damaged), result.stderr


@pytest.mark.parametrize("result", ["passed", "skipped", "missing"])
def test_site_migration_release_gate_requires_real_results(tmp_path, result):
    gate = step("source", "Require automatic site migration on PostgreSQL")
    assert "github.ref_type == 'tag' && !inputs.qualify_clients_only" in gate["if"]
    assert "|| inputs.offline_bundle_only" in gate["if"]
    assert gate["working-directory"] == "${{ runner.temp }}/source"
    assert not gate.get("continue-on-error")
    assert "MOSSWORK_IM_TEST_DATABASE_URL" in gate["run"]
    assert "test_site_upgrade.py" in gate["run"] and "test_site_migration.py" in gate["run"]
    assert "test_site_deploy.py" in gate["run"]
    assert 'export PATH="$bin:$PATH"' in gate["run"]
    for suite in ("test_upgrade_sync.py", "test_upgrade_database.py", "test_upgrade_files.py"):
        assert f"tests/unit/deployment/{suite}" in gate["run"]
    report = tmp_path / "result.xml"
    command = '<testcase name="test_site_migration_command"/>'
    resume = (
        '<testcase name="test_automatic_site_migration_and_resume"/>'
        '<testcase name="test_simultaneous_hosts_and_resume"/>'
        '<testcase name="test_upgrade_backup_and_restore"/>'
        '<testcase name="test_stopped_files_recoverable_and_idempotent"/>'
    )
    if result == "skipped":
        command = '<testcase name="test_site_migration_command"><skipped/></testcase>'
    if result == "missing":
        command = ""
    report.write_text(f"<testsuite>{command}{resume}</testsuite>")
    check = gate["run"].split("<<'PY'\n", 1)[1].split("\nPY", 1)[0]
    execution = run(["python3", "-c", check, report], tmp_path)
    assert (execution.returncode == 0) == (result == "passed"), execution.stderr


def test_release_builds_images_in_parallel_and_downloads_only_installers_for_bundles():
    assert JOBS["image"]["needs"] == JOBS["client"]["needs"] == "source"
    assert set(JOBS["bundle"]["needs"]) == {"source", "image", "client"}
    assert "bundle" in JOBS["prepare-release"]["needs"]
    assert "prepare-release" in JOBS["publish"]["needs"]
    prefix = "${{ matrix.brand.prefix }}"
    installers = step("client", "Upload native installers")["with"]
    updates = step("client", "Upload native update payload and build record")["with"]
    staged = step("bundle", "Stage native installers from this release build")["with"]
    assert staged["pattern"] == prefix + "client-installers-*"
    assert installers["name"].startswith(prefix + "client-installers-")
    assert "*.brand.json" in installers["path"]
    assert "*.dmg\n" in installers["path"]
    assert "mosswork-company-windows-amd64-" in installers["path"]
    assert updates["name"].startswith(prefix + "client-updates-")
    assert "*-update.zip\n" in updates["path"] and "*-update.exe\n" in updates["path"]
    assert any(
        stage.get("with", {}).get("pattern")
        == "{" + prefix + "client-installers-*," + prefix + "client-updates-*}"
        for stage in JOBS["prepare-release"]["steps"]
    )


def test_offline_delivery_runs_embedded_web_check(tmp_path):
    from octop import __version__
    from octop.branding import build_brand

    smoke = step("bundle", "Check local client delivery in the offline image")
    check = smoke["run"].split("<<'PY'\n", 1)[1].split("\nPY", 1)[0]
    check = check.replace('"/data/.mosswork"', repr(str(tmp_path)))
    clients = tmp_path / "clients"
    clients.mkdir()
    write_installers(clients, __version__, build_brand())
    success(
        run(
            [sys.executable, "-B", "-c", check],
            tmp_path,
            RELEASE_VERSION=__version__,
            PRERELEASE="false",
            MOSSWORK_BUILD_BRAND=build_brand(),
            MOSSWORK_ENTERPRISE_RELEASE_SOURCE=str(clients),
            MOSSWORK_DESKTOP_UPDATE_SOURCE="local",
            MOSSWORK_COMPANY_URL="https://offline.example.test",
        )
    )


@pytest.mark.parametrize("archive_type", ["compose", "whole", "split", "missing-part"])
def test_offline_delivery_checks_the_transferred_image(tmp_path, archive_type):
    assets = tmp_path / "assets"
    assets.mkdir()
    source = b"public source"
    (assets / f"mosswork-source-{TAG}.tar.gz").write_bytes(source)
    app = f"moss-server:{TAG[1:]}"
    archive = tmp_path / "installer" / f"moss-server-images-{TAG}-linux-amd64.tar.gz"
    if archive_type == "compose":
        app = "moss-offline/app:123456"
        archive = tmp_path / "compose-images" / "app.tar.gz"
        archive.parent.mkdir()
        (archive.parent / "images.tsv").write_text(f"app {app} sha256:123456\n")
    else:
        archive.parent.mkdir()
    if archive_type in {"split", "missing-part"}:
        archive.with_suffix(".gz.parts").write_text("2\n")
        archive.with_suffix(".gz.part000").write_bytes(b"image")
        if archive_type == "split":
            archive.with_suffix(".gz.part001").write_bytes(b" bytes")
    else:
        archive.write_bytes(b"image bytes")

    docker = tmp_path / "docker"
    docker.write_text(
        "#!/bin/bash\nset -eu\n"
        'case "$1 $2" in\n'
        '  "image load")\n'
        '    if [[ $# == 2 ]]; then loaded=$(cat); else loaded=$(cat "$4"); fi\n'
        '    [[ "$loaded" == "image bytes" ]] ;;\n'
        '  "image inspect") [[ "$5" == "$EXPECTED_APP" ]]; echo "$SOURCE_SHA" ;;\n'
        '  "run --rm") [[ "${@: -3:1}" == "$EXPECTED_APP" ]]; cat >/dev/null ;;\n'
        "  *) exit 1 ;;\n"
        "esac\n"
    )
    docker.chmod(0o755)
    smoke = step("bundle", "Check local client delivery in the offline image")
    result = run(
        ["bash", "-c", smoke["run"]],
        tmp_path,
        RUNNER_TEMP=str(tmp_path),
        RELEASE_TAG=TAG,
        RELEASE_VERSION=TAG[1:],
        IMAGE_ARCH="amd64",
        BRANCH_INSTALLER=str(archive_type != "compose").lower(),
        EXPECTED_APP=app,
        SOURCE_SHA=hashlib.sha256(source).hexdigest(),
        PATH=str(tmp_path) + os.pathsep + os.environ["PATH"],
    )
    if archive_type == "missing-part":
        assert result.returncode != 0
    else:
        success(result)


@pytest.mark.parametrize("probe", [False, True])
def test_render_web_mounts_installed_clients_read_only(tmp_path, monkeypatch, probe):
    scripts = ROOT / "docker/enterprise/offline"
    monkeypatch.syspath_prepend(str(scripts))
    import provisioning
    import render

    example = (scripts / "config/site.env.example").read_text()
    site = tmp_path / "site.env"
    site.write_text(
        "\n".join(
            f"DATA_ROOT={tmp_path}/data" if line.startswith("DATA_ROOT=") else line
            for line in example.splitlines()
        )
    )
    settings = provisioning.config(site)
    monkeypatch.setattr(render, "material", lambda *_: {"identity": "im", "db": "db"})
    monkeypatch.setattr(os, "chown", lambda *_: None)
    monkeypatch.setattr(os, "fchown", lambda *_: None)
    root = tmp_path / "scratch" if probe else Path(settings["DATA_ROOT"])
    web = render.render(
        settings,
        ["web"],
        root,
        tmp_path / "release",
        {"app": {"ref": "test"}},
        "1000",
    )["services"]["web"]
    assert web["ports"] == ["18080:8088"]
    assert web["environment"]["MOSSWORK_CONTROL_URL"] == "http://" + settings["CONTROL_ENDPOINT"]
    source = web["environment"]["MOSSWORK_ENTERPRISE_RELEASE_SOURCE"]
    assert source == "/data/.mosswork/desktop-clients"
    assert f"{root}/desktop-clients:{source}:ro" in web["volumes"]
    assert (root / "web" / "app" / "desktop-clients").is_dir()
    assert web["environment"]["MOSSWORK_DESKTOP_UPDATE_SOURCE"] == "local"


@pytest.mark.parametrize("update_source", ["local", "cos"])
async def test_web_serves_native_downloads_and_local_updates(tmp_path, monkeypatch, update_source):
    from octop.api.enterprise import build_web_app
    from octop.api.routers import auth, update
    from octop.config import MossworkConfig

    monkeypatch.setattr(auth, "__version__", TAG[1:])
    monkeypatch.setattr(update, "__version__", TAG[1:])
    origin = "http://company.test:8080"
    config = MossworkConfig(company_url=origin, desktop_update_source=update_source)
    clients = tmp_path / config.enterprise_release_source
    clients.mkdir()
    for name in (DMG, EXE):
        (clients / name).write_bytes(name.encode())
    paths = SimpleNamespace(root=tmp_path)
    server = SimpleNamespace(
        _started=True,
        paths=paths,
        config=config,
        services=SimpleNamespace(config=config, paths=paths, settings_repo={}, secret_repo={}),
    )
    from octop.api import download_guard

    monkeypatch.setattr(
        download_guard, "image_challenge", lambda: ("QA123", "data:image/png;base64,...")
    )

    def unexpected_upstream(request):
        pytest.fail(f"Forwarded desktop request to {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected_upstream)) as upstream:
        app = build_web_app(
            server, "http://worker", control_url="http://control", runtime_client=upstream
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=origin
        ) as web:
            listing = await web.get("/api/auth/client-downloads")
            assert listing.status_code == 200
            for platform, name in (("macos", DMG), ("windows", EXE)):
                assert (await web.get(listing.json()[f"{platform}_url"])).status_code == 403
                challenge = await web.post(
                    "/api/auth/client-downloads/challenge",
                    json={"platform": platform, "version": TAG[1:]},
                )
                challenge.raise_for_status()
                verify = await web.post(
                    "/api/auth/client-downloads/verify",
                    json={
                        "challenge_id": challenge.json()["challenge_id"],
                        "captcha_token": "QA123",
                    },
                )
                verify.raise_for_status()
                download = await web.get(verify.json()["url"])
                assert download.status_code == 200
                assert download.content == name.encode()
            assert (
                await web.get("/api/auth/client-downloads/windows?version=0.0.0")
            ).status_code == 404
            if update_source != "local":
                return
            feed = await web.get("/api/update/desktop/latest/desktop-update.json")
            assert feed.status_code == 200
            assert feed.json()["version"] == TAG[1:]
            artifacts = {a["platform"]: a for a in feed.json()["artifacts"]}
            for platform, name in (("darwin", DMG), ("windows", EXE)):
                artifact = artifacts[platform]
                payload = await web.get(urljoin(str(feed.url), artifact["url"]))
                assert payload.status_code == 200
                assert len(payload.content) == artifact["size"]
                assert hashlib.sha256(payload.content).digest() == base64.b64decode(
                    artifact["digest"]
                )
                with zipfile.ZipFile(io.BytesIO(payload.content)) as archive:
                    assert (
                        archive.read("mosswork-install/payload/server-url.txt")
                        == (origin + "\n").encode()
                    )
                    assert (
                        archive.read("mosswork-install/payload/mosswork" + Path(name).suffix)
                        == name.encode()
                    )
            (clients / DMG).unlink()
            assert (await web.get("/api/auth/client-downloads")).status_code == 404
            assert (await web.get(feed.url)).status_code == 404


@pytest.fixture
def release(tmp_path):
    assets = tmp_path / "release files"
    assets.mkdir()
    requests = []
    errors = {}

    class Handler(http.server.SimpleHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path.lstrip("/"))
            if self.path in errors:
                self.send_error(errors[self.path])
            else:
                super().do_GET()

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(Handler, directory=str(assets))
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    output = tmp_path / "delivery"
    output.mkdir()

    base_url = f"http://127.0.0.1:{server.server_port}"

    def fetch(**env):
        return run(
            ["bash", FETCH, "--tag", TAG, "--output", output],
            tmp_path,
            MOSSWORK_RELEASE_BASE=base_url,
            NO_PROXY="127.0.0.1",
            **env,
        )

    try:
        yield assets, output, fetch, requests, errors
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def prepare(assets, payload, limit):
    (assets / NAME).write_bytes(payload)
    write_sum(assets, NAME, payload)
    shutil.copy(FETCH, assets)
    config = step("prepare-release", "Prepare offline GitHub assets")
    assert config["env"] == {"ASSET_LIMIT_BYTES": str(2**31), "PART_BYTES": str(2**30)}
    success(
        run(
            ["bash", "-c", config["run"]],
            assets,
            RELEASE_TAG=TAG,
            ASSET_LIMIT_BYTES=str(limit),
            PART_BYTES=str(limit // 2),
        )
    )


@pytest.mark.parametrize("size", [99, 100, 101])
def test_release_threshold_fetches_verified_archive(release, size):
    assets, output, fetch, *_ = release
    data = bytes(range(size))
    prepare(assets, data, 100)
    assert (assets / NAME).exists() == (size < 100)
    success(fetch())
    assert (output / NAME).read_bytes() == data
    success(run(["sha256sum", "-c", NAME + ".sha256"], output))


def test_missing_corrupt_and_resumed_parts(release):
    assets, output, fetch, requests, *_ = release
    data = bytes(range(123))
    prepare(assets, data, 100)
    first, second, third = sorted(assets.glob("*.part[0-9][0-9][0-9]"))
    correct = second.read_bytes()
    second.unlink()
    assert fetch().returncode != 0
    assert not (output / NAME).exists()
    assert (output / first.name).read_bytes() == first.read_bytes()
    second.write_bytes(b"corrupt")
    assert fetch().returncode != 0
    assert not (output / second.name).exists()
    second.write_bytes(correct)
    requests.clear()
    success(fetch())
    assert requests == [NAME + ".sha256", NAME + ".parts.sha256", second.name, third.name]
    assert not list(output.glob(".fetch.*"))
    requests.clear()
    success(fetch())
    assert requests == [NAME + ".sha256"]


@pytest.mark.parametrize(
    "fault",
    ["empty", "unordered", "gap", "extra", "wrong-name", "wrong-whole", "http", "single-corrupt"],
)
def test_failure_preserves_previous_delivery(release, fault):
    assets, output, fetch, requests, errors = release
    data = bytes(range(123))
    prepare(assets, data, 200 if fault == "single-corrupt" else 100)
    index = assets / (NAME + ".parts.sha256")
    if fault in {"empty", "unordered", "gap", "extra"}:
        lines = index.read_text().splitlines()
        modified = {
            "empty": [],
            "unordered": lines[::-1],
            "gap": lines[1:],
            "extra": [lines[0] + " tail"],
        }
        index.write_text("\n".join(modified[fault]))
    elif fault == "wrong-name":
        (assets / (NAME + ".sha256")).write_text("a" * 64 + "  unrelated-file\n")
    elif fault == "wrong-whole":
        write_sum(assets, NAME, b"incorrect source")
    elif fault == "http":
        errors["/" + index.name] = 403
    else:
        (assets / NAME).write_bytes(b"truncated")
    (output / NAME).write_bytes(b"previous delivery")
    (output / (NAME + ".sha256")).write_text("previous checksum")
    assert fetch().returncode != 0
    assert (output / NAME).read_bytes() == b"previous delivery"
    assert (output / (NAME + ".sha256")).read_text() == "previous checksum"
    assert not list(output.glob(".fetch.*"))
    if fault == "http":
        assert NAME not in requests


def test_reassembly_space_before_writing_output(tmp_path):
    assets = tmp_path / "assets"
    assets.mkdir()
    prepare(assets, b"x" * 2048, 2048)
    low_space = tmp_path / "df"
    low_space.write_text("#!/bin/sh\necho 'disk 1024 1023 1 99% /'\n")
    low_space.chmod(0o755)
    result = run(
        ["bash", FETCH, "--tag", TAG, "--from-dir", assets, "--output", tmp_path],
        tmp_path,
        PATH=str(tmp_path) + os.pathsep + os.environ["PATH"],
    )
    assert result.returncode != 0
    assert "need 2048 bytes, available 1024" in result.stderr
    assert not (tmp_path / NAME).exists()
    assert not list(tmp_path.glob(".fetch.*"))


def test_release_publishes_only_to_github():
    publish = step("publish", "Publish GitHub Release")
    assert "gh release upload" in publish["run"]
    assert "gh release edit" in publish["run"]
    assert "fetch-bundle.sh" in publish["run"]
    for job in JOBS.values():
        for release_step in job.get("steps", []):
            assert "coscmd" not in release_step.get("run", "")
    assert not (ROOT / ".github/workflows/mosswork-cos-publish.yml").exists()
