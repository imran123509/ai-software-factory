"""Runs a plan task: write the code in an isolated worktree, check it in the sandbox, and
merge it into the run's integration branch.

execute   the agent works; the result is committed to the task's branch
verify    fixed gates run in the sandbox against the commit (the agent cannot change them)
integrate rebase onto the integration branch, re-check if the base moved, then advance the
          branch with a compare-and-swap. Safe to repeat: finished work is detected.

Cost is charged by the transcript as each model call is saved, so results report 0.
"""

import hashlib
from dataclasses import replace
from typing import Any

import structlog
from sqlalchemy import func, select

from factory.agents.runtime import AgentRuntime, AgentSpec
from factory.artifacts import LocalArtifactStore
from factory.config import LLMSettings
from factory.domain.change_policy import change_problems
from factory.domain.enums import TASK_KIND_WORK, FailureClass, GateOutcome, TaskStatus
from factory.domain.results import (
    ArtifactRef,
    Failure,
    StageResult,
    TaskContext,
    Validation,
    failure_from_exception,
    verification_failure,
)
from factory.domain.review import (
    FINGERPRINT_PREFIX,
    MAX_REVIEW_ROUNDS,
    describe,
    fingerprint,
    sort_findings,
)
from factory.domain.secrets import scan_patch
from factory.orchestration.state import emit
from factory.persistence.db import SessionFactory
from factory.persistence.models import AcceptanceCriterion, Attempt, Document, Run, Task
from factory.roles import developer
from factory.roles.developer_tools import Workbench, line_reader
from factory.roles.gates import (
    PYTHON_GATES,
    GateRun,
    ownership_problems,
    run_gates,
    without_tests_for,
)
from factory.roles.prompts import load_prompt
from factory.roles.registry import register_agent
from factory.roles.reviewer import CodeReviewer, ReviewInputs
from factory.sandbox.base import Sandbox, SandboxPolicy, SandboxUnavailableError
from factory.workspace.manager import (
    MergeConflictError,
    Workspace,
    WorkspaceError,
    WorkspaceManager,
)

log = structlog.get_logger()

MAX_REBASE_ROUNDS = 3
_LOG_EXCERPT = 2500


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


