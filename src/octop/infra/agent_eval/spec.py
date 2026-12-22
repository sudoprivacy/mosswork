"""Validated inputs and deterministic assertions for an evaluation."""

import csv
import io
import json
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import PurePosixPath
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

Identifier = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")]
Nonempty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


def relative_path(name: str) -> str:
    parts = PurePosixPath(name).parts
    if (
        not parts
        or any(not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", part) for part in parts)
        or "/".join(parts) != name
    ):
        raise ValueError("expected a safe workspace-relative path")
    return name


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Assertion(StrictModel):
    kind: Literal["file_exists", "csv_columns", "csv_number", "response_contains"]
    path: str | None = None
    columns: list[Nonempty] = Field(default_factory=list)
    column: Nonempty | None = None
    row: int = Field(default=1, ge=1)
    expected: Nonempty | None = None

    @model_validator(mode="after")
    def require_arguments(self) -> "Assertion":
        if self.kind == "response_contains":
            if self.expected is None or self.path is not None:
                raise ValueError("response_contains requires expected text and no file path")
        else:
            if self.path is None:
                raise ValueError("file assertions require a path")
            relative_path(self.path)
        if self.kind == "csv_columns" and not self.columns:
            raise ValueError("csv_columns requires column names")
        if self.kind == "csv_number":
            if self.column is None or self.expected is None:
                raise ValueError("csv_number requires column and expected")
            try:
                if not Decimal(self.expected).is_finite():
                    raise ValueError("expected a finite number")
            except InvalidOperation as exc:
                raise ValueError("expected a finite number") from exc
        return self


class Case(StrictModel):
    case_id: Identifier
    version: Identifier
    prompt: Nonempty
    fixtures: dict[str, str] = Field(default_factory=dict)
    assertions: list[Assertion] = Field(min_length=1)
    review: Nonempty | None = None

    @field_validator("fixtures")
    @classmethod
    def validate_fixtures(cls, value: dict[str, str]) -> dict[str, str]:
        for destination, source in value.items():
            relative_path(destination)
            relative_path(source)
        return value

    @model_validator(mode="after")
    def forbid_preseeded_outputs(self) -> "Case":
        if any(check.path in self.fixtures for check in self.assertions):
            raise ValueError("an asserted output cannot be supplied as an input fixture")
        return self


class Dataset(StrictModel):
    version: Identifier
    cases: list[Case] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_cases(self) -> "Dataset":
        if len({case.case_id for case in self.cases}) != len(self.cases):
            raise ValueError("case IDs must be unique")
        return self


class ExpertVersion(StrictModel):
    version: Identifier
    code_revision: Nonempty
    system_prompt: Nonempty
    skill_package_ids: list[Identifier] = Field(default_factory=list)
    skills_revision: Nonempty
    model: Annotated[str, StringConstraints(pattern=r"^[^/\s]+/\S+$")]
    temperature: float = Field(default=0, ge=0, le=2)
    max_tokens: int = Field(default=2048, ge=1)
    max_iters: int = Field(default=100, ge=1)
    template_name: Literal["general-assistant"] = "general-assistant"


@dataclass(frozen=True)
class AssertionResult:
    assertion: str
    expected: str
    actual: str
    passed: bool


def evaluate(check: Assertion, artifacts: dict[str, bytes], response: str) -> AssertionResult:
    if check.kind == "response_contains":
        expected = check.expected or ""
        passed = expected in response
        return AssertionResult(check.kind, expected, "found" if passed else "missing", passed)

    path = check.path or ""
    blob = artifacts.get(path)
    if check.kind == "file_exists":
        return AssertionResult(
            path, "file exists", "present" if blob is not None else "missing", blob is not None
        )

    name = f"{path} column {check.column} row {check.row}" if check.column else f"{path} headers"
    expected = check.expected or ", ".join(check.columns)
    if blob is None:
        return AssertionResult(name, expected, "missing file", False)
    try:
        reader = csv.DictReader(io.StringIO(blob.decode("utf-8-sig"), newline=""), strict=True)
        headers = reader.fieldnames or []
        if len(set(headers)) != len(headers):
            return AssertionResult(name, expected, "duplicate headers", False)
        if check.kind == "csv_columns":
            missing = [column for column in check.columns if column not in headers]
            return AssertionResult(
                name,
                expected,
                f"missing columns: {', '.join(missing)}" if missing else "present",
                not missing,
            )
        if check.column not in headers:
            return AssertionResult(name, expected, f"missing column: {check.column}", False)
        for index, row in enumerate(reader, 1):
            if index == check.row:
                value = row.get(check.column) or ""
                try:
                    passed = Decimal(value) == Decimal(expected)
                except InvalidOperation:
                    passed = False
                return AssertionResult(name, expected, value[:200], passed)
    except (UnicodeError, csv.Error):
        return AssertionResult(name, expected, "invalid UTF-8 CSV", False)
    return AssertionResult(name, expected, "missing data row", False)


def version_metadata(spec: ExpertVersion) -> dict[str, object]:
    import hashlib

    data = spec.model_dump(exclude={"system_prompt"})
    data["prompt_sha256"] = hashlib.sha256(spec.system_prompt.encode()).hexdigest()
    normalized = json.dumps(spec.model_dump(), sort_keys=True).encode()
    data["config_sha256"] = hashlib.sha256(normalized).hexdigest()
    return data
