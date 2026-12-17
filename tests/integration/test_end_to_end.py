"""The notification system, from requirement to merged pull request, through the same wiring
the worker uses.

The model is scripted and GitHub is a stand-in, so this says nothing about how well agents
build software. It does prove the workflow holds together and that the gates work on a real
project: here they really run pytest, ruff and the contract comparison.

Where Docker and the sandbox image exist, the same run also uses real containers.

Running them on this machine is safe only because every line of the "generated" project is a
file in this repository. `HostSandbox` must never exist outside the tests.
"""

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from conftest import load_run
from sqlalchemy import select
from test_publishing import FakeGitHub, LocalPublisher, Origin, sh

from factory.api.app import create_app
from factory.composition import build_handler
from factory.config import LLMSettings, Settings
from factory.domain.analysis import (
    CriterionDraft,
    FunctionalRequirement,
    Priority,
    Question,
    RequirementAnalysis,
)
from factory.domain.compliance import ComplianceReport, Evidence, Verdict
from factory.domain.design import ArchitectureDraft, Column, ColumnType, Module, Table
from factory.domain.enums import RunStatus, VerificationMethod
from factory.domain.llm import LLMRequest, LLMResponse, ToolResultBlock
from factory.domain.planning import PlanDraft, TaskDraft
from factory.domain.review import Finding, ReviewReport
from factory.github.client import GitHubClient
from factory.llm.fake import text_response, tool_response
from factory.orchestration.report import build_report, render_report
from factory.orchestration.scheduler import Scheduler
from factory.orchestration.worker import Worker
from factory.persistence.db import SessionFactory
from factory.persistence.models import Event, Project, Run
from factory.roles.prompts import load_prompt
from factory.sandbox.base import ExecResult, SandboxPolicy
from factory.sandbox.docker import DockerSandbox
from factory.workspace.manager import WorkspaceManager

ROOT = Path(__file__).parents[2]
FIXTURE = ROOT / "tests" / "notification_app"
SERVICE = "src/app/notifications/service.py"
TOKEN = "t" * 40


def source(name: str) -> str:
    return (FIXTURE / f"{name}.txt").read_text(encoding="utf-8")


