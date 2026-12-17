"""What a run cost, how long it took and what it actually established. Read from the database;
nothing here is estimated or remembered."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select

from factory.domain.enums import TASK_KIND_WORK, GateOutcome, TaskStatus
from factory.domain.errors import NotFoundError
from factory.persistence.db import SessionFactory
from factory.persistence.models import (
    Approval,
    Attempt,
    Event,
    LLMCall,
    Run,
    Task,
    ValidationResult,
)

# The sandbox has no services, so say so wherever a passing test is reported.
TEST_ENVIRONMENT = "Tests ran without real PostgreSQL, Redis or Kafka servers."


@dataclass(frozen=True)
class AgentUsage:
    agent: str
    calls: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cost_usd: Decimal


@dataclass(frozen=True)
class RunReport:
    run_id: UUID
    status: str
    elapsed_seconds: float
    waiting_for_people_seconds: float
    budget_usd: Decimal
    spent_usd: Decimal
    agents: list[AgentUsage]
    tasks: int
    tasks_completed: int
    tasks_escalated: int
    attempts: int
    failures: dict[str, int]
    gate_failures: dict[str, int]
    gate_skips: dict[str, int]  # gates that had nothing to check
    criteria: dict[str, list[str]] | None  # None until verification has passed


def _seconds(start: datetime, end: datetime) -> float:
    return max(0.0, (end - start).total_seconds())


async def build_report(sessions: SessionFactory, run_id: UUID) -> RunReport:
    async with sessions() as session:
        run = await session.get(Run, run_id)
        if run is None:
            raise NotFoundError(f"run {run_id} not found")
        now: datetime = (await session.execute(select(func.now()))).scalar_one()
        last = await session.scalar(
            select(func.max(Event.created_at)).where(Event.run_id == run_id)
        )
        approvals = await session.scalars(select(Approval).where(Approval.run_id == run_id))
        waiting = sum(_seconds(a.created_at, a.decided_at or now) for a in approvals)
        finished = run.status.value in ("completed", "failed", "cancelled")

        usage = await session.execute(
            select(
                LLMCall.agent,
                func.count(),
                func.sum(LLMCall.input_tokens),
                func.sum(LLMCall.output_tokens),
                func.sum(LLMCall.cache_read_tokens),
                func.sum(LLMCall.cost_usd),
            )
            .join(Attempt, Attempt.id == LLMCall.attempt_id)
            .join(Task, Task.id == Attempt.task_id)
            .where(Task.run_id == run_id)
            .group_by(LLMCall.agent)
        )
        by_agent: dict[str, list[Decimal]] = {}
        for row in usage:
            name = str(row[0]).split(":")[0]  # "reviewer:<commit>" is the reviewer
            total = by_agent.setdefault(name, [Decimal(0)] * 5)
            by_agent[name] = [a + Decimal(str(b or 0)) for a, b in zip(total, row[1:], strict=True)]

        work = list(
            await session.scalars(
                select(Task).where(Task.run_id == run_id, Task.kind == TASK_KIND_WORK)
            )
        )
        attempts = await session.execute(
            select(Attempt.failure_class, func.count())
            .join(Task, Task.id == Attempt.task_id)
            .where(Task.run_id == run_id)
            .group_by(Attempt.failure_class)
        )
        by_failure = {failure: count for failure, count in attempts}
        gates = await session.execute(
            select(ValidationResult.gate, ValidationResult.outcome, func.count())
            .join(Attempt, Attempt.id == ValidationResult.attempt_id)
            .join(Task, Task.id == Attempt.task_id)
            .where(Task.run_id == run_id, ValidationResult.outcome != GateOutcome.PASSED)
            .group_by(ValidationResult.gate, ValidationResult.outcome)
        )
        gate_failures: dict[str, int] = {}
        gate_skips: dict[str, int] = {}
        for gate, outcome, count in gates:
            into = gate_skips if outcome == GateOutcome.SKIPPED else gate_failures
            into[gate] = into.get(gate, 0) + count
        verification = await session.scalar(
            select(Event)
            .where(Event.run_id == run_id, Event.type == "verification.completed")
            .order_by(Event.id.desc())
            .limit(1)
        )

    criteria = None
    if verification:
        criteria = {
            status: [c["key"] for c in entries]
            for status, entries in verification.payload.get("criteria", {}).items()
        }
    return RunReport(
        run_id=run_id,
        status=run.status.value,
        elapsed_seconds=_seconds(run.created_at, (last or now) if finished else now),
        waiting_for_people_seconds=waiting,
        budget_usd=run.budget_usd,
        spent_usd=run.spent_usd,
        agents=[
            AgentUsage(name, int(v[0]), int(v[1]), int(v[2]), int(v[3]), v[4])
            for name, v in sorted(by_agent.items())
        ],
        tasks=len(work),
        tasks_completed=sum(t.status == TaskStatus.COMPLETED for t in work),
        tasks_escalated=sum(t.status == TaskStatus.ESCALATED for t in work),
        attempts=sum(by_failure.values()),
        failures={f.value: n for f, n in by_failure.items() if f is not None},
        gate_failures=gate_failures,
        gate_skips=gate_skips,
        criteria=criteria,
    )


def render_report(report: RunReport) -> str:
    lines = [
        f"run {report.run_id}: {report.status}",
        f"time: {report.elapsed_seconds:.0f}s, of which waiting for a person "
        f"{report.waiting_for_people_seconds:.0f}s",
        f"cost: ${report.spent_usd:.2f} of ${report.budget_usd:.2f}",
        f"tasks: {report.tasks_completed}/{report.tasks} completed, "
        f"{report.tasks_escalated} escalated; attempts (all stages): {report.attempts}",
        f"failed attempts: {report.failures or 'none'}",
        f"gates failed: {report.gate_failures or 'none'}; "
        f"with nothing to check: {report.gate_skips or 'none'}",
    ]
    lines += [
        f"  {a.agent}: {a.calls} calls, {a.input_tokens} in, {a.output_tokens} out, "
        f"{a.cache_read_tokens} cached, ${a.cost_usd:.2f}"
        for a in report.agents
    ]
    if report.criteria is None:
        lines.append("criteria: not verified yet")
    else:
        lines += [f"criteria {status}: {keys}" for status, keys in report.criteria.items() if keys]
        lines.append(TEST_ENVIRONMENT)
    return "\n".join(lines)
