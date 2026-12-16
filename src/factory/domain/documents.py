"""Schemas for the approved documents.

Phase 2 fixes only what the workflow engine depends on. Phases 4 and 5 add the rich
specification, architecture and plan-validation rules.
"""

import hashlib
import json
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from factory.domain.dag import longest_path_lengths
from factory.domain.enums import DocumentKind, VerificationMethod
from factory.domain.errors import InvalidDocumentError

_Key = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Criterion(_Strict):
    key: str = _Key
    text: str = Field(min_length=1)
    verification: VerificationMethod


class SpecContent(_Strict):
    title: str = Field(min_length=1)
    acceptance_criteria: list[Criterion] = Field(min_length=1)
    sections: dict[str, Any] = Field(default_factory=dict)


class ArchitectureContent(_Strict):
    title: str = Field(min_length=1)
    sections: dict[str, Any] = Field(default_factory=dict)


class PlannedTask(_Strict):
    key: str = _Key
    role: str = Field(min_length=1, max_length=32)
    title: str = Field(min_length=1, max_length=200)
    description: str = ""
    depends_on: list[str] = Field(default_factory=list)
    owned_paths: list[str] = Field(default_factory=list)
    resources: list[str] = Field(default_factory=list)
    ac_keys: list[str] = Field(default_factory=list)
    max_attempts: int = Field(default=3, ge=1, le=10)


class PlanContent(_Strict):
    summary: str = ""
    tasks: list[PlannedTask] = Field(min_length=1, max_length=200)


_SCHEMAS: dict[DocumentKind, type[BaseModel]] = {
    DocumentKind.SPEC: SpecContent,
    DocumentKind.ARCHITECTURE: ArchitectureContent,
    DocumentKind.PLAN: PlanContent,
}


def parse_content(kind: DocumentKind, content: dict[str, Any]) -> BaseModel:
    try:
        parsed = _SCHEMAS[kind].model_validate(content)
    except ValidationError as exc:
        raise InvalidDocumentError(str(exc)) from exc
    if isinstance(parsed, SpecContent):
        _require_unique([c.key for c in parsed.acceptance_criteria], "acceptance criterion")
    return parsed


def validate_plan(plan: PlanContent, criterion_keys: set[str]) -> dict[str, int]:
    """Check the plan against the approved spec and return task priorities."""
    _require_unique([t.key for t in plan.tasks], "task")
    covered = {key for task in plan.tasks for key in task.ac_keys}
    if unknown := sorted(covered - criterion_keys):
        raise InvalidDocumentError(f"plan references unknown acceptance criteria {unknown}")
    if uncovered := sorted(criterion_keys - covered):
        raise InvalidDocumentError(f"no task covers acceptance criteria {uncovered}")
    return longest_path_lengths({t.key: t.depends_on for t in plan.tasks})


def content_hash(content: dict[str, Any]) -> str:
    canonical = json.dumps(content, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _require_unique(keys: list[str], what: str) -> None:
    if duplicates := sorted({k for k in keys if keys.count(k) > 1}):
        raise InvalidDocumentError(f"duplicate {what} keys {duplicates}")