class HostSandbox:
    """Runs the gate commands on this machine. Only for code committed to this repository."""

    async def check_available(self) -> None:
        return None

    async def run(
        self, argv: Sequence[str], *, workdir: Path, timeout_seconds: float, name: str
    ) -> ExecResult:
        command = list(argv)
        paths: list[str] = []
        if command[0] == "env":
            command.pop(0)
            while "=" in command[0]:
                key, value = command.pop(0).split("=", 1)
                assert key == "PYTHONPATH"
                paths = [str(workdir / part) for part in value.split(":")]
        tools = Path(sys.executable).parent
        program = {"python": sys.executable, "ruff": str(tools / "ruff")}[command[0]]
        env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "TEMP", "TMP") if k in os.environ}
        env["PYTHONPATH"] = os.pathsep.join([*paths, str(ROOT / "docker" / "sandbox")])
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        done = subprocess.run(  # noqa: ASYNC221 - nothing else is running
            [program, *command[1:]],
            cwd=workdir,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
        return ExecResult(done.returncode, done.stdout + done.stderr)


# -- the scripted model ----------------------------------------------------------------------


def analysis(*, ask: bool) -> RequirementAnalysis:
    texts = {
        "AC-1": ("A posted notification is accepted and published", VerificationMethod.TEST),
        "AC-2": ("A repeated idempotency key sends once", VerificationMethod.TEST),
        "AC-3": ("Publishing is tried at most three times", VerificationMethod.TEST),
        "AC-4": ("GET /health answers 200", VerificationMethod.TEST),
        "AC-5": ("The API matches the approved contract", VerificationMethod.CONTRACT),
        "AC-6": ("Messages go to a Kafka topic", VerificationMethod.REVIEW),
    }
    return RequirementAnalysis(
        title="Notification service",
        summary="Create, deduplicate and publish notifications.",
        functional_requirements=[
            FunctionalRequirement(id="FR-1", text="Manage notifications", priority=Priority.MUST)
        ],
        quality_requirements=[],
        business_rules=[],
        error_handling=["An unknown notification is 404"],
        security=[],
        assumptions=[],
        out_of_scope=[],
        acceptance_criteria=[
            CriterionDraft(key=k, text=t, verification=v, covers=["FR-1"])
            for k, (t, v) in texts.items()
        ],
        questions=[
            Question(
                key="Q-1",
                text="How many attempts?",
                why_it_matters="It bounds retries.",
                blocking=True,
                assumed_default="3",
            )
        ]
        if ask
        else [],
    )


def approved_api() -> dict[str, Any]:
    def op(operation_id: str, *codes: str, **extra: Any) -> dict[str, Any]:
        responses = {code: {"description": "x"} for code in codes}
        return {"operationId": operation_id, "responses": responses, **extra}

    def parameter(name: str, where: str) -> dict[str, Any]:
        return {"name": name, "in": where, "required": True, "schema": {"type": "string"}}

    body = {"content": {"application/json": {"schema": {"type": "object"}}}}
    refs = {"x-requirements": ["FR-1"]}
    return {
        "openapi": "3.1.0",
        "info": {"title": "Notifications", "version": "1"},
        "paths": {
            "/notifications": {
                "post": op(
                    "createNotification",
                    "201",
                    requestBody=body,
                    parameters=[parameter("Idempotency-Key", "header")],
                    **refs,
                )
            },
            "/notifications/{notification_id}": {
                "get": op(
                    "readNotification",
                    "200",
                    "404",
                    parameters=[parameter("notification_id", "path")],
                    **refs,
                )
            },
            "/health": {"get": op("health", "200")},
            "/metrics": {"get": op("metrics", "200")},
        },
    }


def architecture() -> ArchitectureDraft:
    column = Column(
        name="id",
        type=ColumnType.UUID,
        nullable=False,
        primary_key=True,
        unique=False,
        references="",
    )
    return ArchitectureDraft(
        title="Notification architecture",
        summary="FastAPI, Redis for idempotency and records, Kafka for delivery.",
        openapi_json=json.dumps(approved_api()),
        asgi_app="app.main:app",
        tables=[Table(name="notification", purpose="History", columns=[column], indexes=[])],
        modules=[
            Module(
                name="notifications",
                responsibility="Domain and delivery",
                owned_paths=["src/app/notifications/"],
                depends_on=[],
                covers=["FR-1"],
            ),
            Module(
                name="app",
                responsibility="HTTP surface and wiring",
                owned_paths=["src/app/main.py", "src/app/__init__.py", "pyproject.toml"],
                depends_on=["notifications"],
                covers=[],
            ),
        ],
        decisions=[],
        constraints=["Connect to services only when used"],
        risks=[],
    )


def plan() -> PlanDraft:
    everything = [f"AC-{n}" for n in range(1, 7)]

    def task(key: str, role: str, depends: list[str], paths: list[str], **extra: Any) -> TaskDraft:
        fields = {"resources": [], "ac_keys": [], **extra}
        return TaskDraft(
            key=key,
            role=role,
            title=f"Task {key}",
            description=f"Do {key}",
            depends_on=depends,
            owned_paths=paths,
            **fields,
        )

    return PlanDraft(
        summary="Service and acceptance tests, then wiring.",
        tasks=[
            task("T1", "test_author", [], ["tests/**"], ac_keys=everything[:4]),
            task("T2", "developer", [], ["src/app/notifications/**"], ac_keys=["AC-6"]),
            task(
                "T3",
                "developer",
                ["T1", "T2"],
                ["src/app/main.py", "src/app/__init__.py", "pyproject.toml"],
                resources=["wiring", "dependencies"],
                ac_keys=everything,
            ),
        ],
    )


def writes(*files: tuple[str, str]) -> LLMResponse:
    return tool_response(*(("write_file", {"path": p, "content": c}) for p, c in files))


class Model:
    """Answers by who is asking. Two deliberate mistakes: the service first retries too
    little, which review catches; the app first lacks /health, which the tests catch."""

    name = "scripted"

    def __init__(self) -> None:
        self.roles = {
            load_prompt(r).text: r
            for r in (
                "requirement",
                "architect",
                "planner",
                "developer",
                "test_author",
                "reviewer",
                "compliance",
            )
        }
        self.analyses = 0
        self.submissions: dict[str, int] = {}

    async def complete(self, request: LLMRequest) -> LLMResponse:
        role = self.roles[request.system]
        if role == "requirement":
            self.analyses += 1
            return text_response(analysis(ask=self.analyses == 1).model_dump_json())
        if role == "architect":
            return text_response(architecture().model_dump_json())
        if role == "planner":
            return text_response(plan().model_dump_json())
        if role == "reviewer":
            return self._review(request)
        if role == "compliance":
            return self._compliance()
        # Developers: after their tool calls have run, they are done.
        if any(isinstance(b, ToolResultBlock) for b in request.messages[-1].blocks):
            return text_response("done")
        return self._build(request.messages[0].text)

    def _build(self, task: str) -> LLMResponse:
        key = next(k for k in ("T1", "T2", "T3") if f"key: {k}\n" in task)
        number = self.submissions[key] = self.submissions.get(key, 0) + 1
        service = source("service.py")
        if key == "T2":
            if number == 1:
                service = service.replace("range(MAX_ATTEMPTS)", "range(MAX_ATTEMPTS - 2)")
            return writes(("src/app/notifications/__init__.py", ""), (SERVICE, service))
        if key == "T1":
            return writes(("tests/test_notifications.py", source("test_notifications.py")))
        main = source("main.py")
        if number == 1:
            main = main.replace('@app.get("/health"', '@app.get("/alive"')
        return writes(
            ("src/app/__init__.py", ""),
            ("src/app/main.py", main),
            ("pyproject.toml", source("pyproject.toml")),
        )

    def _review(self, request: LLMRequest) -> LLMResponse:
        findings = []
        bad = "for _ in range(MAX_ATTEMPTS - 2):"
        if bad in request.messages[0].text:
            lines = source("service.py").splitlines()
            findings.append(
                Finding(
                    severity="high",
                    category="correctness",
                    path=SERVICE,
                    line=next(i for i, t in enumerate(lines, 1) if "range(MAX_ATTEMPTS)" in t),
                    quote=bad,
                    title="Publishing is not retried",
                    explanation="The loop runs once.",
                    suggestion="Loop MAX_ATTEMPTS times.",
                )
            )
        return text_response(ReviewReport(findings=findings, summary="reviewed").model_dump_json())

    def _compliance(self) -> LLMResponse:
        lines = source("service.py").splitlines()
        quote = "await self._producer.send_and_wait(self._topic, message)"
        line = next(i for i, t in enumerate(lines, 1) if quote in t)
        verdict = Verdict(
            key="AC-6",
            verdict="met",
            reasoning="The Kafka publisher sends to the configured topic.",
            evidence=[Evidence(path=SERVICE, line=line, quote=quote)],
        )
        return text_response(
            ComplianceReport(verdicts=[verdict], spec_conflicts=[]).model_dump_json()
        )


# -- the run ---------------------------------------------------------------------------------


def image_present() -> bool:
    if shutil.which("docker") is None:
        return False
    command = ["docker", "image", "inspect", SandboxPolicy().image]
    return subprocess.run(command, capture_output=True, check=False).returncode == 0


@pytest.mark.parametrize(
    "isolation",
    [
        "host",
        pytest.param(
            "docker",
            marks=pytest.mark.skipif(not image_present(), reason="no Docker or sandbox image"),
        ),
    ],
)
async def test_the_notification_system_from_requirement_to_merge(
    sessions: SessionFactory,
    scheduler: Scheduler,
    tmp_path: Path,
    database_url: str,
    isolation: str,
) -> None:
    sandbox = HostSandbox() if isolation == "host" else DockerSandbox(SandboxPolicy())
    origin = Origin(tmp_path)
    github = FakeGitHub()
    settings = Settings(
        database_url=database_url,
        api_token=TOKEN,
        workspace_dir=tmp_path / "ws",
        artifact_dir=tmp_path / "artifacts",
        _env_file=None,
    )
    # The repository is local, so the project gets its repo_url only when it is published.
    workspaces = WorkspaceManager(settings.workspace_dir, origin.upstream)
    handler = build_handler(
        sessions,
        settings,
        LLMSettings(_env_file=None),
        Model(),
        sandbox,
        SandboxPolicy(),
        workspaces=workspaces,
    )
    publisher = LocalPublisher(
        sessions,
        workspaces,
        GitHubClient("token", transport=httpx.MockTransport(github)),
        "token",
    )
    publisher.origin = origin
    worker = Worker(
        scheduler,
        handler,
        worker_id="e2e",
        concurrency=1,
        heartbeat_seconds=1,
        poll_seconds=0.02,
        stage_timeout_seconds=300,
    )

    async def work() -> None:
        while claim := await scheduler.claim("e2e"):
            await worker.process(claim)

    app = create_app(settings, publisher)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app),
        base_url="http://t",
        headers={"Authorization": f"Bearer {TOKEN}"},
    ) as api:

        async def post(path: str, **body: Any) -> Any:
            response = await api.post(f"/v1{path}", json=body)
            assert response.status_code < 300, response.text
            return response.json()

        async def approve(run_id: str) -> None:
            approvals = (await api.get(f"/v1/runs/{run_id}/approvals")).json()
            [pending] = [a for a in approvals if a["status"] == "pending"]
            await post(
                f"/approvals/{pending['id']}/decision",
                approve=True,
                subject_hash=pending["subject_hash"],
            )

        project = await post("/projects", name="notifications")
        requirement = (ROOT / "examples" / "notification-system.md").read_text(encoding="utf-8")
        saved = await post(f"/projects/{project['id']}/requirements", body=requirement)
        run_id = (await post("/runs", requirement_id=saved["id"]))["id"]

        async def status() -> str:
            return str((await api.get(f"/v1/runs/{run_id}")).json()["status"])

        await work()
        assert await status() == RunStatus.AWAITING_INPUT
        await post(f"/runs/{run_id}/answers", answers={"Q-1": "Three."})
        await work()
        await approve(run_id)  # the specification
        await work()
        await approve(run_id)  # architecture and plan
        await work()

        async with sessions() as session:
            events = list(await session.scalars(select(Event).order_by(Event.id)))
        escalated = [e.payload for e in events if "escalat" in str(e.payload)]
        assert await status() == RunStatus.AWAITING_MERGE, escalated

        async with sessions.begin() as session:
            run = await session.get_one(Run, UUID(run_id))
            (
                await session.get_one(Project, run.project_id)
            ).repo_url = "https://github.com/octo/demo"
        published = await post(f"/runs/{run_id}/publish")
        github.pulls[0]["head"]["sha"] = published["head_sha"]
        github.pulls[0].update(state="closed", merged=True)  # a person merges
        assert (await post(f"/runs/{run_id}/sync"))["run_status"] == "completed"

    # What was published is a working project on top of the repository's main branch.
    branch = WorkspaceManager.integration_branch(UUID(run_id))
    assert sh(origin.path, "ls-tree", "-r", "--name-only", branch).split() == [
        "README.md",
        "pyproject.toml",
        "src/app/__init__.py",
        "src/app/main.py",
        "src/app/notifications/__init__.py",
        SERVICE,
        "tests/test_notifications.py",
    ]
    assert sh(origin.path, "show", f"{branch}:{SERVICE}") == source("service.py")

    report = await build_report(sessions, UUID(run_id))
    assert report.status == "completed"
    assert (await load_run(sessions, run)).spent_usd == report.spent_usd > Decimal(0)
    assert sum(a.cost_usd for a in report.agents) == report.spent_usd
    assert (report.tasks, report.tasks_completed, report.tasks_escalated) == (3, 3, 0)
    assert report.gate_failures == {"tests": 1, "review": 1}  # the two deliberate mistakes
    # The service was built before its acceptance tests could run: skipped, not passed.
    assert report.gate_skips.get("tests")
    assert report.criteria
    assert sorted(report.criteria["verified"]) == [f"AC-{n}" for n in range(1, 7)]
    assert "without real PostgreSQL" in render_report(report)
    body = github.pulls[0]["body"]
    assert "AC-6" in body and "without real PostgreSQL" in body
