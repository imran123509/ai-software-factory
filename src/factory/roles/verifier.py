"""The run-level verification stage: is what was built what was approved?

It runs once every work task is merged, against a disposable checkout of the integration
branch. Facts come first and are decided by programs: the fixed gates, the full test suite
with every test tied to the criterion it verifies, and the real API compared with the approved
contract. Only the criteria no program can decide go to the Compliance agent, whose verdicts
count only with evidence that checks out. Whatever stays unverified is recorded and shown to
the person approving the merge; it is never counted as a pass.

execute    run the programs, then (if any criterion needs it) the Compliance agent
verify     decide: re-reads the saved conversation for free, re-runs the programs
integrate  decide again, then move the run to merge approval with a summary of the evidence
"""

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import structlog
from sqlalchemy import select

from factory.agents.runtime import AgentRuntime, AgentSpec
from factory.artifacts import LocalArtifactStore
from factory.config import LLMSettings
from factory.domain.compliance import (
    OPENAPI_EXPORT,
    OPENAPI_PREFIX,
    Basis,
    ComplianceReport,
    CriterionStatus,
    Status,
    Trace,
    criteria_from_agent,
    criteria_from_tests,
    diff_openapi,
    parse_trace,
)
from factory.domain.enums import FailureClass, GateOutcome, VerificationMethod
from factory.domain.results import (
    ArtifactRef,
    Failure,
    StageResult,
    TaskContext,
    Validation,
    failure_from_exception,
)
from factory.orchestration.runs import RunService
from factory.persistence.db import SessionFactory
from factory.persistence.models import AcceptanceCriterion, Document, Run
from factory.roles.developer_tools import Workbench, developer_tools, line_reader
from factory.roles.gates import AUTHOR_GATES, GateRun, run_gates
from factory.roles.prompts import fence, load_prompt
from factory.roles.registry import register_agent
from factory.sandbox.base import ExecResult, Sandbox, SandboxPolicy, SandboxUnavailableError
from factory.workspace.manager import Workspace, WorkspaceError, WorkspaceManager

log = structlog.get_logger()

ROLE = "verifier"
COMPLIANCE_ROLE = "compliance"
_PYTEST = (
    "env",
    "PYTHONPATH=src:.",
    "python",
    "-m",
    "pytest",
    "-q",
    "-p",
    "no:cacheprovider",
    # The project's own options could deselect tests or unload the traceability plugin.
    "-o",
    "addopts=",
)
_TRACED = (*_PYTEST, "-p", "factory_trace", "--tb=short")
_EXCERPT = 2500
_MAX_LISTED = 12


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


@dataclass
class Assessment:
    """Everything decided so far about the integration branch."""

    gate_runs: list[GateRun] = field(default_factory=list)
    trace: Trace | None = None
    flaky: list[str] = field(default_factory=list)
    contract_checked: bool = False
    contract_problems: list[str] = field(default_factory=list)
    criteria: dict[str, CriterionStatus] = field(default_factory=dict)
    spec_conflicts: list[str] = field(default_factory=list)

    @property
    def validations(self) -> tuple[Validation, ...]:
        return tuple(r.validation for r in self.gate_runs)


def agent_spec(settings: LLMSettings, bench: Workbench | None = None) -> AgentSpec:
    return AgentSpec(
        role=COMPLIANCE_ROLE,
        model=settings.model,
        system=load_prompt(COMPLIANCE_ROLE).text,
        effort=settings.effort,
        max_tokens=settings.max_tokens,
        max_turns=settings.max_turns,
        tools=developer_tools(bench, can_run=False, can_write=False) if bench else (),
        output_model=ComplianceReport,
        max_attempt_cost_usd=settings.max_attempt_cost_usd,
    )


def criteria_for_agent(
    criteria: Sequence[dict[str, str]], decided: dict[str, CriterionStatus]
) -> list[dict[str, str]]:
    """The criteria no program decided: review and schema ones, and contract ones whenever
    the contract could not be compared."""
    return [c for c in criteria if c["key"] not in decided]


def build_prompt(
    criteria: Sequence[dict[str, str]], architecture: dict[str, Any], summary: str
) -> str:
    return "\n\n".join(
        [
            fence("criteria", json.dumps(list(criteria), ensure_ascii=False, indent=1)),
            fence("architecture", json.dumps(architecture, ensure_ascii=False)),
            fence("automatic_results", summary),
        ]
    )


