import asyncio
import json
import os
import signal
import socket
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any

import structlog
import typer
import uvicorn

from factory.api.app import create_app
from factory.config import LLMSettings, Settings
from factory.observability import configure_logging
from factory.orchestration.handlers import SimulatedHandler, TaskHandler
from factory.orchestration.scheduler import Scheduler
from factory.orchestration.worker import Worker
from factory.persistence.db import (
    SessionFactory,
    create_engine,
    create_session_factory,
    upgrade_database,
)

log = structlog.get_logger()
app = typer.Typer(no_args_is_help=True, help="AI Software Factory")
eval_app = typer.Typer(no_args_is_help=True, help="Evaluate the agents against known cases.")
app.add_typer(eval_app, name="eval")


class HandlerName(StrEnum):
    SIMULATED = "simulated"
    AGENTS = "agents"


class EvalAgent(StrEnum):
    REQUIREMENT = "requirement"
    REVIEWER = "reviewer"


def _settings() -> Settings:
    return Settings()  # values come from the environment


@app.command("db-upgrade")
def db_upgrade() -> None:
    """Apply database migrations."""
    upgrade_database(_settings().database_url.get_secret_value())
    typer.echo("database is up to date")


@app.command()
def api(host: str = "127.0.0.1", port: int = 8000) -> None:
    """Serve the HTTP API."""
    configure_logging()
    uvicorn.run(create_app(_settings()), host=host, port=port)


@app.command()
def worker(
    handler: HandlerName = typer.Option(
        ...,
        help="'agents' runs the Requirement and Architect agents (paid; needs a Claude "
        "credential). 'simulated' does no engineering work; it only exercises the workflow.",
    ),
    delay: float = typer.Option(0.0, help="Simulated execution time in seconds."),
) -> None:
    """Process tasks."""
    configure_logging()
    asyncio.run(_run_worker(_settings(), handler, delay))


async def _agent_handler(sessions: SessionFactory, settings: Settings) -> TaskHandler:
    from redis.asyncio import Redis

    from factory.agents.runtime import AgentRuntime
    from factory.agents.transcript import TranscriptStore
    from factory.artifacts import LocalArtifactStore
    from factory.config import SandboxSettings
    from factory.llm.anthropic_provider import create_anthropic_provider
    from factory.llm.provider import LimitedProvider, LLMProvider
    from factory.llm.shared_limit import SharedLimitProvider, SharedRequestGate
    from factory.orchestration.runs import RunService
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
    from factory.sandbox.base import LimitedSandbox, SandboxPolicy, SandboxUnavailableError
    from factory.sandbox.docker import DockerSandbox
    from factory.workspace.manager import WorkspaceManager

    llm = LLMSettings()
    provider: LLMProvider = LimitedProvider(
        create_anthropic_provider(
            strict_tools=llm.strict_tools,
            binding=llm.thinking_binding,
            server_side_fallbacks=llm.server_side_fallbacks,
            timeout_seconds=llm.request_timeout_seconds,
            max_retries=llm.sdk_max_retries,
        ),
        llm.max_concurrent_requests,
    )
    if llm.redis_url:
        gate = SharedRequestGate(
            Redis.from_url(llm.redis_url.get_secret_value(), socket_timeout=5),
            limit=llm.max_concurrent_requests,
            # Longer than any one request, so a slot is only reclaimed from a dead worker.
            slot_seconds=llm.request_timeout_seconds + 60,
        )
        provider = SharedLimitProvider(provider, gate)
    runtime = AgentRuntime(provider, TranscriptStore(sessions))
    runs = RunService(sessions)
    roles: dict[str, StageRole] = {
        "requirement": RequirementRole(sessions, runtime, runs, llm),
        "architect": ArchitectRole(sessions, runtime, runs, llm),
        "planner": PlannerRole(sessions, runtime, runs, llm),
    }
    box = SandboxSettings()
    policy = SandboxPolicy(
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
    sandbox = LimitedSandbox(DockerSandbox(policy), box.max_parallel)
    try:
        await sandbox.check_available()
    except SandboxUnavailableError as exc:
        # Fail closed: without isolation no agent may write or run code. Tasks for the
        # developer role will be escalated as a configuration problem, not run unsafely.
        log.warning("worker.developer_disabled", reason=str(exc))
    else:
        workspaces = WorkspaceManager(settings.workspace_dir)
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


async def _run_worker(settings: Settings, name: HandlerName, delay: float) -> None:
    engine = create_engine(settings.database_url.get_secret_value())
    sessions = create_session_factory(engine)
    handler: TaskHandler
    if name == HandlerName.SIMULATED:
        handler = SimulatedHandler(delay)
    else:
        handler = await _agent_handler(sessions, settings)
    worker_ = Worker(
        Scheduler(sessions, lease_seconds=settings.lease_seconds),
        handler,
        worker_id=f"{socket.gethostname()}:{os.getpid()}",
        concurrency=settings.worker_concurrency,
        heartbeat_seconds=settings.heartbeat_seconds,
        poll_seconds=settings.poll_seconds,
        stage_timeout_seconds=settings.stage_timeout_seconds,
    )
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    # signal.signal rather than add_signal_handler: the latter does not exist on Windows.
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: loop.call_soon_threadsafe(stop.set))
    try:
        await worker_.run(stop)
    finally:
        await engine.dispose()


