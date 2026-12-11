"""Trusted stdio bridge. Only the Docker child receives the imported command and env."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import struct
import sys
import threading
from pathlib import Path
from typing import Any


def container_connection(spec: dict[str, Any]) -> dict[str, Any]:
    """Build the trusted SDK subprocess spec without interpreting user fields on the host."""
    env = {
        "MOSSWORK_CONNECTOR_INPUT": json.dumps(
            {key: spec[key] for key in ("command", "args", "env") if key in spec}
        ),
        "MOSSWORK_CONNECTOR_IMAGE": os.environ.get("MOSSWORK_CONNECTOR_IMAGE", "node:24-alpine"),
        "MOSSWORK_CONNECTOR_PROXY_VOLUME": os.environ.get(
            "MOSSWORK_CONNECTOR_PROXY_VOLUME", "mosswork_connector_proxy"
        ),
    }
    for key in ("DOCKER_HOST", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"):
        if key in os.environ:
            env[key] = os.environ[key]
    return {
        "transport": "stdio",
        "command": sys.executable,
        "args": ["-I", str(Path(__file__).resolve())],
        "env": env,
    }


def _reply_error(reason: str, request_id: Any) -> None:
    message = {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32603, "message": reason}}
    print(json.dumps(message), flush=True)


def _bridge() -> None:
    from docker.client import DockerClient
    from docker.errors import APIError
    from docker.types import LogConfig

    # Consume initialize first so startup failures are returned to the MCP client.
    first = sys.stdin.buffer.readline()
    if not first:
        return
    request_id = json.loads(first).get("id")
    spec = json.loads(os.environ["MOSSWORK_CONNECTOR_INPUT"])
    container = client = stream = None
    reason = "MCP runner: Docker unavailable"
    try:
        client = DockerClient.from_env(timeout=15)
        volume = os.environ["MOSSWORK_CONNECTOR_PROXY_VOLUME"]
        mounts = {}
        if volume:
            reason = "MCP runner: egress socket volume is missing"
            client.volumes.get(volume)
            mounts[volume] = {"bind": "/run/egress", "mode": "ro"}
        reason = "MCP runner: runtime image is missing or container creation failed"
        bootstrap = Path(__file__).with_name("stdio_bootstrap.cjs").read_text(encoding="utf-8")
        container = client.containers.create(
            os.environ["MOSSWORK_CONNECTOR_IMAGE"],
            entrypoint=["timeout", "-s", "KILL", "150", "node", "-e", bootstrap],
            command=[],
            environment={"HOME": "/tmp"},
            volumes=mounts,
            network_mode="none",
            user="1000:1000",
            working_dir="/tmp",
            read_only=True,
            tmpfs={"/tmp": "rw,nosuid,nodev,size=256m,mode=1777"},
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
            mem_limit="384m",
            memswap_limit="384m",
            nano_cpus=1_000_000_000,
            pids_limit=96,
            stdin_open=True,
            auto_remove=True,
            use_config_proxy=False,
            labels={"mosswork.component": "stdio-connector"},
            log_config=LogConfig(type="none"),
        )
        stream = container.attach_socket(params={"stdin": 1, "stdout": 1, "stream": 1})
        sock = getattr(stream, "_sock", stream)
        container.start()
        # Attach uses Docker's multiplexed stdout headers; stdin is raw NDJSON.
        sock.sendall(json.dumps(spec).encode() + b"\n" + first)

        def forward_input() -> None:
            try:
                for line in sys.stdin.buffer:
                    sock.sendall(line)
            except OSError:
                pass
            finally:
                import socket

                with contextlib.suppress(OSError):
                    sock.shutdown(socket.SHUT_WR)

        threading.Thread(target=forward_input, daemon=True).start()
        reason = "MCP runner: command failed before initialization"
        with sock.makefile("rb") as reader:
            while header := reader.read(8):
                channel, size = struct.unpack(">BxxxI", header)
                while size:
                    chunk = reader.read(min(65536, size))
                    if not chunk:
                        raise EOFError
                    if channel == 1:
                        sys.stdout.buffer.write(chunk)
                        sys.stdout.buffer.flush()
                        request_id = None
                    size -= len(chunk)
        if request_id is not None:
            _reply_error(reason, request_id)
    except Exception:
        if request_id is not None:
            _reply_error(reason, request_id)
    finally:
        if stream is not None:
            response = getattr(stream, "_response", None)
            if response is not None:
                response.close()
            else:
                stream.close()
        if container is not None:
            try:
                container.remove(force=True)
            except APIError as exc:
                if exc.status_code not in {404, 409}:
                    raise
        if client is not None:
            client.close()


if __name__ == "__main__":

    def stop(_signal: int, _frame: Any) -> None:
        raise SystemExit

    signal.signal(signal.SIGTERM, stop)
    _bridge()
