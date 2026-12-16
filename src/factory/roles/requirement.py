"""The Requirement agent: prompt construction and analysis, independent of the database."""

import json
from dataclasses import dataclass, field
from typing import Any

from factory.agents.runtime import AgentResult, AgentRuntime, AgentSpec
from factory.config import LLMSettings
from factory.domain.analysis import MAX_QUESTION_ROUNDS, RequirementAnalysis
from factory.domain.results import TaskContext
from factory.roles.prompts import fence, load_prompt

ROLE = "requirement"


@dataclass(frozen=True)
class Answered:
    key: str
    text: str
    answer: str


@dataclass(frozen=True)
class RequirementInputs:
    requirement: str
    answered: list[Answered] = field(default_factory=list)
    # Why the previous specification was rejected, written by the reviewer.
    reviewer_feedback: str | None = None
    previous_spec: dict[str, Any] | None = None
    rounds_used: int = 0
    # Problems the previous attempt's output had, so a retry can fix them.
    previous_failure: str | None = None


def agent_spec(settings: LLMSettings) -> AgentSpec:
    return AgentSpec(
        role=ROLE,
        model=settings.model,
        system=load_prompt(ROLE).text,
        effort=settings.effort,
        max_tokens=settings.max_tokens,
        max_turns=settings.max_turns,
        output_model=RequirementAnalysis,
        max_attempt_cost_usd=settings.max_attempt_cost_usd,
    )


def build_prompt(inputs: RequirementInputs) -> str:
    parts = [fence("requirement", inputs.requirement)]
    if inputs.answered:
        qa = "\n\n".join(f"[{a.key}] {a.text}\nAnswer: {a.answer}" for a in inputs.answered)
        parts.append(fence("answers", qa))
    if inputs.reviewer_feedback:
        parts.append(fence("reviewer_feedback", inputs.reviewer_feedback))
        if inputs.previous_spec is not None:
            parts.append(
                fence("previous_specification", _compact(inputs.previous_spec))
                + "\nRevise it to address the feedback; keep what the reviewer did not object to."
            )
    if inputs.rounds_used >= MAX_QUESTION_ROUNDS:
        parts.append(
            "No more blocking questions may be asked. Mark every open point as non-blocking, "
            "state your assumption for it, and finish the specification."
        )
    if inputs.previous_failure:
        parts.append(
            "Your previous attempt was rejected by automatic checks for these reasons. "
            f"Fix them:\n{inputs.previous_failure}"
        )
    return "\n\n".join(parts)


async def analyze(
    runtime: AgentRuntime, settings: LLMSettings, context: TaskContext, inputs: RequirementInputs
) -> tuple[RequirementAnalysis, AgentResult]:
    result = await runtime.run(context, agent_spec(settings), build_prompt(inputs))
    if not isinstance(result.output, RequirementAnalysis):
        raise TypeError("the requirement agent returned no structured output")
    return result.output, result


def _compact(content: dict[str, Any]) -> str:
    return json.dumps(content, ensure_ascii=False, indent=1)
