"""Sending a verified run to GitHub as a pull request, and learning what a person did with it.

Both are asked for by the operator; no agent can reach them. The factory never merges.
"""

from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import select

from factory.domain.change_policy import change_problems
from factory.domain.enums import TASK_KIND_WORK, RunStatus
from factory.domain.errors import ConfigurationError, ConflictError, NotFoundError
from factory.domain.github import (
    PullReport,
    RepoRef,
    TaskLine,
    parse_repo_url,
    pull_body,
    pull_title,
)
from factory.domain.secrets import scan_patch
from factory.github.client import GitHubClient, PullRequest, WorkflowRun
from factory.orchestration.state import emit, lock_run, set_run_status
from factory.persistence.db import SessionFactory
from factory.persistence.models import (
    Attempt,
    Event,
    Project,
    Requirement,
    Run,
    Task,
    ValidationResult,
)
from factory.workspace.manager import WorkspaceManager
from factory.workspace.remote import Remote, token_environment

PUBLISHED = "pull_request.published"
MERGED = "pull_request.merged"
CLOSED = "pull_request.closed"


def github_remote(project: Project, token: str) -> Remote:
    repo = parse_repo_url(project.repo_url or "")
    return Remote(repo.clone_url, project.default_branch, env=token_environment(token))


def github_upstream(
    sessions: SessionFactory, token: str | None
) -> Callable[[UUID], Awaitable[Remote | None]]:
    """Where a project's work starts from, for `WorkspaceManager`."""

    async def upstream(project_id: UUID) -> Remote | None:
        async with sessions() as session:
            project = await session.get_one(Project, project_id)
        if not project.repo_url:
            return None
        if not token:
            # Building on an empty history instead would produce work that cannot be merged.
            raise ConfigurationError("the project has a repo_url: set FACTORY_GITHUB_TOKEN")
        return github_remote(project, token)

    return upstream


@dataclass(frozen=True)
class Published:
    number: int
    url: str
    draft: bool
    head_sha: str


@dataclass(frozen=True)
class SyncResult:
    run_status: RunStatus
    pull_request: str  # "open", "merged" or "closed"
    url: str
    ci: str  # "none", "pending", "passed" or "failed"


def ci_state(runs: Sequence[WorkflowRun]) -> str:
    """Anything not clearly successful is not reported as passed."""
    if not runs:
        return "none"
    if any(r.status != "completed" for r in runs):
        return "pending"
    good = ("success", "neutral", "skipped")
    return "passed" if all(r.conclusion in good for r in runs) else "failed"


