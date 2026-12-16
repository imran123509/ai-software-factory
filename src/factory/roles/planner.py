"""The Planning agent: prompt construction, independent of the database."""

import json
from dataclasses import dataclass
from typing import Any

from factory.agents.runtime import AgentResult, AgentRuntime, AgentSpec
from factory.config import LLMSettings
from factory.domain.planning import (
    HOT_SPOTS,
    MAX_CRITERIA_PER_TASK,
    MAX_DEPENDENCIES_PER_TASK,
    MAX_PATHS_PER_TASK,
    PlanDraft,
)
from factory.domain.results import TaskContext
from factory.roles.prompts import fence, load_prompt

ROLE = "planner"


@dataclass(frozen=True)
class PlannerInputs:
    specification: dict[str, Any]
    architecture: dict[str, Any]
    reviewer_feedback: str | None = None
    previous_plan: dict[str, Any] | None = None
    previous_failure: str | None = None


def agent_spec(settings: LLMSettings) -> AgentSpec:
    return AgentSpec(
        role=ROLE,
        model=settings.model,
        system=load_prompt(ROLE).text,
        effort=settings.effort,
        max_tokens=settings.max_tokens,
        max_turns=settings.max_turns,
        output_model=PlanDraft,
        max_attempt_cost_usd=settings.max_attempt_cost_usd,
    )


def _shared_files() -> str:
    lines = [f"- resource `{name}`: {', '.join(patterns)}" for name, patterns in HOT_SPOTS.items()]
    limits = (
        f"Limits per task: {MAX_PATHS_PER_TASK} owned paths, {MAX_CRITERIA_PER_TASK} criteria, "
        f"{MAX_DEPENDENCIES_PER_TASK} dependencies."
    )
    return "\n".join(["Shared files and the resource that guards each:", *lines, limits])


def build_prompt(inputs: PlannerInputs) -> str:
    dump = json.dumps
    parts = [
        fence("specification", dump(inputs.specification, ensure_ascii=False, indent=1)),
        fence("architecture", dump(inputs.architecture, ensure_ascii=False)),
        _shared_files(),
    ]
    if inputs.reviewer_feedback:
        parts.append(fence("reviewer_feedback", inputs.reviewer_feedback))
        if inputs.previous_plan is not None:
            parts.append(
                fence("previous_plan", dump(inputs.previous_plan, ensure_ascii=False))
                + "\nRevise it to address the feedback; keep what the reviewer did not object to."
            )
    if inputs.previous_failure:
        parts.append(
            "Your previous attempt was rejected by automatic checks for these reasons. "
            f"Fix them:\n{inputs.previous_failure}"
        )
    return "\n\n".join(parts)


async def plan(
    runtime: AgentRuntime, settings: LLMSettings, context: TaskContext, inputs: PlannerInputs
) -> tuple[PlanDraft, AgentResult]:
    result = await runtime.run(context, agent_spec(settings), build_prompt(inputs))
    if not isinstance(result.output, PlanDraft):
        raise TypeError("the planner returned no structured output")
    return result.output, result
