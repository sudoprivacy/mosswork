"""Execute the release shell entry points against a stateful fake Docker CLI."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Deployment uses POSIX shell")
SCRIPTS = Path(__file__).resolve().parents[3] / "docker/enterprise"


@pytest.fixture
def shell_deployment(tmp_path):
    binary = tmp_path / "bin"
    binary.mkdir()
    docker = binary / "docker"
    docker.write_text(
        f"#!{sys.executable}\n"
        + r"""
import json, os, pathlib, sys
args = sys.argv[1:]
root = pathlib.Path(os.environ['DEPLOY_TEST_ROOT'])
with (root / 'calls.jsonl').open('a') as stream:
    stream.write(json.dumps(args) + '\n')
if os.environ.get('DEPLOY_TEST_FAILURE') in args:
    raise SystemExit('requested Docker failure')
if args[:1] != ['compose']:
    raise SystemExit(0)
data = pathlib.Path(os.environ.get('MOSSWORK_DATA_ROOT', root / 'data'))
users = data / '.fake-users'
if args[-2:] == ['config', '--images']:
    print(os.environ['MOSSWORK_APP_IMAGE'])
    print(os.environ['MOSSWORK_IM_IMAGE'])
    print(os.environ['MOSSWORK_ENTERPRISE_IMAGE'])
    print('postgres:17.11-bookworm')
    if any(path.endswith('/compose.monitoring-release.yml') for path in args):
        print('prom/prometheus:fixture')
elif 'psql' in args:
    if 'to_regclass' in args[-1]:
        print('t' if users.exists() else 'f')
    else:
        print('1' if users.exists() else '0')
elif 'init' in args:
    users.touch()
