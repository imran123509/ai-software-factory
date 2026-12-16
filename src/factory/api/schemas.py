from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from factory.domain.enums import (
    ApprovalStatus,
    ApprovalSubject,
    AttemptStatus,
    DocumentKind,
    DocumentStatus,
    FailureClass,
    RunStatus,
    TaskStatus,
)


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProjectIn(_In):
    name: str = Field(min_length=1, max_length=100)
    repo_url: str | None = None


class ProjectOut(_Out):
    id: UUID
    name: str
    repo_url: str | None
    default_branch: str


class RequirementIn(_In):
    body: str = Field(min_length=1, max_length=100_000)


class RequirementOut(_Out):
    id: UUID
    project_id: UUID
    version: int
    body: str


class RunIn(_In):
    requirement_id: UUID
    budget_usd: Decimal | None = Field(default=None, gt=0, max_digits=12, decimal_places=4)


class ResumeIn(_In):
    budget_usd: Decimal | None = Field(default=None, gt=0, max_digits=12, decimal_places=4)


class RunOut(_Out):
    id: UUID
    project_id: UUID
    requirement_id: UUID
    spec_id: UUID | None
    architecture_id: UUID | None
    plan_id: UUID | None
    status: RunStatus
    pause_reason: str | None
    budget_usd: Decimal
    spent_usd: Decimal


class DocumentIn(_In):
    content: dict[str, Any]


class DocumentOut(_Out):
    id: UUID
    kind: DocumentKind
    version: int
    status: DocumentStatus
    content: dict[str, Any]
    content_hash: str


class ApprovalOut(_Out):
    id: UUID
    run_id: UUID
    subject_kind: ApprovalSubject
    subject_hash: str
    status: ApprovalStatus
    decided_by: str | None
    comment: str | None


class SubmittedOut(BaseModel):
    document: DocumentOut
    approval: ApprovalOut | None


class QuestionOut(_Out):
    key: str
    round: int
    text: str
    why_it_matters: str
    blocking: bool
    assumed_default: str
    answer: str | None


class AnswersIn(_In):
    answers: dict[str, str] = Field(min_length=1)


class BudgetIn(_In):
    budget_usd: Decimal = Field(gt=0)


class PlanAnalysisOut(_Out):
    """The shape of the plan, for the person deciding whether to approve it."""

    waves: list[list[str]]
    critical_path: list[str]
    max_width: int
    contention: dict[str, list[str]]
    unordered_pairs_sharing_resources: int


class DecisionIn(_In):
    approve: bool
    subject_hash: str = Field(min_length=64, max_length=64)
    comment: str | None = Field(default=None, max_length=5000)


class TaskOut(_Out):
    id: UUID
    key: str
    kind: str
    role: str
    title: str
    status: TaskStatus
    failed_attempts: int
    infra_failures: int
    escalation_reason: str | None


class AttemptOut(_Out):
    id: UUID
    number: int
    status: AttemptStatus
    worker_id: str
    resumed_from_id: UUID | None
    failure_class: FailureClass | None
    failure_detail: str | None


class EventOut(_Out):
    id: int
    task_id: UUID | None
    attempt_id: UUID | None
    type: str
    payload: dict[str, Any]
    created_at: datetime


class PublishedOut(_Out):
    number: int
    url: str
    draft: bool
    head_sha: str


class SyncOut(_Out):
    run_status: RunStatus
    pull_request: str
    url: str
    ci: str
