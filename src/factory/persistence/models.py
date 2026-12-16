from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Identity,
    Index,
    MetaData,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from factory.domain.enums import (
    ApprovalStatus,
    ApprovalSubject,
    AttemptStatus,
    DocumentKind,
    DocumentStatus,
    FailureClass,
    GateOutcome,
    RunStatus,
    TaskStatus,
    VerificationMethod,
)


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(table_name)s_%(column_0_N_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
            "pk": "pk_%(table_name)s",
        }
    )
    type_annotation_map = {  # noqa: RUF012 - SQLAlchemy configuration hook
        datetime: DateTime(timezone=True),
        dict[str, Any]: JSONB,
        list[str]: ARRAY(Text),
        Decimal: Numeric(12, 4),
    }


def _enum(enum_type: type[StrEnum], name: str) -> Enum:
    return Enum(
        enum_type,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=32,
        values_callable=lambda members: [m.value for m in members],
    )


def _pk() -> Mapped[UUID]:
    return mapped_column(primary_key=True, default=uuid4)


def _fk(target: str, *, index: bool = False) -> Mapped[UUID]:
    return mapped_column(ForeignKey(target), index=index)


def _created() -> Mapped[datetime]:
    return mapped_column(server_default=func.now())


class Project(Base):
    __tablename__ = "project"

    id: Mapped[UUID] = _pk()
    name: Mapped[str] = mapped_column(String(100), unique=True)
    repo_url: Mapped[str | None]
    default_branch: Mapped[str] = mapped_column(String(100), default="main")
    stack_profile: Mapped[str] = mapped_column(String(50), default="python-fastapi")
    created_at: Mapped[datetime] = _created()


class Requirement(Base):
    __tablename__ = "requirement"
    __table_args__ = (UniqueConstraint("project_id", "version"),)

    id: Mapped[UUID] = _pk()
    project_id: Mapped[UUID] = _fk("project.id")
    version: Mapped[int]
    body: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = _created()


class Document(Base):
    __tablename__ = "document"
    __table_args__ = (UniqueConstraint("project_id", "kind", "version"),)

    id: Mapped[UUID] = _pk()
    project_id: Mapped[UUID] = _fk("project.id")
    kind: Mapped[DocumentKind] = mapped_column(_enum(DocumentKind, "kind"))
    version: Mapped[int]
    content: Mapped[dict[str, Any]]
    content_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[DocumentStatus] = mapped_column(
        _enum(DocumentStatus, "status"), default=DocumentStatus.DRAFT
    )
    created_at: Mapped[datetime] = _created()


class AcceptanceCriterion(Base):
    __tablename__ = "acceptance_criterion"
    __table_args__ = (UniqueConstraint("document_id", "key"),)

    id: Mapped[UUID] = _pk()
    document_id: Mapped[UUID] = _fk("document.id")
    key: Mapped[str] = mapped_column(String(64))
    text: Mapped[str] = mapped_column(Text)
    verification: Mapped[VerificationMethod] = mapped_column(
        _enum(VerificationMethod, "verification")
    )