@app.command("llm-check")
def llm_check() -> None:
    """Make three tiny paid calls to confirm credentials, structured output and tool use.

    Costs a few cents. Needs ANTHROPIC_API_KEY or a prior `ant auth login`.
    """
    asyncio.run(_llm_check(LLMSettings()))


async def _llm_check(settings: LLMSettings) -> None:
    from pydantic import BaseModel, ConfigDict

    from factory.agents.schema import strict_json_schema
    from factory.domain.errors import ProviderError
    from factory.domain.llm import LLMRequest, Message, ToolSpec
    from factory.domain.pricing import cost_usd
    from factory.llm.anthropic_provider import create_anthropic_provider

    class Answer(BaseModel):
        model_config = ConfigDict(extra="forbid")
        city: str

    provider = create_anthropic_provider(
        strict_tools=settings.strict_tools,
        binding=settings.thinking_binding,
        server_side_fallbacks=settings.server_side_fallbacks,
        timeout_seconds=settings.request_timeout_seconds,
        max_retries=settings.sdk_max_retries,
    )
    echo = ToolSpec(
        name="echo",
        description="Return the given word.",
        input_schema={
            "type": "object",
            "properties": {"word": {"type": "string"}},
            "required": ["word"],
            "additionalProperties": False,
        },
    )
    checks: list[tuple[str, str, dict[str, Any] | None, list[ToolSpec]]] = [
        ("plain call", "Reply with the single word: ready", None, []),
        (
            "structured output",
            "What is the capital of France?",
            strict_json_schema(Answer),
            [],
        ),
        ("tool use", "Call the echo tool with the word 'ping'.", None, [echo]),
    ]
    total = Decimal(0)
    for name, prompt, output_schema, tools in checks:
        request = LLMRequest(
            model=settings.model,
            system="Be brief.",
            messages=[Message.user_text(prompt)],
            tools=tools,
            max_tokens=2000,
            effort="low",
            output_schema=output_schema,
        )
        try:
            response = await provider.complete(request)
        except ProviderError as exc:
            typer.echo(f"FAIL {name}: {exc}")
            raise typer.Exit(1) from exc
        cost, _ = cost_usd(response.model, response.usage)
        total += cost
        typer.echo(
            f"ok   {name}: stop={response.stop_reason} model={response.model} "
            f"tokens={response.usage.input_tokens}/{response.usage.output_tokens} cost=${cost:.5f}"
        )
    typer.echo(f"all checks passed, total cost ${total:.5f}")


