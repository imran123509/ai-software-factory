import os
from collections.abc import AsyncIterator, Iterator
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from pg import temporary_cluster
from sqlalchemy import make_url, select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from factory.domain.enums import DocumentKind
from factory.domain.results import TaskContext
from factory.orchestration.runs import RunService
from factory.orchestration.scheduler import Scheduler
from factory.persistence.db import (
    SessionFactory,
    create_engine,
    create_session_factory,
    upgrade_database,
)
from factory.persistence.models import Base, Run, Task


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    """Deliberately fails rather than skips when no database is available."""
    if url := os.environ.get("FACTORY_TEST_DATABASE_URL"):
        if not str(make_url(url).database).endswith("_test"):
            raise RuntimeError("tests erase the database; its name must end in _test")
        upgrade_database(url)
        yield url
    else:
        with temporary_cluster() as url:
            upgrade_database(url)
            yield url


@pytest.fixture(scope="session")
async def engine(database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(database_url)
    yield engine
    await engine.dispose()


@pytest.fixture
async def sessions(engine: AsyncEngine) -> SessionFactory:
    tables = ", ".join(t.name for t in Base.metadata.sorted_tables)
    async with engine.begin() as connection:
        await connection.execute(text(f"TRUNCATE {tables} RESTART IDENTITY CASCADE"))
    return create_session_factory(engine)


@pytest.fixture
def runs(sessions: SessionFactory) -> RunService:
    return RunService(sessions)


@pytest.fixture
def scheduler(sessions: SessionFactory) -> Scheduler:
    return Scheduler(sessions, lease_seconds=60)


def spec_content(*keys: str) -> dict[str, Any]:
    return {
        "title": "Spec",
        "acceptance_criteria": [
            {"key": key, "text": f"{key} holds", "verification": "test"} for key in keys
        ],
    }


def planned(key: str, *depends_on: str, **extra: Any) -> dict[str, Any]:
    return {
        "key": key,
        "role": "developer",
        "title": f"Task {key}",
        "depends_on": list(depends_on),
        **extra,
    }


async def start_run(
    runs: RunService,
    *tasks: dict[str, Any],
    budget: Decimal = Decimal(50),
    spec: dict[str, Any] | None = None,
    architecture: dict[str, Any] | None = None,
) -> Run:
    """Drive a new run through both approvals so that it is executing."""
    tasks[0].setdefault("ac_keys", ["AC-1"])
    project = await runs.create_project(f"p-{uuid4()}")
    requirement = await runs.add_requirement(project.id, "build it")
    run = await runs.create_run(requirement.id, budget)
    _, approval = await runs.submit_document(
        run.id, DocumentKind.SPEC, spec or spec_content("AC-1")
    )
    assert approval
    await runs.decide(approval.id, approve=True, subject_hash=approval.subject_hash, decided_by="t")
    await runs.submit_document(run.id, DocumentKind.ARCHITECTURE, architecture or {"title": "Arch"})
    _, approval = await runs.submit_document(run.id, DocumentKind.PLAN, {"tasks": list(tasks)})
    assert approval
    await runs.decide(approval.id, approve=True, subject_hash=approval.subject_hash, decided_by="t")
    return run


async def tasks_by_key(sessions: SessionFactory, run: Run, kind: str = "work") -> dict[str, Task]:
    """Tasks of the plan by default; pass kind="stage" for the agent stages."""
    async with sessions() as session:
        found = await session.scalars(select(Task).where(Task.run_id == run.id, Task.kind == kind))
        return {t.key: t for t in found}


async def load_run(sessions: SessionFactory, run: Run) -> Run:
    async with sessions() as session:
        return await session.get_one(Run, run.id)


async def claim_context(scheduler: Scheduler, worker: str = "w1") -> TaskContext:
    claim = await scheduler.claim(worker)
    assert claim is not None
    return claim.context
