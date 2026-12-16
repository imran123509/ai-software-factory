"""Leasing, fencing and attempt outcomes.

All lease times use the database clock, so worker clock skew cannot expire or extend a lease.
"""

from datetime import timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, and_, func, literal, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from factory.domain import retry
from factory.domain.enums import (
    ACTIVE_TASK_STATUSES,
    STAGE_ROLE_RUN_STATUS,
    TASK_KIND_STAGE,
    TASK_KIND_WORK,
    AttemptStatus,
    FailureClass,
    RunStatus,
    TaskStatus,
)
from factory.domain.errors import LeaseLostError
from factory.domain.results import Claim, Failure, StageResult, TaskContext
from factory.orchestration.state import (
    active_attempt,
    emit,
    lock_run,
    set_run_status,
    set_task_status,
    settle,
)
from factory.persistence.db import SessionFactory
from factory.persistence.models import Artifact, Attempt, Run, Task, ValidationResult

_RESUMABLE_FAILURES = {
    FailureClass.TRANSIENT,
    FailureClass.INFRASTRUCTURE,
    FailureClass.BUDGET,
}

_NEXT_STAGE = {
    TaskStatus.RUNNING: TaskStatus.VERIFYING,
    TaskStatus.VERIFYING: TaskStatus.INTEGRATING,
    TaskStatus.INTEGRATING: TaskStatus.COMPLETED,
}


def _claimable_in(status: Any) -> ColumnElement[bool]:
    """Which tasks may be claimed while a run is in `status`."""
    stage = [
        and_(Task.role == role, status == run_status)
        for role, run_status in STAGE_ROLE_RUN_STATUS.items()
    ]
    return or_(
        and_(Task.kind == TASK_KIND_WORK, status == RunStatus.EXECUTING),
        and_(Task.kind == TASK_KIND_STAGE, or_(*stage)),
    )


