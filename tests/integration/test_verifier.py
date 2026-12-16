import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from conftest import load_run, planned, spec_content, start_run, tasks_by_key
from samples import openapi, reply
from sqlalchemy import select

from factory.agents.runtime import AgentRuntime
from factory.agents.transcript import TranscriptStore
from factory.artifacts import LocalArtifactStore
from factory.config import LLMSettings
from factory.domain.compliance import (
    OPENAPI_PREFIX,
    TRACE_PREFIX,
    ComplianceReport,
    Evidence,
    Verdict,
)
from factory.domain.enums import AttemptStatus, FailureClass, GateOutcome, RunStatus, TaskStatus
from factory.domain.results import StageResult
from factory.llm.fake import FakeProvider, Step, tool_response
from factory.orchestration.runs import RunService
from factory.orchestration.scheduler import Scheduler
from factory.orchestration.worker import Worker
from factory.persistence.db import SessionFactory
from factory.persistence.models import Artifact, Attempt, Event, Run, Task, ValidationResult
from factory.roles.handler import RoleHandler
from factory.roles.verifier import VerifierRole
from factory.sandbox.base import ExecResult, SandboxPolicy, ScriptedSandbox
from factory.workspace.manager import WorkspaceManager

SOURCE = "def create():\n    return 1\n"


@dataclass
class World:
    """What the pretend sandbox reports about the code."""

    tests: list[tuple[str, str, list[str]]] = field(
        default_factory=lambda: [("tests/test_api.py::test_create", "passed", ["AC-1"])]
    )
    rerun: dict[str, str] = field(default_factory=dict)
    served_api: dict[str, Any] | None = field(default_factory=openapi)
    pytest_exit: int | None = None
    commands: list[tuple[str, ...]] = field(default_factory=list)

    def behave(self, argv: Sequence[str], workdir: Path) -> ExecResult:
        argv = tuple(argv)
        self.commands.append(argv)
        if "pytest" in argv:
            return self._pytest(argv)
        if any(a.startswith(OPENAPI_PREFIX) or "FACTORY-OPENAPI" in a for a in argv):
            if self.served_api is None:
                return ExecResult(1, "ModuleNotFoundError: No module named 'app'")
            return ExecResult(0, OPENAPI_PREFIX + json.dumps(self.served_api))
        return ExecResult(0, "ok", duration_ms=3)

    def _pytest(self, argv: tuple[str, ...]) -> ExecResult:
        selected = [a for a in argv[argv.index("--tb=short") + 1 :]]
        tests: list[tuple[str, str, list[str]]] = (
            [(t, self.rerun.get(t, "failed"), []) for t in selected]  # a re-run of named tests
            if selected
            else self.tests
        )
        body = {
            "collected": len(tests),
            "tests": [{"id": i, "outcome": o, "acs": a} for i, o, a in tests],
        }
        bad = any(o in ("failed", "error") for _, o, _ in tests)
        code = self.pytest_exit if self.pytest_exit is not None else (1 if bad else 0)
        return ExecResult(code, f"...\n{TRACE_PREFIX}{json.dumps(body)}\n", duration_ms=9)


@dataclass
class Env:
    worker: Worker
    provider: FakeProvider
    world: World
    workspaces: WorkspaceManager
    scheduler: Scheduler
    sessions: SessionFactory
    runs: RunService


def make_env(
    sessions: SessionFactory,
    scheduler: Scheduler,
    runs: RunService,
    tmp_path: Path,
    script: list[Step] | None = None,
    world: World | None = None,
) -> Env:
    world = world or World()
    provider = FakeProvider(script or [])
    workspaces = WorkspaceManager(tmp_path / "ws")
    role = VerifierRole(
        sessions,
        AgentRuntime(provider, TranscriptStore(sessions)),
        runs,
        workspaces,
        ScriptedSandbox(world.behave),
        SandboxPolicy(),
        LocalArtifactStore(tmp_path / "artifacts"),
        LLMSettings(_env_file=None),
    )
    worker = Worker(
        scheduler,
        RoleHandler({"verifier": role}),
        worker_id="t",
        concurrency=1,
        heartbeat_seconds=0.05,
        poll_seconds=0.02,
        stage_timeout_seconds=60,
    )
    return Env(worker, provider, world, workspaces, scheduler, sessions, runs)


