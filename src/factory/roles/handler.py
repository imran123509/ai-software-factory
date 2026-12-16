"""Runs the agents that come before the plan, as stages of an ordinary task.

Each stage reuses the task machinery: leases, fencing, retries and a resumable transcript.
`execute` runs the agent (the only paid step), `verify` re-reads the saved transcript and
applies deterministic checks, `integrate` hands the result to the workflow. The last two
cost nothing: the runtime finds the finished conversation and returns without calling the
model. Every cost is charged through the transcript, so results report `cost_usd=0`.
"""

import hashlib
from collections.abc import Callable, Mapping
from typing import Any, Protocol
from uuid import UUID

import structlog
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from factory.agents.runtime import AgentRuntime, AgentSpec
from factory.config import LLMSettings
from factory.domain.analysis import (
    MAX_QUESTION_ROUNDS,
    RequirementAnalysis,
    blocking_questions,
    check_analysis,
    to_spec_content,
)
from factory.domain.design import ArchitectureDraft, Table, check_design, render_ddl
from factory.domain.design import to_architecture_content as architecture_content
from factory.domain.documents import PlanContent, validate_plan
from factory.domain.enums import (
    ApprovalStatus,
    ApprovalSubject,
    DocumentKind,
    DocumentStatus,
    FailureClass,
    GateOutcome,
)
from factory.domain.errors import ConflictError, InvalidDocumentError
from factory.domain.planning import (
    PlanDraft,
    agent_plan_problems,
    plan_problems,
    to_plan_content,
)
from factory.domain.results import (
    Failure,
    StageResult,
    TaskContext,
    Validation,
    failure_from_exception,
)
from factory.orchestration.runs import RunService
from factory.persistence.db import SessionFactory
from factory.persistence.models import (
    Approval,
    Document,
    Question,
    Requirement,
    Run,
    Task,
)
from factory.roles import architect, planner, requirement
from factory.roles.prompts import load_prompt
from factory.roles.registry import register_agent

log = structlog.get_logger()


class StageRole(Protocol):
    async def execute(self, context: TaskContext) -> StageResult: ...

    async def verify(self, context: TaskContext) -> StageResult: ...

    async def integrate(self, context: TaskContext) -> StageResult: ...


class RoleHandler:
    """Dispatches a task to the agent registered for its role. An unknown role is a
    configuration error, never a silent success."""

    def __init__(self, roles: Mapping[str, StageRole]) -> None:
        self._roles = dict(roles)

    async def execute(self, context: TaskContext) -> StageResult:
        return await self._call(context, "execute")

    async def verify(self, context: TaskContext) -> StageResult:
        return await self._call(context, "verify")

    async def integrate(self, context: TaskContext) -> StageResult:
        return await self._call(context, "integrate")

    async def _call(self, context: TaskContext, stage: str) -> StageResult:
        role = self._roles.get(context.role)
        if role is None:
            detail = f"no agent is registered for role {context.role!r}"
            return StageResult(failure=Failure(FailureClass.CONFIGURATION, detail))
        result: StageResult = await getattr(role, stage)(context)
        return result


def _gate_failure(problems: list[str]) -> Failure:
    detail = "\n".join(f"- {p}" for p in problems)[:3000]
    digest = hashlib.sha256("\n".join(sorted(problems)).encode()).hexdigest()[:16]
    return Failure(FailureClass.GATE, detail, f"checks:{digest}")


class _AgentRole:
    role_name: str
    spec_factory: Callable[[LLMSettings], AgentSpec]

    def __init__(
        self,
        sessions: SessionFactory,
        runtime: AgentRuntime,
        runs: RunService,
        settings: LLMSettings,
    ) -> None:
        self._sessions = sessions
        self._runtime = runtime
        self._runs = runs
        self._settings = settings
        log.info("agent.configured", role=self.role_name, prompt_sha256=self._prompt_hash())

    def _prompt_hash(self) -> str:
        return load_prompt(self.role_name).sha256

    async def _output(self, context: TaskContext) -> Any:
        """Run (or resume, or simply re-read) the agent and return its structured output."""
        raise NotImplementedError

    async def _register(self, context: TaskContext) -> None:
        spec = self.spec_factory(self._settings)
        await register_agent(self._sessions, spec, self._prompt_hash(), context.attempt_id)

    async def execute(self, context: TaskContext) -> StageResult:
        try:
            await self._register(context)
            await self._output(context)
        except Exception as exc:
            if (failure := failure_from_exception(exc)) is None:
                raise
            return StageResult(failure=failure)
        return StageResult()

    async def _task(self, task_id: UUID) -> Task:
        async with self._sessions() as session:
            return await session.get_one(Task, task_id)


