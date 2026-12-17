"""Self-update API — mirrors finnie/mosswork dashboard update flow."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, BackgroundTasks, Body, Depends, Query
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from octop import __version__
from octop.api.deps import current_user, get_server, require_permission
from octop.api.routers.update_store import (
    UpgradeTaskStatus,
    cache_status,
    create_task,
    get_cached_status,
    get_task,
    update_task,
)
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.server import MossworkServer
from octop.infra.setup import desktop_release, desktop_update
from octop.infra.setup.self_update import (
    UpgradeResult,
    fetch_pypi_info,
    get_editable_path,
    get_local_version,
    green_packages_dir,
    is_newer,
    is_prerelease,
    parse_changelog_for_version,
    run_upgrade,
    self_update_disabled_reason,
)
from octop.infra.setup.service import (
    ServiceRuntime,
    build_runtime,
    detect_service_mode,
    is_service_installed,
    restart_service,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/update", tags=["update"])
desktop_router = APIRouter(prefix="/desktop")

_STABLE_ONLY_KEY = "update.stable_only"
_CACHE_INTERNAL = frozenset({"latest_any", "latest_stable", "description"})


class DesktopUpdateArtifact(BaseModel):
    model_config = ConfigDict(extra="allow")
    platform: str
    arch: str
    filename: str
    url: str = Field(description="Relative download URL on this company server")
    size: int = Field(description="Complete client payload size in bytes")
    digest_algo: str = Field(alias="digestAlgo")
    digest: str = Field(description="Base64-encoded SHA-256 digest")


class DesktopUpdateManifest(BaseModel):
    model_config = ConfigDict(extra="allow")
    schema_version: int = Field(alias="schemaVersion")
    channel: str
    version: str = Field(description="Client release version advertised by the configured source")
    metadata: dict[str, Any]
    artifacts: list[DesktopUpdateArtifact]


@desktop_router.get(
    "/latest/desktop-update.json",
    summary="Check native client releases",
    description="Public stable client manifest. All artifact URLs point back to this server; no server upgrade permission is required.",
    response_class=JSONResponse,
    response_model=DesktopUpdateManifest,
)
async def desktop_update_manifest(server: MossworkServer = Depends(get_server)) -> dict[str, Any]:
    try:
        config = server.config
        if config is not None and config.desktop_update_source == "local":
            manifest = await asyncio.to_thread(
                desktop_release.update_manifest, config, server.paths.root, __version__
            )
        else:
            manifest = await desktop_update.fetch_manifest()
        DesktopUpdateManifest.model_validate(manifest)
        return manifest
    except httpx.HTTPStatusError as exc:
        upstream_status = exc.response.status_code
        logger.warning("Native update manifest unavailable: upstream HTTP %s", upstream_status)
        code = (
            ErrorCode.DESKTOP_UPDATE_NOT_PUBLISHED
            if upstream_status == 404
            else ErrorCode.DESKTOP_UPDATE_SOURCE_UNAVAILABLE
        )
        raise MossworkError.localized(
            code, details={"reason": "source_http_error", "upstream_status": upstream_status}
        ) from exc
    except httpx.HTTPError as exc:
        logger.warning("Native update manifest unavailable: %s: %s", type(exc).__name__, exc)
        raise MossworkError.localized(
            ErrorCode.DESKTOP_UPDATE_SOURCE_UNAVAILABLE,
            details={
                "reason": "source_timeout"
                if isinstance(exc, httpx.TimeoutException)
                else "source_connection_failed"
            },
        ) from exc
    except OSError as exc:
        logger.warning("Native update manifest unavailable: %s", exc)
        raise MossworkError.localized(
            ErrorCode.DESKTOP_UPDATE_SOURCE_UNAVAILABLE, details={"reason": "source_read_failed"}
        ) from exc
    except (ValueError, KeyError, TypeError) as exc:
        logger.warning("Native update manifest unavailable: invalid manifest: %s", exc)
        raise MossworkError.localized(
            ErrorCode.DESKTOP_UPDATE_MANIFEST_INVALID,
            details={"reason": "manifest_invalid"},
        ) from exc


@desktop_router.get(
    "/releases/v{version}/{filename}",
    summary="Download a complete native client update",
    description="Public streaming download from the server's configured desktop release source.",
    response_class=StreamingResponse,
    responses={
        200: {
            "description": "Complete native client payload",
            "content": {
                "application/octet-stream": {"schema": {"type": "string", "format": "binary"}}
            },
        },
    },
)
async def desktop_update_artifact(
    version: str, filename: str, server: MossworkServer = Depends(get_server)
) -> Response:
    try:
        config = server.config
        if config is not None and config.desktop_update_source == "local":
            for platform, template in desktop_release.INSTALLER_FILENAMES.items():
                if (
                    version == __version__
                    and filename == Path(template.format(version=version)).with_suffix(".zip").name
                ):
                    installer = await asyncio.to_thread(
                        desktop_release.installer_path, config, server.paths.root, version, platform
                    )
                    return StreamingResponse(
                        desktop_release.configured_installer(installer, config.company_url or ""),
                        media_type="application/zip",
                        headers={"Cache-Control": "no-store"},
                    )
            path = await asyncio.to_thread(
                desktop_release.update_payload, config, server.paths.root, version, filename
            )
            return FileResponse(
                path, media_type="application/octet-stream", headers={"Cache-Control": "no-store"}
            )
        client, response = await desktop_update.open_artifact(version, filename)
    except ValueError as exc:
        raise MossworkError.localized(ErrorCode.NOT_FOUND) from exc
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 404:
            raise MossworkError.localized(ErrorCode.NOT_FOUND) from exc
        raise MossworkError.localized(ErrorCode.INTERNAL_ERROR) from exc
    except httpx.HTTPError as exc:
        raise MossworkError.localized(ErrorCode.INTERNAL_ERROR) from exc
    headers = {"Cache-Control": "no-store"}
    if length := response.headers.get("Content-Length"):
        headers["Content-Length"] = length
    return StreamingResponse(
        desktop_update.artifact_bytes(client, response),
        media_type="application/octet-stream",
        headers=headers,
    )


router.include_router(desktop_router)


class UpdateSettingsBody(BaseModel):
    stable_only: bool = Field(..., description="When true, automatic checks ignore pre-releases")


class UpgradeBody(BaseModel):
    version: str | None = Field(
        default=None,
        description="Pin this release. Defaults to the channel latest (stable when stable_only).",
    )


def _read_stable_only(server: Any | None) -> bool:
    """Missing key defaults to true (only remind about stables)."""
    if server is None:
        return True
    raw = server.services.settings_repo.get(_STABLE_ONLY_KEY)
    if raw is None or not str(raw).strip():
        return True
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _channel_latest(
    latest_any: str | None,
    latest_stable: str | None,
    *,
    include_prerelease: bool,
) -> str | None:
    if include_prerelease:
        return latest_any
    if latest_stable:
        return latest_stable
    if latest_any and not is_prerelease(latest_any):
        return latest_any
    return None


def _public_status(payload: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in payload.items() if key not in _CACHE_INTERNAL}


def _present_status(
    cached: dict[str, Any],
    *,
    stable_only: bool,
    include_prerelease: bool,
) -> dict[str, Any]:
    if reason := self_update_disabled_reason():
        cached = {
            "current_version": get_local_version(),
            "error": reason,
            "error_code": "manual_update_required",
        }
    current = str(cached.get("current_version") or get_local_version())
    latest_any = cached.get("latest_any") or cached.get("latest_version")
    latest_stable = cached.get("latest_stable")
    latest = _channel_latest(latest_any, latest_stable, include_prerelease=include_prerelease)
    has_update = bool(latest and is_newer(latest, current))
    description = cached.get("description")
    notes = parse_changelog_for_version(description, latest) if has_update and latest else None
    return {
        "current_version": current,
        "latest_version": latest,
        "latest_any": latest_any,
        "latest_stable": latest_stable,
        "description": description,
        "has_update": has_update,
        "is_editable": get_editable_path() is not None,
        "service_mode": detect_service_mode(),
        "desktop": _is_desktop_process(),
        "error": cached.get("error"),
        "error_code": cached.get("error_code") if cached.get("error") else None,
        "source": cached.get("source") if latest_any is not None else None,
        "last_check_time": cached.get("last_check_time")
        or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "release_notes": notes,
        "stable_only": stable_only,
        "latest_is_prerelease": bool(latest and is_prerelease(latest)),
    }


def _auto_status(cached: dict[str, Any], *, stable_only: bool) -> dict[str, Any]:
    return _public_status(
        _present_status(cached, stable_only=stable_only, include_prerelease=not stable_only)
    )


def _build_status(
    *,
    latest: str | None = None,
    latest_any: str | None = None,
    latest_stable: str | None = None,
    error: str | None = None,
    error_code: str | None = None,
    source: str | None = None,
    description: str | None = None,
    stable_only: bool = True,
    include_prerelease: bool = False,
) -> dict[str, Any]:
    current = get_local_version()
    if reason := self_update_disabled_reason():
        error = reason
        error_code = "manual_update_required"
        latest = latest_any = latest_stable = source = description = None
    if latest_any is None:
        latest_any = latest
    if latest_any is None and error is None:
        info = fetch_pypi_info()
        if info is not None:
            latest_any = info.version
            latest_stable = info.latest_stable
            source = info.source
            description = info.description
    if latest_stable is None and latest_any and not is_prerelease(latest_any):
        latest_stable = latest_any
    payload = _present_status(
        {
            "current_version": current,
            "latest_any": latest_any,
            "latest_stable": latest_stable,
            "description": description,
            "error": error,
            "error_code": error_code,
            "source": source,
        },
        stable_only=stable_only,
        include_prerelease=include_prerelease,
    )
    cache_status(payload)
    return _public_status(payload)


def _resolve_upgrade_target(
    *,
    requested: str | None,
    latest_any: str | None,
    latest_stable: str | None,
    stable_only: bool,
) -> str | None:
    wanted = (requested or "").strip() or None
    if wanted:
        return wanted
    return _channel_latest(latest_any, latest_stable, include_prerelease=not stable_only)


@router.get("/status")
async def update_status(
    _: Any = Depends(current_user),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    """Return last check result; re-probe PyPI when the server cache TTL expires."""
    stable_only = _read_stable_only(server)
    cached = get_cached_status()
    if cached is not None:
        return _auto_status(cached, stable_only=stable_only)
    return await asyncio.to_thread(
        _build_status,
        stable_only=stable_only,
        include_prerelease=not stable_only,
    )


@router.post("/check")
async def check_for_updates(
    _: Any = Depends(require_permission("update")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    stable_only = _read_stable_only(server)
    if self_update_disabled_reason() is not None:
        return _build_status(stable_only=stable_only, include_prerelease=True)
    pypi_info = await asyncio.to_thread(fetch_pypi_info)
    if pypi_info is None:
        return await asyncio.to_thread(
            _build_status,
            latest=None,
            error="could not reach PyPI",
            error_code="pypi_unreachable",
            stable_only=stable_only,
            include_prerelease=True,
        )
    return await asyncio.to_thread(
        _build_status,
        latest_any=pypi_info.version,
        latest_stable=pypi_info.latest_stable,
        source=pypi_info.source,
        description=pypi_info.description,
        stable_only=stable_only,
        include_prerelease=True,
    )


@router.patch("/settings")
async def update_settings(
    body: UpdateSettingsBody,
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("update")),
) -> dict[str, Any]:
    """Persist whether automatic checks should ignore pre-release versions."""
    server.services.settings_repo.set(_STABLE_ONLY_KEY, "true" if body.stable_only else "false")
    cached = get_cached_status()
    if cached is None:
        return await asyncio.to_thread(
            _build_status,
            stable_only=body.stable_only,
            include_prerelease=not body.stable_only,
        )
    remapped = _present_status(
        cached, stable_only=body.stable_only, include_prerelease=not body.stable_only
    )
    cache_status(remapped)
    return _public_status(remapped)


async def _upgrade_worker(
    task_id: str,
    *,
    allow_prerelease: bool = False,
    version: str | None = None,
) -> None:
    await update_task(task_id, stage="downloading", percent=20)
    upgrade_task = asyncio.create_task(
        asyncio.to_thread(
            run_upgrade,
            verbose=False,
            allow_prerelease=allow_prerelease,
            version=version,
        )
    )
    percent = 20
    try:
        while True:
            try:
                result: UpgradeResult = await asyncio.wait_for(
                    asyncio.shield(upgrade_task),
                    timeout=5,
                )
                break
            except TimeoutError:
                percent = min(percent + 5, 85)
                await update_task(task_id, stage="installing", percent=percent)
    except Exception as exc:
        logger.exception("upgrade task %s failed unexpectedly", task_id)
        await update_task(
            task_id,
            status=UpgradeTaskStatus.ERROR,
            stage="error",
            percent=None,
            success=False,
            error=str(exc) or type(exc).__name__,
        )
        return
    mirror_errors = result.mirror_errors or None
    if not result.success:
        await update_task(
            task_id,
            status=UpgradeTaskStatus.ERROR,
            stage="error",
            percent=None,
            success=False,
            error=result.error or "upgrade failed",
            mirror_errors=mirror_errors,
        )
        return
    new_version = result.installed_version or version
    await update_task(
        task_id,
        status=UpgradeTaskStatus.COMPLETE,
        stage="complete",
        percent=100,
        new_version=new_version,
        success=True,
        error=None,
        mirror_errors=mirror_errors,
    )


@router.post("/upgrade")
async def trigger_upgrade(
    body: UpgradeBody = Body(default_factory=UpgradeBody),
    server: Any = Depends(get_server),
    _: Any = Depends(require_permission("update")),
) -> dict[str, Any]:
    if reason := self_update_disabled_reason():
        raise MossworkError(ErrorCode.FORBIDDEN, reason)
    if get_editable_path() is not None:
        raise MossworkError(
            ErrorCode.FORBIDDEN,
            "editable installs must be upgraded manually (git pull / uv sync)",
        )
    stable_only = _read_stable_only(server)
    info = await asyncio.to_thread(fetch_pypi_info)
    requested = body.version if body is not None else None
    target = _resolve_upgrade_target(
        requested=requested,
        latest_any=info.version if info else None,
        latest_stable=info.latest_stable if info else None,
        stable_only=stable_only,
    )
    allow_prerelease = bool(target and is_prerelease(target))
    task = await create_task()
    asyncio.create_task(
        _upgrade_worker(task.task_id, allow_prerelease=allow_prerelease, version=target)
    )
    return {"task_id": task.task_id, "status": "started"}


@router.get("/progress")
async def upgrade_progress(
    task_id: str = Query(...),
    _: Any = Depends(require_permission("update")),
) -> dict[str, Any]:
    task = await get_task(task_id)
    if task is None:
        raise MossworkError(ErrorCode.NOT_FOUND, "upgrade task not found")
    return {
        "task_id": task.task_id,
        "status": task.status.value,
        "stage": task.stage,
        "percent": task.percent,
        "new_version": task.new_version,
        "success": task.success,
        "error": task.error,
        "mirror_errors": task.mirror_errors,
    }


def _is_desktop_process() -> bool:
    if green_packages_dir() is not None:
        return True
    raw = (os.environ.get("MOSSWORK_DESKTOP") or "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _restart_desktop_process(server: MossworkServer) -> None:
    time.sleep(0.4)

    # Flush SQLite WAL before replacing the process image, otherwise uncheckpointed
    # writes (common in WAL mode) are lost when the connection FD is closed by execv.
    if server.services is not None and getattr(server.services.db, "dialect", None) == "sqlite":
        try:
            with server.services.db.connect() as conn:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            server.services.db.close()
        except Exception:
            logger.exception("failed to checkpoint/close database before desktop restart")

    argv = list(getattr(sys, "orig_argv", None) or [sys.executable, *sys.argv])
    os.execv(argv[0], argv)


def _restart_service_task(runtime: ServiceRuntime) -> None:
    try:
        restart_service(runtime)
    except Exception:
        logger.exception("background service restart failed")


@router.post("/restart")
async def restart_service_endpoint(
    background_tasks: BackgroundTasks,
    server: MossworkServer = Depends(get_server),
    _: Any = Depends(require_permission("update")),
) -> dict[str, Any]:
    if _is_desktop_process():
        background_tasks.add_task(_restart_desktop_process, server)
        return {"status": "restarting", "service_mode": "desktop"}
    mode = detect_service_mode()
    if mode is None:
        raise MossworkError(
            ErrorCode.FORBIDDEN,
            "service restart is only available when MOSSWORK_SERVICE_MODE is set",
        )
    try:
        runtime = build_runtime(mode=mode)
        if not is_service_installed(
            runtime.mode,
            scope=runtime.scope,
            run_as_user=runtime.run_as_user,
        ):
            raise RuntimeError(
                f"mosswork system service is not installed (expected unit for mode={runtime.mode})"
            )
    except RuntimeError as exc:
        raise MossworkError(ErrorCode.INTERNAL_ERROR, str(exc)) from exc
    except Exception as exc:
        raise MossworkError(ErrorCode.INTERNAL_ERROR, str(exc)) from exc
    background_tasks.add_task(_restart_service_task, runtime)
    return {"status": "restarting", "service_mode": mode}
