"""Single-node, loopback-only Nexus qualification with disposable agent identities."""

from __future__ import annotations

import base64
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse


def provider(requests, *, tool=None):
    app = FastAPI()

    @app.post("/v1/chat/completions")
    async def complete(request: Request):
        body = await request.json()
        requests.append(body)
        n = len(requests)

        async def reply():
            prefix = {
                "id": f"chatcmpl-fixture-{n}",
                "created": 1700000000,
                "object": "chat.completion.chunk",
                "model": body["model"],
            }
            call = tool(body) if tool else None
            delta = {"role": "assistant", "content": f"isolated-result-{n}"}
            if call:
                name, arguments = call
                delta = {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": f"call-{n}",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(arguments)},
                        }
                    ],
                }
            for chunk, stop in [(delta, None), ({}, "tool_calls" if call else "stop")]:
                line = dict(**prefix, choices=[{"index": 0, "delta": chunk, "finish_reason": stop}])
                yield "data: " + json.dumps(line) + "\n\n"
            yield "data: [DONE]\n\n"

        return StreamingResponse(reply(), media_type="text/event-stream")

    return app


@dataclass(frozen=True)
class IsolatedNode:
    profile: Path
    read: Callable[[str], bytes | None]


@contextmanager
def managed_node(folder: Path, **options):
    """Expose just the profile path to controller and operations tests."""
    with managed_runtime(folder, **options) as live:
        yield live.profile


@contextmanager
def managed_runtime(
    folder: Path,
    *,
    engine: str,
    url: str,
    vault_socket: Path | None = None,
    memory: bytes | None = None,
    cohost: bool = False,
):
    """Use a new CA, DB, root zone, private model and loopback socket per test."""
    assert url.startswith("http://127.0.0.1:")
    with (
        tempfile.TemporaryDirectory(dir=folder.parent, prefix=folder.name) as root,
        _node(Path(root).resolve(), engine, url, vault_socket, memory, cohost) as live,
    ):
        yield live


