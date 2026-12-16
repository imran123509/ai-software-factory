"""The Code Review agent: reads one task's change and reports findings with evidence.

It only reports. What may block a merge is decided by `domain.review.sort_findings`, and what
happens then by the role that asked for the review.
"""

import json
from dataclasses import dataclass
from typing import Any

from factory.agents.runtime import AgentRuntime, AgentSpec
from factory.config import LLMSettings
from factory.domain.results import TaskContext
from factory.domain.review import ReviewReport
from factory.persistence.db import SessionFactory
from factory.roles.developer_tools import Workbench, developer_tools
from factory.roles.prompts import fence, load_prompt
from factory.roles.registry import register_agent
from factory.sandbox.base import Sandbox, SandboxPolicy
from factory.workspace.manager import Workspace

ROLE = "reviewer"
MAX_DIFF_CHARS = 150_000


@dataclass(frozen=True)
class ReviewInputs:
    context: TaskContext
    architecture: dict[str, Any]
    criteria: list[dict[str, str]]
    changed: list[str]
    diff: str


def agent_spec(
    settings: LLMSettings, *, bench: Workbench | None = None, head_sha: str = ""
) -> AgentSpec:
    return AgentSpec(
        role=ROLE,
        # A saved review is reused only for the exact commit it looked at.
        conversation=f"{ROLE}:{head_sha[:12]}",
        model=settings.model,
        system=load_prompt(ROLE).text,
        effort=settings.effort,
        max_tokens=settings.max_tokens,
        max_turns=settings.max_turns,
        tools=developer_tools(bench, can_run=False, can_write=False) if bench else (),
        output_model=ReviewReport,
        max_attempt_cost_usd=settings.max_attempt_cost_usd,
    )


def build_prompt(inputs: ReviewInputs) -> str:
    task = inputs.context
    description = "\n".join(
        [
            f"key: {task.key}",
            f"kind of work: {task.role}",
            f"title: {task.title}",
            f"description: {task.description}",
            f"files changed: {inputs.changed}",
        ]
    )
    diff = inputs.diff
    if len(diff) > MAX_DIFF_CHARS:
        diff = diff[:MAX_DIFF_CHARS] + "\n[diff cut off here; read the changed files directly]"
    return "\n\n".join(
        [
            fence("task", description),
            fence("criteria", json.dumps(inputs.criteria, ensure_ascii=False, indent=1)),
            fence("architecture", json.dumps(inputs.architecture, ensure_ascii=False)),
            fence("diff", diff),
        ]
    )


class CodeReviewer:
    def __init__(
        self,
        sessions: SessionFactory,
        runtime: AgentRuntime,
        sandbox: Sandbox,
        policy: SandboxPolicy,
        settings: LLMSettings,
    ) -> None:
        self._sessions = sessions
        self._runtime = runtime
        self._sandbox = sandbox
        self._policy = policy
        self._settings = settings

    async def review(
        self,
        inputs: ReviewInputs,
        workspace: Workspace,
        *,
        head_sha: str,
        readable: tuple[str, ...] | None,
    ) -> ReviewReport:
        """`readable` limits what the reviewer can open. A review of the Test Author's work
        goes back to the Test Author, so it must not see what that agent may not."""
        context = inputs.context
        bench = Workbench(
            root=workspace.path,
            owned_paths=(),
            sandbox=self._sandbox,
            policy=self._policy,
            container_prefix=f"factory-{context.attempt_id.hex[:12]}",
            readable_paths=readable,
        )
        spec = agent_spec(self._settings, bench=bench, head_sha=head_sha)
        await register_agent(self._sessions, spec, load_prompt(ROLE).sha256, None)
        result = await self._runtime.run(context, spec, build_prompt(inputs))
        if not isinstance(result.output, ReviewReport):
            raise TypeError("the reviewer returned no structured output")
        return result.output
