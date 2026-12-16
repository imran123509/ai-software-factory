from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest
from conftest import load_run, tasks_by_key
from samples import analysis, design, question, reply
from sqlalchemy import select, text, update

from factory.agents.runtime import AgentRuntime
from factory.agents.transcript import TranscriptStore
from factory.config import LLMSettings
from factory.domain.design import ArchitectureDraft
from factory.domain.enums import (
    AttemptStatus,
    DocumentKind,
    FailureClass,
    RunStatus,
    TaskStatus,
)
from factory.domain.errors import ConflictError, LeaseLostError
from factory.domain.results import StageResult, TaskContext
from factory.llm.fake import FakeProvider, Step
from factory.orchestration.handlers import SimulatedHandler
from factory.orchestration.runs import RunService
from factory.orchestration.scheduler import Scheduler
from factory.orchestration.worker import Worker
from factory.persistence.db import SessionFactory
from factory.persistence.models import Attempt, Document, Event, Question, Run
from factory.roles.handler import (
    ArchitectRole,
    PlannerRole,
    RequirementRole,
    RoleHandler,
    check_ddl,
)

CALL_COST = Decimal("0.008")  # 1000 input and 200 output tokens at the opus-5-5 rate


def build(
    sessions: SessionFactory, script: list[Step], scheduler: Scheduler
) -> tuple[Worker, FakeProvider, RunService]:
    provider = FakeProvider(script)
    runs = RunService(sessions)
    settings = LLMSettings(_env_file=None)
    runtime = AgentRuntime(provider, TranscriptStore(sessions))
    handler = RoleHandler(
        {
            "requirement": RequirementRole(sessions, runtime, runs, settings),
            "architect": ArchitectRole(sessions, runtime, runs, settings),
            "planner": PlannerRole(sessions, runtime, runs, settings),
        }
    )
    worker = Worker(
        scheduler,
        handler,
        worker_id="t",
        concurrency=1,
        heartbeat_seconds=0.05,
        poll_seconds=0.02,
        stage_timeout_seconds=30,
    )
    return worker, provider, runs


async def new_run(runs: RunService, text: str = "Build a notification service") -> Run:
    project = await runs.create_project(f"p-{uuid4()}")
    requirement = await runs.add_requirement(project.id, text)
    return await runs.create_run(requirement.id, Decimal(50))


async def process_one(worker: Worker, scheduler: Scheduler) -> TaskContext:
    claim = await scheduler.claim("t")
    assert claim is not None
    await worker.process(claim)
    return claim.context


async def spec_pending(runs: RunService, sessions: SessionFactory, run: Run) -> Any:
    async with sessions() as session:
        return await session.scalar(
            select(Document).where(
                Document.kind == DocumentKind.SPEC, Document.project_id == run.project_id
            )
        )


async def test_a_run_starts_with_a_requirement_stage(
    runs: RunService, sessions: SessionFactory
) -> None:
    run = await new_run(runs)
    stages = await tasks_by_key(sessions, run, "stage")
    assert [(t.key, t.role, t.status) for t in stages.values()] == [
        ("requirement-1", "requirement", TaskStatus.READY)
    ]
    assert await tasks_by_key(sessions, run) == {}


async def test_requirement_stage_produces_a_spec_for_approval(
    sessions: SessionFactory, scheduler: Scheduler
) -> None:
    worker, provider, runs = build(sessions, [reply(analysis())], scheduler)
    run = await new_run(runs)
    await process_one(worker, scheduler)

    assert len(provider.requests) == 1  # verify and integrate re-read the saved conversation
    assert "Build a notification service" in provider.requests[0].messages[0].text
    after = await load_run(sessions, run)
    assert after.status == RunStatus.AWAITING_SPEC_APPROVAL
    assert after.spent_usd == CALL_COST
    stage = (await tasks_by_key(sessions, run, "stage"))["requirement-1"]
    assert stage.status == TaskStatus.COMPLETED
    async with sessions() as session:
        spec = await session.get_one(Document, after.spec_id)
    assert spec.content["title"] == "Notification service"
    assert [c["key"] for c in spec.content["acceptance_criteria"]] == ["AC-1", "AC-2"]


