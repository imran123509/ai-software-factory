"""Human- and agent-facing operations on a run: documents, approvals and controls.

Phases 4 and 5 call `submit_document` from agents; until then it is called through the API.
"""

from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from factory.domain.documents import (
    PlanContent,
    SpecContent,
    content_hash,
    parse_content,
    validate_plan,
)
from factory.domain.enums import (
    ACTIVE_TASK_STATUSES,
    TASK_KIND_STAGE,
    ApprovalStatus,
    ApprovalSubject,
    AttemptStatus,
    DocumentKind,
    DocumentStatus,
    RunStatus,
    TaskStatus,
)
from factory.domain.errors import ConflictError, InvalidDocumentError, NotFoundError
from factory.domain.github import parse_repo_url
from factory.domain.planning import plan_problems
from factory.orchestration.state import (
    WAITING_ON_ESCALATIONS,
    emit,
    enqueue_stage,
    lock_run,
    set_run_status,
    set_task_status,
    settle,
)
from factory.persistence.db import SessionFactory
from factory.persistence.models import (
    AcceptanceCriterion,
    Approval,
    Attempt,
    Document,
    Event,
    Project,
    Question,
    Requirement,
    Run,
    Task,
    TaskDependency,
)
from factory.policy.approvals import plan_subject_hash, spec_subject_hash

_REQUIRED_STATUS = {
    DocumentKind.SPEC: RunStatus.ANALYZING,
    DocumentKind.ARCHITECTURE: RunStatus.DESIGNING,
    DocumentKind.PLAN: RunStatus.PLANNING,
}


async def _lock_project(session: AsyncSession, project_id: UUID) -> Project:
    project = await session.scalar(
        select(Project).where(Project.id == project_id).with_for_update()
    )
    if project is None:
        raise NotFoundError(f"project {project_id} not found")
    return project


async def _supersede_stages(session: AsyncSession, run: Run, keep: UUID | None) -> None:
    """A document arrived by another route: stop agent stages that are still working."""
    query = select(Task).where(
        Task.run_id == run.id,
        Task.kind == TASK_KIND_STAGE,
        Task.status.not_in([TaskStatus.COMPLETED, TaskStatus.CANCELLED]),
    )
    if keep is not None:
        query = query.where(Task.id != keep)
    stages = await session.scalars(query.with_for_update())
    for task in stages:
        if task.status in ACTIVE_TASK_STATUSES:
            task.lease_epoch += 1  # fences out the worker still running it
            attempt = await session.scalar(
                select(Attempt).where(
                    Attempt.task_id == task.id, Attempt.status == AttemptStatus.ACTIVE
                )
            )
            if attempt:
                attempt.status = AttemptStatus.ABANDONED
                attempt.ended_at = func.now()
        set_task_status(session, task, TaskStatus.CANCELLED, reason="superseded")


async def _already_applied(
    session: AsyncSession, task_id: UUID | None, *types: str
) -> Event | None:
    """Stage handlers may run their final step twice (a crash after it, before the task
    completes). The event it left behind makes the second run a no-op."""
    if task_id is None:
        return None
    return await session.scalar(
        select(Event).where(Event.task_id == task_id, Event.type.in_(types)).limit(1)
    )


async def _open_review_findings(session: AsyncSession, run_id: UUID) -> list[dict[str, Any]]:
    """What reviews said about the work as merged, without blocking it: the latest review of
    each task. Shown to the person who approves the merge."""
    reviews = await session.scalars(
        select(Event)
        .where(Event.run_id == run_id, Event.type == "review.completed")
        .order_by(Event.id)
    )
    latest = {e.task_id: e.payload for e in reviews}
    return [finding for payload in latest.values() for finding in payload["advisory"]]


