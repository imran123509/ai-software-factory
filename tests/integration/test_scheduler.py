import asyncio
from decimal import Decimal

import pytest
from conftest import load_run, planned, start_run, tasks_by_key
from sqlalchemy import func, select, update

from factory.domain.enums import (
    AttemptStatus,
    FailureClass,
    GateOutcome,
    RunStatus,
    TaskStatus,
)
from factory.domain.errors import ConflictError, LeaseLostError
from factory.domain.results import ArtifactRef, Claim, Failure, StageResult, Validation
from factory.orchestration import scheduler as scheduler_module
from factory.orchestration.runs import RunService
from factory.orchestration.scheduler import Scheduler
from factory.persistence.db import SessionFactory
from factory.persistence.models import Artifact, Attempt, Task, ValidationResult

STAGES = (TaskStatus.RUNNING, TaskStatus.VERIFYING, TaskStatus.INTEGRATING)


async def complete(scheduler: Scheduler, claim: Claim) -> None:
    for stage in STAGES:
        await scheduler.finish_stage(claim, stage, StageResult())


async def fail(
    scheduler: Scheduler, claim: Claim, failure_class: FailureClass, fingerprint: str | None = None
) -> TaskStatus:
    failure = Failure(failure_class, "boom", fingerprint)
    return await scheduler.finish_stage(claim, TaskStatus.RUNNING, StageResult(failure=failure))


async def claim_one(scheduler: Scheduler, worker: str = "w1") -> Claim:
    claim = await scheduler.claim(worker)
    assert claim is not None
    return claim


async def expire_leases(sessions: SessionFactory) -> None:
    async with sessions.begin() as session:
        await session.execute(
            update(Task)
            .where(Task.lease_expires_at.is_not(None))
            .values(lease_expires_at=func.now() - func.make_interval(0, 0, 0, 0, 0, 1))
        )


async def attempts(sessions: SessionFactory) -> list[Attempt]:
    async with sessions() as session:
        return list(await session.scalars(select(Attempt).order_by(Attempt.number)))


async def test_dependencies_gate_readiness_and_run_advances(
    runs: RunService, scheduler: Scheduler, sessions: SessionFactory
) -> None:
    run = await start_run(runs, planned("a"), planned("b", "a"))
    tasks = await tasks_by_key(sessions, run)
    assert (tasks["a"].status, tasks["b"].status) == (TaskStatus.READY, TaskStatus.PENDING)

    claim = await claim_one(scheduler)
    assert claim.context.key == "a"
    assert await scheduler.claim("w2") is None
    await complete(scheduler, claim)

    await complete(scheduler, await claim_one(scheduler))
    assert (await load_run(sessions, run)).status == RunStatus.VERIFYING


async def test_critical_path_is_claimed_first(runs: RunService, scheduler: Scheduler) -> None:
    await start_run(runs, planned("a-leaf"), planned("z-root"), planned("child", "z-root"))
    assert (await claim_one(scheduler)).context.key == "z-root"


async def test_concurrent_workers_never_share_a_task(
    runs: RunService, scheduler: Scheduler, sessions: SessionFactory
) -> None:
    await start_run(runs, *[planned(f"t{i}") for i in range(8)])
    claimed: list[str] = []

    async def drain(worker: str) -> None:
        for _ in range(40):
            if claim := await scheduler.claim(worker):
                claimed.append(claim.context.key)
            await asyncio.sleep(0.005)

    await asyncio.gather(*(drain(f"w{i}") for i in range(6)))
    assert sorted(claimed) == [f"t{i}" for i in range(8)]
    assert len(await attempts(sessions)) == 8


