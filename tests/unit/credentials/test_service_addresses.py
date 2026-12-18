import base64
import io
from unittest.mock import AsyncMock

import httpx
import pytest

from octop.infra.credentials import transfers
from octop.infra.credentials.ssrf_guard import (
    SERVICE_HTTPS,
    UnsafeBrokerUrlError,
    service_base,
    validate_brokered_url,
)


@pytest.mark.parametrize(
    "url",
    [
        "https://localhost",
        "https://127.0.0.1",
        "https://169.254.169.254",
        "https://[::1]",
        "https://[fd00:ec2::254]",
        "https://x@y.example",
        "https://example.com/x?key",
        "https://example.com/#fragment",
        "https://example.com/a/%252e%252e",
        "https://example.com/a/..",
        "https://example.com/a//b",
        "http://10.0.0.1",
        "https://example.com:0",
    ],
)
def test_unsafe_site(url):
    with pytest.raises(UnsafeBrokerUrlError):
        service_base(url)


def test_site_directory():
    assert (
        validate_brokered_url(
            "https://Example.com:8443/zentao/", "/api/demo", network_scope=SERVICE_HTTPS
        )
        == "https://example.com:8443/zentao/api/demo"
    )
    assert service_base("https://10.0.0.1:443/") == "https://10.0.0.1"


@pytest.mark.asyncio
async def test_transfer_is_bound_to_task():
    uploads = transfers.Uploads()
    part = transfers.Chunk(
        id="a" * 32,
        size=6,
        offset=0,
        mime="application/octet-stream",
        data=base64.b64encode(b"abc").decode(),
    )
    assert await uploads.append(("one",), part) is None
    part.offset = 3
    with pytest.raises(ValueError):
        await uploads.append(("two",), part)
    with await uploads.append(("one",), part) as stream:
        assert stream.read() == b"abcabc"
    assert not uploads.pending


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["azure", "s3", "fallback", "key"])
async def test_storage_never_receives_api_key(mode, monkeypatch):
    calls = []
    content = b"file-data" * 10000

    def storage(request):
        assert "x-api-key" not in request.headers
        assert content in request.content
        if mode == "azure":
            assert request.headers["x-ms-blob-type"] == "BlockBlob"
            assert request.method == "PUT"
        else:
            assert request.method == "POST"
            assert b"policy-data" in request.content
        calls.append("storage")
        return httpx.Response(201)

    monkeypatch.setattr(
        transfers, "pinned_https_transport", AsyncMock(return_value=httpx.MockTransport(storage))
    )

    def api(request):
        assert request.headers["x-api-key"] == "fixture"
        calls.append(request.url.path.split("/")[-1])
        if calls[-1] == "credential":
            if mode == "fallback":
                return httpx.Response(400, text="Direct upload is only supported")
            return httpx.Response(
                200,
                json={
                    "upload_url": "https://storage.example/upload",
                    "upload_type": mode,
                    "upload_fields": {"policy": "policy-data"},
                    "share_id": "id",
                },
            )
        if mode == "key":
            assert request.headers["idempotency-key"] == "unique"
        if calls[-1] == "files":
            assert content in request.content
        return httpx.Response(200, json={"share_url": "https://example.com/s/id"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(api)) as client:
        headers = {"X-API-Key": "fixture"}
        if mode == "key":
            headers["Idempotency-Key"] = "unique"
        result = await transfers.shareone_upload(
            client,
            "https://example.com/api/v1/files",
            headers,
            {"filename": "file.bin", "content_type": "application/octet-stream"},
            io.BytesIO(content),
            len(content),
            AsyncMock(),
        )
        assert result.is_success
        assert calls == {"key": ["files"], "fallback": ["credential", "files"]}.get(
            mode, ["credential", "storage", "confirm"]
        )


@pytest.mark.asyncio
async def test_granted_file_download_uses_one_time_handles():
    from octop.infra.credentials.script_services import ScriptService
    from octop.infra.credentials.script_transport import script_endpoints

    downloads = transfers.Downloads()
    scope = ("task", "binding", 1)
    content = bytes(range(256)) * 2300
    requests = []

    async def call(request):
        requests.append(request)
        if "transfer" not in request:
            data, handle, size = await downloads.start(
                scope, httpx.Response(200, content=content), "private-api-key"
            )
        else:
            grant = request["transfer"]["continuation"]
            with pytest.raises(ValueError):
                await downloads.resume(("task", "binding", 2), grant)
            data, handle, size = await downloads.resume(scope, grant)
            with pytest.raises(ValueError):
                await downloads.resume(scope, grant)
        return {
            "status": 200,
            "text": data,
            "continuation": handle,
            "file_size": size,
            "content_type": "application/octet-stream",
            "disposition": "attachment; filename=sample.bin",
        }

    service = ScriptService(id="SHAREONE_BASE_URL", template_ref="shareone-api")
    async with (
        script_endpoints([service], call) as env,
        httpx.AsyncClient(trust_env=False) as client,
    ):
        response = await client.get(env[service.id] + "/api/v1/shares/demo/download")
    assert response.content == content
    assert response.headers["content-disposition"] == "attachment; filename=sample.bin"
    assert len(requests) == 3 and not downloads.pending


def test_public_policy_keeps_site_path_without_allowing_private_ips():
    assert (
        validate_brokered_url(
            "https://1.1.1.1:8443/site/", "/api/v1/me", network_scope="public_https"
        )
        == "https://1.1.1.1:8443/site/api/v1/me"
    )
    with pytest.raises(UnsafeBrokerUrlError):
        validate_brokered_url("https://10.0.0.1/site", "/api/v1/me", network_scope="public_https")