class RunService:
    def __init__(self, sessions: SessionFactory) -> None:
        self._sessions = sessions

    async def create_project(self, name: str, repo_url: str | None = None) -> Project:
        async with self._sessions.begin() as session:
            if await session.scalar(select(Project.id).where(Project.name == name)):
                raise ConflictError(f"project {name!r} already exists")
            if repo_url is not None:
                parse_repo_url(repo_url)
            project = Project(name=name, repo_url=repo_url)
            session.add(project)
        return project

    async def add_requirement(self, project_id: UUID, body: str) -> Requirement:
        async with self._sessions.begin() as session:
            await _lock_project(session, project_id)
            latest = await session.scalar(
                select(func.max(Requirement.version)).where(Requirement.project_id == project_id)
            )
            requirement = Requirement(project_id=project_id, version=(latest or 0) + 1, body=body)
            session.add(requirement)
        return requirement

    async def create_run(self, requirement_id: UUID, budget_usd: Decimal) -> Run:
        async with self._sessions.begin() as session:
            requirement = await session.get(Requirement, requirement_id)
            if requirement is None:
                raise NotFoundError(f"requirement {requirement_id} not found")
            run = Run(
                project_id=requirement.project_id,
                requirement_id=requirement.id,
                budget_usd=budget_usd,
            )
            session.add(run)
            await session.flush()
            emit(session, run.id, "run.created", budget_usd=str(budget_usd))
            await enqueue_stage(session, run, "requirement")
        return run

    async def submit_document(
        self,
        run_id: UUID,
        kind: DocumentKind,
        content: dict[str, Any],
        *,
        by_task_id: UUID | None = None,
    ) -> tuple[Document, Approval | None]:
        """`by_task_id` is the agent stage submitting; omit it for a human submission, which
        supersedes any agent stage still running."""
        parsed = parse_content(kind, content)
        normalized = parsed.model_dump(mode="json")
        async with self._sessions.begin() as session:
            run = await lock_run(session, run_id)
            if done := await _already_applied(session, by_task_id, "document.submitted"):
                document = await session.get_one(Document, UUID(done.payload["document_id"]))
                return document, None
            if run.status != _REQUIRED_STATUS[kind]:
                raise ConflictError(f"a {kind} cannot be submitted while the run is {run.status}")
            if isinstance(parsed, PlanContent):
                keys = await session.scalars(
                    select(AcceptanceCriterion.key).where(
                        AcceptanceCriterion.document_id == run.spec_id
                    )
                )
                validate_plan(parsed, set(keys))
                architecture = await session.get_one(Document, run.architecture_id)
                modules = architecture.content.get("sections", {}).get("modules")
                problems = plan_problems(
                    parsed,
                    module_paths=[p for m in modules for p in m["owned_paths"]]
                    if modules
                    else None,
                )
                if problems:
                    raise InvalidDocumentError("; ".join(problems))

            await _supersede_stages(session, run, keep=by_task_id)
            await _lock_project(session, run.project_id)
            latest = await session.scalar(
                select(func.max(Document.version)).where(
                    Document.project_id == run.project_id, Document.kind == kind
                )
            )
            document = Document(
                project_id=run.project_id,
                kind=kind,
                version=(latest or 0) + 1,
                content=normalized,
                content_hash=content_hash(normalized),
            )
            session.add(document)
            await session.flush()
            emit(
                session,
                run.id,
                "document.submitted",
                task_id=by_task_id,
                kind=kind,
                document_id=str(document.id),
                content_hash=document.content_hash,
            )

            approval: Approval | None = None
            if isinstance(parsed, SpecContent):
                session.add_all(
                    AcceptanceCriterion(
                        document_id=document.id,
                        key=c.key,
                        text=c.text,
                        verification=c.verification,
                    )
                    for c in parsed.acceptance_criteria
                )
                run.spec_id = document.id
                set_run_status(session, run, RunStatus.AWAITING_SPEC_APPROVAL)
                approval = Approval(
                    run_id=run.id,
                    subject_kind=ApprovalSubject.SPEC,
                    subject_hash=spec_subject_hash(document),
                )
            elif kind == DocumentKind.ARCHITECTURE:
                run.architecture_id = document.id
                set_run_status(session, run, RunStatus.PLANNING)
                await enqueue_stage(session, run, "planner")
            else:
                run.plan_id = document.id
                architecture = await session.get_one(Document, run.architecture_id)
                set_run_status(session, run, RunStatus.AWAITING_PLAN_APPROVAL)
                approval = Approval(
                    run_id=run.id,
                    subject_kind=ApprovalSubject.PLAN,
                    subject_hash=plan_subject_hash(architecture, document),
                )
            if approval:
                session.add(approval)
        return document, approval

    async def complete_verification(
        self, run_id: UUID, summary: dict[str, Any], *, by_task_id: UUID
    ) -> Run:
        """The verifier stage found every deterministic and agent check satisfied. Moves the
        run to merge approval and records what was and was not verified, so the person who
        approves the merge sees it. Idempotent, and a no-op if the stage was superseded."""
        async with self._sessions.begin() as session:
            run = await lock_run(session, run_id)
            if await _already_applied(session, by_task_id, "verification.completed"):
                return run
            task = await session.get_one(Task, by_task_id)
            if task.status in (TaskStatus.CANCELLED, TaskStatus.ESCALATED):
                return run
            if run.status != RunStatus.VERIFYING:
                raise ConflictError(f"a run cannot finish verification while it is {run.status}")
            summary = {**summary, "review_findings": await _open_review_findings(session, run.id)}
            emit(session, run.id, "verification.completed", task_id=by_task_id, **summary)
            set_run_status(session, run, RunStatus.AWAITING_MERGE)
            return run

    async def decide(
        self,
        approval_id: UUID,
        *,
        approve: bool,
        subject_hash: str,
        decided_by: str,
        comment: str | None = None,
    ) -> Approval:
        async with self._sessions.begin() as session:
            run_id = await session.scalar(select(Approval.run_id).where(Approval.id == approval_id))
            if run_id is None:
                raise NotFoundError(f"approval {approval_id} not found")
            run = await lock_run(session, run_id)
            approval = await session.get_one(Approval, approval_id)
            if approval.status != ApprovalStatus.PENDING:
                raise ConflictError(f"approval is already {approval.status}")
            if approval.subject_hash != subject_hash:
                raise ConflictError("the reviewed content does not match what is awaiting approval")

            approval.status = ApprovalStatus.APPROVED if approve else ApprovalStatus.REJECTED
            approval.decided_by = decided_by
            approval.decided_at = func.now()
            approval.comment = comment
            emit(
                session,
                run.id,
                "approval.decided",
                subject=approval.subject_kind,
                status=approval.status,
                decided_by=decided_by,
            )

            document_status = DocumentStatus.APPROVED if approve else DocumentStatus.REJECTED
            if approval.subject_kind == ApprovalSubject.SPEC:
                spec = await session.get_one(Document, run.spec_id)
                spec.status = document_status
                if approve:
                    set_run_status(session, run, RunStatus.DESIGNING)
                    await enqueue_stage(session, run, "architect")
                else:
                    set_run_status(session, run, RunStatus.ANALYZING)
                    await enqueue_stage(session, run, "requirement", comment)
            else:
                architecture = await session.get_one(Document, run.architecture_id)
                plan = await session.get_one(Document, run.plan_id)
                architecture.status = plan.status = document_status
                if approve:
                    await self._materialize_tasks(session, run, plan)
                    set_run_status(session, run, RunStatus.EXECUTING)
                    await settle(session, run)
                else:
                    set_run_status(session, run, RunStatus.DESIGNING)
                    await enqueue_stage(session, run, "architect", comment)
        return approval

    async def request_input(
        self, run_id: UUID, questions: list[dict[str, Any]], *, by_task_id: UUID | None = None
    ) -> int:
        """The Requirement agent needs answers. Returns the question round."""
        async with self._sessions.begin() as session:
            run = await lock_run(session, run_id)
            if done := await _already_applied(session, by_task_id, "run.input_requested"):
                return int(done.payload["round"])
            if run.status != RunStatus.ANALYZING:
                raise ConflictError(f"input cannot be requested while the run is {run.status}")
            await _supersede_stages(session, run, keep=by_task_id)
            round_ = await self.question_round(session, run.id) + 1
            session.add_all(Question(run_id=run.id, round=round_, **q) for q in questions)
            emit(session, run.id, "run.input_requested", task_id=by_task_id, round=round_)
            set_run_status(session, run, RunStatus.AWAITING_INPUT)
        return round_

    @staticmethod
    async def question_round(session: AsyncSession, run_id: UUID) -> int:
        return (
            await session.scalar(
                select(func.coalesce(func.max(Question.round), 0)).where(Question.run_id == run_id)
            )
            or 0
        )

    async def answer_questions(
        self, run_id: UUID, answers: dict[str, str], *, answered_by: str
    ) -> Run:
        """Answer the open round. Every blocking question needs an answer; others may be
        skipped, in which case their assumed default stands."""
        async with self._sessions.begin() as session:
            run = await lock_run(session, run_id)
            if run.status != RunStatus.AWAITING_INPUT:
                raise ConflictError(f"the run is not waiting for answers; it is {run.status}")
            round_ = await self.question_round(session, run.id)
            open_ = {
                q.key: q
                for q in await session.scalars(
                    select(Question).where(Question.run_id == run.id, Question.round == round_)
                )
            }
            if unknown := sorted(set(answers) - open_.keys()):
                raise ConflictError(f"no such question(s) {unknown}")
            if blank := sorted(k for k, v in answers.items() if not v.strip()):
                raise ConflictError(f"empty answer(s) for {blank}")
            if missing := sorted(k for k, q in open_.items() if q.blocking and k not in answers):
                raise ConflictError(f"blocking question(s) still unanswered: {missing}")
            for key, answer in answers.items():
                open_[key].answer = answer
                open_[key].answered_by = answered_by
                open_[key].answered_at = func.now()
            emit(session, run.id, "run.input_received", round=round_, answered=sorted(answers))
            set_run_status(session, run, RunStatus.ANALYZING)
            await enqueue_stage(session, run, "requirement")
        return run

    async def set_budget(self, run_id: UUID, budget_usd: Decimal) -> Run:
        """Change the budget of a run in any state, e.g. to unblock an escalated agent stage."""
        async with self._sessions.begin() as session:
            run = await lock_run(session, run_id)
            if budget_usd <= 0:
                raise ConflictError("budget must be positive")
            emit(session, run.id, "run.budget_changed", budget_usd=str(budget_usd))
            run.budget_usd = budget_usd
        return run

    async def _materialize_tasks(self, session: AsyncSession, run: Run, plan: Document) -> None:
        content = PlanContent.model_validate(plan.content)
        priorities = validate_plan(content, {k for t in content.tasks for k in t.ac_keys})
        tasks = {
            planned.key: Task(
                run_id=run.id,
                key=planned.key,
                role=planned.role,
                title=planned.title,
                description=planned.description,
                priority=priorities[planned.key],
                owned_paths=planned.owned_paths,
                resources=planned.resources,
                ac_keys=planned.ac_keys,
                max_attempts=planned.max_attempts,
            )
            for planned in content.tasks
        }
        session.add_all(tasks.values())
        await session.flush()
        session.add_all(
            TaskDependency(task_id=tasks[p.key].id, depends_on_id=tasks[dep].id)
            for p in content.tasks
            for dep in set(p.depends_on)
        )

    async def pause(self, run_id: UUID, reason: str = "paused by operator") -> Run:
        """Stops new claims. Tasks already running are allowed to finish."""
        async with self._sessions.begin() as session:
            run = await lock_run(session, run_id)
            set_run_status(session, run, RunStatus.PAUSED, reason=reason)
        return run

    async def resume(self, run_id: UUID, budget_usd: Decimal | None = None) -> Run:
        async with self._sessions.begin() as session:
            run = await lock_run(session, run_id)
            # Several states may legally enter EXECUTING; only a pause may be resumed,
            # otherwise this would bypass plan approval.
            if run.status != RunStatus.PAUSED:
                raise ConflictError(f"only a paused run can be resumed; run is {run.status}")
            if budget_usd is not None:
                emit(session, run.id, "run.budget_changed", budget_usd=str(budget_usd))
                run.budget_usd = budget_usd
            if run.spent_usd >= run.budget_usd:
                raise ConflictError("budget is exhausted; resume with a higher budget_usd")
            set_run_status(session, run, RunStatus.EXECUTING)
            await settle(session, run)
        return run

    async def cancel(self, run_id: UUID) -> Run:
        async with self._sessions.begin() as session:
            run = await lock_run(session, run_id)
            set_run_status(session, run, RunStatus.CANCELLED)
            tasks = await session.scalars(
                select(Task)
                .where(
                    Task.run_id == run.id,
                    Task.status.not_in([TaskStatus.COMPLETED, TaskStatus.CANCELLED]),
                )
                .with_for_update()
            )
            for task in tasks:
                if task.status in ACTIVE_TASK_STATUSES:
                    task.lease_epoch += 1  # fences out the worker still running it
                set_task_status(session, task, TaskStatus.CANCELLED)
            attempts = await session.scalars(
                select(Attempt)
                .join(Task, Task.id == Attempt.task_id)
                .where(Task.run_id == run.id, Attempt.status == AttemptStatus.ACTIVE)
            )
            for attempt in attempts:
                attempt.status = AttemptStatus.ABANDONED
                attempt.ended_at = func.now()
            pending = await session.scalars(
                select(Approval).where(
                    Approval.run_id == run.id, Approval.status == ApprovalStatus.PENDING
                )
            )
            for approval in pending:
                approval.status = ApprovalStatus.VOID
        return run

    async def retry_task(self, task_id: UUID) -> Task:
        """A human unblocks an escalated task. Retry counters start again."""
        async with self._sessions.begin() as session:
            run_id = await session.scalar(select(Task.run_id).where(Task.id == task_id))
            if run_id is None:
                raise NotFoundError(f"task {task_id} not found")
            run = await lock_run(session, run_id)
            task = await session.get_one(Task, task_id, with_for_update=True)
            if task.status != TaskStatus.ESCALATED:
                raise ConflictError(f"only escalated tasks can be retried; task is {task.status}")
            last = await session.scalar(
                select(func.max(Attempt.number)).where(Attempt.task_id == task.id)
            )
            task.retry_floor = last or 0
            task.failed_attempts = task.infra_failures = task.transient_failures = 0
            task.escalation_reason = None
            task.available_at = func.now()
            set_task_status(session, task, TaskStatus.READY, reason="retried by operator")
            # Only undo the automatic pause; a pause the operator asked for stays.
            if run.pause_reason == WAITING_ON_ESCALATIONS and run.spent_usd < run.budget_usd:
                set_run_status(session, run, RunStatus.EXECUTING)
        return task