async def test_spec_then_architecture_reach_planning(
    sessions: SessionFactory, scheduler: Scheduler
) -> None:
    worker, provider, runs = build(sessions, [reply(analysis()), reply(design())], scheduler)
    run = await new_run(runs)
    await process_one(worker, scheduler)
    approval = await _approval(sessions, run)
    await runs.decide(approval.id, approve=True, subject_hash=approval.subject_hash, decided_by="t")
    assert (await load_run(sessions, run)).status == RunStatus.DESIGNING
    assert "architect-1" in await tasks_by_key(sessions, run, "stage")

    await process_one(worker, scheduler)
    after = await load_run(sessions, run)
    assert after.status == RunStatus.PLANNING
    assert after.spent_usd == 2 * CALL_COST
    async with sessions() as session:
        architecture = await session.get_one(Document, after.architecture_id)
        events = (await session.scalars(select(Event.type).where(Event.run_id == run.id))).all()
    assert architecture.content["sections"]["modules"][0]["name"] == "api"
    assert "<specification>" in provider.requests[1].messages[0].text
    assert events.count("document.submitted") == 2


async def _approval(sessions: SessionFactory, run: Run) -> Any:
    from factory.persistence.models import Approval

    async with sessions() as session:
        return await session.scalar(
            select(Approval).where(Approval.run_id == run.id, Approval.status == "pending")
        )


async def test_blocking_questions_pause_the_run_until_answered(
    sessions: SessionFactory, scheduler: Scheduler
) -> None:
    asking = analysis(questions=[question("Q-1"), question("Q-2", blocking=False)])
    worker, provider, runs = build(sessions, [reply(asking), reply(analysis())], scheduler)
    run = await new_run(runs)
    await process_one(worker, scheduler)
    assert (await load_run(sessions, run)).status == RunStatus.AWAITING_INPUT
    # Nothing is claimable while a person is being asked.
    assert await scheduler.claim("t") is None

    with pytest.raises(ConflictError, match="blocking question"):
        await runs.answer_questions(run.id, {"Q-2": "x"}, answered_by="alice")
    with pytest.raises(ConflictError, match="no such question"):
        await runs.answer_questions(run.id, {"Q-1": "x", "Q-9": "y"}, answered_by="alice")
    with pytest.raises(ConflictError, match="empty"):
        await runs.answer_questions(run.id, {"Q-1": "  "}, answered_by="alice")
    await runs.answer_questions(run.id, {"Q-1": "Email and SMS"}, answered_by="alice")
    with pytest.raises(ConflictError, match="not waiting"):
        await runs.answer_questions(run.id, {"Q-1": "again"}, answered_by="alice")

    assert (await load_run(sessions, run)).status == RunStatus.ANALYZING
    await process_one(worker, scheduler)
    assert (await load_run(sessions, run)).status == RunStatus.AWAITING_SPEC_APPROVAL
    second_prompt = provider.requests[1].messages[0].text
    assert "Email and SMS" in second_prompt
    assert "[Q-2]" not in second_prompt  # unanswered, non-blocking questions are not replayed
    async with sessions() as session:
        saved = (await session.scalars(select(Question).order_by(Question.key))).all()
    assert [(q.key, q.answer, q.answered_by) for q in saved] == [
        ("Q-1", "Email and SMS", "alice"),
        ("Q-2", None, None),
    ]


async def test_after_the_question_cap_open_points_become_visible_assumptions(
    sessions: SessionFactory, scheduler: Scheduler
) -> None:
    asking = analysis(questions=[question("Q-1")])
    script = [reply(asking), reply(analysis(questions=[question("Q-2")])), reply(asking)]
    worker, provider, runs = build(sessions, script, scheduler)
    run = await new_run(runs)
    await process_one(worker, scheduler)
    await runs.answer_questions(run.id, {"Q-1": "a"}, answered_by="alice")
    await process_one(worker, scheduler)
    await runs.answer_questions(run.id, {"Q-2": "b"}, answered_by="alice")
    await process_one(worker, scheduler)

    assert "No more blocking questions" in provider.requests[2].messages[0].text
    after = await load_run(sessions, run)
    assert after.status == RunStatus.AWAITING_SPEC_APPROVAL
    async with sessions() as session:
        spec = await session.get_one(Document, after.spec_id)
    assert any("UNANSWERED (Q-1)" in a for a in spec.content["sections"]["assumptions"])


async def test_failed_checks_retry_with_the_reasons(
    sessions: SessionFactory, scheduler: Scheduler
) -> None:
    broken = analysis(acceptance_criteria=[analysis().acceptance_criteria[1]])  # FR-1 uncovered
    worker, provider, runs = build(sessions, [reply(broken), reply(analysis())], scheduler)
    run = await new_run(runs)
    await process_one(worker, scheduler)

    stage = (await tasks_by_key(sessions, run, "stage"))["requirement-1"]
    assert (stage.status, stage.failed_attempts) == (TaskStatus.READY, 1)
    assert (await load_run(sessions, run)).status == RunStatus.ANALYZING
    async with sessions() as session:
        first = await session.scalar(select(Attempt).where(Attempt.task_id == stage.id))
    assert first is not None
    assert first.failure_class == FailureClass.GATE
    assert "must-have requirements without" in (first.failure_detail or "")

    await process_one(worker, scheduler)
    retry_prompt = provider.requests[1].messages[0].text
    assert "must-have requirements without" in retry_prompt
    assert (await load_run(sessions, run)).status == RunStatus.AWAITING_SPEC_APPROVAL


