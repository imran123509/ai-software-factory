"""Well-formed agent outputs, and helpers to damage them one way at a time."""

import json
from typing import Any

from factory.domain.analysis import (
    CriterionDraft,
    FunctionalRequirement,
    Priority,
    Quality,
    QualityRequirement,
    Question,
    RequirementAnalysis,
)
from factory.domain.design import (
    ArchitectureDraft,
    Column,
    ColumnType,
    Decision,
    Index,
    Module,
    Table,
)
from factory.domain.enums import VerificationMethod
from factory.llm.fake import text_response


def question(key: str = "Q-1", *, blocking: bool = True) -> Question:
    return Question(
        key=key,
        text="Which channels must be supported?",
        why_it_matters="Each channel needs its own provider integration.",
        blocking=blocking,
        assumed_default="Email only",
    )


def analysis(**changes: Any) -> RequirementAnalysis:
    base = RequirementAnalysis(
        title="Notification service",
        summary="Send notifications to users.",
        functional_requirements=[
            FunctionalRequirement(id="FR-1", text="Create a notification", priority=Priority.MUST),
            FunctionalRequirement(id="FR-2", text="Read a notification", priority=Priority.SHOULD),
        ],
        quality_requirements=[
            QualityRequirement(id="NFR-1", quality=Quality.PERFORMANCE, text="p95 under 200 ms")
        ],
        business_rules=["A notification belongs to one user"],
        error_handling=["Unknown notification returns 404"],
        security=["Callers must authenticate"],
        assumptions=["Email is the only channel"],
        out_of_scope=["Push notifications"],
        acceptance_criteria=[
            CriterionDraft(
                key="AC-1",
                text="When a notification is posted, it is stored",
                verification=VerificationMethod.TEST,
                covers=["FR-1"],
            ),
            CriterionDraft(
                key="AC-2",
                text="When a stored notification is requested, it is returned within 200 ms",
                verification=VerificationMethod.TEST,
                covers=["FR-2", "NFR-1"],
            ),
        ],
        questions=[],
    )
    return base.model_copy(update=changes)


def openapi(**operation_changes: Any) -> dict[str, Any]:
    def op(operation_id: str, refs: list[str]) -> dict[str, Any]:
        return {
            "operationId": operation_id,
            "x-requirements": refs,
            "responses": {"200": {"description": "ok"}},
        }

    document: dict[str, Any] = {
        "openapi": "3.1.0",
        "info": {"title": "Notifications", "version": "1.0.0"},
        "paths": {
            "/notifications": {"post": op("createNotification", ["FR-1"])},
            "/notifications/{id}": {
                "get": {
                    **op("readNotification", ["FR-2", "NFR-1"]),
                    "parameters": [
                        {"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}
                    ],
                }
            },
        },
    }
    for name in ("health", "metrics"):
        operation = {"operationId": name, "responses": {"200": {"description": "ok"}}}
        document["paths"][f"/{name}"] = {"get": operation}
    document["paths"]["/notifications"]["post"].update(operation_changes)
    return document


def _column(name: str, type_: ColumnType, *, pk: bool = False, references: str = "") -> Column:
    return Column(
        name=name,
        type=type_,
        nullable=False,
        primary_key=pk,
        unique=False,
        references=references,
    )


def design(**changes: Any) -> ArchitectureDraft:
    base = ArchitectureDraft(
        title="Notification architecture",
        summary="A FastAPI service with one table per aggregate.",
        openapi_json=json.dumps(openapi()),
        asgi_app="app.main:app",
        tables=[
            Table(
                name="notification",
                purpose="A notification to deliver",
                columns=[
                    _column("id", ColumnType.UUID, pk=True),
                    _column("body", ColumnType.TEXT),
                    _column("created_at", ColumnType.TIMESTAMPTZ),
                ],
                indexes=[Index(columns=["created_at"], unique=False)],
            ),
            Table(
                name="delivery",
                purpose="One delivery attempt",
                columns=[
                    _column("id", ColumnType.UUID, pk=True),
                    _column("notification_id", ColumnType.UUID, references="notification.id"),
                ],
                indexes=[Index(columns=["notification_id"], unique=False)],
            ),
        ],
        modules=[
            Module(
                name="api",
                responsibility="HTTP surface",
                owned_paths=["src/app/api/"],
                depends_on=["store"],
                covers=["FR-1", "FR-2"],
            ),
            Module(
                name="store",
                responsibility="Persistence",
                owned_paths=["src/app/store/"],
                depends_on=[],
                covers=["NFR-1"],
            ),
        ],
        decisions=[
            Decision(
                title="Sync API",
                decision="Handle requests synchronously",
                rationale="Simple",
                alternatives_rejected=["A message queue"],
            )
        ],
        constraints=["No raw SQL in handlers"],
        risks=["Provider outages"],
    )
    return base.model_copy(update=changes)


def reply(output: Any) -> Any:
    """A model reply whose text is the structured output."""
    return text_response(output.model_dump_json())


def plan_draft(**changes: Any) -> Any:
    from factory.domain.planning import PlanDraft, TaskDraft

    def task(key: str, role: str, depends: list[str], paths: list[str], **extra: Any) -> TaskDraft:
        fields: dict[str, Any] = {
            "key": key,
            "role": role,
            "title": f"Task {key}",
            "description": f"Do {key} as the architecture says",
            "depends_on": depends,
            "owned_paths": paths,
            "resources": [],
            "ac_keys": [],
        }
        return TaskDraft(**{**fields, **extra})

    base = PlanDraft(
        summary="Scaffold, then store and API in parallel with the tests, then wire up.",
        tasks=[
            task("T1", "developer", [], ["pyproject.toml"], resources=["dependencies"]),
            task("T2", "developer", ["T1"], ["src/app/store/**"], ac_keys=["AC-2"]),
            task("T3", "developer", ["T1"], ["src/app/api/**"], ac_keys=["AC-1"]),
            task("T4", "test_author", ["T1"], ["tests/**"]),
            task(
                "T5",
                "developer",
                ["T2", "T3", "T4"],
                ["src/app/main.py"],
                resources=["wiring"],
            ),
        ],
    )
    return base.model_copy(update=changes)