class VerifierRole:
    role_name = ROLE

    def __init__(
        self,
        sessions: SessionFactory,
        runtime: AgentRuntime,
        runs: RunService,
        workspaces: WorkspaceManager,
        sandbox: Sandbox,
        policy: SandboxPolicy,
        artifacts: LocalArtifactStore,
        settings: LLMSettings,
    ) -> None:
        self._sessions = sessions
        self._runtime = runtime
        self._runs = runs
        self._workspaces = workspaces
        self._sandbox = sandbox
        self._policy = policy
        self._artifacts = artifacts
        self._settings = settings
        log.info("agent.configured", role=COMPLIANCE_ROLE, prompt_sha256=self._prompt_hash())

    @staticmethod
    def _prompt_hash() -> str:
        return load_prompt(COMPLIANCE_ROLE).sha256

    # -- facts ------------------------------------------------------------------------------

    async def _facts(
        self, context: TaskContext
    ) -> tuple[Any, dict[str, Any], list[dict[str, str]]]:
        async with self._sessions() as session:
            run = await session.get_one(Run, context.run_id)
            if run.spec_id is None or run.architecture_id is None:
                raise WorkspaceError("the run has no approved specification and architecture")
            architecture = (await session.get_one(Document, run.architecture_id)).content
            rows = await session.scalars(
                select(AcceptanceCriterion)
                .where(AcceptanceCriterion.document_id == run.spec_id)
                .order_by(AcceptanceCriterion.key)
            )
            criteria = [
                {"key": c.key, "text": c.text, "verification": c.verification.value} for c in rows
            ]
            return run.project_id, architecture, criteria

    def _prefix(self, context: TaskContext) -> str:
        return f"factory-{context.attempt_id.hex[:12]}"

    async def _run(
        self, context: TaskContext, workspace: Workspace, argv: Sequence[str], name: str
    ) -> ExecResult:
        return await self._sandbox.run(
            argv,
            workdir=workspace.path,
            timeout_seconds=self._policy.default_timeout_seconds,
            name=f"{self._prefix(context)}-{name}",
        )

    # -- the programs -----------------------------------------------------------------------

    async def _tests(
        self, context: TaskContext, workspace: Workspace, assessment: Assessment
    ) -> None:
        result = await self._run(context, workspace, _TRACED, "tests")
        trace = parse_trace(result.output)
        assessment.trace = trace
        log_text = f"$ pytest (traced)\nexit {result.exit_code}\n{result.output}"
        if result.timed_out:
            outcome, why = GateOutcome.ERROR, "the test run timed out"
        elif trace is None:
            outcome, why = GateOutcome.FAILED, "the test run produced no traceability report"
        elif trace.collected == 0:
            outcome, why = GateOutcome.FAILED, "no tests were collected; zero tests is a failure"
        elif result.exit_code == 0:
            outcome, why = GateOutcome.PASSED, ""
        else:
            outcome, why = GateOutcome.FAILED, ""
            failing = [t.id for t in trace.tests if t.outcome in ("failed", "error")]
            assessment.flaky = await self._flaky(context, workspace, failing)
        if why:
            log_text = f"{why}\n{log_text}"
        assessment.gate_runs.append(
            GateRun(Validation("tests", outcome, duration_ms=result.duration_ms), log_text)
        )

    async def _flaky(
        self, context: TaskContext, workspace: Workspace, failing: list[str]
    ) -> list[str]:
        """Failing tests that pass when run again alone: reported separately, because the cause
        is the test or its environment, not the behaviour it checks."""
        if not failing:
            return []
        again = await self._run(context, workspace, (*_TRACED, *failing[:50]), "rerun")
        trace = parse_trace(again.output)
        if trace is None:
            return []
        return sorted(t.id for t in trace.tests if t.outcome == "passed" and t.id in failing)

    async def _contract(
        self,
        context: TaskContext,
        workspace: Workspace,
        architecture: dict[str, Any],
        assessment: Assessment,
    ) -> None:
        sections = architecture.get("sections", {})
        target = sections.get("asgi_app") or ""
        approved = sections.get("openapi") or {}
        if not target or not approved.get("paths"):
            return  # nothing to compare; criteria that rely on it go to the agent
        assessment.contract_checked = True
        result = await self._run(
            context,
            workspace,
            ("env", "PYTHONPATH=src:.", "python", "-c", OPENAPI_EXPORT, target),
            "contract",
        )
        exported = next(
            (
                line[len(OPENAPI_PREFIX) :]
                for line in reversed(result.output.splitlines())
                if line.startswith(OPENAPI_PREFIX)
            ),
            None,
        )
        actual: Any = None
        if exported is not None:
            try:
                actual = json.loads(exported)
            except ValueError:
                actual = None
        if not isinstance(actual, dict):
            tail = result.output[-_EXCERPT:]
            assessment.contract_problems.append(
                f"the application {target} could not be imported to read its API:\n{tail}"
            )
        else:
            assessment.contract_problems = diff_openapi(approved, actual)
        outcome = GateOutcome.FAILED if assessment.contract_problems else GateOutcome.PASSED
        assessment.gate_runs.append(
            GateRun(
                Validation("contract", outcome, duration_ms=result.duration_ms),
                "\n".join(assessment.contract_problems) or "the API matches the approved contract",
            )
        )

    async def _programs(
        self,
        context: TaskContext,
        workspace: Workspace,
        architecture: dict[str, Any],
        criteria: list[dict[str, str]],
    ) -> Assessment:
        assessment = Assessment()
        assessment.gate_runs = await run_gates(
            self._sandbox,
            workspace.path,
            name_prefix=self._prefix(context),
            timeout_seconds=self._policy.default_timeout_seconds,
            gates=AUTHOR_GATES,
        )
        if all(r.validation.outcome != GateOutcome.ERROR for r in assessment.gate_runs):
            await self._tests(context, workspace, assessment)
            await self._contract(context, workspace, architecture, assessment)
        assessment.criteria.update(criteria_from_tests(criteria, assessment.trace))
        if assessment.contract_checked:
            for c in criteria:
                if c["verification"] == VerificationMethod.CONTRACT:
                    failed = bool(assessment.contract_problems)
                    assessment.criteria[c["key"]] = CriterionStatus(
                        c["key"],
                        Status.FAILED if failed else Status.VERIFIED,
                        Basis.CONTRACT,
                        "; ".join(assessment.contract_problems[:3])
                        if failed
                        else "the API matches the approved contract",
                    )
        return assessment

    # -- the agent --------------------------------------------------------------------------

    @staticmethod
    def _summary(assessment: Assessment) -> str:
        lines = [f"{r.validation.gate}: {r.validation.outcome}" for r in assessment.gate_runs]
        lines += [f"{k}: {v.status} ({v.detail})" for k, v in assessment.criteria.items()]
        return "\n".join(lines) or "nothing ran"

    async def _agent(
        self,
        context: TaskContext,
        workspace: Workspace,
        architecture: dict[str, Any],
        pending: list[dict[str, str]],
        assessment: Assessment,
    ) -> ComplianceReport | None:
        if not pending:
            return None
        bench = Workbench(
            root=workspace.path,
            owned_paths=(),
            sandbox=self._sandbox,
            policy=self._policy,
            container_prefix=self._prefix(context),
        )
        spec = agent_spec(self._settings, bench)
        await register_agent(self._sessions, spec, self._prompt_hash(), context.attempt_id)
        prompt = build_prompt(pending, architecture, self._summary(assessment))
        result = await self._runtime.run(context, spec, prompt)
        if not isinstance(result.output, ComplianceReport):
            raise TypeError("the compliance reviewer returned no structured output")
        return result.output

    async def _assess(self, context: TaskContext) -> tuple[Assessment, int]:
        """Run every check against a fresh checkout. Returns the findings and how many
        criteria were put to the agent."""
        project_id, architecture, criteria = await self._facts(context)
        workspace = await self._workspaces.checkout_integration(project_id, context.run_id)
        try:
            assessment = await self._programs(context, workspace, architecture, criteria)
            pending = criteria_for_agent(criteria, assessment.criteria)
            report = await self._agent(context, workspace, architecture, pending, assessment)
            keys = [c["key"] for c in pending]
            assessment.criteria.update(
                criteria_from_agent(keys, report, line_reader(workspace.path))
            )
            if report:
                assessment.spec_conflicts = list(report.spec_conflicts)
            return assessment, len(pending)
        finally:
            await self._workspaces.release(workspace)

    # -- the decision -----------------------------------------------------------------------

    def _decide(self, assessment: Assessment) -> Failure | None:
        problems: list[str] = []
        for run in assessment.gate_runs:
            if run.validation.outcome != GateOutcome.PASSED:
                problems.append(f"gate {run.validation.gate} {run.validation.outcome}")
        if assessment.flaky:
            names = ", ".join(assessment.flaky[:_MAX_LISTED])
            problems.append(f"tests that failed, then passed when run again (flaky): {names}")
        failed = [c for c in assessment.criteria.values() if c.status == Status.FAILED]
        problems += [f"{c.key} is not satisfied ({c.basis}): {c.detail}" for c in failed]
        if assessment.spec_conflicts:
            detail = "\n".join(f"- {c}" for c in assessment.spec_conflicts)
            return Failure(
                FailureClass.SPEC_CONFLICT,
                f"The specification and the code cannot both be right:\n{detail}",
                f"spec-conflict:{_digest(detail)}",
            )
        if not problems:
            return None
        logs = "\n\n".join(
            r.log[:_EXCERPT]
            for r in assessment.gate_runs
            if r.validation.outcome != GateOutcome.PASSED
        )
        text = "\n".join(f"- {p}" for p in problems)
        return Failure(
            FailureClass.GATE, f"{text}\n\n{logs}"[:6000], f"verification:{_digest(text)}"
        )

    @staticmethod
    def _report(assessment: Assessment, asked: int) -> dict[str, Any]:
        by_status: dict[str, list[dict[str, str]]] = {s.value: [] for s in Status}
        for c in assessment.criteria.values():
            by_status[c.status.value].append(
                {"key": c.key, "basis": str(c.basis), "detail": c.detail}
            )
        return {
            "criteria": by_status,
            "gates": {r.validation.gate: r.validation.outcome.value for r in assessment.gate_runs},
            "tests_collected": assessment.trace.collected if assessment.trace else 0,
            "contract_checked": assessment.contract_checked,
            "flaky": assessment.flaky,
            "criteria_put_to_agent": asked,
        }

    def _evidence(self, assessment: Assessment, asked: int) -> tuple[ArtifactRef, ...]:
        report = json.dumps(self._report(assessment, asked), indent=1).encode()
        logs = "\n\n".join(r.log for r in assessment.gate_runs).encode()
        return (
            self._artifacts.put("verification-report", report),
            self._artifacts.put("gate-log", logs),
        )

    @staticmethod
    def _failure(exc: BaseException) -> Failure | None:
        if isinstance(exc, SandboxUnavailableError):
            return Failure(FailureClass.CONFIGURATION, str(exc))
        if isinstance(exc, WorkspaceError):
            return Failure(FailureClass.GATE, str(exc), f"workspace:{_digest(str(exc))}")
        return failure_from_exception(exc)

    # -- stages -----------------------------------------------------------------------------

    async def execute(self, context: TaskContext) -> StageResult:
        try:
            await self._sandbox.check_available()
            await self._assess(context)
        except Exception as exc:
            if (failure := self._failure(exc)) is None:
                raise
            return StageResult(failure=failure)
        return StageResult()

    async def verify(self, context: TaskContext) -> StageResult:
        try:
            await self._sandbox.check_available()
            assessment, asked = await self._assess(context)
        except Exception as exc:
            if (failure := self._failure(exc)) is None:
                raise
            return StageResult(failure=failure)
        return StageResult(
            failure=self._decide(assessment),
            validations=assessment.validations,
            artifacts=self._evidence(assessment, asked),
        )

    async def integrate(self, context: TaskContext) -> StageResult:
        try:
            await self._sandbox.check_available()
            assessment, asked = await self._assess(context)
            if failure := self._decide(assessment):
                return StageResult(failure=failure, validations=assessment.validations)
            await self._runs.complete_verification(
                context.run_id, self._report(assessment, asked), by_task_id=context.task_id
            )
        except Exception as exc:
            if (failure := self._failure(exc)) is None:
                raise
            return StageResult(failure=failure)
        return StageResult()
