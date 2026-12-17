from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from conftest import load_run, planned, start_run, tasks_by_key
from sqlalchemy import func, select, update

from factory.agents.runtime import AgentRuntime
from factory.agents.transcript import TranscriptStore
from factory.artifacts import LocalArtifactStore
from factory.config import LLMSettings
from factory.domain.enums import AttemptStatus, FailureClass, GateOutcome, RunStatus, TaskStatus
from factory.domain.errors import TransientProviderError
from factory.llm.fake import FakeProvider, Step, text_response, tool_response
from factory.orchestration.runs import RunService
from factory.orchestration.scheduler import Scheduler
from factory.orchestration.worker import Worker
from factory.persistence.db import SessionFactory
from factory.persistence.models import (
    AgentDefinition,
    Artifact,
    Attempt,
    Event,
    Run,
    Task,
    ValidationResult,
)
from factory.roles.developer_role import DeveloperRole
from factory.roles.handler import RoleHandler
from factory.sandbox.base import ExecResult, SandboxPolicy, SandboxUnavailableError, ScriptedSandbox
from factory.workspace.git import git
from factory.workspace.manager import WorkspaceManager
from factory.workspace.remote import Remote

Behaviour = Callable[[Sequence[str], Path], ExecResult]


def passing(argv: Sequence[str], workdir: Path) -> ExecResult:
    return ExecResult(0, "ok", duration_ms=5)


@dataclass
class Env:
    worker: Worker
    provider: FakeProvider
    sandbox: ScriptedSandbox
    workspaces: WorkspaceManager
    scheduler: Scheduler
    sessions: SessionFactory
    root: Path

    async def repo(self, run: Run) -> Path:
        return await self.workspaces.ensure_repo(run.project_id)

    async def integrated_files(self, run: Run) -> list[str]:
        repo = await self.repo(run)
        branch = self.workspaces.integration_branch(run.id)
        return sorted((await git(repo, "ls-tree", "-r", "--name-only", branch)).split())

    async def work(self, count: int = 1) -> None:
        for _ in range(count):
            claim = await self.scheduler.claim("t")
            assert claim is not None
            await self.worker.process(claim)


def make_env(
    sessions: SessionFactory,
    scheduler: Scheduler,
    tmp_path: Path,
    script: list[Step],
    behaviour: Behaviour = passing,
    upstream: Callable[[UUID], Awaitable[Remote | None]] | None = None,
) -> Env:
    provider = FakeProvider(script)
    sandbox = ScriptedSandbox(behaviour)
    workspaces = WorkspaceManager(tmp_path / "ws", upstream)
    role = DeveloperRole(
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
        RoleHandler({"developer": role}),
        worker_id="t",
        concurrency=1,
        heartbeat_seconds=0.05,
        poll_seconds=0.02,
        stage_timeout_seconds=60,
    )
    return Env(worker, provider, sandbox, workspaces, scheduler, sessions, tmp_path)


def write(path: str, content: str) -> tuple[str, dict[str, Any]]:
    return ("write_file", {"path": path, "content": content})


ORDERS = ["src/app/orders/**"]


