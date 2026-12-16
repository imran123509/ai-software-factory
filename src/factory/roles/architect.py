"""The Architect agent: prompt construction and design checks, independent of the database."""

import json
from dataclasses import dataclass
from typing import Any

from factory.agents.runtime import AgentResult, AgentRuntime, AgentSpec
from factory.config import LLMSettings
from factory.domain.design import ArchitectureDraft
from factory.domain.results import TaskContext
from factory.roles.prompts import fence, load_prompt

ROLE = "architect"


@dataclass(frozen=True)
class ArchitectInputs:
    specification: dict[str, Any]
    reviewer_feedback: str | None = None
    previous_design: dict[str, Any] | None = None
    previous_failure: str | None = None


def agent_spec(settings: LLMSettings) -> AgentSpec:
    return AgentSpec(
        role=ROLE,
        model=settings.model,
        system=load_prompt(ROLE).text,
        effort=settings.effort,
        max_tokens=settings.max_tokens,
        max_turns=settings.max_turns,
        output_model=ArchitectureDraft,
        max_attempt_cost_usd=settings.max_attempt_cost_usd,
    )


def requirement_ids(specification: dict[str, Any]) -> tuple[set[str], set[str]]:
    """(every citable id, the must-have ids). Specs written by hand have no requirement
    sections, so their acceptance criteria stand in."""
    sections = specification.get("sections", {})
    functional = sections.get("functional_requirements", [])
    quality = sections.get("quality_requirements", [])
    if functional:
        ids = {r["id"] for r in functional} | {r["id"] for r in quality}
        return ids, {r["id"] for r in functional if r["priority"] == "must"}
    keys = {c["key"] for c in specification["acceptance_criteria"]}
    return keys, keys


def build_prompt(inputs: ArchitectInputs) -> str:
    parts = [fence("specification", json.dumps(inputs.specification, ensure_ascii=False, indent=1))]
    if inputs.reviewer_feedback:
        parts.append(fence("reviewer_feedback", inputs.reviewer_feedback))
        if inputs.previous_design is not None:
            parts.append(
                fence("previous_design", json.dumps(inputs.previous_design, ensure_ascii=False))
                + "\nRevise it to address the feedback; keep what the reviewer did not object to."
            )
    if inputs.previous_failure:
        parts.append(
            "Your previous attempt was rejected by automatic checks for these reasons. "
            f"Fix them:\n{inputs.previous_failure}"
        )
    return "\n\n".join(parts)


async def design(
    runtime: AgentRuntime, settings: LLMSettings, context: TaskContext, inputs: ArchitectInputs
) -> tuple[ArchitectureDraft, AgentResult]:
    result = await runtime.run(context, agent_spec(settings), build_prompt(inputs))
    if not isinstance(result.output, ArchitectureDraft):
        raise TypeError("the architect agent returned no structured output")
    return result.output, result
