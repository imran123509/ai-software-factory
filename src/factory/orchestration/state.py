"""The only place that writes run and task status.

Concurrency rule: every transaction that changes workflow state locks the run row first,
then any task rows. This serializes state changes per run, which closes two races that
row-level task locks do not: two parents completing at once and neither seeing the other,
and two workers claiming tasks that share an exclusive resource. Transactions are short
and runs are independent, so the cost is negligible.
"""

from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from factory.domain.enums import (
    ACTIVE_TASK_STATUSES,
    TASK_KIND_STAGE,
    TASK_KIND_WORK,
    AttemptStatus,
    RunStatus,
    TaskStatus,
)
from factory.domain.errors import NotFoundError
from factory.domain.transitions import ensure_run_transition, ensure_task_transition
from factory.persistence.models import Attempt, Event, Run, Task, TaskDependency

WAITING_ON_ESCALATIONS = "waiting on escalated tasks"


async def lock_run(session: AsyncSession, run_id: UUID) -> Run:
    run = await session.scalar(select(Run).where(Run.id == run_id).with_for_update())
    if run is None:
        raise NotFoundError(f"run {run_id} not found")
    return run


def emit(
    session: AsyncSession,
    run_id: UUID,
    type_: str,
    *,
    task_id: UUID | None = None,
    attempt_id: UUID | None = None,
    **payload: Any,
) -> None:
    session.add(
        Event(run_id=run_id, task_id=task_id, attempt_id=attempt_id, type=type_, payload=payload)
    )


def set_run_status(
    session: AsyncSession, run: Run, target: RunStatus, *, reason: str | None = None
) -> None:
    ensure_run_transition(run.status, target)
    emit(session, run.id, "run.status", previous=run.status, status=target, reason=reason)
    run.status = target
    run.pause_reason = reason if target == RunStatus.PAUSED else None


def set_task_status(
    session: AsyncSession,
    task: Task,
    target: TaskStatus,
    *,
    attempt_id: UUID | None = None,
    **payload: Any,
) -> None:
    ensure_task_transition(task.status, target)
    emit(
        session,
        task.run_id,
        "task.status",
        task_id=task.id,
        attempt_id=attempt_id,
        previous=task.status,
        status=target,
        **payload,
    )
    task.status = target
    if target not in ACTIVE_TASK_STATUSES:
        task.lease_owner = None
        task.lease_expires_at = None


STAGE_TITLES = {
    "requirement": "Analyze requirement",
    "architect": "Design architecture",
    "planner": "Plan the work",
    "verifier": "Verify the finished work",
}


async def enqueue_stage(
    session: AsyncSession,
    run: Run,
    role: str,
    feedback: str | None = None,
    *,
    max_attempts: int | None = None,
) -> Task:
    """Queue an agent stage. The caller must hold the run lock."""
    existing = await session.scalar(
        select(func.count())
        .select_from(Task)
        .where(Task.run_id == run.id, Task.kind == TASK_KIND_STAGE, Task.role == role)
    )
    task = Task(
        run_id=run.id,
        key=f"{role}-{(existing or 0) + 1}",
        kind=TASK_KIND_STAGE,
        role=role,
        title=STAGE_TITLES[role],
        description=feedback or "",
        status=TaskStatus.READY,
    )
    if max_attempts is not None:
        task.max_attempts = max_attempts
    session.add(task)
    await session.flush()
    emit(session, run.id, "task.status", task_id=task.id, previous=None, status=task.status)
    return task


async def settle(session: AsyncSession, run: Run) -> None:
    """Promote unblocked tasks and advance the run. The caller must hold the run lock."""
    await session.flush()
    parent = aliased(Task)
    unmet = (
        select(TaskDependency.task_id)
        .join(parent, parent.id == TaskDependency.depends_on_id)
        .where(TaskDependency.task_id == Task.id, parent.status != TaskStatus.COMPLETED)
    )
    unblocked = await session.scalars(
        select(Task).where(
            Task.run_id == run.id, Task.status == TaskStatus.PENDING, ~unmet.exists()
        )
    )
    for task in unblocked:
        set_task_status(session, task, TaskStatus.READY)
    await session.flush()

    if run.status != RunStatus.EXECUTING:
        return
    rows = await session.execute(
        select(Task.status, func.count())
        .where(Task.run_id == run.id, Task.kind == TASK_KIND_WORK)
        .group_by(Task.status)
    )
    counts: dict[TaskStatus, int] = {status: count for status, count in rows}
    if set(counts) == {TaskStatus.COMPLETED}:
        set_run_status(session, run, RunStatus.VERIFYING)
        # One attempt: a failed verification needs a person, not a blind retry.
        await enqueue_stage(session, run, "verifier", max_attempts=1)
    elif counts.get(TaskStatus.ESCALATED) and not any(
        counts.get(s) for s in (TaskStatus.READY, *ACTIVE_TASK_STATUSES)
    ):
        set_run_status(session, run, RunStatus.PAUSED, reason=WAITING_ON_ESCALATIONS)


async def active_attempt(session: AsyncSession, task_id: UUID) -> Attempt:
    attempt = await session.scalar(
        select(Attempt).where(Attempt.task_id == task_id, Attempt.status == AttemptStatus.ACTIVE)
    )
    if attempt is None:
        raise NotFoundError(f"task {task_id} has no active attempt")
    return attempt