@contextmanager
def _node(folder, engine, url, vault_socket, memory, cohost):
    assert not cohost or engine == "sudocode"
    source = Path(os.environ["MOSSWORK_TEST_NEXUS_SOURCE"]).resolve(strict=True)
    node = Path(
        os.environ["MOSSWORK_TEST_COHOST_PATH" if cohost else "MOSSWORK_TEST_NEXUS_DAEMON"]
    ).resolve(strict=True)
    controller = Path(os.environ["MOSSWORK_TEST_NEXUS_CONTROLLER"]).resolve(strict=True)
    proto = source / "proto"
    grpcurl = shutil.which("grpcurl")
    assert grpcurl and shutil.which("node")
    model = "gpt-6.2-sol"
    agent, owner, caller = "operator-acp", "fixture-owner", "fixture-dashboard"
    data, identity, config, workspace, profile, home = [
        folder / name for name in ("data", "identity", "config", "workspace", "profile", "home")
    ]
    for path in (data, identity, config, workspace, profile, home, folder / "blobs"):
        path.mkdir(mode=0o700)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        endpoint = f"127.0.0.1:{sock.getsockname()[1]}"
    policy = profile / "egress-policy.json"
    policy.write_text(
        json.dumps(
            {
                "version": 1,
                "revision": 1,
                "enabled": True,
                "mode": "redact",
                "modelMounts": ["/model"],
                "a2aMounts": [],
                "analyzer": None,
                "businessPolicy": {
                    "version": 1,
                    "public_organizations": [],
                    "protected_terms": [],
                    "protected_markers": [],
                },
            }
        )
    )
    env = {
        "HOME": str(folder),
        "PATH": os.defpath,
        "NEXUS_DATA_DIR": str(data),
        "NEXUS_IDENTITY_DIR": str(identity),
        "NEXUS_ADVERTISE_ADDR": endpoint,
        "NEXUS_EGRESS_GATE_CONFIG": str(policy),
        "RUST_LOG": "info",
    }
    log = folder / "node.log"

    @contextmanager
    def daemon(**settings):
        with log.open("wb") as out:
            process = subprocess.Popen(
                [node, "--bind-addr", endpoint],
                env={**env, **settings},
                stdout=out,
                stderr=out,
                cwd=folder,
                stdin=subprocess.DEVNULL,
            )
            try:
                deadline = time.monotonic() + 45
                while b"VFS data plane ready" not in log.read_bytes():
                    if process.poll() is not None or time.monotonic() > deadline:
                        raise RuntimeError("Isolated Nexus startup failed")
                    time.sleep(0.1)
                yield
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()

    with daemon(
        NEXUS_CLUSTER_INIT="qualification", NEXUS_CLUSTER_INIT_MOUNTS="/qualification=qualification"
    ):
        for name in (agent, caller):
            subprocess.run(
                [
                    node,
                    "auth",
                    "mint",
                    "--subject-type",
                    "agent",
                    "--subject-id",
                    name,
                    "--bind-addr",
                    endpoint,
                ],
                env=env,
                capture_output=True,
                check=True,
                timeout=30,
            )
        bundle = data / "agents" / caller
        manifest = json.loads((bundle / "credential.json").read_bytes())
        tls = data / "tls"

        def rpc(schema, method, payload):
            result = subprocess.run(
                [
                    grpcurl,
                    "-import-path",
                    proto,
                    "-proto",
                    schema,
                    "-cacert",
                    tls / "ca.pem",
                    "-cert",
                    tls / "node.pem",
                    "-key",
                    tls / "node-key.pem",
                    "-servername",
                    manifest["server_name"],
                    "-max-time",
                    "10",
                    "-d",
                    "@",
                    endpoint,
                    method,
                ],
                input=json.dumps(payload).encode(),
                env=env,
                capture_output=True,
                check=True,
                timeout=15,
            )
            response = json.loads(result.stdout)
            assert not response.get("isError")
            return response

        assert rpc(
            "nexus/raft/transport.proto",
            "nexus.raft.ZoneApiService/AllowSessionMinter",
            {"agentId": caller},
        )["success"]
    for key, target in [("ca", "ca.pem"), ("cert", "agent.pem"), ("key", "agent-key.pem")]:
        shutil.copy(bundle / manifest[key], profile / target)
    (profile / "nexus.json").write_text(
        json.dumps(
            {
                "agent_id": agent,
                **({"runtime": "cohost"} if cohost else {}),
                "owner_id": owner,
                "issuer_endpoint": endpoint,
                "server_name": manifest["server_name"],
                "model": model,
                "model_mount": "/model",
                **({} if cohost else {"workspace": str(workspace)}),
                "node_executable": shutil.which("node"),
                "controller_entry": str(controller),
            }
        )
    )
    if engine == "deepagent":
        subprocess.run(
            [
                "protoc",
                f"--proto_path={proto}",
                f"--descriptor_set_out={config}/vfs.pb",
                "nexus/grpc/vfs/vfs.proto",
            ],
            capture_output=True,
            check=True,
        )
        cmd = sys.executable
        args = ["-I", "-m", "octop.infra.native_host.deep_agent", str(config), "--managed"]
    else:
        if not cohost:
            cmd = os.environ["MOSSWORK_TEST_SCODE_PATH"]
            args = ["acp", "managed"]
        (config / "sudocode.json").write_text(
            json.dumps(
                {
                    "auth_modes": {"api-key": {"openai": {"baseUrl": "nexus:///model"}}},
                    "models": {
                        model: {
                            "alias": model,
                            "name": "isolated",
                            "input": ["text"],
                            "providers": {"api-key": {"provider": "openai", "model": model}},
                        }
                    },
                }
            )
        )
    runtime_env = {
        "SUDO_CODE_CONFIG_HOME": str(config),
        "SCODE_GLOBAL_CONFIG_DIR": str(config),
        **({"SCODE_VAULT_SOCKET": str(vault_socket)} if vault_socket else {}),
    }
    if not cohost:
        child = config / "managed-child.json"
        child.write_text(
            json.dumps(
                {
                    "agent": agent,
                    "owner": owner,
                    "zone": "root",
                    "model": model,
                    "connection": {
                        "endpoint": "https://" + endpoint,
                        "credentialDirectory": str(data / "agents" / agent),
                    },
                    "launch": {
                        "cmd": cmd,
                        "args": args,
                        "cwd": str(workspace),
                        "env": {"HOME": str(home), "PATH": os.defpath, **runtime_env},
                    },
                }
            )
        )
        runtime_env = {"NEXUS_MANAGED_CHILD_PROFILE": str(child)}
    with daemon(**runtime_env):
        assert (
            rpc(
                "nexus/grpc/vfs/vfs.proto",
                "nexus.grpc.vfs.NexusVFSService/Setattr",
                {
                    "path": "/model",
                    "entryType": 2,
                    "backendName": "openai",
                    "backendType": "openai",
                    "backendParams": {
                        "blob_root": str(folder / "blobs"),
                        "base_url": url + "/v1",
                        "api_key": "fixture",
                        "default_model": model,
                    },
                },
            )["path"]
            == "/model"
        )
        if memory is not None:
            rpc(
                "nexus/grpc/vfs/vfs.proto",
                "nexus.grpc.vfs.NexusVFSService/Write",
                {
                    "path": f"/agents/{agent}/memory/login.md",
                    "content": base64.b64encode(memory).decode(),
                },
            )

        def read(path: str) -> bytes | None:
            # Read through the disposable node's VFS. A native shell directory
            # is not evidence that the managed file tool used its mount.
            schema = "nexus/grpc/vfs/vfs.proto"
            service = "nexus.grpc.vfs.NexusVFSService/"
            if not rpc(schema, service + "Stat", {"path": path}).get("found"):
                return None
            return base64.b64decode(rpc(schema, service + "Read", {"path": path})["content"])

        yield IsolatedNode(profile, read)