class RequirementRole(_AgentRole):
    role_name = requirement.ROLE
    spec_factory = staticmethod(requirement.agent_spec)

    async def _inputs(self, context: TaskContext) -> requirement.RequirementInputs:
        async with self._sessions() as session:
            run = await session.get_one(Run, context.run_id)
            body = await session.scalar(
                select(Requirement.body).where(Requirement.id == run.requirement_id)
            )
            asked = await session.scalars(
                select(Question)
                .where(Question.run_id == run.id, Question.answer.is_not(None))
                .order_by(Question.round, Question.key)
            )
            answered = [requirement.Answered(q.key, q.text, q.answer or "") for q in asked]
            rounds = await RunService.question_round(session, run.id)
            task = await session.get_one(Task, context.task_id)
            previous = await session.get(Document, run.spec_id) if run.spec_id else None
            rejected = previous is not None and previous.status == DocumentStatus.REJECTED
            return requirement.RequirementInputs(
                requirement=body or "",
                answered=answered,
                reviewer_feedback=task.description or None,
                previous_spec=previous.content if rejected and previous else None,
                rounds_used=rounds,
                previous_failure=context.previous_failure,
            )

    async def _output(self, context: TaskContext) -> RequirementAnalysis:
        analysis, _ = await requirement.analyze(
            self._runtime, self._settings, context, await self._inputs(context)
        )
        return analysis

    async def verify(self, context: TaskContext) -> StageResult:
        analysis = await self._output(context)  # free: the conversation is already complete
        problems = check_analysis(analysis)
        gates = (Validation("schema", GateOutcome.PASSED),)
        if problems:
            return StageResult(
                failure=_gate_failure(problems),
                validations=(*gates, Validation("traceability", GateOutcome.FAILED)),
            )
        return StageResult(validations=(*gates, Validation("traceability", GateOutcome.PASSED)))

    async def integrate(self, context: TaskContext) -> StageResult:
        analysis = await self._output(context)
        async with self._sessions() as session:
            rounds = await RunService.question_round(session, context.run_id)
        blocking = blocking_questions(analysis)
        if blocking and rounds < MAX_QUESTION_ROUNDS:
            await self._runs.request_input(
                context.run_id,
                [
                    {
                        "key": q.key,
                        "text": q.text,
                        "why_it_matters": q.why_it_matters,
                        "blocking": q.blocking,
                        "assumed_default": q.assumed_default,
                    }
                    for q in analysis.questions
                ],
                by_task_id=context.task_id,
            )
        else:
            await self._runs.submit_document(
                context.run_id,
                DocumentKind.SPEC,
                to_spec_content(analysis, unanswered=analysis.questions),
                by_task_id=context.task_id,
            )
        return StageResult()


class ArchitectRole(_AgentRole):
    role_name = architect.ROLE
    spec_factory = staticmethod(architect.agent_spec)

    async def _spec(self, context: TaskContext) -> dict[str, Any]:
        async with self._sessions() as session:
            run = await session.get_one(Run, context.run_id)
            if run.spec_id is None:
                raise ConflictError("the run has no specification to design from")
            spec = await session.get_one(Document, run.spec_id)
            return spec.content

    async def _inputs(self, context: TaskContext) -> architect.ArchitectInputs:
        async with self._sessions() as session:
            run = await session.get_one(Run, context.run_id)
            task = await session.get_one(Task, context.task_id)
            previous = (
                await session.get(Document, run.architecture_id) if run.architecture_id else None
            )
            rejected = previous is not None and previous.status == DocumentStatus.REJECTED
        return architect.ArchitectInputs(
            specification=await self._spec(context),
            reviewer_feedback=task.description or None,
            previous_design=previous.content if rejected and previous else None,
            previous_failure=context.previous_failure,
        )

    async def _output(self, context: TaskContext) -> ArchitectureDraft:
        draft, _ = await architect.design(
            self._runtime, self._settings, context, await self._inputs(context)
        )
        return draft

    async def verify(self, context: TaskContext) -> StageResult:
        draft = await self._output(context)
        ids, must = architect.requirement_ids(await self._spec(context))
        problems = check_design(draft, ids, must)
        ddl_error = await check_ddl(self._sessions, draft.tables) if not problems else None
        if ddl_error:
            problems.append(f"the database design does not create cleanly: {ddl_error}")
        gates = [
            Validation("schema", GateOutcome.PASSED),
            Validation("design", GateOutcome.FAILED if problems else GateOutcome.PASSED),
        ]
        if problems:
            return StageResult(failure=_gate_failure(problems), validations=tuple(gates))
        return StageResult(validations=tuple(gates))

    async def integrate(self, context: TaskContext) -> StageResult:
        draft = await self._output(context)
        await self._runs.submit_document(
            context.run_id,
            DocumentKind.ARCHITECTURE,
            architecture_content(draft),
            by_task_id=context.task_id,
        )
        return StageResult()