"""
    )
    docker.chmod(0o755)
    bundle = tmp_path / "deployment"
    shutil.copytree(SCRIPTS, bundle)
    releases = bundle / "desktop-clients"
    releases.mkdir()
    for version in ("0.0.3", "0.0.4"):
        for name in (
            f"mosswork-company-windows-amd64-{version}.exe",
            f"mosswork-company-macos-arm64-{version}.dmg",
        ):
            (releases / name).write_bytes(name.encode())
    install = tmp_path / "nested parent" / "installation"
    env = {key: value for key, value in os.environ.items() if not key.startswith("MOSSWORK_")}
    env.update(PATH=str(binary) + os.pathsep + env["PATH"], DEPLOY_TEST_ROOT=str(tmp_path))

    def run(
        version="v0.0.3",
        *,
        failure="",
        upgrade=False,
        directory=install,
        script=None,
        source=bundle,
        bind=None,
        monitoring=False,
    ):
        if script:
            command = ["bash", str(directory / script)]
        else:
            command = [
                "bash",
                str(source / "deploy.sh"),
                "--version",
                version,
                "--install-dir",
                str(directory),
            ]
            if upgrade:
                command.append("--upgrade")
            if monitoring:
                command.append("--with-monitoring")
            if bind is not None:
                command.extend(["--bind", bind])
        return subprocess.run(
            command,
            env={**env, "DEPLOY_TEST_FAILURE": failure},
            capture_output=True,
            text=True,
            timeout=30,
        )

    def calls():
        return [json.loads(line) for line in (tmp_path / "calls.jsonl").read_text().splitlines()]

    return install, run, calls


def test_first_install_and_restart_keep_secrets_private(shell_deployment, tmp_path):
    install, run, calls = shell_deployment
    result = run()
    assert result.returncode == 0, result.stderr
    for name in (
        "mosswork-company-windows-amd64-0.0.3.exe",
        "mosswork-company-macos-arm64-0.0.3.dmg",
    ):
        assert (install / "data/desktop-clients" / name).read_bytes() == (
            tmp_path / "deployment/desktop-clients" / name
        ).read_bytes()
    config = (install / ".env").read_text()
    initial = (install / "initial-admin.json").read_bytes()
    password = json.loads(initial)["password"]
    assert "MOSSWORK_BIND_ADDRESS=0.0.0.0" in config
    for name in (".env", "deployment.env", "initial-admin.json", "data/secrets/im_identity"):
        assert (install / name).stat().st_mode & 0o777 == 0o600
    assert not (install / ".deployment-runtime.env").exists()
    assert not (install / "current").readlink().is_absolute()
    assert (install / "docker-compose.yml").is_file()
    # PostgreSQL executes this bind-mounted script as the container's postgres user.
    assert (install / "current/init-databases.sh").stat().st_mode & 0o777 == 0o755
    deploy_calls = calls()
    compose_file = str((install / "current/compose.release.yml").resolve())
    assert deploy_calls[-1][deploy_calls[-1].index("-f") + 1] == compose_file
    compose = [
        "compose",
        "--project-name",
        "moss-server",
        "--env-file",
        str(install / ".env"),
        "--file",
        compose_file,
        "--file",
        str((install / "current/compose.monitoring.yml").resolve()),
        "--file",
        str((install / "current/compose.monitoring-release.yml").resolve()),
    ]
    assert run(script="stop.sh").returncode == 0
    result = run(script="start.sh")
    assert result.returncode == 0, result.stderr
    assert calls()[len(deploy_calls) :] == [
        [*compose, "down"],
        [*compose, "up", "-d", "--no-build", "--wait", "--wait-timeout", "300"],
    ]
    assert (install / "initial-admin.json").read_bytes() == initial
    assert (install / ".env").read_text() == config
    assert sum("init" in call for call in calls()) == 1
    assert password not in json.dumps(calls())
    assert (install / "data/.fake-users").exists()


@pytest.mark.parametrize("failure", ["inspect", "--migrate", "1200"])
def test_failed_first_install_resumes_without_rotating_keys(shell_deployment, failure):
    install, run, calls = shell_deployment
    assert run(failure=failure).returncode != 0
    key = (install / "data/secrets/im_identity").read_bytes()
    result = run()
    assert result.returncode == 0, result.stderr
    assert (install / "data/secrets/im_identity").read_bytes() == key
    assert sum("init" in call for call in calls()) == 1


@pytest.mark.parametrize(
    ("bind", "configured", "expected"),
    [
        ("10.23.45.67", "", "10.23.45.67"),
        ("172.31.0.2", "", "172.31.0.2"),
        ("192.168.1.2", "", "192.168.1.2"),
        ("0.0.0.0", "", ""),
        ("127.0.0.1", "", ""),
        ("172.32.0.2", "", ""),
        ("10.23.45.67", "console.example.test", "console.example.test"),
    ],
)
def test_first_install_persists_lan_host(shell_deployment, bind, configured, expected):
    install, run, _ = shell_deployment
    install.mkdir(parents=True)
    (install / ".env").write_text(f"MOSSWORK_ENTERPRISE_LAN_HOST={configured}\n")
    result = run(bind=bind)
    assert result.returncode == 0, result.stderr
    config = (install / ".env").read_text().splitlines()
    assert [line for line in config if line.startswith("MOSSWORK_ENTERPRISE_LAN_HOST=")] == (
        [f"MOSSWORK_ENTERPRISE_LAN_HOST={expected}"] if expected else []
    )


def test_https_proxy_upgrade_retains_public_port(shell_deployment):
    install, run, _ = shell_deployment
    install.mkdir(parents=True)
    env = install / ".env"
    env.write_text(
        "MOSSWORK_COMPANY_URL=https://login.example.test/\n"
        "MOSSWORK_ENTERPRISE_PORT=18780\n"
        "MOSSWORK_ENTERPRISE_PUBLIC_PORT=8780\n"
    )
    assert run(bind="10.0.0.4").returncode == 0
    assert run("v0.0.4", upgrade=True).returncode == 0
    config = env.read_text()
    assert "MOSSWORK_COMPANY_URL=https://login.example.test/\n" in config
    assert "MOSSWORK_ENTERPRISE_PUBLIC_PORT=8780\n" in config
    assert "MOSSWORK_ENTERPRISE_PORT=18780\n" in config
    assert "MOSSWORK_ENTERPRISE_LAN_HOST=" not in config


def test_upgrade_checks_database_and_only_commits_after_health(shell_deployment):
    install, run, calls = shell_deployment
    assert run().returncode == 0
    # Simulate a pre-shell installation, which has no local initialized marker.
    (install / "deployment.env").unlink()
    (install / ".env").rename(install / "deployment.env")
    config = (install / "deployment.env").read_bytes()
    assert run("v0.0.4").returncode != 0
    assert run("v0.0.4", upgrade=True, failure="1200").returncode != 0
    assert (install / "deployment.env").read_bytes() == config
    assert (install / "current").resolve().name == "v0.0.3"
    result = run("v0.0.4", upgrade=True)
    assert result.returncode == 0, result.stderr
    assert "moss-server:0.0.4" in (install / ".env").read_text()
    assert (install / "current").resolve().name == "v0.0.4"
    assert sum("init" in call for call in calls()) == 1
    assert (install / "current/.monitoring-enabled").is_file()
    assert any(arg.endswith("/compose.monitoring.yml") for call in calls() for arg in call)


def test_monitoring_starts_by_default_and_survives_upgrade_and_daily_lifecycle(shell_deployment):
    install, run, calls = shell_deployment
    assert run().returncode == 0
    current = install / "current"
    assert (current / ".monitoring-enabled").is_file()
    assert (current / "monitoring/start-prometheus.sh").is_file()
    assert (current / "monitoring/start-prometheus.sh").stat().st_mode & 0o777 == 0o755
    assert (install / "monitoring/start-prometheus.sh").stat().st_mode & 0o777 == 0o755
    env_before = (install / ".env").read_bytes()
    assert b"MONITORING" not in env_before
    # A site installed before monitoring has no monitoring files or state.
    (current / ".monitoring-enabled").unlink()
    (current / "compose.monitoring.yml").unlink()
    (current / "compose.monitoring-release.yml").unlink()
    shutil.rmtree(current / "monitoring")
    before = len(calls())
    result = run("v0.0.4", upgrade=True, failure="prom/prometheus:fixture")
    assert result.returncode != 0
    assert "Docker image is not loaded" in result.stderr
    assert not any("stop" in call for call in calls()[before:])
    assert current.resolve().name == "v0.0.3"
    assert (install / ".env").read_bytes() == env_before

    assert run("v0.0.4", upgrade=True, failure="1200").returncode != 0
    assert not (install / "releases/v0.0.4/.monitoring-enabled").exists()
    assert current.resolve().name == "v0.0.3"

    result = run("v0.0.4", upgrade=True)
    assert result.returncode == 0, result.stderr
    assert (current / ".monitoring-enabled").is_file()
    assert (current / "monitoring/prometheus.yml").is_file()
    assert (install / "releases/v0.0.4/.monitoring-enabled").is_file()
    assert b"MONITORING" not in (install / ".env").read_bytes()
    for script, operation in (("stop.sh", "down"), ("start.sh", "up")):
        result = run(script=script)
        assert result.returncode == 0, result.stderr
        assert operation in calls()[-1]
        assert str((current / "compose.monitoring.yml").resolve()) in calls()[-1]
        assert str((current / "compose.monitoring-release.yml").resolve()) in calls()[-1]
    assert sum("init" in call for call in calls()) == 1


def test_deployment_accepts_the_legacy_monitoring_flag(shell_deployment):
    install, run, _ = shell_deployment
    result = run(monitoring=True)
    assert result.returncode == 0, result.stderr
    assert (install / "current/.monitoring-enabled").is_file()


def test_upgrade_from_published_client_directory(shell_deployment, tmp_path):
    install, run, calls = shell_deployment
    assert run().returncode == 0
    config = install / ".env"
    with config.open("a") as stream:
        stream.write("MOSSWORK_PACKAGED_CLIENT_SOURCE=desktop-clients/published-v0.0.3\n")
    credentials = (install / "initial-admin.json").read_bytes()
    clients = install / "data/desktop-clients"
    previous = clients / "bundle-old"
    previous.mkdir()
    (clients / "published-v0.0.3").symlink_to(previous.name, target_is_directory=True)
    for path in clients.glob("mosswork-company-*"):
        path.rename(previous / path.name)
        (tmp_path / "deployment/desktop-clients" / path.name).write_bytes(
            b"rebuilt " + path.name.encode()
        )

    result = run(upgrade=True)
    assert result.returncode == 0, result.stderr
    assert (
        "MOSSWORK_PACKAGED_CLIENT_SOURCE"
        not in (install / "current/compose.release.yml").read_text()
    )
    for old in previous.iterdir():
        assert (clients / old.name).read_bytes() == b"rebuilt " + old.read_bytes()
    assert (install / "initial-admin.json").read_bytes() == credentials
    assert sum("init" in call for call in calls()) == 1


def test_missing_installer_stops_upgrade_before_service_shutdown(shell_deployment, tmp_path):
    install, run, calls = shell_deployment
    assert run().returncode == 0
    before = len(calls())
    (tmp_path / "deployment/desktop-clients/mosswork-company-macos-arm64-0.0.4.dmg").unlink()
    result = run("v0.0.4", upgrade=True)
    assert result.returncode != 0
    assert "Missing matching client installer" in result.stderr
    assert (install / "current").resolve().name == "v0.0.3"
    assert not any("stop" in call for call in calls()[before:])


def test_stable_update_payloads_are_installed_with_the_feed(shell_deployment, tmp_path):
    install, run, _ = shell_deployment
    source = tmp_path / "deployment/desktop-clients"
    files = [
        "mosswork-company-windows-amd64-0.0.3-update.exe",
        "mosswork-company-macos-arm64-0.0.3-update.zip",
        "desktop-update-0.0.3.json",
    ]
    for name in files[1:]:
        (source / name).write_bytes(name.encode())
    result = run()
    assert result.returncode != 0
    target = install / "data/desktop-clients"
    assert not (target / files[-1]).exists()

    (source / files[0]).write_bytes(files[0].encode())
    result = run()
    assert result.returncode == 0, result.stderr
    for name in files:
        assert (target / name).read_bytes() == (source / name).read_bytes()


def test_copied_directory_uses_new_project_port_and_data(shell_deployment, tmp_path):
    install, run, calls = shell_deployment
    assert run().returncode == 0
    copy = tmp_path / "copy"
    shutil.copytree(install, copy, symlinks=True)
    config = (copy / ".env").read_text().replace("moss-server\n", "moss-server-test\n")
    config = config.replace("MOSSWORK_PORT=8088", "MOSSWORK_PORT=18089")
    config = config.replace(str(install / "data"), str(copy / "data"))
    (copy / ".env").write_text(config)
    result = run(directory=copy, script="start.sh")
    assert result.returncode == 0, result.stderr
    assert (copy / "current").resolve().is_relative_to(copy)
    assert "MOSSWORK_PORT=8088" in (install / ".env").read_text()
    assert calls()[-1][:7] == [
        "compose",
        "--project-name",
        "moss-server-test",
        "--env-file",
        str(copy / ".env"),
        "--file",
        str((copy / "current/compose.release.yml").resolve()),
    ]


def test_release_template_is_deployed_in_place_before_start(shell_deployment, tmp_path):
    _, run, _ = shell_deployment
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    for name in (
        "deploy.sh",
        "prepare.sh",
        "start.sh",
        "stop.sh",
        "compose.release.yml",
        "compose.monitoring.yml",
        "compose.monitoring-release.yml",
        "init-databases.sh",
    ):
        shutil.copy2(SCRIPTS / name, bundle / name)
    shutil.copytree(SCRIPTS / "monitoring", bundle / "monitoring")
    shutil.copytree(tmp_path / "deployment/desktop-clients", bundle / "desktop-clients")
    (bundle / ".env").write_text(
        (SCRIPTS / ".env.example")
        .read_text()
        .replace("@@MOSSWORK_RELEASE_TAG@@", "v0.0.3")
        .replace("MOSSWORK_COMPANY_URL=\n", "MOSSWORK_COMPANY_URL=https://company.example.test/\n")
    )
    result = run(directory=bundle, script="start.sh")
    assert result.returncode != 0
    assert "Run deploy.sh first." in result.stderr
    assert not (bundle / "data").exists()
    result = run(directory=bundle, source=bundle)
    assert result.returncode == 0, result.stderr
    result = run(directory=bundle, script="start.sh")
    assert result.returncode == 0, result.stderr
    assert (bundle / "data/.fake-users").exists()
    assert "MOSSWORK_COMPANY_URL=https://company.example.test/\n" in (bundle / ".env").read_text()


@pytest.mark.parametrize("tag", ["main", "v0.0.3/evil", "v0.0.3\n"])
def test_invalid_version_cannot_write_installation(shell_deployment, tag):
    install, run, _ = shell_deployment
    assert run(tag).returncode != 0
    assert not install.exists()
