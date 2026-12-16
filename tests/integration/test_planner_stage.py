from decimal import Decimal

import pytest
from conftest import load_run, tasks_by_key
from samples import analysis, design, plan_draft, reply
from sqlalchemy import select
from test_stages import _approval, build, new_run, process_one

from factory.domain.enums import (
    ApprovalSubject,
    DocumentKind,
    FailureClass,
    RunStatus,
    TaskStatus,
)
from factory.domain.errors import InvalidDocumentError
from factory.llm.fake import FakeProvider, Step
from factory.orchestration.runs import RunService
from factory.orchestration.scheduler import Scheduler
from factory.orchestration.worker import Worker
from factory.persistence.db import SessionFactory
from factory.persistence.models import AgentDefinition, Approval, Attempt, Document, Run
from factory.roles.prompts import load_prompt

CALL_COST = Decimal("0.008")


async def plan_ready_run(
    sessions: SessionFactory, scheduler: Scheduler, *plan_replies: Step
) -> tuple[Run, RunService, Worker, FakeProvider]:
    """A run whose spec and architecture are approved and submitted, planner queued."""
    script = [reply(analysis()), reply(design()), *plan_replies]
    worker, provider, runs = build(sessions, script, scheduler)
    run = await new_run(runs)
    await process_one(worker, scheduler)
    approval = await _approval(sessions, run)
    await runs.decide(approval.id, approve=True, subject_hash=approval.subject_hash, decided_by="t")
    await process_one(worker, scheduler)
    assert (await load_run(sessions, run)).status == RunStatus.PLANNING
    return run, runs, worker, provider


async def test_the_planner_turns_the_architecture_into_a_plan_for_approval(
    sessions: SessionFactory, scheduler: Scheduler
) -> None:
    run, runs, worker, provider = await plan_ready_run(sessions, scheduler, reply(plan_draft()))
    assert "planner-1" in await tasks_by_key(sessions, run, "stage")
    await process_one(worker, scheduler)

    after = await load_run(sessions, run)
    assert after.status == RunStatus.AWAITING_PLAN_APPROVAL
    assert after.spent_usd == 3 * CALL_COST
    prompt = provider.requests[2].messages[0].text
    assert "<architecture>" in prompt
    assert "createNotification" in prompt
    assert "resource `wiring`" in prompt
    async with sessions() as session:
        plan = await session.get_one(Document, after.plan_id)
    assert [t["key"] for t in plan.content["tasks"]] == ["T1", "T2", "T3", "T4", "T5"]
    assert plan.content["summary"].startswith("Scaffold")

    approval = await _approval(sessions, run)
    await runs.decide(approval.id, approve=True, subject_hash=approval.subject_hash, decided_by="t")
    assert (await load_run(sessions, run)).status == RunStatus.EXECUTING
    work = await tasks_by_key(sessions, run)
    assert {k: t.status for k, t in work.items()} == {
        "T1": TaskStatus.READY,
        "T2": TaskStatus.PENDING,
        "T3": TaskStatus.PENDING,
        "T4": TaskStatus.PENDING,
        "T5": TaskStatus.PENDING,
    }
    assert work["T1"].priority == 3  # head of the longest chain
    assert work["T5"].resources == ["wiring"]


async def test_a_plan_with_clashing_paths_is_sent_back_with_the_reasons(
    sessions: SessionFactory, scheduler: Scheduler
) -> None:
    clashing = plan_draft()
    tasks = list(clashing.tasks)
    tasks[2] = tasks[2].model_copy(
        update={"owned_paths": ["src/app/store/**"]}
    )  # T3 clashes with T2
    clashing = clashing.model_copy(update={"tasks": tasks})
    run, _, worker, provider = await plan_ready_run(
        sessions, scheduler, reply(clashing), reply(plan_draft())
    )
    await process_one(worker, scheduler)
    stage = (await tasks_by_key(sessions, run, "stage"))["planner-1"]
    assert (stage.status, stage.failed_attempts) == (TaskStatus.READY, 1)
    async with sessions() as session:
        first = await session.scalar(select(Attempt).where(Attempt.task_id == stage.id))
    assert first is not None
    assert first.failure_class == FailureClass.GATE
    assert "T2 and T3 can run at the same time" in (first.failure_detail or "")

    await process_one(worker, scheduler)
    assert "T2 and T3 can run at the same time" in provider.requests[3].messages[0].text
    assert (await load_run(sessions, run)).status == RunStatus.AWAITING_PLAN_APPROVAL


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"role": "wizard"}, "role 'wizard'"),
        ({"owned_paths": ["src/nowhere/sub/**"]}, "outside every architecture module"),
        ({"ac_keys": []}, "no task covers acceptance criteria"),
        ({"depends_on": ["T9"]}, "unknown"),
    ],
)
async def test_each_kind_of_bad_plan_fails_the_gate(
    sessions: SessionFactory, scheduler: Scheduler, change: dict[str, object], expected: str
) -> None:
    draft = plan_draft()
    tasks = list(draft.tasks)
    target = 2 if "ac_keys" in change else 1
    tasks[target] = tasks[target].model_copy(update=change)
    run, _, worker, _ = await plan_ready_run(
        sessions, scheduler, reply(draft.model_copy(update={"tasks": tasks}))
    )
    await process_one(worker, scheduler)
    stage = (await tasks_by_key(sessions, run, "stage"))["planner-1"]
    assert stage.status == TaskStatus.READY
    async with sessions() as session:
        attempt = await session.scalar(select(Attempt).where(Attempt.task_id == stage.id))
    assert attempt is not None
    assert expected in (attempt.failure_detail or "")
    assert (await load_run(sessions, run)).status == RunStatus.PLANNING


