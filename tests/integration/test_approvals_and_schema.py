import asyncio
from decimal import Decimal

import pytest
from alembic import command
from conftest import load_run, planned, spec_content, start_run, tasks_by_key
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from factory.domain.enums import DocumentKind, RunStatus
from factory.domain.errors import ConflictError, InvalidDocumentError
from factory.orchestration.runs import RunService
from factory.persistence.db import SessionFactory, alembic_config


async def _submitted_spec(runs: RunService):  # type: ignore[no-untyped-def]
    project = await runs.create_project("demo")
    requirement = await runs.add_requirement(project.id, "build it")
    run = await runs.create_run(requirement.id, Decimal(5))
    _, approval = await runs.submit_document(run.id, DocumentKind.SPEC, spec_content("AC-1"))
    return run, approval


async def test_approval_is_bound_to_the_reviewed_content(
    runs: RunService, sessions: SessionFactory
) -> None:
    run, approval = await _submitted_spec(runs)
    with pytest.raises(ConflictError, match="does not match"):
        await runs.decide(approval.id, approve=True, subject_hash="0" * 64, decided_by="t")
    assert (await load_run(sessions, run)).status == RunStatus.AWAITING_SPEC_APPROVAL

    await runs.decide(approval.id, approve=True, subject_hash=approval.subject_hash, decided_by="t")
    with pytest.raises(ConflictError, match="already"):
        await runs.decide(
            approval.id, approve=False, subject_hash=approval.subject_hash, decided_by="t"
        )


async def test_rejected_spec_returns_to_analysis_and_gets_a_new_version(
    runs: RunService, sessions: SessionFactory
) -> None:
    run, approval = await _submitted_spec(runs)
    await runs.decide(
        approval.id, approve=False, subject_hash=approval.subject_hash, decided_by="t"
    )
    assert (await load_run(sessions, run)).status == RunStatus.ANALYZING
    document, _ = await runs.submit_document(run.id, DocumentKind.SPEC, spec_content("AC-2"))
    assert document.version == 2


async def test_steps_cannot_be_skipped(runs: RunService) -> None:
    run, _ = await _submitted_spec(runs)
    with pytest.raises(ConflictError):
        await runs.submit_document(run.id, DocumentKind.PLAN, {"tasks": [planned("a")]})


async def test_resume_cannot_bypass_plan_approval(
    runs: RunService, sessions: SessionFactory
) -> None:
    run, approval = await _submitted_spec(runs)
    await runs.decide(approval.id, approve=True, subject_hash=approval.subject_hash, decided_by="t")
    await runs.submit_document(run.id, DocumentKind.ARCHITECTURE, {"title": "A"})
    plan = {"tasks": [planned("a", ac_keys=["AC-1"])]}
    await runs.submit_document(run.id, DocumentKind.PLAN, plan)
    with pytest.raises(ConflictError, match="only a paused run"):
        await runs.resume(run.id)
    assert (await load_run(sessions, run)).status == RunStatus.AWAITING_PLAN_APPROVAL


async def test_invalid_plan_leaves_no_trace(runs: RunService, sessions: SessionFactory) -> None:
    run, approval = await _submitted_spec(runs)
    await runs.decide(approval.id, approve=True, subject_hash=approval.subject_hash, decided_by="t")
    await runs.submit_document(run.id, DocumentKind.ARCHITECTURE, {"title": "A"})
    cyclic = [planned("a", "b", ac_keys=["AC-1"]), planned("b", "a")]
    with pytest.raises(InvalidDocumentError, match="cycle"):
        await runs.submit_document(run.id, DocumentKind.PLAN, {"tasks": cyclic})
    assert (await load_run(sessions, run)).status == RunStatus.PLANNING
    assert await tasks_by_key(sessions, run) == {}


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE event SET type = 'x'",
        "DELETE FROM event",
        "UPDATE document SET content = '{}'",
        "DELETE FROM document",
    ],
)
async def test_database_refuses_to_rewrite_history(
    runs: RunService, sessions: SessionFactory, statement: str
) -> None:
    await start_run(runs, planned("a"))
    with pytest.raises(DBAPIError, match="not allowed"):
        async with sessions.begin() as session:
            await session.execute(text(statement))


async def test_database_refuses_a_running_task_without_a_lease(
    runs: RunService, sessions: SessionFactory
) -> None:
    await start_run(runs, planned("a"))
    with pytest.raises(IntegrityError, match="lease_matches_status"):
        async with sessions.begin() as session:
            await session.execute(text("UPDATE task SET status = 'running'"))


async def test_models_and_migrations_agree(database_url: str) -> None:
    # `check` raises if autogenerate would produce any operation.
    await asyncio.to_thread(command.check, alembic_config(database_url))
