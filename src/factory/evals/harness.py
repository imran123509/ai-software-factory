"""Runs evaluation cases against a provider. Costs real money with a real provider, so every
run has a hard budget enforced by the same runtime check that protects a production run."""

import json
import tempfile
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol
from uuid import uuid4

from factory.agents.runtime import AgentRuntime
from factory.agents.transcript import InMemoryTranscripts
from factory.config import LLMSettings
from factory.domain.errors import ConfigurationError, FactoryError
from factory.domain.results import TaskContext
from factory.domain.review import ReviewReport, sort_findings
from factory.evals.cases import CASES, Check, EvalCase
from factory.evals.review_cases import REVIEW_CASES, ReviewCase
from factory.llm.provider import LLMProvider
from factory.roles import requirement, reviewer
from factory.roles.developer_tools import Workbench, line_reader
from factory.roles.prompts import load_prompt
from factory.sandbox.base import ExecResult, SandboxPolicy, ScriptedSandbox

# The reviewer has no tool that runs anything; its workbench still needs a sandbox object.
_NO_SANDBOX = ScriptedSandbox(lambda argv, workdir: ExecResult(1, "nothing can run here"))


@dataclass
class CaseReport:
    name: str
    passed: bool
    checks: list[Check] = field(default_factory=list)
    error: str | None = None
    cost_usd: Decimal = Decimal(0)
    turns: int = 0
    output_tokens: int = 0


@dataclass
class EvalReport:
    model: str
    prompt_sha256: str
    budget_usd: Decimal
    spent_usd: Decimal
    cases: list[CaseReport]

    @property
    def passed(self) -> bool:
        return all(c.passed for c in self.cases)

    def to_json_dict(self) -> dict[str, Any]:
        data = asdict(self) | {"passed": self.passed}
        result: dict[str, Any] = json.loads(json.dumps(data, default=str))
        return result


def select_cases(names: list[str] | None) -> list[EvalCase]:
    return _select(CASES, names)


def select_review_cases(names: list[str] | None) -> list[ReviewCase]:
    return _select(REVIEW_CASES, names)


class _Named(Protocol):
    @property
    def name(self) -> str: ...


def _select[CaseT: _Named](cases: Sequence[CaseT], names: list[str] | None) -> list[CaseT]:
    if not names:
        return list(cases)
    known = {c.name: c for c in cases}
    if unknown := sorted(set(names) - known.keys()):
        raise ValueError(f"unknown eval case(s) {unknown}; known: {sorted(known)}")
    return [known[n] for n in names]


async def run_requirement_evals(
    provider: LLMProvider,
    settings: LLMSettings,
    cases: list[EvalCase],
    *,
    budget_usd: Decimal,
) -> EvalReport:
    transcripts = InMemoryTranscripts(budget_usd)
    runtime = AgentRuntime(provider, transcripts)
    reports: list[CaseReport] = []
    for case in cases:
        before = transcripts.spent_usd
        context = TaskContext(
            run_id=uuid4(),
            task_id=uuid4(),
            attempt_id=uuid4(),
            attempt_number=1,
            key=f"eval-{case.name}",
            role=requirement.ROLE,
            title=case.name,
            description="",
        )
        report = CaseReport(case.name, passed=False)
        try:
            analysis, result = await requirement.analyze(
                runtime, settings, context, requirement.RequirementInputs(case.requirement)
            )
            report.checks = case.grade(analysis)
            report.passed = all(c.passed for c in report.checks)
            report.turns, report.output_tokens = result.turns, result.usage.output_tokens
        except ConfigurationError:
            raise  # no credential: nothing was run, so there is no result to report
        except FactoryError as exc:
            # A refusal, a malformed reply or an exhausted budget is a result, not a crash.
            report.error = f"{type(exc).__name__}: {exc}"
        report.cost_usd = transcripts.spent_usd - before
        reports.append(report)
    return EvalReport(
        model=settings.model,
        prompt_sha256=load_prompt(requirement.ROLE).sha256,
        budget_usd=budget_usd,
        spent_usd=transcripts.spent_usd,
        cases=reports,
    )


def _as_diff(files: dict[str, str]) -> str:
    """The files as a change that adds them."""
    parts = []
    for path, text in files.items():
        lines = text.splitlines()
        header = f"diff --git a/{path} b/{path}\n--- /dev/null\n+++ b/{path}"
        parts.append(
            "\n".join([header, f"@@ -0,0 +1,{len(lines)} @@", *(f"+{line}" for line in lines)])
        )
    return "\n".join(parts)


def _materialize(directory: Path, files: dict[str, str]) -> Path:
    root = directory.resolve()
    for path, text in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
    return root


def grade_review(case: ReviewCase, report: ReviewReport, root: Path) -> list[Check]:
    """Judged exactly as production judges it: only findings that would block count."""
    found = sort_findings(report.findings, set(case.files), line_reader(root))
    listed = "; ".join(f"{f.path}:{f.line} {f.title}" for f in found.blocking)
    if case.defect_path is None:
        return [Check("does not block correct code", not found.blocking, listed)]
    caught = any(f.path == case.defect_path and f.line in case.defect_lines for f in found.blocking)
    return [Check("blocks the planted defect", caught, listed or "nothing blocked")]


async def run_review_evals(
    provider: LLMProvider,
    settings: LLMSettings,
    cases: list[ReviewCase],
    *,
    budget_usd: Decimal,
) -> EvalReport:
    transcripts = InMemoryTranscripts(budget_usd)
    runtime = AgentRuntime(provider, transcripts)
    reports: list[CaseReport] = []
    for case in cases:
        before = transcripts.spent_usd
        context = TaskContext(
            run_id=uuid4(),
            task_id=uuid4(),
            attempt_id=uuid4(),
            attempt_number=1,
            key=f"eval-{case.name}",
            role="developer",
            title="Implement the criterion",
            description=case.criterion,
        )
        report = CaseReport(case.name, passed=False)
        with tempfile.TemporaryDirectory() as directory:
            root = _materialize(Path(directory), case.files)
            bench = Workbench(root, (), _NO_SANDBOX, SandboxPolicy(), f"eval-{case.name}")
            inputs = reviewer.ReviewInputs(
                context,
                {},
                [{"key": "AC-1", "text": case.criterion, "verification": "review"}],
                list(case.files),
                _as_diff(case.files),
            )
            try:
                result = await runtime.run(
                    context,
                    reviewer.agent_spec(settings, bench=bench),
                    reviewer.build_prompt(inputs),
                )
                if not isinstance(result.output, ReviewReport):
                    raise TypeError("the reviewer returned no structured output")
                report.checks = grade_review(case, result.output, root)
                report.passed = all(c.passed for c in report.checks)
                report.turns, report.output_tokens = result.turns, result.usage.output_tokens
            except ConfigurationError:
                raise
            except FactoryError as exc:
                report.error = f"{type(exc).__name__}: {exc}"
        report.cost_usd = transcripts.spent_usd - before
        reports.append(report)
    return EvalReport(
        model=settings.model,
        prompt_sha256=load_prompt(reviewer.ROLE).sha256,
        budget_usd=budget_usd,
        spent_usd=transcripts.spent_usd,
        cases=reports,
    )
