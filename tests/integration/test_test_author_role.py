from pathlib import Path

from conftest import load_run, planned, spec_content, start_run, tasks_by_key
from sqlalchemy import select
from test_developer_role import Env, passing, write

from factory.agents.runtime import AgentRuntime
from factory.agents.transcript import TranscriptStore
from factory.artifacts import LocalArtifactStore
from factory.config import LLMSettings
from factory.domain.enums import AttemptStatus, RunStatus, TaskStatus
from factory.llm.fake import FakeProvider, Step, text_response, tool_response
from factory.orchestration.runs import RunService
from factory.orchestration.scheduler import Scheduler
from factory.orchestration.worker import Worker
from factory.persistence.db import SessionFactory
from factory.persistence.models import Attempt, ValidationResult
from factory.roles.handler import RoleHandler
from factory.roles.test_author_role import TestAuthorRole
from factory.sandbox.base import SandboxPolicy, ScriptedSandbox
from factory.workspace.manager import WorkspaceManager

TESTS = ["tests/api/**"]
GOOD = (
    "import pytest\n\n"
    '@pytest.mark.ac("AC-1")\n'
    "def test_creating_returns_201():\n"
    "    assert 201 == 201\n"
)


def make_env(
    sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path, script: list[Step]
) -> Env:
    provider = FakeProvider(script)
    sandbox = ScriptedSandbox(passing)
    workspaces = WorkspaceManager(tmp_path / "ws")
    role = TestAuthorRole(
        sessions,
        AgentRuntime(provider, TranscriptStore(sessions)),
        workspaces,
        sandbox,
        SandboxPolicy(),
        LocalArtifactStore(tmp_path / "artifacts"),
        LLMSettings(_env_file=None),
        None,
    )
    worker = Worker(
        scheduler,
        RoleHandler({"test_author": role}),
        worker_id="t",
        concurrency=1,
        heartbeat_seconds=0.05,
        poll_seconds=0.02,
        stage_timeout_seconds=60,
    )
    return Env(worker, provider, sandbox, workspaces, scheduler, sessions, tmp_path)


async def authored(runs: RunService) -> object:
    return await start_run(
        runs,
        planned("t", role="test_author", owned_paths=TESTS, ac_keys=["AC-1"]),
        spec=spec_content("AC-1"),
    )


async def failure_of(sessions: SessionFactory) -> str:
    async with sessions() as session:
        attempts = list(await session.scalars(select(Attempt).order_by(Attempt.number)))
    return "\n".join(a.failure_detail or "" for a in attempts if a.status == AttemptStatus.FAILED)