async def test_the_database_gate_leaves_no_tables_behind(
    sessions: SessionFactory, scheduler: Scheduler
) -> None:
    good = design()
    worker, _, runs = build(sessions, [reply(analysis()), reply(good)], scheduler)
    run = await new_run(runs)
    await process_one(worker, scheduler)
    approval = await _approval(sessions, run)
    await runs.decide(approval.id, approve=True, subject_hash=approval.subject_hash, decided_by="t")
    await process_one(worker, scheduler)
    assert (await load_run(sessions, run)).status == RunStatus.PLANNING
    assert await check_ddl(sessions, good.tables) is None
    async with sessions() as session:
        leaked = await session.scalars(
            text(
                "select table_name from information_schema.tables where table_name = any(:n)"
            ).bindparams(n=["notification", "delivery"])
        )
        assert list(leaked) == []


async def test_the_database_gate_reports_what_postgres_rejects(sessions: SessionFactory) -> None:
    tables = design().tables
    clash = tables[0].model_copy(update={"indexes": [tables[0].indexes[0]] * 2})
    unique_missing = tables[1].model_copy(
        update={
            "columns": [
                tables[1].columns[0],
                tables[1].columns[1].model_copy(update={"references": "notification.body"}),
            ]
        }
    )
    assert await check_ddl(sessions, [clash]) is None  # distinct generated names
    message = await check_ddl(sessions, [tables[0], unique_missing])
    assert message is not None
    assert "unique" in message.lower()


async def test_rejected_spec_sends_the_reviewers_feedback_to_a_new_attempt(
    sessions: SessionFactory, scheduler: Scheduler
) -> None:
    worker, provider, runs = build(sessions, [reply(analysis()), reply(analysis())], scheduler)
    run = await new_run(runs)
    await process_one(worker, scheduler)
    approval = await _approval(sessions, run)
    await runs.decide(
        approval.id,
        approve=False,
        subject_hash=approval.subject_hash,
        decided_by="t",
        comment="Add rate limiting",
    )
    assert (await load_run(sessions, run)).status == RunStatus.ANALYZING
    assert set(await tasks_by_key(sessions, run, "stage")) == {"requirement-1", "requirement-2"}
    await process_one(worker, scheduler)
    prompt = provider.requests[1].messages[0].text
    assert "Add rate limiting" in prompt
    assert "Notification service" in prompt  # the rejected specification travels along
    assert (await load_run(sessions, run)).status == RunStatus.AWAITING_SPEC_APPROVAL


async def test_a_human_submission_supersedes_the_agent(
    runs: RunService, scheduler: Scheduler, sessions: SessionFactory
) -> None:
    run = await new_run(runs)
    claim = await scheduler.claim("w")
    assert claim is not None
    from conftest import spec_content

    await runs.submit_document(run.id, DocumentKind.SPEC, spec_content("AC-1"))
    stage = (await tasks_by_key(sessions, run, "stage"))["requirement-1"]
    assert stage.status == TaskStatus.CANCELLED
    with pytest.raises(LeaseLostError):
        await scheduler.finish_stage(claim, TaskStatus.RUNNING, StageResult())
    async with sessions() as session:
        attempt = await session.get_one(Attempt, claim.context.attempt_id)
    assert attempt.status == AttemptStatus.ABANDONED


async def test_integrating_twice_creates_one_document(
    sessions: SessionFactory, scheduler: Scheduler
) -> None:
    worker, _, runs = build(sessions, [reply(analysis())], scheduler)
    run = await new_run(runs)
    claim = await scheduler.claim("t")
    assert claim is not None
    role = worker._handler._roles["requirement"]  # type: ignore[attr-defined]
    await role.execute(claim.context)
    await role.integrate(claim.context)
    await role.integrate(claim.context)  # a crash before the task completed would do this
    async with sessions() as session:
        documents = (await session.scalars(select(Document))).all()
    assert len(documents) == 1
    assert (await load_run(sessions, run)).status == RunStatus.AWAITING_SPEC_APPROVAL