def architecture(asgi_app: str = "app.main:app") -> dict[str, Any]:
    return {"title": "Arch", "sections": {"asgi_app": asgi_app, "openapi": openapi()}}


def spec(*criteria: tuple[str, str]) -> dict[str, Any]:
    document = spec_content()
    document["acceptance_criteria"] = [
        {"key": key, "text": f"{key} holds", "verification": how} for key, how in criteria
    ]
    return document


async def built_run(env: Env, *, criteria: Sequence[tuple[str, str]], arch: Any = None) -> Run:
    """A run whose one work task is done and merged, so it is waiting to be verified."""
    run = await start_run(
        env.runs,
        planned("a", owned_paths=["src/app/orders/**"], ac_keys=[key for key, _ in criteria]),
        spec=spec(*criteria),
        architecture=arch or architecture(),
    )
    # Put real code on the integration branch, as a merged developer task would have.
    workspace = await env.workspaces.prepare(run.project_id, run.id, "a", resume=False)
    (workspace.path / "src" / "app").mkdir(parents=True)
    (workspace.path / "src" / "app" / "main.py").write_text(SOURCE)
    await env.workspaces.commit_all(workspace, "a")
    rebase = await env.workspaces.rebase_onto_integration(workspace)
    assert await env.workspaces.advance_integration(workspace, rebase)
    await env.workspaces.release(workspace)

    claim = await env.scheduler.claim("builder")
    assert claim is not None
    for stage in (TaskStatus.RUNNING, TaskStatus.VERIFYING, TaskStatus.INTEGRATING):
        await env.scheduler.finish_stage(claim, stage, StageResult())
    return run


async def verify(env: Env) -> None:
    claim = await env.scheduler.claim("t")
    assert claim is not None
    assert claim.context.role == "verifier"
    await env.worker.process(claim)


async def verifier_task(sessions: SessionFactory, run: Run) -> Task:
    return (await tasks_by_key(sessions, run, "stage"))["verifier-1"]


async def events(sessions: SessionFactory, kind: str) -> list[Event]:
    async with sessions() as session:
        return list(await session.scalars(select(Event).where(Event.type == kind)))


def verdict(key: str, kind: str = "met", *, line: int = 2, quote: str = "return 1") -> Verdict:
    evidence = [Evidence(path="src/app/main.py", line=line, quote=quote)] if kind == "met" else []
    return Verdict(key=key, verdict=kind, reasoning="read it", evidence=evidence)  # type: ignore[arg-type]


def report(*verdicts: Verdict, conflicts: Sequence[str] = ()) -> Any:
    return reply(ComplianceReport(verdicts=list(verdicts), spec_conflicts=list(conflicts)))


