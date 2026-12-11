import argparse
import base64
import hashlib
import importlib.util
import os
import secrets
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.agents import AgentRepo
from octop.infra.db.repos.execution import ExecutionConflict, ExecutionRepo
from octop.infra.db.repos.users import UserRepo
from octop.infra.execution.recovery import apply_certificate, verify_certificate

SCRIPT = Path(__file__).resolve().parents[2] / "docker/enterprise/verify_workspace_restore.py"
spec = importlib.util.spec_from_file_location("restore_verifier", SCRIPT)
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)


def raw_public(key):
    return base64.b64encode(key.public_key().public_bytes_raw()).decode()


def write_json(path, value):
    path.write_bytes(tool.wire(value))
    return path


@pytest.mark.skipif(
    os.name != "posix" or not hasattr(os, "listxattr"), reason="POSIX manifest metadata"
)
def test_manifest_file_modes_links_and_special_files(tmp_path):
    root = tmp_path / "volume"
    root.mkdir()
    file = root / "file"
    file.write_bytes(b"first")
    file.chmod(0o640)
    link = root / "link"
    link.symlink_to("file")
    (root / "hard").hardlink_to(file)
    entries = tool.manifest(root)
    assert entries["file"]["sha256"] == hashlib.sha256(b"first").hexdigest()
    assert entries["file"]["mode"] == 0o640
    assert entries["link"]["target"] == "file"
    assert entries["hard"]["hardlink_to"] == entries["file"]["hardlink_to"]
    os.mkfifo(root / "pipe")
    with pytest.raises(ValueError, match="special file"):
        tool.manifest(root)


