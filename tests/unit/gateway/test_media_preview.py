"""tests/unit/test_media_preview.py"""

from __future__ import annotations

import tempfile
import time
from pathlib import Path

import pytest
from deepagents.backends.local_shell import LocalShellBackend
from moss_harness.backends.workspace import BackendWorkspace

from octop.infra.gateway.media.backend_files import (
    is_previewable_mime,
    media_preview_url,
    resolve_preview_payload,
)


def test_image_and_av_mime_prefixes_are_previewable() -> None:
    assert is_previewable_mime("image/heic")
    assert is_previewable_mime("video/x-matroska")
    assert is_previewable_mime("audio/ogg")
    assert is_previewable_mime("audio/x-wav")
    assert not is_previewable_mime("application/pdf")
    assert not is_previewable_mime("application/x-msdownload")


def test_media_preview_url_encodes_source() -> None:
    src = "file:///tmp/a.png"
    url = media_preview_url("agent-1", src, "image/png")
    assert url.startswith("/api/agents/agent-1/media/preview?")
    assert "file%3A%2F%2F" in url
    assert "mime_type=image%2Fpng" in url


@pytest.mark.asyncio
async def test_resolve_preview_from_outbound_screenshots() -> None:
    with tempfile.TemporaryDirectory() as ws:
        shots = Path(ws) / "outbound" / "screenshots"
        shots.mkdir(parents=True)
        png = shots / "harness.png"
        png.write_bytes(b"\x89PNG\r\n")
        # Match POSIX default agent backend (root_dir=/).
        backend = LocalShellBackend(root_dir="/", virtual_mode=True)
        workspace = BackendWorkspace(backend, ws)
        payload = await resolve_preview_payload(
            source=png.as_uri(),
            workspace=workspace,
            mime_hint="image/png",
        )
        assert payload is not None
        data, mime = payload
        assert data == b"\x89PNG\r\n"
        assert mime == "image/png"


@pytest.mark.asyncio
async def test_resolve_preview_from_tmp_screenshot() -> None:
    with tempfile.TemporaryDirectory() as ws, tempfile.TemporaryDirectory() as ext_dir:
        png = Path(ext_dir) / f"orca-test-preview-{time.time_ns()}.png"
        png.write_bytes(b"\x89PNG\r\n")
        backend = LocalShellBackend(root_dir="/", virtual_mode=True)
        workspace = BackendWorkspace(backend, ws)
        payload = await resolve_preview_payload(
            source=png.as_uri(),
            workspace=workspace,
            mime_hint="image/png",
        )
        assert payload is not None
        data, mime = payload
        assert data == b"\x89PNG\r\n"
        assert mime == "image/png"


@pytest.mark.asyncio
async def test_isolated_workspace_missing_media_stays_in_sandbox(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from octop.infra.backend.isolation import ManagedWorkspaceSandbox
    from octop.infra.gateway.media import backend_files

    workspace = SimpleNamespace(
        backend=ManagedWorkspaceSandbox(),
        workspace_dir=tmp_path,
        adownload_bytes=AsyncMock(return_value=None),
    )
    host_read = AsyncMock(side_effect=AssertionError("unexpected host read"))
    monkeypatch.setattr(backend_files, "_read_host_file_bytes", host_read)
    source = (tmp_path / "missing.png").as_uri()
    assert await resolve_preview_payload(source=source, workspace=workspace) is None
    assert await backend_files.read_file_url_bytes(workspace, source) is None
    host_read.assert_not_awaited()