class Publisher:
    def __init__(
        self,
        sessions: SessionFactory,
        workspaces: WorkspaceManager,
        client: GitHubClient,
        token: str,
        *,
        extra_dependencies: Collection[str] = (),
    ) -> None:
        self._sessions = sessions
        self._workspaces = workspaces
        self._client = client
        self._token = token
        self._extra_dependencies = extra_dependencies

    def _remote(self, project: Project) -> Remote:
        return github_remote(project, self._token)

    async def _load(self, run_id: UUID) -> tuple[Run, Project, RepoRef]:
        async with self._sessions() as session:
            run = await session.get(Run, run_id)
            if run is None:
                raise NotFoundError(f"run {run_id} not found")
            project = await session.get_one(Project, run.project_id)
        if not project.repo_url:
            raise ConflictError("the run's project has no repo_url")
        return run, project, parse_repo_url(project.repo_url)

    async def _last_event(self, run_id: UUID, type_: str) -> Event | None:
        async with self._sessions() as session:
            query = select(Event).where(Event.run_id == run_id, Event.type == type_)
            return await session.scalar(query.order_by(Event.id.desc()).limit(1))

    async def _report(self, run: Run, behind: int) -> PullReport:
        verification = await self._last_event(run.id, "verification.completed")
        if verification is None:
            raise ConflictError("the run has no verification report")
        async with self._sessions() as session:
            requirement = await session.get_one(Requirement, run.requirement_id)
            tasks = await session.scalars(
                select(Task)
                .where(Task.run_id == run.id, Task.kind == TASK_KIND_WORK)
                .order_by(Task.priority.desc(), Task.key)
            )
            rows = await session.execute(
                select(Attempt.task_id, ValidationResult.gate, ValidationResult.outcome)
                .join(ValidationResult, ValidationResult.attempt_id == Attempt.id)
                .join(Task, Task.id == Attempt.task_id)
                .where(Task.run_id == run.id)
                .order_by(Attempt.number, ValidationResult.created_at)
            )
            gates: dict[UUID, dict[str, str]] = {}
            for task_id, gate, outcome in rows:
                gates.setdefault(task_id, {})[gate] = outcome.value  # the latest wins
            lines = [TaskLine(t.key, t.title, gates.get(t.id, {})) for t in tasks]
        return PullReport(
            run_id=str(run.id),
            requirement=requirement.body,
            tasks=lines,
            verification=verification.payload,
            spent_usd=run.spent_usd,
            budget_usd=run.budget_usd,
            behind=behind,
        )

    async def publish(self, run_id: UUID) -> Published:
        """Push the run's integration branch and open (or refresh) its pull request. Safe to
        repeat: a run has one branch and at most one open pull request."""
        run, project, repo = await self._load(run_id)
        if run.status != RunStatus.AWAITING_MERGE:
            raise ConflictError(f"only a verified run can be published; run is {run.status}")
        remote = self._remote(project)
        outgoing = await self._workspaces.outgoing(project.id, run.id, remote)
        # The same rules each task passed, applied again to the whole of what is leaving.
        if problems := change_problems(
            outgoing.changed, outgoing.contents.get, self._extra_dependencies
        ):
            raise ConflictError("not published: " + "; ".join(problems[:5]))
        if findings := scan_patch(outgoing.history):
            listed = "; ".join(str(f) for f in findings[:5])
            raise ConflictError(f"not published, the history holds a credential: {listed}")

        report = await self._report(run, outgoing.behind)
        branch = self._workspaces.integration_branch(run.id)
        await self._workspaces.push_integration(project.id, run.id, remote, outgoing.head_sha)
        title, body = pull_title(report), pull_body(report)
        existing = await self._client.find_open_pull(repo, branch)
        pull: PullRequest
        if existing:
            pull = await self._client.update_pull(repo, existing.number, title=title, body=body)
        else:
            pull = await self._client.create_pull(
                repo,
                title=title,
                body=body,
                head=branch,
                base=project.default_branch,
                draft=outgoing.behind > 0,
            )
        await self._record(
            run.id,
            PUBLISHED,
            number=pull.number,
            url=pull.url,
            head_sha=outgoing.head_sha,
            behind=outgoing.behind,
        )
        return Published(pull.number, pull.url, pull.draft, outgoing.head_sha)

    async def _record(self, run_id: UUID, type_: str, **payload: Any) -> None:
        async with self._sessions.begin() as session:
            await lock_run(session, run_id)
            emit(session, run_id, type_, **payload)

    async def sync(self, run_id: UUID) -> SyncResult:
        """Read the pull request and CI. A merge made by a person completes the run."""
        run, _, repo = await self._load(run_id)
        published = await self._last_event(run_id, PUBLISHED)
        if published is None:
            raise ConflictError("the run has not been published")
        pull = await self._client.get_pull(repo, published.payload["number"])
        ci = ci_state(await self._client.workflow_runs(repo, pull.head_sha))
        state = "merged" if pull.merged else pull.state
        status = run.status
        async with self._sessions.begin() as session:
            locked = await lock_run(session, run_id)
            status = locked.status
            if pull.merged and status == RunStatus.AWAITING_MERGE:
                emit(
                    session,
                    run_id,
                    MERGED,
                    number=pull.number,
                    head_sha=pull.head_sha,
                    ci=ci,
                    # Commits added on GitHub after the factory's checks.
                    changed_after_publish=pull.head_sha != published.payload["head_sha"],
                )
                set_run_status(session, locked, RunStatus.COMPLETED)
                status = RunStatus.COMPLETED
            elif state == "closed" and status == RunStatus.AWAITING_MERGE:
                seen = await session.scalar(
                    select(Event.id).where(Event.run_id == run_id, Event.type == CLOSED).limit(1)
                )
                if seen is None:
                    emit(session, run_id, CLOSED, number=pull.number)
        return SyncResult(status, state, pull.url, ci)