@pytest.mark.skipif(
    not os.environ.get("MOSSWORK_TEST_RESTORE_IMAGE"),
    reason="requires preloaded local Docker reader image",
)
def test_signed_restore_with_real_docker_mounts(tmp_path, monkeypatch):
    image = os.environ["MOSSWORK_TEST_RESTORE_IMAGE"]

    def docker(*args, data=None):
        return tool.docker("default", *args, data=data).decode().strip()

    endpoint = docker(
        "context", "inspect", "default", "--format", '{{(index .Endpoints "docker").Host}}'
    )
    assert endpoint.startswith("unix://")
    label = "verify-" + secrets.token_hex(5)
    volume = "mosswork_workspace_" + secrets.token_hex(12)
    scratch = label + "-fixtures"
    agent = "agent-verify"
    with ExitStack() as cleanup:
        db = SqlitePool(tmp_path / "control.db")
        cleanup.callback(db.close)
        run_migrations(db)
        for name in (scratch, volume):
            docker("volume", "create", "--label", "mosswork.agent.id=" + agent, name)
            cleanup.callback(docker, "volume", "rm", name)
        scratch_path = docker("volume", "inspect", "--format", "{{.Mountpoint}}", scratch)
        worker = docker(
            "run",
            "-d",
            "--pull=never",
            "--network=none",
            "--label",
            "org.mosswork.node=target",
            "--label",
            "org.mosswork.incarnation=testboot",
            image,
            "sleep",
            "300",
        )
        cleanup.callback(docker, "rm", "-f", worker)
        started = docker("container", "inspect", "--format", "{{.State.StartedAt}}", worker)
        generation = (
            "testboot:"
            + hashlib.sha256(started.encode()).hexdigest()[:16]
            + ":"
            + secrets.token_hex(16)
        )
        repo = ExecutionRepo(db)
        repo.configure_topology({"source": "http://source", "target": "http://target"})
        repo.enable_placements()
        user = UserRepo(db).create(username="recovery-owner", role="user")
        AgentRepo(db).create(agent_id=agent, user_id=user, name=agent)
        repo.register("source", "source-boot", "worker", container_id="source", ttl=300)
        repo.route_agent(user, agent)
        repo.register("target", generation, "worker", container_id=worker, ttl=300)
        challenge = repo.freeze_workspace(agent, "target", "source-boot")
        backup_key, recovery_key = Ed25519PrivateKey.generate(), Ed25519PrivateKey.generate()
        policy = {
            "cluster": challenge["cluster"],
            "machines": {"source": "physical-source", "target": "physical-target"},
            "snapshot_public_key": raw_public(backup_key),
            "snapshot_context": "default",
            "reader_image": image,
            "targets": {
                "target": {
                    "daemon_id": docker("info", "--format", "{{.ID}}"),
                    "context": "default",
                    "instances": {
                        str(challenge["instance_id"]): {
                            name: f"{scratch_path}/stage/{name}"
                            for name in ("memory", "checkpoint")
                        }
                    },
                }
            },
        }
        trust = {
            "cluster": policy["cluster"],
            "machines": policy["machines"],
            "keys": {"restored-snapshot-v1": raw_public(recovery_key)},
        }
        monkeypatch.setenv(
            "MOSSWORK_RECOVERY_TRUST_FILE", str(write_json(tmp_path / "trust", trust))
        )
        policy_path = write_json(tmp_path / "policy", policy)
        snapshot = scratch_path + "/archive"

        def edit(body):
            docker(
                "run",
                "--rm",
                "--pull=never",
                "--network=none",
                "-v",
                f"{scratch}:/fixtures",
                "-v",
                f"{volume}:/volume",
                image,
                "sh",
                "-ec",
                body,
            )

        edit(
            "mkdir -p /fixtures/archive/volume /fixtures/archive/memory /fixtures/archive/checkpoint /fixtures/stage\n"
            "echo work >/fixtures/archive/volume/data\n"
            "ln -s data /fixtures/archive/volume/link\n"
            "echo mem >/fixtures/archive/memory/data\n"
            "echo ckpt >/fixtures/archive/checkpoint/data\n"
            "cp -a /fixtures/archive/volume/. /volume/\n"
            "cp -a /fixtures/archive/memory /fixtures/archive/checkpoint /fixtures/stage/"
        )
        common = [sys.executable, str(SCRIPT)]
        source_args = ["--policy", str(policy_path), "--snapshot", snapshot]
        hash_value = subprocess.check_output([*common, "manifest", *source_args], text=True).strip()
        record = {
            name: challenge[name]
            for name in (
                "cluster",
                "agent_id",
                "instance_id",
                "user_id",
                "source_node",
                "source_boot",
                "source_version",
            )
        }
        record.update(
            kind="consistent-workspace-snapshot-v1",
            consistency="volume-memory-and-checkpoint",
            source_machine="physical-source",
            volume_name=volume,
            snapshot_id="snap-1",
            checkpoint_id="ckpt-1",
            snapshot_at=int(time.time()),
            manifest_sha256=hash_value,
        )
        signed = {
            "payload": record,
            "signature": base64.b64encode(backup_key.sign(tool.wire(record))).decode(),
        }
        args = argparse.Namespace(
            challenge=write_json(tmp_path / "challenge", challenge),
            nodes=write_json(tmp_path / "nodes", repo.nodes()),
            record=write_json(tmp_path / "catalog", signed),
            key=tmp_path / "key",
            output=tmp_path / "success",
        )
        args.key.write_bytes(
            recovery_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        argv = [*common, "issue", *source_args]
        for name, value in vars(args).items():
            argv.extend(("--" + name, str(value)))
        subprocess.run(argv, check=True)
        certificate = args.output / "certificate.json"
        _, proof = verify_certificate(repo, certificate)
        assert proof.target_boot == generation and proof.volume_name == volume
        assert proof.archive_manifest_sha256 == tool.digest(
            tool.read_json(args.output / "evidence.json")
        )
        with pytest.raises(ExecutionConflict, match="executor_stop_unconfirmed"):
            apply_certificate(repo, certificate)
        archive = tool.mounted_scan("default", image, [tool.bind(snapshot, "/trees")])
        args.output = tmp_path / "rejected"
        for corrupt, repair, expected in [
            (
                "echo changed >/volume/data",
                "cp -a /fixtures/archive/volume/data /volume/",
                "volume/data",
            ),
            ("chmod 600 /volume/data", "chmod 644 /volume/data", "volume/data"),
            ("chown 1234:4321 /volume/data", "chown 0:0 /volume/data", "volume/data"),
            ("ln -sfn elsewhere /volume/link", "ln -sfn data /volume/link", "volume/link"),
            (
                "rm /fixtures/stage/memory/data",
                "cp -a /fixtures/archive/memory/data /fixtures/stage/memory/",
                "memory/data",
            ),
            (
                "echo extra >/fixtures/stage/checkpoint/extra",
                "rm /fixtures/stage/checkpoint/extra",
                "checkpoint/extra",
            ),
            ("mkfifo /volume/pipe", "rm /volume/pipe", None),
        ]:
            edit(corrupt)
            with pytest.raises(
                (ValueError, subprocess.CalledProcessError),
                match=expected,
            ):
                tool.issue(args, policy, archive)
            assert not args.output.exists()
            edit(repair)
        altered = {**record, "snapshot_id": "different"}
        write_json(args.record, {**signed, "payload": altered})
        with pytest.raises(ValueError, match="catalog signature"):
            tool.issue(args, policy, archive)
        wrong_source = {**record, "source_machine": "different"}
        write_json(
            args.record,
            {
                "payload": wrong_source,
                "signature": base64.b64encode(backup_key.sign(tool.wire(wrong_source))).decode(),
            },
        )
        with pytest.raises(ValueError, match="snapshot source mismatch"):
            tool.issue(args, policy, archive)
        write_json(args.record, signed)
        bad_volume = "mosswork_workspace_" + secrets.token_hex(12)
        docker("volume", "create", "--label", "mosswork.agent.id=another-agent", bad_volume)
        cleanup.callback(docker, "volume", "rm", bad_volume)
        with pytest.raises(ValueError, match="volume identity mismatch"):
            tool.inspect_target(
                policy,
                challenge,
                next(row for row in repo.nodes() if row["node_id"] == "target"),
                bad_volume,
            )
        bad = repo.nodes()
        next(row for row in bad if row["node_id"] == "target")["incarnation"] = (
            "old:0000000000000000:" + "a" * 32
        )
        write_json(args.nodes, bad)
        with pytest.raises(ValueError, match="generation mismatch"):
            tool.issue(args, policy, archive)
        assert not args.output.exists()