class Scheduler:
    def __init__(self, sessions: SessionFactory, *, lease_seconds: float) -> None:
        self._sessions = sessions
        self._lease = timedelta(seconds=lease_seconds)

    async def claim(self, worker_id: str) -> Claim | None:
        async with self._sessions() as session:
            claimable = (
                select(Task.id)
                .where(
                    Task.run_id == Run.id,
                    Task.status == TaskStatus.READY,
                    Task.available_at <= func.now(),
                    _claimable_in(Run.status),
                )
                .exists()
            )
            # Runs with the least work in progress first, then the oldest, so one large run
            # cannot keep every worker slot while others wait.
            in_progress = (
                select(func.count())
                .select_from(Task)
                .where(Task.run_id == Run.id, Task.status.in_(ACTIVE_TASK_STATUSES))
                .correlate(Run)
                .scalar_subquery()
            )
            run_ids = list(
                await session.scalars(
                    select(Run.id).where(claimable).order_by(in_progress, Run.created_at)
                )
            )
        for run_id in run_ids:
            if claim := await self._claim_in_run(run_id, worker_id):
                return claim
        return None

    async def _claim_in_run(self, run_id: UUID, worker_id: str) -> Claim | None:
        async with self._sessions.begin() as session:
            run = await session.scalar(
                select(Run).where(Run.id == run_id).with_for_update(skip_locked=True)
            )
            if run is None:
                return None

            busy: set[str] = set()
            for resources in await session.scalars(
                select(Task.resources).where(
                    Task.run_id == run_id, Task.status.in_(ACTIVE_TASK_STATUSES)
                )
            ):
                busy.update(resources)

            ready = await session.scalars(
                select(Task)
                .where(
                    Task.run_id == run_id,
                    Task.status == TaskStatus.READY,
                    Task.available_at <= func.now(),
                    _claimable_in(literal(run.status.value)),
                )
                .order_by(Task.priority.desc(), Task.key)
            )
            task = next((t for t in ready if busy.isdisjoint(t.resources)), None)
            if task is None:
                return None

            previous = await session.scalar(
                select(Attempt)
                .where(Attempt.task_id == task.id)
                .order_by(Attempt.number.desc())
                .limit(1)
            )
            # Failures that say nothing about the work itself continue the same transcript,
            # so a retry does not pay again for turns that already completed.
            abandoned = previous is not None and (
                previous.status == AttemptStatus.ABANDONED
                or previous.failure_class in _RESUMABLE_FAILURES
            )
            attempt = Attempt(
                task_id=task.id,
                number=previous.number + 1 if previous else 1,
                agent_role=task.role,
                worker_id=worker_id,
                resumed_from_id=previous.id if previous and abandoned else None,
            )
            session.add(attempt)
            await session.flush()

            task.lease_epoch += 1
            task.lease_owner = worker_id
            task.lease_expires_at = func.now() + self._lease
            set_task_status(session, task, TaskStatus.RUNNING, attempt_id=attempt.id)

            return Claim(
                worker_id=worker_id,
                lease_epoch=task.lease_epoch,
                context=TaskContext(
                    run_id=run_id,
                    task_id=task.id,
                    attempt_id=attempt.id,
                    attempt_number=attempt.number,
                    key=task.key,
                    role=task.role,
                    title=task.title,
                    description=task.description,
                    owned_paths=tuple(task.owned_paths),
                    ac_keys=tuple(task.ac_keys),
                    previous_failure=previous.failure_detail if previous else None,
                    fresh_context=task.fresh_context,
                    resumed_from_attempt_id=attempt.resumed_from_id,
                    kind=task.kind,
                ),
            )

    async def heartbeat(self, claim: Claim) -> bool:
        """Extend the lease. False means the task now belongs to someone else."""
        async with self._sessions.begin() as session:
            renewed = await session.scalar(
                update(Task)
                .where(
                    Task.id == claim.context.task_id,
                    Task.lease_epoch == claim.lease_epoch,
                    Task.lease_owner == claim.worker_id,
                )
                .values(lease_expires_at=func.now() + self._lease)
                .returning(Task.id)
            )
        return renewed is not None

    async def finish_stage(
        self, claim: Claim, stage: TaskStatus, result: StageResult
    ) -> TaskStatus:
        """Record a stage's evidence and move the task, atomically. Returns the new status."""
        async with self._sessions.begin() as session:
            run = await lock_run(session, claim.context.run_id)
            task = await session.get_one(Task, claim.context.task_id, with_for_update=True)
            if (
                task.lease_epoch != claim.lease_epoch
                or task.lease_owner != claim.worker_id
                or task.status != stage
            ):
                raise LeaseLostError(f"lease on task {task.key} was lost")
            attempt = await active_attempt(session, task.id)

            session.add_all(
                ValidationResult(
                    attempt_id=attempt.id,
                    gate=v.gate,
                    outcome=v.outcome,
                    tree_sha=v.tree_sha,
                    duration_ms=v.duration_ms,
                )
                for v in result.validations
            )
            session.add_all(
                Artifact(
                    attempt_id=attempt.id, kind=a.kind, sha256=a.sha256, size=a.size, uri=a.uri
                )
                for a in result.artifacts
            )
            run.spent_usd += result.cost_usd

            if result.failure:
                attempt.status = AttemptStatus.FAILED
                await self._apply_failure(session, run, task, attempt, result.failure)
            else:
                target = _NEXT_STAGE[stage]
                set_task_status(session, task, target, attempt_id=attempt.id)
                if target == TaskStatus.COMPLETED:
                    attempt.status = AttemptStatus.SUCCEEDED
                    attempt.ended_at = func.now()

            if run.status == RunStatus.EXECUTING and run.spent_usd >= run.budget_usd:
                set_run_status(session, run, RunStatus.PAUSED, reason="budget exhausted")
            await settle(session, run)
            return task.status

    async def reap_expired(self) -> int:
        """Return tasks held by dead or stalled workers to the queue."""
        async with self._sessions() as session:
            expired = (
                await session.execute(
                    select(Task.run_id, Task.id).where(Task.lease_expires_at < func.now())
                )
            ).all()
        reaped = 0
        for run_id, task_id in expired:
            async with self._sessions.begin() as session:
                run = await lock_run(session, run_id)
                # Re-check under the lock: a heartbeat may have renewed it meanwhile.
                task = await session.scalar(
                    select(Task)
                    .where(Task.id == task_id, Task.lease_expires_at < func.now())
                    .with_for_update()
                )
                if task is None:
                    continue
                attempt = await active_attempt(session, task.id)
                attempt.status = AttemptStatus.ABANDONED
                emit(
                    session,
                    run_id,
                    "task.lease_expired",
                    task_id=task.id,
                    attempt_id=attempt.id,
                    worker_id=task.lease_owner,
                )
                task.lease_epoch += 1
                failure = Failure(FailureClass.INFRASTRUCTURE, "worker lease expired")
                await self._apply_failure(session, run, task, attempt, failure)
                await settle(session, run)
                reaped += 1
        return reaped

    async def _apply_failure(
        self, session: AsyncSession, run: Run, task: Task, attempt: Attempt, failure: Failure
    ) -> None:
        same: int | None = 0
        if failure.fingerprint:
            same = await session.scalar(
                select(func.count())
                .select_from(Attempt)
                .where(
                    Attempt.task_id == task.id,
                    Attempt.id != attempt.id,
                    Attempt.number > task.retry_floor,
                    Attempt.failure_fingerprint == failure.fingerprint,
                )
            )
        attempt.failure_class = failure.failure_class
        attempt.failure_fingerprint = failure.fingerprint
        attempt.failure_detail = failure.detail
        attempt.ended_at = func.now()

        decision = retry.decide(
            failure.failure_class,
            retry.RetryState(
                failed_attempts=task.failed_attempts,
                max_attempts=task.max_attempts,
                infra_failures=task.infra_failures,
                transient_failures=task.transient_failures,
                same_fingerprint_failures=same or 0,
            ),
        )
        task.failed_attempts = decision.state.failed_attempts
        task.infra_failures = decision.state.infra_failures
        task.transient_failures = decision.state.transient_failures
        task.fresh_context = decision.fresh_context

        # A stage task cannot pause the run it is trying to advance; a human must step in.
        escalate = (
            failure.final
            or decision.action == retry.Action.ESCALATE
            or (task.kind == TASK_KIND_STAGE and decision.action == retry.Action.PAUSE_RUN)
        )
        if escalate:
            reason = "needs a person's decision" if failure.final else decision.reason
            task.escalation_reason = f"{reason}: {failure.detail}"
            set_task_status(
                session, task, TaskStatus.ESCALATED, attempt_id=attempt.id, reason=reason
            )
            return
        task.available_at = func.now() + timedelta(seconds=decision.delay_seconds)
        set_task_status(
            session, task, TaskStatus.READY, attempt_id=attempt.id, reason=failure.detail
        )
        if (
            decision.action == retry.Action.PAUSE_RUN
            and run.status == RunStatus.EXECUTING
            and task.kind == TASK_KIND_WORK
        ):
            set_run_status(session, run, RunStatus.PAUSED, reason=decision.reason)