class PlannerRole(_AgentRole):
    role_name = planner.ROLE
    spec_factory = staticmethod(planner.agent_spec)

    async def _documents(self, context: TaskContext) -> tuple[dict[str, Any], dict[str, Any]]:
        async with self._sessions() as session:
            run = await session.get_one(Run, context.run_id)
            if run.spec_id is None or run.architecture_id is None:
                raise ConflictError("the run has no approved specification and architecture")
            spec = await session.get_one(Document, run.spec_id)
            architecture = await session.get_one(Document, run.architecture_id)
            return spec.content, architecture.content

    async def _inputs(self, context: TaskContext) -> planner.PlannerInputs:
        specification, architecture = await self._documents(context)
        async with self._sessions() as session:
            run = await session.get_one(Run, context.run_id)
            rejection = await session.scalar(
                select(Approval)
                .where(
                    Approval.run_id == run.id,
                    Approval.subject_kind == ApprovalSubject.PLAN,
                    Approval.status == ApprovalStatus.REJECTED,
                )
                .order_by(Approval.created_at.desc())
                .limit(1)
            )
            previous = await session.get(Document, run.plan_id) if run.plan_id else None
            rejected = previous is not None and previous.status == DocumentStatus.REJECTED
            return planner.PlannerInputs(
                specification=specification,
                architecture=architecture,
                reviewer_feedback=rejection.comment if rejection else None,
                previous_plan=previous.content if rejected and previous else None,
                previous_failure=context.previous_failure,
            )

    async def _output(self, context: TaskContext) -> PlanDraft:
        draft, _ = await planner.plan(
            self._runtime, self._settings, context, await self._inputs(context)
        )
        return draft

    async def verify(self, context: TaskContext) -> StageResult:
        draft = await self._output(context)
        specification, architecture = await self._documents(context)
        problems = agent_plan_problems(draft)
        try:
            plan = PlanContent.model_validate(to_plan_content(draft))
            keys = {c["key"] for c in specification["acceptance_criteria"]}
            validate_plan(plan, keys)
            modules = architecture.get("sections", {}).get("modules")
            paths = [p for m in modules for p in m["owned_paths"]] if modules else None
            problems += plan_problems(plan, module_paths=paths)
        except (ValidationError, InvalidDocumentError) as exc:
            problems.append(str(exc)[:1500])
        gates = (
            Validation("schema", GateOutcome.PASSED),
            Validation("plan", GateOutcome.FAILED if problems else GateOutcome.PASSED),
        )
        if problems:
            return StageResult(failure=_gate_failure(problems), validations=gates)
        return StageResult(validations=gates)

    async def integrate(self, context: TaskContext) -> StageResult:
        draft = await self._output(context)
        await self._runs.submit_document(
            context.run_id, DocumentKind.PLAN, to_plan_content(draft), by_task_id=context.task_id
        )
        return StageResult()


async def check_ddl(sessions: SessionFactory, tables: list[Table]) -> str | None:
    """Create the designed tables as temporary tables in a transaction that is rolled back.
    Returns the database's complaint, or None if they are valid."""
    async with sessions() as session:
        transaction = await session.begin()
        try:
            connection = await session.connection()
            await connection.execute(text("SET LOCAL statement_timeout = '5s'"))
            for statement in render_ddl(tables, temporary=True):
                await connection.exec_driver_sql(statement)
        except DBAPIError as exc:
            return str(exc.orig)[:400]
        finally:
            await transaction.rollback()
    return None