async def test_the_simulated_handler_refuses_to_play_an_agent(
    runs: RunService, scheduler: Scheduler, sessions: SessionFactory
) -> None:
    run = await new_run(runs)
    worker = Worker(
        scheduler,
        SimulatedHandler(),
        worker_id="t",
        concurrency=1,
        heartbeat_seconds=0.05,
        poll_seconds=0.02,
        stage_timeout_seconds=10,
    )
    await process_one(worker, scheduler)
    stage = (await tasks_by_key(sessions, run, "stage"))["requirement-1"]
    assert stage.status == TaskStatus.ESCALATED
    assert "cannot run the 'requirement' agent" in (stage.escalation_reason or "")
    async with sessions() as session:
        attempt = await session.scalar(select(Attempt).where(Attempt.task_id == stage.id))
    assert attempt is not None
    assert attempt.failure_class == FailureClass.CONFIGURATION
    assert (await load_run(sessions, run)).status == RunStatus.ANALYZING


async def test_an_unregistered_role_fails_closed(
    sessions: SessionFactory, scheduler: Scheduler
) -> None:
    runs = RunService(sessions)
    worker = Worker(
        scheduler,
        RoleHandler({}),
        worker_id="t",
        concurrency=1,
        heartbeat_seconds=0.05,
        poll_seconds=0.02,
        stage_timeout_seconds=10,
    )
    run = await new_run(runs)
    await process_one(worker, scheduler)
    stage = (await tasks_by_key(sessions, run, "stage"))["requirement-1"]
    assert stage.status == TaskStatus.ESCALATED
    assert "no agent is registered" in (stage.escalation_reason or "")


async def test_a_spent_budget_escalates_the_stage_until_a_human_raises_it(
    sessions: SessionFactory, scheduler: Scheduler
) -> None:
    worker, provider, runs = build(sessions, [reply(analysis())], scheduler)
    run = await new_run(runs)
    await runs.set_budget(run.id, Decimal(1))
    async with sessions.begin() as session:  # the budget is already used up
        await session.execute(update(Run).where(Run.id == run.id).values(spent_usd=Decimal(1)))
    await process_one(worker, scheduler)
    stage = (await tasks_by_key(sessions, run, "stage"))["requirement-1"]
    assert stage.status == TaskStatus.ESCALATED
    assert (await load_run(sessions, run)).status == RunStatus.ANALYZING  # not paused
    assert provider.requests == []

    await runs.set_budget(run.id, Decimal(5))
    await runs.retry_task(stage.id)
    await process_one(worker, scheduler)
    assert (await load_run(sessions, run)).status == RunStatus.AWAITING_SPEC_APPROVAL
    with pytest.raises(ConflictError, match="positive"):
        await runs.set_budget(run.id, Decimal(0))


async def test_stage_tasks_do_not_count_toward_run_completion(
    sessions: SessionFactory, scheduler: Scheduler
) -> None:
    from conftest import planned, start_run

    runs = RunService(sessions)
    run = await start_run(runs, planned("a"))
    # start_run submitted documents by hand, so the agent stages were cancelled.
    stages = await tasks_by_key(sessions, run, "stage")
    assert {t.status for t in stages.values()} == {TaskStatus.CANCELLED}
    claim = await scheduler.claim("w")
    assert claim is not None
    assert (claim.context.kind, claim.context.key) == ("work", "a")


async def test_an_invalid_openapi_design_fails_the_gate_and_is_retried(
    sessions: SessionFactory, scheduler: Scheduler
) -> None:
    broken: ArchitectureDraft = design(openapi_json="{not json")
    worker, provider, runs = build(
        sessions, [reply(analysis()), reply(broken), reply(design())], scheduler
    )
    run = await new_run(runs)
    await process_one(worker, scheduler)
    approval = await _approval(sessions, run)
    await runs.decide(approval.id, approve=True, subject_hash=approval.subject_hash, decided_by="t")
    await process_one(worker, scheduler)
    assert (await load_run(sessions, run)).status == RunStatus.DESIGNING
    await process_one(worker, scheduler)
    assert "not valid JSON" in provider.requests[2].messages[0].text
    assert (await load_run(sessions, run)).status == RunStatus.PLANNING


async def test_an_agent_stage_is_claimed_only_in_its_own_run_status(
    runs: RunService, scheduler: Scheduler, sessions: SessionFactory
) -> None:
    run = await new_run(runs)
    for status in (RunStatus.AWAITING_INPUT, RunStatus.DESIGNING, RunStatus.EXECUTING):
        async with sessions.begin() as session:
            await session.execute(update(Run).where(Run.id == run.id).values(status=status))
        assert await scheduler.claim("w") is None, status
    async with sessions.begin() as session:
        await session.execute(
            update(Run).where(Run.id == run.id).values(status=RunStatus.ANALYZING)
        )
    claim = await scheduler.claim("w")
    assert claim is not None
    assert (claim.context.kind, claim.context.role) == ("stage", "requirement")