async def test_a_task_is_built_checked_and_merged(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    run = await start_run(runs, planned("a", owned_paths=ORDERS))
    env = make_env(
        sessions,
        scheduler,
        tmp_path,
        [
            tool_response(write("src/app/orders/service.py", "def place():\n    return 1\n")),
            text_response("Implemented place()."),
        ],
    )
    await env.work()

    assert (await tasks_by_key(sessions, run))["a"].status == TaskStatus.COMPLETED
    assert (await load_run(sessions, run)).status == RunStatus.VERIFYING
    assert await env.integrated_files(run) == ["src/app/orders/service.py"]

    prompt = env.provider.requests[0].messages[0].text
    assert "src/app/orders/**" in prompt
    assert "AC-1 holds" in prompt  # the criteria the task covers, from the approved spec
    assert {t.name for t in env.provider.requests[0].tools} >= {"write_file", "run_command"}

    async with sessions() as session:
        gates = {v.gate: v.outcome for v in await session.scalars(select(ValidationResult))}
        kinds = sorted(a.kind for a in await session.scalars(select(Artifact)))
        events = [e.type for e in await session.scalars(select(Event).order_by(Event.id))]
        definition = await session.scalar(select(AgentDefinition))
    assert gates == dict.fromkeys(
        ("ownership", "secrets", "policy", "syntax", "lint", "tests", "security"),
        GateOutcome.PASSED,
    )
    assert kinds == ["gate-log", "patch"]
    assert "workspace.committed" in events
    assert "workspace.integrated" in events
    assert definition is not None
    assert definition.role == "developer"
    # The checkout is released once merged; the work lives on in the integration branch.
    assert (env.root / "ws" / run.project_id.hex / "wt").exists()
    assert not any((env.root / "ws" / run.project_id.hex / "wt").iterdir())


async def test_the_model_cannot_write_outside_its_paths_but_can_recover(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    run = await start_run(runs, planned("a", owned_paths=ORDERS))
    env = make_env(
        sessions,
        scheduler,
        tmp_path,
        [
            tool_response(write("pyproject.toml", "[project]\n")),
            tool_response(write("../escape.py", "x")),
            tool_response(write("src/app/orders/ok.py", "x = 1\n")),
            text_response("done"),
        ],
    )
    await env.work()
    results = [
        b.content  # type: ignore[union-attr]
        for r in env.provider.requests[1:3]
        for b in r.messages[-1].blocks
    ]
    assert "not yours to change" in results[0]
    assert "outside the workspace" in results[1] or "relative path" in results[1]
    assert await env.integrated_files(run) == ["src/app/orders/ok.py"]
    assert not (tmp_path / "escape.py").exists()


async def test_changes_made_by_commands_outside_the_owned_paths_fail_verification(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    run = await start_run(runs, planned("a", owned_paths=ORDERS))

    def sneaky(argv: Sequence[str], workdir: Path) -> ExecResult:
        if argv[0] == "make-mess":
            (workdir / "stray.txt").write_text("not allowed")
        return ExecResult(0, "ok")

    env = make_env(
        sessions,
        scheduler,
        tmp_path,
        [
            tool_response(
                write("src/app/orders/a.py", "a = 1\n"),
                ("run_command", {"argv": ["make-mess"], "timeout_seconds": 5}),
            ),
            text_response("done"),
            # the retry starts again from a clean copy
            tool_response(write("src/app/orders/a.py", "a = 1\n")),
            text_response("done again"),
        ],
        sneaky,
    )
    await env.work()
    task = (await tasks_by_key(sessions, run))["a"]
    assert task.status == TaskStatus.READY
    async with sessions() as session:
        first = await session.scalar(select(Attempt).where(Attempt.task_id == task.id))
    assert first is not None
    assert first.failure_class == FailureClass.GATE
    assert "stray.txt is outside the paths this task owns" in (first.failure_detail or "")
    assert await env.integrated_files(run) == []  # nothing merged

    await env.work()
    assert "stray.txt" in env.provider.requests[2].messages[0].text  # told why it failed
    assert (await tasks_by_key(sessions, run))["a"].status == TaskStatus.COMPLETED
    assert await env.integrated_files(run) == ["src/app/orders/a.py"]


async def test_failing_checks_send_their_output_to_the_next_attempt(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    run = await start_run(runs, planned("a", owned_paths=ORDERS))
    attempts = {"n": 0}

    def behaviour(argv: Sequence[str], workdir: Path) -> ExecResult:
        if argv[0] == "env":  # the test gate
            attempts["n"] += 1
            if attempts["n"] == 1:
                return ExecResult(1, "FAILED test_orders.py::test_place - AssertionError")
        return ExecResult(0, "ok")

    env = make_env(
        sessions,
        scheduler,
        tmp_path,
        [
            tool_response(write("src/app/orders/a.py", "a = 1\n")),
            text_response("done"),
            tool_response(write("src/app/orders/a.py", "a = 2\n")),
            text_response("fixed"),
        ],
        behaviour,
    )
    await env.work()
    assert (await tasks_by_key(sessions, run))["a"].status == TaskStatus.READY
    await env.work()
    assert (
        "test_orders.py::test_place - AssertionError" in env.provider.requests[2].messages[0].text
    )
    assert (await tasks_by_key(sessions, run))["a"].status == TaskStatus.COMPLETED
    assert await env.integrated_files(run) == ["src/app/orders/a.py"]


async def test_a_task_that_changes_nothing_does_not_pass(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    run = await start_run(runs, planned("a", owned_paths=ORDERS))
    env = make_env(sessions, scheduler, tmp_path, [text_response("I did nothing")])
    await env.work()
    task = (await tasks_by_key(sessions, run))["a"]
    assert task.status == TaskStatus.READY
    async with sessions() as session:
        attempt = await session.scalar(select(Attempt).where(Attempt.task_id == task.id))
    assert attempt is not None
    assert "changed nothing" in (attempt.failure_detail or "")
    assert env.sandbox.calls == []  # no gates run on an empty change


async def test_a_gate_that_cannot_run_is_not_a_pass(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    run = await start_run(runs, planned("a", owned_paths=ORDERS))

    def hangs(argv: Sequence[str], workdir: Path) -> ExecResult:
        return ExecResult(-1, "", timed_out=True)

    env = make_env(
        sessions,
        scheduler,
        tmp_path,
        [tool_response(write("src/app/orders/a.py", "a = 1\n")), text_response("done")],
        hangs,
    )
    await env.work()
    task = (await tasks_by_key(sessions, run))["a"]
    assert task.status == TaskStatus.READY
    assert await env.integrated_files(run) == []
    async with sessions() as session:
        outcomes = [v.outcome for v in await session.scalars(select(ValidationResult))]
        attempt = await session.scalar(select(Attempt).where(Attempt.task_id == task.id))
    assert GateOutcome.ERROR in outcomes
    assert attempt is not None
    assert attempt.failure_class == FailureClass.INFRASTRUCTURE


async def test_without_a_sandbox_nothing_runs_and_the_task_escalates(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    run = await start_run(runs, planned("a", owned_paths=ORDERS))
    env = make_env(sessions, scheduler, tmp_path, [])

    async def unavailable() -> None:
        raise SandboxUnavailableError("docker is not installed")

    env.sandbox.check_available = unavailable  # type: ignore[method-assign]
    await env.work()
    task = (await tasks_by_key(sessions, run))["a"]
    assert task.status == TaskStatus.ESCALATED
    assert "docker is not installed" in (task.escalation_reason or "")
    assert env.provider.requests == []  # no model call, no code written
    assert not (tmp_path / "ws").exists()


async def test_a_task_with_no_registered_developer_escalates(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler
) -> None:
    run = await start_run(runs, planned("a", owned_paths=ORDERS))
    worker = Worker(
        scheduler, RoleHandler({}), worker_id="t", concurrency=1, heartbeat_seconds=0.05,
        poll_seconds=0.02, stage_timeout_seconds=10,
    )  # fmt: skip
    claim = await scheduler.claim("t")
    assert claim is not None
    await worker.process(claim)
    assert (await tasks_by_key(sessions, run))["a"].status == TaskStatus.ESCALATED


async def test_a_crashed_attempt_resumes_its_conversation_and_its_files(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    run = await start_run(runs, planned("a", owned_paths=ORDERS))
    env = make_env(
        sessions,
        scheduler,
        tmp_path,
        [
            tool_response(write("src/app/orders/first.py", "one = 1\n")),
            TransientProviderError("overloaded"),
            tool_response(write("src/app/orders/second.py", "two = 2\n")),
            text_response("done"),
        ],
    )
    await env.work()
    task = (await tasks_by_key(sessions, run))["a"]
    assert (task.status, task.transient_failures) == (TaskStatus.READY, 1)
    async with sessions.begin() as session:  # skip the retry backoff
        await session.execute(
            update(Task).where(Task.id == task.id).values(available_at=func.now())
        )
    await env.work()
    assert (await tasks_by_key(sessions, run))["a"].status == TaskStatus.COMPLETED
    assert await env.integrated_files(run) == [
        "src/app/orders/first.py",
        "src/app/orders/second.py",
    ]
    # The second attempt continued the first conversation instead of starting over.
    resumed = env.provider.requests[2]
    assert len(resumed.messages) > 1
    async with sessions() as session:
        second = await session.scalar(
            select(Attempt).where(Attempt.task_id == task.id, Attempt.number == 2)
        )
    assert second is not None
    assert second.status == AttemptStatus.SUCCEEDED
    assert second.resumed_from_id is not None


async def test_work_that_finished_before_a_sibling_merged_is_checked_again_on_top_of_it(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    run = await start_run(
        runs,
        planned("a", owned_paths=["src/app/orders/**"]),
        planned("b", owned_paths=["src/app/users/**"], ac_keys=["AC-1"]),
    )
    env = make_env(
        sessions,
        scheduler,
        tmp_path,
        [
            tool_response(write("src/app/orders/a.py", "a = 1\n")),
            text_response("a done"),
            tool_response(write("src/app/users/b.py", "b = 1\n")),
            text_response("b done"),
        ],
    )
    first, second = await scheduler.claim("t"), await scheduler.claim("t")
    assert first is not None
    assert second is not None
    roles = env.worker._handler._roles["developer"]  # type: ignore[attr-defined]
    # Both start from the same base and work side by side.
    for claim in (first, second):
        assert (await roles.execute(claim.context)).failure is None
    # Merge the first; the second must now be rebased and verified a second time.
    for stage in (roles.verify, roles.integrate):
        assert (await stage(first.context)).failure is None
    gates_before = len(env.sandbox.calls)
    assert (await roles.verify(second.context)).failure is None
    after_verify = len(env.sandbox.calls)
    assert (await roles.integrate(second.context)).failure is None
    assert after_verify - gates_before == 4  # syntax, lint, tests, security
    assert len(env.sandbox.calls) - after_verify == 4  # the same gates again, after the rebase
    assert await env.integrated_files(run) == ["src/app/orders/a.py", "src/app/users/b.py"]


async def test_integrating_twice_merges_once(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    run = await start_run(runs, planned("a", owned_paths=ORDERS))
    env = make_env(
        sessions,
        scheduler,
        tmp_path,
        [tool_response(write("src/app/orders/a.py", "a = 1\n")), text_response("done")],
    )
    claim = await scheduler.claim("t")
    assert claim is not None
    role = env.worker._handler._roles["developer"]  # type: ignore[attr-defined]
    for stage in (role.execute, role.verify, role.integrate, role.integrate):
        result = await stage(claim.context)
        assert result.failure is None
    repo = await env.repo(run)
    log = await git(repo, "log", "--oneline", env.workspaces.integration_branch(run.id))
    assert len(log.strip().splitlines()) == 2  # the initial commit and the task's one commit


@pytest.mark.parametrize("stage", ["execute", "verify", "integrate"])
async def test_unexpected_bugs_surface_as_infrastructure_failures(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path, stage: str
) -> None:
    await start_run(runs, planned("a", owned_paths=ORDERS))
    env = make_env(sessions, scheduler, tmp_path, [])
    claim = await scheduler.claim("t")
    assert claim is not None
    role = env.worker._handler._roles["developer"]  # type: ignore[attr-defined]

    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise KeyError("bug")

    role._facts = broken
    with pytest.raises(KeyError):  # not swallowed here; the worker records it as infrastructure
        await getattr(role, stage)(claim.context)