async def test_facts_decide_what_they_can_and_only_the_rest_goes_to_the_agent(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    env = make_env(
        sessions,
        scheduler,
        runs,
        tmp_path,
        [tool_response(("read_file", {"path": "src/app/main.py"})), report(verdict("AC-2"))],
    )
    run = await built_run(env, criteria=[("AC-1", "test"), ("AC-2", "review")])
    await verify(env)

    assert (await load_run(sessions, run)).status == RunStatus.AWAITING_MERGE
    assert (await verifier_task(sessions, run)).status == TaskStatus.COMPLETED

    prompt = env.provider.requests[0].messages[0].text
    assert "AC-2" in prompt
    assert '"key": "AC-1"' not in prompt  # decided by the test run, not by the agent
    # The reviewer can look but not change or run anything.
    names = {t.name for t in env.provider.requests[0].tools}
    assert names == {"read_file", "list_files", "search"}

    [done] = await events(sessions, "verification.completed")
    criteria = done.payload["criteria"]
    assert [c["key"] for c in criteria["verified"]] == ["AC-1", "AC-2"]
    assert criteria["verified"][0]["basis"] == "tests"
    assert criteria["verified"][1]["basis"] == "agent"
    assert done.payload["contract_checked"] is True
    assert done.payload["tests_collected"] == 1

    async with sessions() as session:
        gates = {v.gate: v.outcome for v in await session.scalars(select(ValidationResult))}
        kinds = sorted(a.kind for a in await session.scalars(select(Artifact)))
    assert gates == {
        "syntax": GateOutcome.PASSED,
        "lint": GateOutcome.PASSED,
        "tests": GateOutcome.PASSED,
        "contract": GateOutcome.PASSED,
    }
    assert kinds == ["gate-log", "verification-report"]


async def test_no_model_call_is_made_when_programs_decide_everything(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    env = make_env(sessions, scheduler, runs, tmp_path)
    run = await built_run(env, criteria=[("AC-1", "test"), ("AC-9", "contract")])
    await verify(env)
    assert (await load_run(sessions, run)).status == RunStatus.AWAITING_MERGE
    assert env.provider.requests == []
    [done] = await events(sessions, "verification.completed")
    assert done.payload["criteria_put_to_agent"] == 0
    assert {c["basis"] for c in done.payload["criteria"]["verified"]} == {"tests", "contract"}


async def test_the_verification_checkout_is_removed_and_the_tests_ran_traced(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    env = make_env(sessions, scheduler, runs, tmp_path)
    run = await built_run(env, criteria=[("AC-1", "test")])
    await verify(env)
    traced = [c for c in env.world.commands if "pytest" in c]
    assert traced
    assert "factory_trace" in traced[0]
    assert "PYTHONPATH=src:." in traced[0]
    leftovers = list((tmp_path / "ws" / run.project_id.hex / "wt").iterdir())
    assert leftovers == []


async def escalated(env: Env, run: Run) -> str:
    """The verifier gets one attempt: a failed verification waits for a person."""
    task = await verifier_task(env.sessions, run)
    assert task.status == TaskStatus.ESCALATED
    assert (await load_run(env.sessions, run)).status == RunStatus.VERIFYING
    assert await events(env.sessions, "verification.completed") == []
    async with env.sessions() as session:
        attempt = await session.scalar(select(Attempt).where(Attempt.task_id == task.id))
    assert attempt is not None
    assert attempt.status == AttemptStatus.FAILED
    return f"{attempt.failure_class}\n{attempt.failure_detail}"


async def test_zero_tests_collected_is_a_failure(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    env = make_env(sessions, scheduler, runs, tmp_path, world=World(tests=[], pytest_exit=5))
    run = await built_run(env, criteria=[("AC-1", "test")])
    await verify(env)
    assert "zero tests" in await escalated(env, run)


async def test_a_criterion_with_no_tagged_test_fails(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    world = World(tests=[("tests/test_api.py::test_other", "passed", ["AC-7"])])
    env = make_env(sessions, scheduler, runs, tmp_path, world=world)
    run = await built_run(env, criteria=[("AC-1", "test")])
    await verify(env)
    assert "AC-1 is not satisfied" in await escalated(env, run)


async def test_a_skipped_tagged_test_does_not_count(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    world = World(tests=[("tests/test_api.py::test_create", "skipped", ["AC-1"])])
    env = make_env(sessions, scheduler, runs, tmp_path, world=world)
    run = await built_run(env, criteria=[("AC-1", "test")])
    await verify(env)
    assert "skipped" in await escalated(env, run)


async def test_a_test_that_fails_then_passes_is_reported_as_flaky(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    node = "tests/test_api.py::test_create"
    world = World(tests=[(node, "failed", ["AC-1"])], rerun={node: "passed"})
    env = make_env(sessions, scheduler, runs, tmp_path, world=world)
    run = await built_run(env, criteria=[("AC-1", "test")])
    await verify(env)
    assert "flaky" in await escalated(env, run)


async def test_an_api_that_drifted_from_the_approved_contract_fails(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    drifted = openapi()
    del drifted["paths"]["/notifications"]
    env = make_env(sessions, scheduler, runs, tmp_path, world=World(served_api=drifted))
    run = await built_run(env, criteria=[("AC-1", "test")])
    await verify(env)
    assert "POST /notifications" in await escalated(env, run)


async def test_an_app_that_cannot_be_imported_fails_the_contract_check(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    env = make_env(sessions, scheduler, runs, tmp_path, world=World(served_api=None))
    run = await built_run(env, criteria=[("AC-1", "test")])
    await verify(env)
    assert "could not be imported" in await escalated(env, run)


async def test_without_an_application_target_contract_criteria_go_to_the_agent(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    env = make_env(sessions, scheduler, runs, tmp_path, [report(verdict("AC-9"))])
    run = await built_run(
        env, criteria=[("AC-1", "test"), ("AC-9", "contract")], arch=architecture("")
    )
    await verify(env)
    assert (await load_run(sessions, run)).status == RunStatus.AWAITING_MERGE
    assert not any("FACTORY-OPENAPI" in " ".join(c) for c in env.world.commands)
    [done] = await events(sessions, "verification.completed")
    assert done.payload["contract_checked"] is False
    assert done.payload["criteria_put_to_agent"] == 1


async def test_a_met_verdict_without_real_evidence_is_not_a_pass(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    lie = verdict("AC-2", quote="this line does not exist")
    env = make_env(sessions, scheduler, runs, tmp_path, [report(lie)])
    run = await built_run(env, criteria=[("AC-1", "test"), ("AC-2", "review")])
    await verify(env)

    # Not verified does not block the merge decision, but it is recorded loudly for the human.
    assert (await load_run(sessions, run)).status == RunStatus.AWAITING_MERGE
    [done] = await events(sessions, "verification.completed")
    unverified = done.payload["criteria"]["not_verified"]
    assert [c["key"] for c in unverified] == ["AC-2"]
    assert "evidence" in unverified[0]["detail"] or "quote" in unverified[0]["detail"]
    assert [c["key"] for c in done.payload["criteria"]["verified"]] == ["AC-1"]


async def test_an_agent_verdict_of_not_met_fails_verification(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    env = make_env(sessions, scheduler, runs, tmp_path, [report(verdict("AC-2", "not_met"))])
    run = await built_run(env, criteria=[("AC-1", "test"), ("AC-2", "review")])
    await verify(env)
    assert "AC-2 is not satisfied" in await escalated(env, run)


async def test_a_conflict_between_spec_and_code_is_escalated_as_such(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    conflicts = ["AC-2 needs a field the table does not have"]
    env = make_env(
        sessions, scheduler, runs, tmp_path, [report(verdict("AC-2"), conflicts=conflicts)]
    )
    run = await built_run(env, criteria=[("AC-1", "test"), ("AC-2", "review")])
    await verify(env)
    detail = await escalated(env, run)
    assert FailureClass.SPEC_CONFLICT in detail
    assert "needs a field the table does not have" in detail


async def test_completing_verification_twice_is_harmless_and_never_resurrects_a_cancelled_stage(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    env = make_env(sessions, scheduler, runs, tmp_path)
    run = await built_run(env, criteria=[("AC-1", "test")])
    task = await verifier_task(sessions, run)

    await runs.complete_verification(run.id, {"criteria": {}}, by_task_id=task.id)
    await runs.complete_verification(run.id, {"criteria": {}}, by_task_id=task.id)
    assert len(await events(sessions, "verification.completed")) == 1
    assert (await load_run(sessions, run)).status == RunStatus.AWAITING_MERGE


@pytest.mark.parametrize("status", [TaskStatus.CANCELLED, TaskStatus.ESCALATED])
async def test_a_stage_that_was_stopped_cannot_complete_verification(
    status: TaskStatus,
    runs: RunService,
    sessions: SessionFactory,
    scheduler: Scheduler,
    tmp_path: Path,
) -> None:
    env = make_env(sessions, scheduler, runs, tmp_path)
    run = await built_run(env, criteria=[("AC-1", "test")])
    task = await verifier_task(sessions, run)
    async with sessions.begin() as session:
        (await session.get_one(Task, task.id)).status = status

    await runs.complete_verification(run.id, {}, by_task_id=task.id)
    assert (await load_run(sessions, run)).status == RunStatus.VERIFYING


async def test_verification_is_queued_once_and_only_runs_while_the_run_is_verifying(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    env = make_env(sessions, scheduler, runs, tmp_path)
    run = await built_run(env, criteria=[("AC-1", "test")])
    stages = await tasks_by_key(sessions, run, "stage")
    assert [k for k in stages if k.startswith("verifier")] == ["verifier-1"]
    assert stages["verifier-1"].max_attempts == 1
    assert stages["verifier-1"].status == TaskStatus.READY

    # Not claimable unless the run is verifying.
    async with sessions.begin() as session:
        (await session.get_one(Run, run.id)).status = RunStatus.PAUSED
    assert await scheduler.claim("w") is None