class Run(Base):
    __tablename__ = "run"

    id: Mapped[UUID] = _pk()
    project_id: Mapped[UUID] = _fk("project.id", index=True)
    requirement_id: Mapped[UUID] = _fk("requirement.id")
    spec_id: Mapped[UUID | None] = mapped_column(ForeignKey("document.id"))
    architecture_id: Mapped[UUID | None] = mapped_column(ForeignKey("document.id"))
    plan_id: Mapped[UUID | None] = mapped_column(ForeignKey("document.id"))
    status: Mapped[RunStatus] = mapped_column(
        _enum(RunStatus, "status"), default=RunStatus.ANALYZING, index=True
    )
    pause_reason: Mapped[str | None]
    budget_usd: Mapped[Decimal]
    spent_usd: Mapped[Decimal] = mapped_column(default=Decimal(0))
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class Task(Base):
    __tablename__ = "task"
    __table_args__ = (
        UniqueConstraint("run_id", "key"),
        # A task holds a lease exactly while a worker is acting on it.
        CheckConstraint(
            "(status IN ('running','verifying','integrating')) = "
            "(lease_owner IS NOT NULL AND lease_expires_at IS NOT NULL)",
            name="lease_matches_status",
        ),
        Index("ix_task_run_id_status", "run_id", "status"),
        Index(
            "ix_task_lease_expires_at",
            "lease_expires_at",
            postgresql_where=text("lease_expires_at IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = _pk()
    run_id: Mapped[UUID] = _fk("run.id")
    key: Mapped[str] = mapped_column(String(64))
    # "work" tasks come from the approved plan; "stage" tasks run the pre-plan agents.
    kind: Mapped[str] = mapped_column(String(16), default="work", server_default="work")
    role: Mapped[str] = mapped_column(String(32))
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[TaskStatus] = mapped_column(
        _enum(TaskStatus, "status"), default=TaskStatus.PENDING
    )
    priority: Mapped[int] = mapped_column(default=0)
    owned_paths: Mapped[list[str]] = mapped_column(default=list)
    resources: Mapped[list[str]] = mapped_column(default=list)
    ac_keys: Mapped[list[str]] = mapped_column(default=list)
    max_attempts: Mapped[int] = mapped_column(default=3)
    failed_attempts: Mapped[int] = mapped_column(default=0)
    infra_failures: Mapped[int] = mapped_column(default=0)
    transient_failures: Mapped[int] = mapped_column(default=0)
    # Attempts numbered at or below this are ignored by no-progress detection.
    retry_floor: Mapped[int] = mapped_column(default=0)
    fresh_context: Mapped[bool] = mapped_column(default=False)
    available_at: Mapped[datetime] = mapped_column(server_default=func.now())
    lease_owner: Mapped[str | None] = mapped_column(String(200))
    lease_epoch: Mapped[int] = mapped_column(default=0)
    lease_expires_at: Mapped[datetime | None]
    escalation_reason: Mapped[str | None]
    created_at: Mapped[datetime] = _created()
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())


class TaskDependency(Base):
    __tablename__ = "task_dependency"
    __table_args__ = (CheckConstraint("task_id <> depends_on_id", name="not_self"),)

    task_id: Mapped[UUID] = mapped_column(ForeignKey("task.id"), primary_key=True)
    depends_on_id: Mapped[UUID] = mapped_column(ForeignKey("task.id"), primary_key=True, index=True)


class AgentDefinition(Base):
    """What an agent was: the exact prompt and model settings an attempt ran with."""

    __tablename__ = "agent_definition"
    __table_args__ = (UniqueConstraint("role", "model", "effort", "prompt_sha256"),)

    id: Mapped[UUID] = _pk()
    role: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(64))
    effort: Mapped[str] = mapped_column(String(16))
    prompt_sha256: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = _created()


class Attempt(Base):
    __tablename__ = "attempt"
    __table_args__ = (
        UniqueConstraint("task_id", "number"),
        Index(
            "uq_attempt_one_active_per_task",
            "task_id",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
    )

    id: Mapped[UUID] = _pk()
    task_id: Mapped[UUID] = _fk("task.id")
    number: Mapped[int]
    status: Mapped[AttemptStatus] = mapped_column(
        _enum(AttemptStatus, "status"), default=AttemptStatus.ACTIVE
    )
    agent_role: Mapped[str] = mapped_column(String(32))
    worker_id: Mapped[str] = mapped_column(String(200))
    resumed_from_id: Mapped[UUID | None] = mapped_column(ForeignKey("attempt.id"))
    agent_definition_id: Mapped[UUID | None] = mapped_column(ForeignKey("agent_definition.id"))
    failure_class: Mapped[FailureClass | None] = mapped_column(_enum(FailureClass, "failure_class"))
    failure_fingerprint: Mapped[str | None] = mapped_column(Text)
    failure_detail: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = _created()
    ended_at: Mapped[datetime | None]


class Artifact(Base):
    __tablename__ = "artifact"

    id: Mapped[UUID] = _pk()
    attempt_id: Mapped[UUID] = _fk("attempt.id", index=True)
    kind: Mapped[str] = mapped_column(String(50))
    sha256: Mapped[str] = mapped_column(String(64))
    size: Mapped[int] = mapped_column(BigInteger)
    uri: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = _created()


class ValidationResult(Base):
    __tablename__ = "validation_result"

    id: Mapped[UUID] = _pk()
    attempt_id: Mapped[UUID] = _fk("attempt.id", index=True)
    gate: Mapped[str] = mapped_column(String(50))
    outcome: Mapped[GateOutcome] = mapped_column(_enum(GateOutcome, "outcome"))
    tree_sha: Mapped[str | None] = mapped_column(String(64))
    duration_ms: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime] = _created()


class LLMCall(Base):
    """One model round trip. The transcript is rebuilt from these rows, so a retried attempt
    never pays again for turns that already completed."""

    __tablename__ = "llm_call"
    __table_args__ = (UniqueConstraint("attempt_id", "agent", "seq"),)

    id: Mapped[UUID] = _pk()
    attempt_id: Mapped[UUID] = _fk("attempt.id", index=True)
    # Which conversation within the attempt: the agent's role, or role plus input version.
    agent: Mapped[str] = mapped_column(String(64))
    seq: Mapped[int]
    provider: Mapped[str] = mapped_column(String(32))
    model: Mapped[str] = mapped_column(String(64))
    request_hash: Mapped[str] = mapped_column(String(64))
    # Messages added to the conversation since the previous call, then the model's reply.
    input_messages: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    response_message: Mapped[dict[str, Any]]
    stop_reason: Mapped[str] = mapped_column(String(32))
    input_tokens: Mapped[int]
    output_tokens: Mapped[int]
    cache_read_tokens: Mapped[int]
    cache_write_tokens: Mapped[int]
    cost_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6))
    cost_estimated: Mapped[bool] = mapped_column(default=False)
    latency_ms: Mapped[int]
    provider_request_id: Mapped[str | None] = mapped_column(String(100))
    input_transformations: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    created_at: Mapped[datetime] = _created()


