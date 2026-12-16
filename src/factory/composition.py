"""Wiring the agents to their dependencies. The worker command and the end-to-end test build
the same thing here; they differ only in the model provider and the sandbox they pass in."""

from factory.agents.runtime import AgentRuntime
from factory.agents.transcript import TranscriptStore
from factory.artifacts import LocalArtifactStore
from factory.config import LLMSettings, SandboxSettings, Settings
from factory.llm.provider import LLMProvider
from factory.orchestration.publishing import github_upstream
from factory.orchestration.runs import RunService
from factory.persistence.db import SessionFactory
from factory.roles.developer_role import DeveloperRole
from factory.roles.handler import (
    ArchitectRole,
    PlannerRole,
    RequirementRole,
    RoleHandler,
    StageRole,
)
from factory.roles.reviewer import CodeReviewer
from factory.roles.test_author_role import TestAuthorRole
from factory.roles.verifier import VerifierRole
from factory.sandbox.base import Sandbox, SandboxPolicy
from factory.workspace.manager import WorkspaceManager


def sandbox_policy(box: SandboxSettings) -> SandboxPolicy:
    return SandboxPolicy(
        image=box.image,
        cpus=box.cpus,
        memory_mb=box.memory_mb,
        pids=box.pids,
        default_timeout_seconds=box.default_timeout_seconds,
        max_timeout_seconds=box.max_timeout_seconds,
        max_output_bytes=box.max_output_bytes,
        workspace_mb=box.workspace_mb,
        file_mb=box.file_mb,
        runtime=box.runtime,
        extra_dependencies=box.allowed_dependencies,
    )


def build_handler(
    sessions: SessionFactory,
    settings: Settings,
    llm: LLMSettings,
    provider: LLMProvider,
    sandbox: Sandbox | None,
    policy: SandboxPolicy,
    github_token: str | None = None,
    workspaces: WorkspaceManager | None = None,
) -> RoleHandler:
    """Without a sandbox only the planning agents are registered: no agent may write or run
    code, and tasks that need one are escalated."""
    runtime = AgentRuntime(provider, TranscriptStore(sessions))
    runs = RunService(sessions)
    roles: dict[str, StageRole] = {
        "requirement": RequirementRole(sessions, runtime, runs, llm),
        "architect": ArchitectRole(sessions, runtime, runs, llm),
        "planner": PlannerRole(sessions, runtime, runs, llm),
    }
    if sandbox is not None:
        workspaces = workspaces or WorkspaceManager(
            settings.workspace_dir, github_upstream(sessions, github_token)
        )
        artifacts = LocalArtifactStore(settings.artifact_dir)
        reviewer = CodeReviewer(sessions, runtime, sandbox, policy, llm)
        for author in (DeveloperRole, TestAuthorRole):
            roles[author.role_name] = author(
                sessions, runtime, workspaces, sandbox, policy, artifacts, llm, reviewer
            )
        roles["verifier"] = VerifierRole(
            sessions, runtime, runs, workspaces, sandbox, policy, artifacts, llm
        )
    return RoleHandler(roles)
