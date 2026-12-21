"""Read and atomically replace versioned package and expert directories."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeVar

from octop.infra.db.repos.execution import ExecutionConflict
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.shared_resources import SharedResources, enabled

T = TypeVar("T")


@contextmanager
def _errors(kind: str, key: str) -> Iterator[None]:
    details = {"kind": kind, "resource_id": key}
    try:
        yield
    except ExecutionConflict as exc:
        raise MossworkError.localized(ErrorCode.SHARED_RESOURCE_CHANGED, details=details) from exc
    except (OSError, ValueError) as exc:
        raise MossworkError.localized(
            ErrorCode.SHARED_RESOURCE_UNAVAILABLE, details=details
        ) from exc


class ResourceSnapshots:
    def __init__(self, services: Any, kind: str, directory: Path) -> None:
        self.kind = kind
        self.directory = directory
        self.shared = (
            SharedResources(services, root=directory.parent)
            if services is not None and enabled(services)
            else None
        )

    def read(self, key: str) -> tuple[str | None, Path]:
        if self.shared is None:
            return None, self.directory / key
        with _errors(self.kind, key):
            version = self.shared.version(self.kind, key)
            if not version:
                raise FileNotFoundError(key)
            return version, self.shared.resolve_tree(self.kind, key, version=version)

    def publish(self, key: str, root: Path, expected: str | None, write: Callable[[Any], T]) -> T:
        assert self.shared is not None
        result: list[T] = []
        with _errors(self.kind, key):
            self.shared.publish_tree(
                self.kind,
                key,
                root,
                expected=expected,
                write=lambda conn: result.append(write(conn)),
            )
        return result[0]

    def withdraw(self, key: str, write: Callable[[Any], None]) -> None:
        assert self.shared is not None
        with _errors(self.kind, key):
            version = self.shared.version(self.kind, key)
            if not version:
                raise FileNotFoundError(key)
            self.shared.withdraw(self.kind, key, expected=version, write=write)