class Question(Base):
    """A question the Requirement agent could not resolve from the requirement alone."""

    __tablename__ = "question"
    __table_args__ = (UniqueConstraint("run_id", "round", "key"),)

    id: Mapped[UUID] = _pk()
    run_id: Mapped[UUID] = _fk("run.id", index=True)
    round: Mapped[int]
    key: Mapped[str] = mapped_column(String(64))
    text: Mapped[str] = mapped_column(Text)
    why_it_matters: Mapped[str] = mapped_column(Text)
    blocking: Mapped[bool]
    assumed_default: Mapped[str] = mapped_column(Text)
    answer: Mapped[str | None] = mapped_column(Text)
    answered_by: Mapped[str | None] = mapped_column(String(100))
    answered_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = _created()


class Approval(Base):
    __tablename__ = "approval"
    __table_args__ = (
        Index(
            "uq_approval_one_pending",
            "run_id",
            "subject_kind",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
    )

    id: Mapped[UUID] = _pk()
    run_id: Mapped[UUID] = _fk("run.id", index=True)
    subject_kind: Mapped[ApprovalSubject] = mapped_column(_enum(ApprovalSubject, "subject_kind"))
    subject_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[ApprovalStatus] = mapped_column(
        _enum(ApprovalStatus, "status"), default=ApprovalStatus.PENDING
    )
    decided_by: Mapped[str | None] = mapped_column(String(100))
    decided_at: Mapped[datetime | None]
    comment: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created()


class Event(Base):
    """Append-only audit log. A database trigger rejects UPDATE and DELETE."""

    __tablename__ = "event"
    __table_args__ = (Index("ix_event_run_id_id", "run_id", "id"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    run_id: Mapped[UUID] = _fk("run.id")
    task_id: Mapped[UUID | None] = mapped_column(ForeignKey("task.id"))
    attempt_id: Mapped[UUID | None] = mapped_column(ForeignKey("attempt.id"))
    type: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict[str, Any]] = mapped_column(default=dict)
    created_at: Mapped[datetime] = _created()
