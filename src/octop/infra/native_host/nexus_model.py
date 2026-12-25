"""Authenticated Nexus model mount for a managed Deep Agent.

The descriptor set is built from the deployed daemon's vfs.proto. No provider
credential, human bearer token, TCP listener or direct HTTP fallback is needed.
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx


def validate_bootstrap(frame: Any, profile: dict[str, Any]) -> Path:
    if not isinstance(frame, dict) or set(frame) != {
        "kind",
        "descriptor",
        "childOsPid",
        "connection",
        "workspaceVfsRoot",
        "shellRoot",
        "authenticatedSenders",
    }:
        raise ValueError("Invalid managed bootstrap")
    desc = frame["descriptor"]
    if (
        frame["kind"] != "nexus.managed-bootstrap.v1"
        or type(frame["childOsPid"]) is not int
        or frame["childOsPid"] != os.getpid()
        or frame["authenticatedSenders"] is not True
        or not isinstance(desc, dict)
        or desc.get("state") not in {"REGISTERED", "WARMING_UP", "READY", "BUSY", "AWAITING_INPUT"}
        or desc.get("kind") != "MANAGED"
        or desc.get("exit_code") is not None
        or desc["name"] != profile["agent"]
        or desc["owner_id"] != profile["owner"]
        or desc["zone_id"] != profile["zone"]
        or frame["connection"] != profile["connection"]
        or frame["shellRoot"] != profile["launch"]["cwd"]
        or Path(frame["shellRoot"]).resolve(strict=True) != Path.cwd()
    ):
        raise ValueError("Unexpected managed identity")
    for field in ("pid", "name", "owner_id", "zone_id"):
        value = desc[field]
        if (
            not isinstance(value, str)
            or not value
            or value in {".", ".."}
            or "/" in value
            or "\\" in value
            or not value.isprintable()
            or value.strip() != value
        ):
            raise ValueError("Invalid managed descriptor")
    if frame["workspaceVfsRoot"] not in (
        f"/agents/{desc['name']}/workspace",
        f"/proc/{desc['pid']}/workspace",
    ):
        raise ValueError("Invalid managed workspace")
    endpoint = urlsplit(frame["connection"]["endpoint"])
    if not endpoint.port or endpoint.geturl() != f"https://127.0.0.1:{endpoint.port}":
        raise ValueError("Only the local daemon is accepted")
    directory = Path(frame["connection"]["credentialDirectory"])
    if not directory.is_absolute() or directory.resolve(strict=True) != directory:
        raise ValueError("Invalid credential directory")
    return directory


def _credentials(directory: Path, agent: str) -> tuple[Any, str]:
    import grpc
    from cryptography import x509

    def read(name: str) -> bytes:
        path = directory / name
        if not name or name != Path(name).name or path.is_symlink() or not path.is_file():
            raise ValueError("Invalid Nexus bundle file")
        return path.read_bytes()

    manifest = json.loads(read("credential.json"))
    if manifest["version"] != 1 or manifest["agent"] != agent or not manifest["server_name"]:
        raise ValueError("Unexpected managed credential")
    cert = read(manifest["cert"])
    leaf = x509.load_pem_x509_certificate(cert)
    san = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    if san.get_values_for_type(x509.UniformResourceIdentifier) != [f"nexus://agent/{agent}"]:
        raise ValueError("Credential subject mismatch")
    return grpc.ssl_channel_credentials(
        read(manifest["ca"]), read(manifest["key"]), cert
    ), manifest["server_name"]


def vfs_service(descriptor: bytes) -> Any:
    from google.protobuf import descriptor_pb2, descriptor_pool

    files = descriptor_pb2.FileDescriptorSet.FromString(descriptor)
    pool = descriptor_pool.DescriptorPool()
    for entry in files.file:
        pool.Add(entry)
    service = pool.FindServiceByName("nexus.grpc.vfs.NexusVFSService")
    for method in ("Stat", "Write", "Read"):
        if method not in service.methods_by_name:
            raise ValueError("Invalid VFS descriptor")
    return service


class Vfs:
    """Only Stat, Write and Read on authenticated private streams."""

    def __init__(self, channel: Any, descriptor: bytes):
        from google.protobuf import message_factory

        service = vfs_service(descriptor)
        self._methods = {}
        for name in ("Stat", "Write", "Read"):
            method = service.methods_by_name[name]
            self._methods[name] = (
                message_factory.GetMessageClass(method.input_type),
                channel.unary_unary(
                    f"/{service.full_name}/{name}",
                    request_serializer=lambda msg: msg.SerializeToString(),
                    response_deserializer=message_factory.GetMessageClass(
                        method.output_type
                    ).FromString,
                ),
            )

    async def call(self, name: str, **kwargs: Any) -> Any:
        request, rpc = self._methods[name]
        response = await rpc(request(**kwargs), timeout=5)
        if response.is_error:
            # The typed Read RPC encodes FileNotFound in-band (Nexus rpc-error-codes).
            if name == "Read" and json.loads(response.error_payload).get("code") == -32007:
                raise FileNotFoundError
            raise OSError("VFS request refused")
        return response


@asynccontextmanager
async def managed_vfs(folder: Path, frame: Any, profile: dict[str, Any]) -> AsyncIterator[Vfs]:
    import grpc

    directory = validate_bootstrap(frame, profile)
    tls, server = _credentials(directory, profile["agent"])
    endpoint = urlsplit(frame["connection"]["endpoint"])
    async with grpc.aio.secure_channel(
        endpoint.netloc,
        tls,
        options=(
            ("grpc.ssl_target_name_override", server),
            ("grpc.enable_http_proxy", 0),
            ("grpc.enable_retries", 0),
        ),
    ) as channel:
        vfs = Vfs(channel, (folder / "vfs.pb").read_bytes())
        stat = await vfs.call("Stat", path=frame["workspaceVfsRoot"], zone_id=profile["zone"])
        if not stat.found or not stat.is_directory:
            raise PermissionError("Workspace admission refused")
        yield vfs


class Reply(httpx.AsyncByteStream):
    def __init__(self, vfs: Vfs, path: str):
        self._vfs = vfs
        self._path = path
        self._offset = 0

    async def record(self, timeout: int) -> bytes:
        import grpc

        async with asyncio.timeout(timeout):
            while True:
                try:
                    part = await self._vfs.call(
                        "Read", path=self._path, offset=self._offset, timeout_ms=1000
                    )
                except FileNotFoundError:
                    if self._offset:
                        raise
                except grpc.aio.AioRpcError as error:
                    if self._offset or error.code() != grpc.StatusCode.NOT_FOUND:
                        raise
                else:
                    if part.content:
                        if (
                            not part.HasField("stream_next_offset")
                            or part.stream_next_offset <= self._offset
                        ):
                            raise OSError("Invalid model stream cursor")
                        self._offset = part.stream_next_offset
                        return bytes(part.content)
                # Only the initial publication race or a completed, empty blocking read.
                await asyncio.sleep(0.05)

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while True:
            item = await self.record(300)
            if item.startswith(b"\0"):
                yield item[1:]
            elif json.loads(item).get("type") == "done":
                return
            else:
                raise OSError("Incomplete model response")


class NexusModel(httpx.AsyncBaseTransport):
    def __init__(self, vfs: Vfs, model: str):
        self._vfs = vfs
        self._model = model

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(await request.aread())
        if (
            request.method != "POST"
            or str(request.url) != "https://nexus.invalid/chat/completions"
            or body.get("model") != self._model
        ):
            raise PermissionError("Unbound model request")
        request_id = str(uuid.uuid4())
        envelope = {
            "nexus_http": {
                "version": 1,
                "path": "chat/completions",
                "headers": {"x-request-id": request_id},
            },
            "body": body,
        }
        stem = f"/model/{request_id}"
        await self._vfs.call(
            "Write", path=stem + ".prompt", content=json.dumps(envelope, allow_nan=False).encode()
        )
        reply = Reply(self._vfs, stem + ".reply")
        header = json.loads(await reply.record(60))
        if (
            header.get("type") != "response"
            or header.get("version") != 1
            or type(header.get("status")) is not int
        ):
            raise OSError("Invalid model response")
        return httpx.Response(header["status"], headers=header.get("headers", {}), stream=reply)
