"""The Developer agent: prompt construction, independent of git and the database."""

import json
from dataclasses import dataclass
from typing import Any

from factory.agents.runtime import AgentSpec
from factory.config import LLMSettings
from factory.domain.results import TaskContext
from factory.roles.developer_tools import Workbench, developer_tools
from factory.roles.prompts import fence, load_prompt

ROLE = "developer"


@dataclass(frozen=True)
class DeveloperInputs:
    context: TaskContext
    architecture: dict[str, Any]
    criteria: list[dict[str, str]]
    previous_failure: str | None = None


def agent_spec(
    settings: LLMSettings, *, bench: Workbench | None = None, role: str = ROLE
) -> AgentSpec:
    return AgentSpec(
        role=role,
        model=settings.model,
        system=load_prompt(role).text,
        effort=settings.effort,
        max_tokens=settings.max_tokens,
        max_turns=settings.developer_max_turns,
        tools=developer_tools(bench) if bench else (),
        max_attempt_cost_usd=settings.max_attempt_cost_usd,
    )


def build_prompt(inputs: DeveloperInputs) -> str:
    task = inputs.context
    description = "\n".join(
        [
            f"key: {task.key}",
            f"title: {task.title}",
            f"description: {task.description}",
            f"owned paths (the only files you may change): {list(task.owned_paths)}",
        ]
    )
    parts = [
        fence("task", description),
        fence("criteria", json.dumps(inputs.criteria, ensure_ascii=False, indent=1)),
        fence("architecture", json.dumps(inputs.architecture, ensure_ascii=False)),
    ]
    if inputs.previous_failure:
        parts.append(
            fence("previous_attempt", inputs.previous_failure)
            + "\nThe last attempt at this task was rejected for the reasons above. "
            "You are starting again from a clean copy; fix them."
        )
    return "\n\n".join(parts)