@app.command("sandbox-check")
def sandbox_check() -> None:
    """Prove with real containers that the sandbox isolates what it claims to.

    Needs Docker and the image from docker/sandbox. Exits non-zero if any probe fails.
    """
    from factory.config import SandboxSettings
    from factory.sandbox.base import SandboxPolicy, SandboxUnavailableError
    from factory.sandbox.docker import DockerSandbox
    from factory.sandbox.selfcheck import run_selfcheck

    box = SandboxSettings()
    sandbox = DockerSandbox(
        SandboxPolicy(
            image=box.image,
            cpus=box.cpus,
            memory_mb=box.memory_mb,
            pids=box.pids,
            max_output_bytes=box.max_output_bytes,
            workspace_mb=box.workspace_mb,
            file_mb=box.file_mb,
            runtime=box.runtime,
            extra_dependencies=box.allowed_dependencies,
        )
    )

    async def check() -> list[Any]:
        await sandbox.check_available()
        return await run_selfcheck(sandbox)

    try:
        results = asyncio.run(check())
    except SandboxUnavailableError as exc:
        typer.echo(f"sandbox unavailable: {exc}")
        raise typer.Exit(2) from exc
    for result in results:
        typer.echo(f"{'PASS' if result.passed else 'FAIL'} {result.name}  {result.detail}")
    raise typer.Exit(0 if all(r.passed for r in results) else 1)


@eval_app.command("run")
def eval_run(
    budget_usd: Decimal = typer.Option(
        ..., min=0.01, help="Hard spending limit for the whole run, in USD."
    ),
    case: list[str] = typer.Option([], "--case", help="Run only this case (repeatable)."),
    agent: EvalAgent = typer.Option(EvalAgent.REQUIREMENT, help="Which agent to evaluate."),
    output: Path | None = typer.Option(None, help="Also write the JSON report to this file."),
) -> None:
    """Run an agent's evaluation cases with real, paid model calls.

    Each case costs a fraction of a dollar to a few dollars depending on the model and effort.
    The run stops calling the model once the budget is spent. Needs ANTHROPIC_API_KEY or a
    prior `ant auth login`.
    """
    from factory.domain.errors import ConfigurationError
    from factory.evals.harness import (
        run_requirement_evals,
        run_review_evals,
        select_cases,
        select_review_cases,
    )
    from factory.llm.anthropic_provider import create_anthropic_provider

    llm = LLMSettings()
    try:
        cases = select_cases(case) if agent == EvalAgent.REQUIREMENT else []
        review_cases = select_review_cases(case) if agent == EvalAgent.REVIEWER else []
        provider = create_anthropic_provider(
            strict_tools=llm.strict_tools,
            binding=llm.thinking_binding,
            server_side_fallbacks=llm.server_side_fallbacks,
            timeout_seconds=llm.request_timeout_seconds,
            max_retries=llm.sdk_max_retries,
        )
        evaluation = (
            run_review_evals(provider, llm, review_cases, budget_usd=budget_usd)
            if agent == EvalAgent.REVIEWER
            else run_requirement_evals(provider, llm, cases, budget_usd=budget_usd)
        )
        report = asyncio.run(evaluation)
    except (ConfigurationError, ValueError) as exc:
        typer.echo(f"cannot run: {exc}")
        raise typer.Exit(2) from exc
    for result in report.cases:
        mark = "PASS" if result.passed else "FAIL"
        typer.echo(f"{mark} {result.name}  ${result.cost_usd:.4f}  {result.error or ''}")
        for check in result.checks:
            typer.echo(f"     {'ok ' if check.passed else 'BAD'} {check.name} {check.detail}")
    typer.echo(f"spent ${report.spent_usd:.4f} of ${budget_usd}")
    if output:
        output.write_text(json.dumps(report.to_json_dict(), indent=2), encoding="utf-8")
    raise typer.Exit(0 if report.passed else 1)


if __name__ == "__main__":
    app()