async def test_parents_finishing_together_still_release_the_child(
    runs: RunService,
    scheduler: Scheduler,
    sessions: SessionFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = await start_run(runs, planned("p1"), planned("p2"), planned("child", "p1", "p2"))
    claims = [await claim_one(scheduler, "w1"), await claim_one(scheduler, "w2")]
    for claim in claims:
        for stage in STAGES[:-1]:
            await scheduler.finish_stage(claim, stage, StageResult())

    # Hold each transaction open after it has looked for unblocked tasks. Without the
    # per-run lock, neither would see the other's completion and the child would stall.
    original = scheduler_module.settle

    async def slow_settle(*args: object) -> None:
        await original(*args)  # type: ignore[arg-type]
        await asyncio.sleep(0.5)

    monkeypatch.setattr(scheduler_module, "settle", slow_settle)
    await asyncio.gather(
        *(scheduler.finish_stage(c, TaskStatus.INTEGRATING, StageResult()) for c in claims)
    )

    assert (await tasks_by_key(sessions, run))["child"].status == TaskStatus.READY


async def test_shared_resource_is_exclusive(runs: RunService, scheduler: Scheduler) -> None:
    await start_run(
        runs,
        planned("a", resources=["lockfile"]),
        planned("b", resources=["lockfile", "migrations"]),
    )
    first, second = await asyncio.gather(scheduler.claim("w1"), scheduler.claim("w2"))
    held = [c for c in (first, second) if c]
    held += [c for c in [await scheduler.claim("w3")] if c]
    assert len(held) == 1
    await complete(scheduler, held[0])
    assert await scheduler.claim("w3") is not None


async def test_expired_lease_is_reassigned_and_old_worker_is_fenced(
    runs: RunService, scheduler: Scheduler, sessions: SessionFactory
) -> None:
    run = await start_run(runs, planned("a"))
    stale = await claim_one(scheduler, "dead")
    await expire_leases(sessions)

    assert await scheduler.reap_expired() == 1
    fresh = await claim_one(scheduler, "alive")

    assert fresh.lease_epoch > stale.lease_epoch
    assert fresh.context.resumed_from_attempt_id == stale.context.attempt_id
    assert await scheduler.heartbeat(stale) is False
    with pytest.raises(LeaseLostError):
        await scheduler.finish_stage(stale, TaskStatus.RUNNING, StageResult())
    task = (await tasks_by_key(sessions, run))["a"]
    assert (task.infra_failures, task.failed_attempts) == (1, 0)
    assert [a.status for a in await attempts(sessions)] == [
        AttemptStatus.ABANDONED,
        AttemptStatus.ACTIVE,
    ]


async def test_heartbeat_keeps_a_lease(
    runs: RunService, scheduler: Scheduler, sessions: SessionFactory
) -> None:
    await start_run(runs, planned("a"))
    claim = await claim_one(scheduler)
    await expire_leases(sessions)
    assert await scheduler.heartbeat(claim) is True
    assert await scheduler.reap_expired() == 0


async def test_repeatedly_dying_workers_escalate_and_pause(
    runs: RunService, scheduler: Scheduler, sessions: SessionFactory
) -> None:
    run = await start_run(runs, planned("a"))
    for _ in range(3):
        await claim_one(scheduler)
        await expire_leases(sessions)
        await scheduler.reap_expired()
    assert (await tasks_by_key(sessions, run))["a"].status == TaskStatus.ESCALATED
    assert (await load_run(sessions, run)).status == RunStatus.PAUSED


async def test_exhausted_attempts_escalate_then_human_retry_resumes(
    runs: RunService, scheduler: Scheduler, sessions: SessionFactory
) -> None:
    run = await start_run(runs, planned("a", max_attempts=2), planned("b", "a"))
    assert await fail(scheduler, await claim_one(scheduler), FailureClass.GATE) == TaskStatus.READY
    second = await claim_one(scheduler)
    assert second.context.previous_failure == "boom"
    assert await fail(scheduler, second, FailureClass.GATE) == TaskStatus.ESCALATED
    assert (await load_run(sessions, run)).status == RunStatus.PAUSED
    assert await scheduler.claim("w1") is None

    await runs.retry_task((await tasks_by_key(sessions, run))["a"].id)
    assert (await load_run(sessions, run)).status == RunStatus.EXECUTING
    await complete(scheduler, await claim_one(scheduler))


async def test_same_failure_twice_requests_fresh_context(
    runs: RunService, scheduler: Scheduler
) -> None:
    await start_run(runs, planned("a", max_attempts=10))
    await fail(scheduler, await claim_one(scheduler), FailureClass.GATE, "test_x")
    second = await claim_one(scheduler)
    assert second.context.fresh_context is False
    await fail(scheduler, second, FailureClass.GATE, "test_x")
    third = await claim_one(scheduler)
    assert third.context.fresh_context is True
    assert await fail(scheduler, third, FailureClass.GATE, "test_x") == TaskStatus.ESCALATED


async def test_transient_failure_delays_the_next_claim(
    runs: RunService, scheduler: Scheduler
) -> None:
    await start_run(runs, planned("a"))
    await fail(scheduler, await claim_one(scheduler), FailureClass.TRANSIENT)
    assert await scheduler.claim("w1") is None


async def test_operator_pause_survives_a_task_retry(
    runs: RunService, scheduler: Scheduler, sessions: SessionFactory
) -> None:
    run = await start_run(runs, planned("a"), planned("b"))
    await fail(scheduler, await claim_one(scheduler), FailureClass.SPEC_CONFLICT)
    await runs.pause(run.id)
    await runs.retry_task((await tasks_by_key(sessions, run))["a"].id)
    assert (await load_run(sessions, run)).status == RunStatus.PAUSED


async def test_budget_pauses_the_run_and_requires_a_raise(
    runs: RunService, scheduler: Scheduler, sessions: SessionFactory
) -> None:
    run = await start_run(runs, planned("a"), planned("b"), budget=Decimal(1))
    claim = await claim_one(scheduler)
    await scheduler.finish_stage(claim, TaskStatus.RUNNING, StageResult(cost_usd=Decimal("1.5")))

    assert (await load_run(sessions, run)).status == RunStatus.PAUSED
    assert await scheduler.claim("w2") is None
    # The in-flight task is still allowed to finish.
    await scheduler.finish_stage(claim, TaskStatus.VERIFYING, StageResult())
    with pytest.raises(ConflictError, match="budget"):
        await runs.resume(run.id)
    await runs.resume(run.id, Decimal(10))
    assert await scheduler.claim("w2") is not None


async def test_cancel_fences_running_workers(
    runs: RunService, scheduler: Scheduler, sessions: SessionFactory
) -> None:
    run = await start_run(runs, planned("a"), planned("b", "a"))
    claim = await claim_one(scheduler)
    await runs.cancel(run.id)

    assert await scheduler.heartbeat(claim) is False
    with pytest.raises(LeaseLostError):
        await scheduler.finish_stage(claim, TaskStatus.RUNNING, StageResult())
    statuses = {t.status for t in (await tasks_by_key(sessions, run)).values()}
    assert statuses == {TaskStatus.CANCELLED}
    assert [a.status for a in await attempts(sessions)] == [AttemptStatus.ABANDONED]


async def test_evidence_is_persisted_with_the_stage(
    runs: RunService, scheduler: Scheduler, sessions: SessionFactory
) -> None:
    await start_run(runs, planned("a"))
    claim = await claim_one(scheduler)
    result = StageResult(
        validations=(Validation("unit", GateOutcome.PASSED, 12, "abc"),),
        artifacts=(ArtifactRef("log", "0" * 64, 3, "file:///x"),),
    )
    await scheduler.finish_stage(claim, TaskStatus.RUNNING, result)
    async with sessions() as session:
        assert (await session.scalars(select(ValidationResult.gate))).all() == ["unit"]
        assert (await session.scalars(select(Artifact.kind))).all() == ["log"]
