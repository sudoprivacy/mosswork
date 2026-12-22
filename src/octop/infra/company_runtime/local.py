"""Local operation receipts and supervised processes. CWD is not an OS sandbox."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import mimetypes
import os
import time
from collections.abc import Callable
from contextvars import ContextVar
from pathlib import Path
from typing import Annotated, Any, NotRequired

from deepagents.backends.protocol import ExecuteResponse
from langchain.agents.middleware import AgentMiddleware, AgentState, ExtendedModelResponse
from langchain.agents.middleware.types import PrivateStateAttr
from langchain_core.messages import AIMessage
from langgraph.types import Command
from moss_harness.backends.local_shell import HarnessLocalShellBackend

from octop.infra.company_runtime.processes import (
    _TOOL_CALL_ID,
    ProjectProcesses,
)
from octop.infra.company_runtime.processes import (
    atomic_json as atomic_json,
)
from octop.infra.company_runtime.processes import (
    windows_python_command as windows_python_command,
)
from octop.infra.credits.guards import DESKTOP_LOCAL_TOOLS
from octop.infra.utils.asyncio import offload

company_operation_id: ContextVar[str | None] = ContextVar("company_operation_id", default=None)


class LocalArtifactError(RuntimeError):
    """A user-actionable failure while collecting local task artifacts."""

    def __init__(self, code: str, message: str | None = None) -> None:
        super().__init__(message or code)
        self.code = code
        self.retryable = code in {"workspace_file_locked", "workspace_permission_denied"}
        self.action = (
            "close_file_and_retry" if code == "workspace_file_locked" else "check_file_permissions"
        )


def _ignored_artifact(path: Path) -> bool:
    name = path.name
    return (
        name.startswith("~$")
        or name in {".DS_Store", "Thumbs.db", "desktop.ini"}
        or name.endswith((".tmp", ".temp"))
    )


def local_attachment_metadata(project: Path, files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep verified imported originals in user history without uploading their bytes."""
    if len(files) > 50:
        raise ValueError("too_many_local_attachments")
    metadata = []
    for file in files:
        path = Path(file["path"]).resolve(strict=True)
        if not path.is_relative_to(project.resolve()) or not path.is_file():
            raise ValueError("local_attachment_outside_project")
        size = path.stat().st_size
        if not 0 < size <= 50 * 1024 * 1024 or size != file["size"]:
            raise ValueError("local_attachment_size_changed")
        with path.open("rb") as source:
            digest = hashlib.file_digest(source, "sha256").hexdigest()
        if digest != file["sha256"]:
            raise ValueError("local_attachment_checksum_mismatch")
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        kind = mime.split("/", 1)[0]
        metadata.append(
            {
                "workspace_path": str(path),
                "filename": path.name,
                "media_type": mime,
                "kind": kind if kind in {"image", "audio", "video"} else "file",
                "execution_location": "desktop",
                "size": size,
                "sha256": digest,
            }
        )
    return metadata


def image_reference_inputs(project: Path, references: list[str]) -> list[str]:
    """Upload only explicitly selected project images to the image-editing tool."""
    if len(references) > 4:
        raise ValueError("At most four reference images are supported")
    encoded = []
    total = 0
    for reference in references:
        path = (project / reference).resolve(strict=True)
        if not path.is_relative_to(project.resolve()) or not path.is_file():
            raise ValueError("Reference image must be inside this project")
        mime = mimetypes.guess_type(path.name)[0]
        if mime not in {"image/png", "image/jpeg", "image/webp"}:
            raise ValueError("Reference images must be PNG, JPEG or WebP")
        with path.open("rb") as source:
            data = source.read(10 * 1024 * 1024 + 1)
        total += len(data)
        if not data or total > 10 * 1024 * 1024:
            raise ValueError("Reference images must total at most 10 MB")
        encoded.append(f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}")
    return encoded


type _ReceiptKey = str | tuple[str, str]


