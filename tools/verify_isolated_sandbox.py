#!/usr/bin/env python3
"""Disposable Docker isolation smoke test; mounts no production data."""

from __future__ import annotations

import argparse
import importlib.util
import ipaddress
import json
import os
import shlex
import sys
import tempfile
import uuid
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlsplit

import docker

from octop.infra.execution.profiles import memory_bytes, node_sandbox_limits
from octop.infra.utils.paths import PathLayout

PROBE = """
import http.client, socket, ssl, sys
host, port, path, address, nonce, mode, ca = sys.argv[1:]
port = int(port)
if mode == "none":
    for target in (host, address):
        try:
            with socket.create_connection((target, port), timeout=5):
                raise AssertionError("unexpected outbound connection")
        except OSError:
            pass
else:
    assert address in {item[4][0] for item in socket.getaddrinfo(host, port)}
    context = ssl.create_default_context(cadata=ca or None)
    for method, expected in (("GET", b"mosswork-ok"), ("POST", nonce.encode())):
        client = http.client.HTTPSConnection(host, port, context=context, timeout=8)
        client.request(method, path, body=expected if method == "POST" else None)
        response = client.getresponse()
        assert response.status == 200 and response.read(1024) == expected
        client.close()
print("probe-ok")
"""


def probe(backend, mode, args):
    backend._container.reload()
    attrs = backend._container.attrs
    assert attrs["HostConfig"]["NetworkMode"] == mode
    assert set(attrs["NetworkSettings"]["Networks"]) == {mode}
    assert not attrs["HostConfig"]["PortBindings"]
    if not args.probe_url:
        return
    endpoint = urlsplit(args.probe_url)
    ca = args.probe_ca.read_text() if args.probe_ca else ""
    command = shlex.join(
        [
            "python3",
            "-c",
            PROBE,
            endpoint.hostname,
            str(endpoint.port or 443),
            endpoint.path or "/",
            str(args.probe_address),
            uuid.uuid4().hex,
            mode,
            ca,
        ]
    )
    result = backend.execute(command, timeout=30)
    assert result.exit_code == 0 and result.output.strip() == "probe-ok", result.output[-250:]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe-url", help="Controlled HTTPS GET marker and POST echo endpoint")
    parser.add_argument("--probe-address", type=ipaddress.ip_address)
    parser.add_argument("--probe-ca", type=Path)
    args = parser.parse_args()
    if args.probe_url:
        url = urlsplit(args.probe_url)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
            or not args.probe_address
        ):
            parser.error("use a credential-free HTTPS endpoint and --probe-address")
    elif args.probe_address or args.probe_ca:
        parser.error("--probe-url required")
    check = Path("/check")
    if not check.is_dir():
        check = Path(__file__).resolve().parent
    module_spec = importlib.util.spec_from_file_location(
        "sandbox_under_test",
        check / "isolation.py"
        if (check / "isolation.py").is_file()
        else check.parent / "src/octop/infra/backend/isolation.py",
    )
    module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)
    sys.modules["octop.infra.backend.isolation"] = module
    mode = module.deployment_sandbox_network()
    client = docker.from_env()
    prefix = "verify_" + uuid.uuid4().hex[:12]
    paths = PathLayout(Path("/data/.mosswork"))
    backends = []
    specs = []
    checks = []
    try:
        for suffix in ("a", "b"):
            aid = prefix + suffix
            spec = module.isolated_spec(paths, aid, paths.agents_dir / aid, network_mode=mode)
            specs.append(spec)
            if mode == "bridge" and suffix == "a":
                offline = module.create_isolated_backend({**spec, "network_mode": "none"})
                backends.append(offline)
                marker = uuid.uuid4().hex
                assert offline.execute(f"printf {marker} > marker").exit_code == 0
                probe(offline, "none", args)
                offline.release()
            backends.append(module.create_isolated_backend(spec))
        a, b = backends[-2:]
        for handle in (a, b):
            probe(handle, mode, args)
            helper = client.containers.get(handle._container.name + "_init")
            assert helper.attrs["HostConfig"]["NetworkMode"] == "none"
            assert helper.status == "exited"
        assert all(
            not result.error for result in a.upload_files([("secret.txt", b"employee-a-private")])
        )
        assert a.execute("cat secret.txt").output.strip() == "employee-a-private"
        assert a.execute("printf 'updated' > secret.txt").exit_code == 0
        checks.append("workspace uploads and commands run as the unprivileged owner")
        assert b.execute("cat " + specs[0]["workspace_path"] + "/secret.txt").exit_code != 0
        checks.append("another employee's workspace is inaccessible")
        assert (
            a.execute(
                "test ! -e /data/.mosswork/mosswork.db && test ! -e /run/secrets/im_identity && test ! -e /var/run/docker.sock"
            ).exit_code
            == 0
        )
        assert (
            a.execute(
                'test -z "$MOSSWORK_DATABASE_URL$MOSSWORK_IM_IDENTITY_KEY$SANDBOX_TEST_CONTROL_SECRET"'
            ).exit_code
            == 0
        )
        checks.append("no control database, signing keys, host environment or Docker socket")
        assert a.execute("touch /app/isolation-write-check").exit_code != 0
        link_result = a.execute("ln -s /data/.mosswork/mosswork.db leaked && test ! -r leaked")
        assert link_result.exit_code == 0, str(link_result) + str(
            a.execute(
                'python3 -c \'import os; print(os.getcwd(),os.getuid(),os.getgid(),os.stat(".")); open("created.txt","w").write("ok")\''
            )
        )
        checks.append("read-only root filesystem and symlink escape blocked")
        cfg = a._container.attrs["HostConfig"]
        assert (
            cfg["NetworkMode"] == mode
            and cfg["CapDrop"] == ["ALL"]
            and cfg["PidsLimit"] == node_sandbox_limits()[1]
        )
        expected_memory = memory_bytes(os.environ.get("MOSSWORK_SANDBOX_MEMORY", "1g"))
        assert not cfg["Privileged"] and cfg["Memory"] == expected_memory
        assert a._container.attrs["Config"]["Healthcheck"]["Test"] == ["NONE"]
        checks.append(f"network={mode}, capabilities dropped, resource limits applied")
        a.close()
        again = module.create_isolated_backend(specs[0])
        backends.append(again)
        assert again._container.id == a._container.id
        probe(again, mode, args)
        assert again.suspend_idle(float("inf"))
        assert again.execute("cat secret.txt").output.strip() == "updated"
        probe(again, mode, args)
        checks.append("private content survives backend restart")
        managed = module.create_isolated_backend(specs[0], managed_lifecycle=True)
        backends.append(managed)
        # The harness closes old agents while their replacement config and
        # workspace middleware still reference the manager-owned backend.
        from moss_harness.agent import HarnessAgent

        retiring_agent = object.__new__(HarnessAgent)
        retiring_agent._backend = managed
        retiring_agent._close_backend()
        assert managed.execute("cat secret.txt").output.strip() == "updated"
        managed.hibernate(idle=True)
        try:
            managed.execute("cat secret.txt")
        except RuntimeError as exc:
            assert "closed" in str(exc)
        else:
            raise AssertionError("manager release must detach its backend")
        checks.append("harness reload preserves a borrowed workspace; manager release closes it")
        if mode == "bridge":
            assert again._container.id != offline._container.id
            assert client.containers.get(again._container.id).status == "exited"
            restored = module.create_isolated_backend({**specs[0], "network_mode": "none"})
            backends.append(restored)
            assert restored._container.id == offline._container.id
            assert restored.execute("cat marker").output.strip() == marker
            probe(restored, "none", args)
            writers = client.containers.list(filters={"volume": specs[0]["volume"]})
            assert [c.id for c in writers] == [restored._container.id]
            checks.append("none -> bridge -> none preserved volume with one writer")
            b.hibernate(idle=True)
            b = module.create_isolated_backend({**specs[1], "network_mode": "none"})
            backends.append(b)
        if args.probe_url:
            checks.append(
                "DNS, verified HTTPS GET/POST and offline TCP"
                if mode == "bridge"
                else "offline hostname and IP TCP"
            )
        migration_spec = importlib.util.spec_from_file_location(
            "migration_under_test", check / "migrate_isolated_workspaces.py"
        )
        migration = importlib.util.module_from_spec(migration_spec)
        migration_spec.loader.exec_module(migration)
        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary)
            (source / ".mosswork").mkdir()
            (source / ".mosswork" / "manifest.json").write_text('{"name":"test"}')
            (source / ".mosswork" / "memory.sqlite").write_text("runtime stays private")
            (source / "script.py").write_text("print('test')")
            (source / "shortcut").symlink_to("script.py")
            hashes = migration.copy_workspace(b, source, migration.content_entries(source))
            result = b._container.exec_run(
                ["python3", "-c", migration.VERIFY_SCRIPT, specs[1]["workspace_path"]]
            )
            assert result.exit_code == 0 and json.loads(result.output) == hashes
            assert ".mosswork/memory.sqlite" not in hashes
        checks.append("migration verifies file hashes and symlinks, excludes runtime databases")
        print(json.dumps({"passed": checks}, ensure_ascii=False, indent=2))
    finally:
        for backend in reversed(backends):
            backend.hibernate(idle=True)
        for spec in specs:
            for container in client.containers.list(
                all=True, filters={"label": "mosswork.agent.id=" + spec["agent_id"]}
            ):
                container.remove(force=True)
            with suppress(docker.errors.NotFound):
                client.volumes.get(spec["volume"]).remove()


if __name__ == "__main__":
    main()