async def test_tagged_tests_are_written_checked_and_merged(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    run = await start_run(
        runs,
        planned("t", role="test_author", owned_paths=TESTS, ac_keys=["AC-1"]),
    )
    env = make_env(
        sessions,
        scheduler,
        tmp_path,
        [tool_response(write("tests/api/test_create.py", GOOD)), text_response("covered AC-1")],
    )
    await env.work()

    assert (await tasks_by_key(sessions, run))["t"].status == TaskStatus.COMPLETED
    assert (await load_run(sessions, run)).status == RunStatus.VERIFYING
    assert await env.integrated_files(run) == ["tests/api/test_create.py"]
    async with sessions() as session:
        gates = {v.gate: v.outcome.value for v in await session.scalars(select(ValidationResult))}
    assert gates == {
        "ownership": "passed",
        "secrets": "passed",
        "policy": "passed",
        "syntax": "passed",
        "lint": "passed",
        "test-quality": "passed",
        "ac-tagging": "passed",
    }
    # It is told what it may not look at, and its tools say the same.
    assert "tests/api/**" in env.provider.requests[0].messages[0].text
    assert "run_command" in {t.name for t in env.provider.requests[0].tools}


async def test_the_application_code_is_unreadable_to_the_test_author(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    run = await start_run(
        runs, planned("t", role="test_author", owned_paths=TESTS, ac_keys=["AC-1"])
    )
    # The implementation is already merged on the integration branch.
    workspace = await WorkspaceManager(tmp_path / "ws").prepare(
        run.project_id, run.id, "impl", resume=False
    )
    (workspace.path / "src" / "app").mkdir(parents=True)
    (workspace.path / "src" / "app" / "service.py").write_text("SECRET = 1\n")
    manager = WorkspaceManager(tmp_path / "ws")
    await manager.commit_all(workspace, "impl")
    assert await manager.advance_integration(
        workspace, await manager.rebase_onto_integration(workspace)
    )
    await manager.release(workspace)

    env = make_env(
        sessions,
        scheduler,
        tmp_path,
        [
            tool_response(("read_file", {"path": "src/app/service.py"})),
            tool_response(("search", {"pattern": "SECRET", "glob": "**/*"})),
            tool_response(write("tests/api/test_create.py", GOOD)),
            text_response("done"),
        ],
    )
    await env.work()
    first, second = (
        [b.content for b in r.messages[-1].blocks]  # type: ignore[union-attr]
        for r in env.provider.requests[1:3]
    )
    assert "not available to you" in first[0]
    assert "SECRET" not in first[0]
    assert "service.py" not in second[0]


async def test_a_skipped_test_is_rejected_and_the_retry_is_told_why(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    run = await start_run(
        runs, planned("t", role="test_author", owned_paths=TESTS, ac_keys=["AC-1"])
    )
    skipped = GOOD.replace("def test", '@pytest.mark.skip(reason="later")\ndef test')
    env = make_env(
        sessions,
        scheduler,
        tmp_path,
        [
            tool_response(write("tests/api/test_create.py", skipped)),
            text_response("done"),
            tool_response(write("tests/api/test_create.py", GOOD)),
            text_response("fixed"),
        ],
    )
    await env.work()
    assert "skip" in await failure_of(sessions)
    await env.work()  # the retry
    assert "skip" in env.provider.requests[2].messages[0].text  # the retry is told why
    assert (await tasks_by_key(sessions, run))["t"].status == TaskStatus.COMPLETED


async def test_a_criterion_without_a_tagged_test_is_rejected(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    await start_run(runs, planned("t", role="test_author", owned_paths=TESTS, ac_keys=["AC-1"]))
    untagged = "def test_something():\n    assert True\n"
    env = make_env(
        sessions,
        scheduler,
        tmp_path,
        [tool_response(write("tests/api/test_create.py", untagged)), text_response("done")],
    )
    await env.work()
    assert "AC-1" in await failure_of(sessions)


async def test_tests_citing_an_unknown_criterion_are_rejected(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    await start_run(runs, planned("t", role="test_author", owned_paths=TESTS, ac_keys=["AC-1"]))
    bogus = GOOD.replace('"AC-1"', '"AC-1", "AC-99"')
    env = make_env(
        sessions,
        scheduler,
        tmp_path,
        [tool_response(write("tests/api/test_create.py", bogus)), text_response("done")],
    )
    await env.work()
    assert "AC-99" in await failure_of(sessions)


async def test_a_test_that_asserts_nothing_is_rejected(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    await start_run(runs, planned("t", role="test_author", owned_paths=TESTS, ac_keys=["AC-1"]))
    hollow = GOOD.replace("    assert 201 == 201\n", "    pass\n")
    env = make_env(
        sessions,
        scheduler,
        tmp_path,
        [tool_response(write("tests/api/test_create.py", hollow)), text_response("done")],
    )
    await env.work()
    assert "asserts nothing" in await failure_of(sessions)


async def test_tests_from_other_tasks_are_not_this_tasks_problem(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    """Only the files this task changed are judged: an earlier task's bad test cannot
    block it."""
    run = await start_run(
        runs, planned("t", role="test_author", owned_paths=TESTS, ac_keys=["AC-1"])
    )
    manager = WorkspaceManager(tmp_path / "ws")
    workspace = await manager.prepare(run.project_id, run.id, "old", resume=False)
    (workspace.path / "tests" / "legacy").mkdir(parents=True)
    (workspace.path / "tests" / "legacy" / "test_old.py").write_text("def test_x():\n    pass\n")
    await manager.commit_all(workspace, "old")
    assert await manager.advance_integration(
        workspace, await manager.rebase_onto_integration(workspace)
    )
    await manager.release(workspace)

    env = make_env(
        sessions,
        scheduler,
        tmp_path,
        [tool_response(write("tests/api/test_create.py", GOOD)), text_response("done")],
    )
    await env.work()
    assert (await tasks_by_key(sessions, run))["t"].status == TaskStatus.COMPLETED