async def test_a_rejected_plan_returns_to_design_and_the_planner_sees_the_comment(
    sessions: SessionFactory, scheduler: Scheduler
) -> None:
    run, runs, worker, provider = await plan_ready_run(
        sessions, scheduler, reply(plan_draft()), reply(design()), reply(plan_draft())
    )
    await process_one(worker, scheduler)
    approval = await _approval(sessions, run)
    await runs.decide(
        approval.id,
        approve=False,
        subject_hash=approval.subject_hash,
        decided_by="t",
        comment="Split T5 in two",
    )
    assert (await load_run(sessions, run)).status == RunStatus.DESIGNING
    await process_one(worker, scheduler)  # architect revises
    await process_one(worker, scheduler)  # planner replans
    prompt = provider.requests[4].messages[0].text
    assert "Split T5 in two" in prompt
    assert "<previous_plan>" in prompt
    assert (await load_run(sessions, run)).status == RunStatus.AWAITING_PLAN_APPROVAL
    async with sessions() as session:
        pending = await session.scalar(
            select(Approval).where(
                Approval.run_id == run.id,
                Approval.subject_kind == ApprovalSubject.PLAN,
                Approval.status == "pending",
            )
        )
    assert pending is not None


async def test_a_hand_written_plan_gets_the_same_checks(
    sessions: SessionFactory, scheduler: Scheduler
) -> None:
    run, runs, _, _ = await plan_ready_run(sessions, scheduler)
    clash = {
        "tasks": [
            {"key": "a", "role": "developer", "title": "a", "ac_keys": ["AC-1", "AC-2"],
             "owned_paths": ["src/app/api/**"]},
            {"key": "b", "role": "developer", "title": "b", "owned_paths": ["src/app/api/x.py"]},
        ]
    }  # fmt: skip
    with pytest.raises(InvalidDocumentError, match="can run at the same time"):
        await runs.submit_document(run.id, DocumentKind.PLAN, clash)
    assert (await load_run(sessions, run)).status == RunStatus.PLANNING
    # Fixing the order makes it acceptable, and supersedes the queued planner.
    clash["tasks"][1]["depends_on"] = ["a"]  # type: ignore[index]
    await runs.submit_document(run.id, DocumentKind.PLAN, clash)
    assert (await load_run(sessions, run)).status == RunStatus.AWAITING_PLAN_APPROVAL
    stage = (await tasks_by_key(sessions, run, "stage"))["planner-1"]
    assert stage.status == TaskStatus.CANCELLED


async def test_every_attempt_records_the_exact_agent_it_ran_with(
    sessions: SessionFactory, scheduler: Scheduler
) -> None:
    _, _, worker, _ = await plan_ready_run(sessions, scheduler, reply(plan_draft()))
    await process_one(worker, scheduler)
    async with sessions() as session:
        rows = (
            await session.execute(
                select(
                    AgentDefinition.role, AgentDefinition.prompt_sha256, Attempt.agent_role
                ).join(Attempt, Attempt.agent_definition_id == AgentDefinition.id)
            )
        ).all()
    assert sorted((r.role, r.agent_role) for r in rows) == [
        ("architect", "architect"),
        ("planner", "planner"),
        ("requirement", "requirement"),
    ]
    hashes = {r.role: r.prompt_sha256 for r in rows}
    assert hashes["planner"] == load_prompt("planner").sha256
    async with sessions() as session:
        assert len((await session.scalars(select(AgentDefinition))).all()) == 3