class DeveloperRole:
    role_name = developer.ROLE

    def __init__(
        self,
        sessions: SessionFactory,
        runtime: AgentRuntime,
        workspaces: WorkspaceManager,
        sandbox: Sandbox,
        policy: SandboxPolicy,
        artifacts: LocalArtifactStore,
        settings: LLMSettings,
        reviewer: CodeReviewer | None,
    ) -> None:
        self._sessions = sessions
        self._runtime = runtime
        self._workspaces = workspaces
        self._sandbox = sandbox
        self._policy = policy
        self._artifacts = artifacts
        self._settings = settings
        # None only where there is deliberately no model to ask (tests of the other gates).
        self._reviewer = reviewer
        log.info("agent.configured", role=self.role_name, prompt_sha256=self._prompt_hash())

    def _prompt_hash(self) -> str:
        return load_prompt(self.role_name).sha256

    # -- what differs between a Developer and a Testing agent ---------------------------------

    def _readable(self, context: TaskContext) -> tuple[str, ...] | None:
        return None

    def _agent_spec(self, bench: Workbench) -> AgentSpec:
        return developer.agent_spec(self._settings, bench=bench, role=self.role_name)

    # A task may have no tests of its own yet: the run-level verification is what demands
    # tests, and fails a run that collects none.
    MAY_SKIP: frozenset[str] = frozenset({"tests"})

    async def _gates(self, context: TaskContext, workspace: Workspace) -> list[GateRun]:
        pending = await self._unfinished_criteria(context)
        return await run_gates(
            self._sandbox,
            workspace.path,
            name_prefix=self._name_prefix(context),
            timeout_seconds=self._policy.default_timeout_seconds,
            gates=without_tests_for(PYTHON_GATES, workspace.path, pending),
        )

    async def _unfinished_criteria(self, context: TaskContext) -> set[str]:
        """Criteria that another developer task still has to finish building."""
        async with self._sessions() as session:
            rows = await session.scalars(
                select(Task.ac_keys).where(
                    Task.run_id == context.run_id,
                    Task.kind == TASK_KIND_WORK,
                    Task.role == DeveloperRole.role_name,
                    Task.key != context.key,
                    Task.status.not_in([TaskStatus.COMPLETED, TaskStatus.CANCELLED]),
                )
            )
            return {key for keys in rows for key in keys}

    # -- shared helpers -------------------------------------------------------------------

    async def _facts(
        self, context: TaskContext
    ) -> tuple[Any, dict[str, Any], list[dict[str, str]]]:
        async with self._sessions() as session:
            run = await session.get_one(Run, context.run_id)
            architecture = (
                (await session.get_one(Document, run.architecture_id)).content
                if run.architecture_id
                else {}
            )
            rows = await session.scalars(
                select(AcceptanceCriterion).where(
                    AcceptanceCriterion.document_id == run.spec_id,
                    AcceptanceCriterion.key.in_(context.ac_keys),
                )
            )
            criteria = [
                {"key": c.key, "text": c.text, "verification": c.verification.value} for c in rows
            ]
            return run.project_id, architecture, sorted(criteria, key=lambda c: c["key"])

    async def _open(self, context: TaskContext, *, resume: bool) -> Workspace:
        project_id, _, _ = await self._facts(context)
        return await self._workspaces.prepare(
            project_id, context.run_id, context.key, resume=resume
        )

    def _name_prefix(self, context: TaskContext) -> str:
        return f"factory-{context.attempt_id.hex[:12]}"

    async def _event(self, context: TaskContext, type_: str, **payload: Any) -> None:
        async with self._sessions.begin() as session:
            emit(
                session,
                context.run_id,
                type_,
                task_id=context.task_id,
                attempt_id=context.attempt_id,
                **payload,
            )

    @staticmethod
    def _failure(exc: BaseException) -> Failure | None:
        if isinstance(exc, SandboxUnavailableError):
            return Failure(FailureClass.CONFIGURATION, str(exc))
        if isinstance(exc, MergeConflictError):
            paths = ",".join(exc.paths)
            return Failure(FailureClass.MERGE_CONFLICT, str(exc), f"conflict:{paths}")
        if isinstance(exc, WorkspaceError):
            return Failure(FailureClass.GATE, str(exc), f"workspace:{_digest(str(exc))}")
        return failure_from_exception(exc)

    # -- stages ---------------------------------------------------------------------------

    async def execute(self, context: TaskContext) -> StageResult:
        try:
            await self._sandbox.check_available()
            project_id, architecture, criteria = await self._facts(context)
            workspace = await self._workspaces.prepare(
                project_id,
                context.run_id,
                context.key,
                resume=context.resumed_from_attempt_id is not None,
            )
            bench = Workbench(
                root=workspace.path,
                owned_paths=context.owned_paths,
                sandbox=self._sandbox,
                policy=self._policy,
                container_prefix=self._name_prefix(context),
                readable_paths=self._readable(context),
            )
            spec = self._agent_spec(bench)
            await register_agent(self._sessions, spec, self._prompt_hash(), context.attempt_id)
            inputs = developer.DeveloperInputs(
                context, architecture, criteria, context.previous_failure
            )
            await self._runtime.run(context, spec, developer.build_prompt(inputs))
            head = await self._workspaces.commit_all(workspace, f"{context.key}: {context.title}")
            await self._event(
                context,
                "workspace.committed",
                branch=workspace.branch,
                base_sha=workspace.base_sha,
                head_sha=head,
                commands_run=bench.commands_run,
            )
        except Exception as exc:
            if (failure := self._failure(exc)) is None:
                raise
            return StageResult(failure=failure)
        return StageResult()

    async def verify(self, context: TaskContext) -> StageResult:
        try:
            await self._sandbox.check_available()
            workspace = await self._open(context, resume=True)
            head = await self._workspaces.commit_all(workspace, f"{context.key}: {context.title}")
            checked = await self._check(context, workspace)
            if checked.failure or self._reviewer is None:
                return checked
            return await self._review(self._reviewer, context, workspace, head, checked)
        except Exception as exc:
            if (failure := self._failure(exc)) is None:
                raise
            return StageResult(failure=failure)

    async def _check(self, context: TaskContext, workspace: Workspace) -> StageResult:
        """Ownership, then the gates, against exactly what is committed."""
        changed = await self._workspaces.changed_paths(workspace)
        if not changed:
            return StageResult(
                failure=Failure(
                    FailureClass.GATE,
                    "The task changed nothing. Implement it, or say in your summary why it "
                    "cannot be done.",
                    "no-changes",
                )
            )
        if problems := ownership_problems(changed, context.owned_paths):
            detail = "; ".join(problems[:10])
            return StageResult(
                failure=Failure(FailureClass.GATE, detail, f"ownership:{_digest(detail)}"),
                validations=(Validation("ownership", GateOutcome.FAILED),),
            )

        # Before anything runs or is kept: a diff holding a credential goes nowhere.
        patch = await self._workspaces.patch(workspace)
        if secrets := scan_patch(patch.decode(errors="replace")):
            detail = "; ".join(str(s) for s in secrets[:10])
            return StageResult(
                failure=Failure(
                    FailureClass.GATE,
                    f"Remove these credentials and read them from the environment: {detail}",
                    f"secrets:{_digest(detail)}",
                ),
                validations=(
                    Validation("ownership", GateOutcome.PASSED),
                    Validation("secrets", GateOutcome.FAILED),
                ),
            )

        read = line_reader(workspace.path)

        def content(path: str) -> str | None:
            lines = read(path)
            return None if lines is None else "\n".join(lines)

        if problems := change_problems(changed, content, self._policy.extra_dependencies):
            detail = "; ".join(problems[:10])
            return StageResult(
                failure=Failure(FailureClass.GATE, detail, f"policy:{_digest(detail)}"),
                validations=(
                    Validation("ownership", GateOutcome.PASSED),
                    Validation("secrets", GateOutcome.PASSED),
                    Validation("policy", GateOutcome.FAILED),
                ),
            )

        runs = await self._gates(context, workspace)
        validations = (
            Validation("ownership", GateOutcome.PASSED),
            Validation("secrets", GateOutcome.PASSED),
            Validation("policy", GateOutcome.PASSED),
            *(r.validation for r in runs),
        )
        if not await self._workspaces.is_clean(workspace):
            validations = (*validations, Validation("workspace-clean", GateOutcome.FAILED))
            detail = "running the checks changed files in the workspace"
            return StageResult(
                failure=Failure(FailureClass.GATE, detail, "dirty-workspace"),
                validations=validations,
            )
        artifacts = await self._evidence(workspace, runs)
        failure = verification_failure(validations, may_skip=self.MAY_SKIP)
        if failure:
            failure = Failure(
                failure.failure_class,
                f"{failure.detail}\n\n{self._excerpt(runs)}",
                failure.fingerprint,
            )
        return StageResult(
            failure=failure, validations=validations, artifacts=artifacts, may_skip=self.MAY_SKIP
        )

    async def _review(
        self,
        reviewer: CodeReviewer,
        context: TaskContext,
        workspace: Workspace,
        head_sha: str,
        checked: StageResult,
    ) -> StageResult:
        """The paid, last check: only work that passed every free one is reviewed."""
        _, architecture, criteria = await self._facts(context)
        changed = await self._workspaces.changed_paths(workspace)
        patch = (await self._workspaces.patch(workspace)).decode(errors="replace")
        report = await reviewer.review(
            ReviewInputs(context, architecture, criteria, changed, patch),
            workspace,
            head_sha=head_sha,
            readable=self._readable(context),
        )
        found = sort_findings(report.findings, set(changed), line_reader(workspace.path))
        await self._event(
            context,
            "review.completed",
            head_sha=head_sha,
            summary=report.summary[:1000],
            blocking=[f.model_dump(mode="json") for f in found.blocking],
            advisory=[
                {**f.model_dump(mode="json"), "not_blocking_because": why}
                for f, why in found.advisory
            ],
        )
        artifact = self._artifacts.put("review-report", report.model_dump_json(indent=1).encode())
        outcome = GateOutcome.FAILED if found.blocking else GateOutcome.PASSED
        validations = (*checked.validations, Validation("review", outcome))
        artifacts = (*checked.artifacts, artifact)
        if not found.blocking:
            return StageResult(validations=validations, artifacts=artifacts, may_skip=self.MAY_SKIP)

        round_ = 1 + await self._earlier_review_rejections(context)
        listed = "\n".join(f"- {describe(f)}" for f in found.blocking)
        failure = Failure(
            FailureClass.GATE,
            f"Code review round {round_} of {MAX_REVIEW_ROUNDS} found problems that must be "
            f"fixed:\n{listed}"[:6000],
            fingerprint(found.blocking),
            final=round_ >= MAX_REVIEW_ROUNDS,
        )
        return StageResult(
            failure=failure, validations=validations, artifacts=artifacts, may_skip=self.MAY_SKIP
        )

    async def _earlier_review_rejections(self, context: TaskContext) -> int:
        """Rejections by earlier attempts since a person last re-opened the task."""
        async with self._sessions() as session:
            task = await session.get_one(Task, context.task_id)
            count = await session.scalar(
                select(func.count())
                .select_from(Attempt)
                .where(
                    Attempt.task_id == task.id,
                    Attempt.id != context.attempt_id,
                    Attempt.number > task.retry_floor,
                    Attempt.failure_fingerprint.startswith(FINGERPRINT_PREFIX),
                )
            )
        return count or 0

    @staticmethod
    def _excerpt(runs: list[GateRun]) -> str:
        failing = [r for r in runs if r.validation.outcome != GateOutcome.PASSED]
        return "\n\n".join(r.log[:_LOG_EXCERPT] for r in failing)

    async def _evidence(self, workspace: Workspace, runs: list[GateRun]) -> tuple[ArtifactRef, ...]:
        patch = await self._workspaces.patch(workspace)
        logs = "\n\n".join(r.log for r in runs).encode()
        return (self._artifacts.put("patch", patch), self._artifacts.put("gate-log", logs))

    async def integrate(self, context: TaskContext) -> StageResult:
        try:
            await self._sandbox.check_available()
            workspace = await self._open(context, resume=True)
            project_id, _, _ = await self._facts(context)
            # Queue for the integration branch: tasks merge one at a time, so a task is
            # never sent back because a sibling merged while its gates were running.
            async with self._workspaces.merge_queue(project_id, context.run_id):
                return await self._merge(context, workspace)
        except Exception as exc:
            if (failure := self._failure(exc)) is None:
                raise
            return StageResult(failure=failure)

    async def _merge(self, context: TaskContext, workspace: Workspace) -> StageResult:
        """Caller holds the run's merge queue."""
        if await self._workspaces.already_integrated(workspace):
            await self._workspaces.release(workspace)
            return StageResult()
        validations: tuple[Validation, ...] = ()
        for _ in range(MAX_REBASE_ROUNDS):
            rebase = await self._workspaces.rebase_onto_integration(workspace)
            if rebase.rebased:
                # The base moved, so what was verified is not what would be merged.
                # Judge only this task's own changes: relative to the new base, not the old.
                moved = replace(workspace, base_sha=rebase.tip_sha)
                again = await self._check(context, moved)
                validations = (*validations, *again.validations)
                if again.failure:
                    return StageResult(failure=again.failure, validations=validations)
            if await self._workspaces.advance_integration(workspace, rebase):
                await self._event(
                    context,
                    "workspace.integrated",
                    branch=workspace.integration_branch,
                    head_sha=rebase.head_sha,
                    rebased=rebase.rebased,
                )
                await self._workspaces.release(workspace)
                return StageResult(validations=validations)
        return StageResult(
            failure=Failure(
                FailureClass.MERGE_CONFLICT,
                "the integration branch kept changing underneath this task",
                "integration:contention",
            ),
            validations=validations,
        )