class OperationJournal:
    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True, mode=0o700)

    def path(self, operation: _ReceiptKey) -> Path:
        if isinstance(operation, tuple):
            digest = hashlib.sha256(json.dumps(operation).encode()).hexdigest()
            return self.root / f"v2-{digest}.json"
        return self.root / (hashlib.sha256(operation.encode()).hexdigest() + ".json")

    def get(self, operation: _ReceiptKey) -> dict[str, Any] | None:
        path = self.path(operation)
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def save(self, operation: _ReceiptKey, **data: Any) -> None:
        if isinstance(operation, tuple):
            data["model_step_id"], call_id = operation
        else:
            call_id = operation
        atomic_json(
            self.path(operation), {"operation_id": call_id, "updated_at": time.time(), **data}
        )


class _ReceiptState(AgentState[Any]):
    company_receipt_scope: NotRequired[Annotated[str, PrivateStateAttr]]


class ReceiptMiddleware(AgentMiddleware[_ReceiptState]):
    state_schema = _ReceiptState
    ALLOWED = DESKTOP_LOCAL_TOOLS

    async def awrap_model_call(self, request: Any, handler: Any) -> Any:
        tools = [
            tool
            for tool in request.tools
            if (tool.get("name") if isinstance(tool, dict) else getattr(tool, "name", ""))
            in self.ALLOWED | self.connector_tool_names
        ]
        response = await handler(request.override(tools=tools))
        if any(isinstance(msg, AIMessage) and msg.tool_calls for msg in response.result):
            return ExtendedModelResponse(
                model_response=response,
                command=Command(
                    update={"company_receipt_scope": request.runtime.execution_info.task_id}
                ),
            )
        return response

    def __init__(
        self,
        journal: OperationJournal,
        saver: Any,
        authorize: Callable[..., Any],
        connector_tool_names: set[str] | None = None,
    ) -> None:
        self.journal, self.saver, self.authorize = journal, saver, authorize
        self.connector_tool_names = frozenset(connector_tool_names or ())
        self.locks: dict[_ReceiptKey, asyncio.Lock] = {}

    def _allows(self, name: str) -> bool:
        return name in self.ALLOWED or name in self.connector_tool_names

    async def awrap_tool_call(self, request: Any, handler: Any) -> Any:
        call = request.tool_call
        if call["name"] in {"write_file", "edit_file"} and str(
            call.get("args", {}).get("file_path", "")
        ).startswith("/company-skills/"):
            raise RuntimeError("company_skill_cache_read_only")
        if not self._allows(str(call["name"])):
            raise RuntimeError("company_tool_not_granted")
        call_id = str(call["id"])
        scope = request.state.get("company_receipt_scope")
        key: _ReceiptKey = (scope, call_id) if scope is not None else call_id
        digest = hashlib.sha256(
            json.dumps(call, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()
        async with self.locks.setdefault(key, asyncio.Lock()):
            await self.authorize(
                "company_connector_call"
                if str(call["name"]) in self.connector_tool_names
                else call["name"]
            )
            old = await offload(self.journal.get, key)
            if old:
                if old["request_hash"] != digest:
                    raise RuntimeError("operation_identity_conflict")
                if old["status"] == "completed":
                    return self.saver.unpack(old["result"])
                raise RuntimeError(
                    "operation_result_unknown: inspect the existing output before retry"
                )
            await offload(
                self.journal.save, key, request_hash=digest, status="running", tool=call["name"]
            )
            token = _TOOL_CALL_ID.set(call_id)
            operation = company_operation_id.set(
                hashlib.sha256(json.dumps(key).encode()).hexdigest()
            )
            try:
                result = await handler(request)
            except BaseException:
                await offload(
                    self.journal.save, key, request_hash=digest, status="unknown", tool=call["name"]
                )
                raise
            finally:
                company_operation_id.reset(operation)
                _TOOL_CALL_ID.reset(token)
            await offload(
                self.journal.save,
                key,
                request_hash=digest,
                status="completed",
                tool=call["name"],
                result=self.saver.pack(result),
            )
            return result


class ProjectBackend(ProjectProcesses, HarnessLocalShellBackend):
    def __init__(
        self, project: Path, state: Path, emit: Callable[..., None], *, tool_path: str
    ) -> None:
        HarnessLocalShellBackend.__init__(
            self,
            root_dir=project,
            workspace_dir=project,
            virtual_mode=True,
            inherit_env=False,
            timeout=900,
        )
        ProjectProcesses.__init__(self, project, state, emit, tool_path=tool_path)

    def _resolve_path(self, key: str) -> Path:
        # File tools accept both project-relative paths and the native absolute
        # paths shown in shell output; preserve virtual-root escape checks.
        native = Path(key)
        if native.is_absolute() and native.is_relative_to(self.project):
            key = native.relative_to(self.project).as_posix()
        return super()._resolve_path(key)

    def artifact_metadata(self, file_path: str) -> dict[str, Any]:
        """Describe an existing project file for the native preview/reveal bridge."""
        target = self._resolve_path(file_path)
        if not target.is_file():
            raise ValueError("local_file_not_found")
        with target.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
            size = os.fstat(stream.fileno()).st_size
        return {"path": str(target), "size": size, "sha256": digest}

    def execute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        raise RuntimeError("Synchronous execution is disabled; use asynchronous runtime")

    async def aexecute(self, command: str, *, timeout: int | None = None) -> ExecuteResponse:
        result = await ProjectProcesses.aexecute(self, command, timeout=timeout)
        return ExecuteResponse(
            output=result.output, exit_code=result.exit_code, truncated=result.truncated
        )


def existing_project(state: Path, thread: str, agent: str) -> tuple[str, Path] | None:
    try:
        catalog = json.loads((state / "projects.json").read_bytes())
    except FileNotFoundError:
        return None
    record = catalog["threads"].get(thread)
    if not record:
        return None
    if record["agent_id"] != agent:
        raise RuntimeError("project_binding_required")
    path = Path(record["path"])
    if (
        not path.is_absolute()
        or not path.is_dir()
        or path.resolve() != path
        or state.is_relative_to(path)
        or path.is_relative_to(state)
    ):
        raise RuntimeError("project_unavailable")
    return record["id"], path


def project_snapshot(project: Path) -> dict[Path, tuple[int, int]]:
    snapshot = {}
    for parent, dirs, files in project.walk():
        dirs[:] = [
            d
            for d in dirs
            if d not in {".git", ".venv", "node_modules", "__pycache__"}
            and not (parent / d).is_junction()
        ]
        for name in files:
            path = parent / name
            if _ignored_artifact(path) or path.is_symlink():
                continue
            try:
                info = path.stat()
            except FileNotFoundError:
                continue
            snapshot[path] = (info.st_mtime_ns, info.st_size)
    return snapshot


def artifact_index(
    project: Path,
    *,
    previous: list[dict[str, Any]] | None = None,
    snapshot: dict[Path, tuple[int, int]] | None = None,
    limit: int | None = 1000,
) -> list[dict[str, Any]]:
    """Index only new/changed bytes when a pre-turn snapshot is supplied."""
    known = {item["path"]: item["sha256"] for item in previous or []}
    outputs = []
    paths = (
        project.rglob("*")
        if snapshot is None
        else (p for p, stamp in project_snapshot(project).items() if snapshot.get(p) != stamp)
    )
    for path in sorted(paths):
        if (
            _ignored_artifact(path)
            or path.is_symlink()
            or not path.is_file()
            or not path.resolve().is_relative_to(project)
        ):
            continue
        try:
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            size = path.stat().st_size
        except FileNotFoundError:
            # Files can disappear while the task is finishing; omit the stale entry.
            continue
        except PermissionError as exc:
            winerror = getattr(exc, "winerror", None)
            code = (
                "workspace_file_locked" if winerror in {32, 33} else "workspace_permission_denied"
            )
            raise LocalArtifactError(code) from exc
        if known.get(str(path)) == digest:
            continue
        outputs.append({"path": str(path), "size": size, "sha256": digest})
        if limit is not None and len(outputs) >= limit:
            break
    return outputs
