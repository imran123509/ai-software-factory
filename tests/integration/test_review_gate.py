from collections.abc import Sequence
from pathlib import Path
from typing import Any

from conftest import load_run, planned, start_run, tasks_by_key
from sqlalchemy import select
from test_developer_role import Env, passing, write

from factory.agents.runtime import AgentRuntime
from factory.agents.transcript import TranscriptStore
from factory.artifacts import LocalArtifactStore
from factory.config import LLMSettings
from factory.domain.enums import GateOutcome, RunStatus, TaskStatus
from factory.domain.review import Finding, ReviewReport
from factory.llm.fake import FakeProvider, Step, text_response, tool_response
from factory.orchestration.runs import RunService
from factory.orchestration.scheduler import Scheduler
from factory.orchestration.worker import Worker
from factory.persistence.db import SessionFactory
from factory.persistence.models import (
    Artifact,
    Attempt,
    Event,
    LLMCall,
    Run,
    Task,
    ValidationResult,
)
from factory.roles.developer_role import DeveloperRole
from factory.roles.handler import RoleHandler
from factory.roles.reviewer import CodeReviewer
from factory.roles.test_author_role import TestAuthorRole
from factory.sandbox.base import ExecResult, SandboxPolicy, ScriptedSandbox
from factory.workspace.manager import WorkspaceManager

ORDERS = ["src/app/orders/**"]
CODE = "def total(items):\n    return sum(items[1:])\n"
FIXED = "def total(items):\n    return sum(items)\n"
PATH = "src/app/orders/total.py"


def make_env(
    sessions: SessionFactory,
    scheduler: Scheduler,
    tmp_path: Path,
    script: list[Step],
    behaviour: Any = passing,
    role_class: type[DeveloperRole] = DeveloperRole,
) -> tuple[Env, DeveloperRole]:
    provider = FakeProvider(script)
    sandbox = ScriptedSandbox(behaviour)
    workspaces = WorkspaceManager(tmp_path / "ws")
    runtime = AgentRuntime(provider, TranscriptStore(sessions))
    settings = LLMSettings(_env_file=None)
    role = role_class(
        sessions,
        runtime,
        workspaces,
        sandbox,
        SandboxPolicy(),
        LocalArtifactStore(tmp_path / "artifacts"),
        settings,
        CodeReviewer(sessions, runtime, sandbox, SandboxPolicy(), settings),
    )
    worker = Worker(
        scheduler,
        RoleHandler({role.role_name: role}),
        worker_id="t",
        concurrency=1,
        heartbeat_seconds=0.05,
        poll_seconds=0.02,
        stage_timeout_seconds=60,
    )
    return Env(worker, provider, sandbox, workspaces, scheduler, sessions, tmp_path), role


def build(content: str, path: str = PATH) -> list[Step]:
    return [tool_response(write(path, content)), text_response("done")]


def review(*findings: Finding) -> Step:
    return text_response(ReviewReport(findings=list(findings), summary="read it").model_dump_json())


def bug(**changes: Any) -> Finding:
    base = Finding(
        severity="high",
        category="correctness",
        path=PATH,
        line=2,
        quote="return sum(items[1:])",
        title="first item dropped",
        explanation="The slice skips the first item.",
        suggestion="Sum all items.",
    )
    return base.model_copy(update=changes)


async def events(sessions: SessionFactory, kind: str) -> list[dict[str, Any]]:
    async with sessions() as session:
        found = await session.scalars(select(Event).where(Event.type == kind).order_by(Event.id))
        return [e.payload for e in found]


async def gates(sessions: SessionFactory) -> list[tuple[str, GateOutcome]]:
    async with sessions() as session:
        return [(v.gate, v.outcome) for v in await session.scalars(select(ValidationResult))]


async def test_a_clean_review_lets_the_work_merge(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    run = await start_run(runs, planned("a", owned_paths=ORDERS))
    env, _ = make_env(sessions, scheduler, tmp_path, [*build(FIXED), review()])
    await env.work()

    assert (await tasks_by_key(sessions, run))["a"].status == TaskStatus.COMPLETED
    assert await env.integrated_files(run) == [PATH]
    assert ("review", GateOutcome.PASSED) in await gates(sessions)
    request = env.provider.requests[2]
    assert "+    return sum(items)" in request.messages[0].text  # it reviews the diff
    assert {t.name for t in request.tools} == {"read_file", "list_files", "search"}
    async with sessions() as session:
        calls = [
            c.agent for c in await session.scalars(select(LLMCall).order_by(LLMCall.created_at))
        ]
        kinds = sorted(a.kind for a in await session.scalars(select(Artifact)))
    assert calls[:2] == ["developer", "developer"]
    assert calls[2].startswith("reviewer:")  # its own conversation, not the developer's
    assert kinds == ["gate-log", "patch", "review-report"]


async def test_a_blocking_finding_sends_the_task_back_with_the_reason(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    run = await start_run(runs, planned("a", owned_paths=ORDERS))
    env, _ = make_env(
        sessions,
        scheduler,
        tmp_path,
        [*build(CODE), review(bug()), *build(FIXED), review()],
    )
    await env.work()
    task = (await tasks_by_key(sessions, run))["a"]
    assert task.status == TaskStatus.READY
    assert ("review", GateOutcome.FAILED) in await gates(sessions)

    await env.work()
    retry_prompt = env.provider.requests[3].messages[0].text
    assert "first item dropped" in retry_prompt
    assert "round 1 of 2" in retry_prompt
    assert (await tasks_by_key(sessions, run))["a"].status == TaskStatus.COMPLETED


async def test_after_two_rejected_rounds_a_person_decides(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    run = await start_run(runs, planned("a", owned_paths=ORDERS))
    env, _ = make_env(
        sessions,
        scheduler,
        tmp_path,
        [*build(CODE), review(bug()), *build(CODE), review(bug(title="still dropped"))],
    )
    await env.work(2)

    async with sessions() as session:
        task = await session.scalar(select(Task).where(Task.run_id == run.id, Task.key == "a"))
    assert task is not None
    assert task.status == TaskStatus.ESCALATED
    assert task.max_attempts == 3  # stopped by the review limit, not by running out
    assert "still dropped" in (task.escalation_reason or "")
    assert (await load_run(sessions, run)).status == RunStatus.PAUSED
    assert await env.integrated_files(run) == []


async def test_a_high_finding_without_real_evidence_does_not_block_but_reaches_the_human(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    run = await start_run(runs, planned("a", owned_paths=ORDERS))
    invented = bug(quote="eval(user_input)", title="imagined")
    nit = bug(severity="low", title="naming")
    env, _ = make_env(sessions, scheduler, tmp_path, [*build(FIXED), review(invented, nit)])
    await env.work()

    assert (await tasks_by_key(sessions, run))["a"].status == TaskStatus.COMPLETED
    [done] = await events(sessions, "review.completed")
    assert done["blocking"] == []
    assert [f["title"] for f in done["advisory"]] == ["imagined", "naming"]

    stage = (await tasks_by_key(sessions, run, "stage"))["verifier-1"]
    await runs.complete_verification(run.id, {}, by_task_id=stage.id)
    [verified] = await events(sessions, "verification.completed")
    assert [f["title"] for f in verified["review_findings"]] == ["imagined", "naming"]


async def test_a_credential_in_the_change_is_stopped_before_anything_else_sees_it(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    run = await start_run(runs, planned("a", owned_paths=ORDERS))
    leaked = 'PASSWORD = "s3cr3t-pa55word"\n'
    env, _ = make_env(sessions, scheduler, tmp_path, build(leaked))
    await env.work()

    assert await gates(sessions) == [
        ("ownership", GateOutcome.PASSED),
        ("secrets", GateOutcome.FAILED),
    ]
    assert env.sandbox.calls == []  # no gate ran on it
    assert len(env.provider.requests) == 2  # and no reviewer was sent it
    assert await env.integrated_files(run) == []
    async with sessions() as session:
        assert list(await session.scalars(select(Artifact))) == []  # nor is the patch kept
        attempt = await session.scalar(select(Attempt))
    assert attempt is not None
    assert "src/app/orders/total.py:1" in (attempt.failure_detail or "")
    assert "s3cr3t" not in (attempt.failure_detail or "")


async def test_work_that_fails_a_free_gate_is_never_reviewed(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    await start_run(runs, planned("a", owned_paths=ORDERS))

    def insecure(argv: Sequence[str], workdir: Path) -> ExecResult:
        return ExecResult(1 if "--isolated" in argv else 0, "S608 possible SQL injection")

    env, _ = make_env(sessions, scheduler, tmp_path, build(FIXED), insecure)
    await env.work()
    assert ("security", GateOutcome.FAILED) in await gates(sessions)
    assert len(env.provider.requests) == 2


async def test_verifying_again_does_not_pay_for_the_review_again(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    await start_run(runs, planned("a", owned_paths=ORDERS))
    env, role = make_env(sessions, scheduler, tmp_path, [*build(FIXED), review()])
    claim = await scheduler.claim("t")
    assert claim is not None
    assert (await role.execute(claim.context)).failure is None
    assert (await role.verify(claim.context)).failure is None
    assert (await role.verify(claim.context)).failure is None
    assert len(env.provider.requests) == 3


async def test_the_review_of_a_test_author_cannot_show_it_the_implementation(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    await start_run(
        runs,
        planned("t", role="test_author", owned_paths=["tests/api/**"], ac_keys=["AC-1"]),
    )
    test = 'import pytest\n\n\n@pytest.mark.ac("AC-1")\ndef test_a():\n    assert 1 == 1\n'
    env, _ = make_env(
        sessions,
        scheduler,
        tmp_path,
        [
            *build(test, "tests/api/test_a.py"),
            tool_response(("read_file", {"path": "src/app/orders/total.py"})),
            review(),
        ],
        role_class=TestAuthorRole,
    )
    await env.work()
    [result] = env.provider.requests[3].messages[-1].blocks
    assert "not available to you" in result.content  # type: ignore[union-attr]


async def test_a_saved_review_is_not_reused_for_a_different_commit(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    await start_run(runs, planned("a", owned_paths=ORDERS))
    env, role = make_env(sessions, scheduler, tmp_path, [*build(FIXED), review(), review(bug())])
    claim = await scheduler.claim("t")
    assert claim is not None
    assert (await role.execute(claim.context)).failure is None
    assert (await role.verify(claim.context)).failure is None

    # The work changes after it was reviewed (a crash and a resume could do this).
    workspace = await env.workspaces.prepare(
        (await run_of(sessions, claim.context.run_id)).project_id,
        claim.context.run_id,
        "a",
        resume=True,
    )
    (workspace.path / PATH).write_text(CODE, newline="\n")
    result = await role.verify(claim.context)
    assert len(env.provider.requests) == 4  # reviewed again
    assert result.failure is not None


async def run_of(sessions: SessionFactory, run_id: Any) -> Run:
    async with sessions() as session:
        return await session.get_one(Run, run_id)
