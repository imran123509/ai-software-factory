import asyncio
import json
import os
import signal
import socket
from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Any
from uuid import UUID

import structlog
import typer
import uvicorn

from factory.api.app import create_app
from factory.config import GitHubSettings, LLMSettings, Settings
from factory.domain.errors import FactoryError
from factory.observability import configure_logging
from factory.operator_cli import register as register_operator_commands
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
register_operator_commands(app)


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

    from factory.composition import build_handler, sandbox_policy
    from factory.config import SandboxSettings
    from factory.llm.anthropic_provider import create_anthropic_provider
    from factory.llm.provider import LimitedProvider, LLMProvider
    from factory.llm.shared_limit import SharedLimitProvider, SharedRequestGate
    from factory.sandbox.base import LimitedSandbox, Sandbox, SandboxUnavailableError
    from factory.sandbox.docker import DockerSandbox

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
    box = SandboxSettings()
    policy = sandbox_policy(box)
    docker = DockerSandbox(policy)
    sandbox: Sandbox | None = LimitedSandbox(docker, box.max_parallel)
    try:
        await docker.check_available()
    except SandboxUnavailableError as exc:
        # Fail closed: without isolation no agent may write or run code. Tasks for the
        # developer role will be escalated as a configuration problem, not run unsafely.
        log.warning("worker.developer_disabled", reason=str(exc))
        sandbox = None
    token = GitHubSettings().token
    return build_handler(
        sessions,
        settings,
        llm,
        provider,
        sandbox,
        policy,
        token.get_secret_value() if token else None,
    )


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


@app.command()
def publish(run_id: UUID) -> None:
    """Push a verified run to GitHub and open its pull request. Never merges."""
    result = asyncio.run(_github(run_id, "publish"))
    draft = " (draft: the base branch has moved)" if result.draft else ""
    typer.echo(f"pull request #{result.number}{draft}: {result.url}")


@app.command()
def sync(run_id: UUID) -> None:
    """Read the pull request and CI. A merge made on GitHub completes the run."""
    result = asyncio.run(_github(run_id, "sync"))
    typer.echo(
        f"run {result.run_status}; pull request {result.pull_request}; CI {result.ci}: {result.url}"
    )


async def _github(run_id: UUID, action: str) -> Any:
    from factory.config import SandboxSettings
    from factory.github.client import GitHubClient
    from factory.orchestration.publishing import Publisher
    from factory.workspace.manager import WorkspaceManager

    token = GitHubSettings().token
    if token is None:
        typer.echo("set FACTORY_GITHUB_TOKEN")
        raise typer.Exit(2)
    settings = _settings()
    engine = create_engine(settings.database_url.get_secret_value())
    publisher = Publisher(
        create_session_factory(engine),
        WorkspaceManager(settings.workspace_dir),
        GitHubClient(token.get_secret_value()),
        token.get_secret_value(),
        extra_dependencies=SandboxSettings().allowed_dependencies,
    )
    try:
        return await getattr(publisher, action)(run_id)
    except FactoryError as exc:
        typer.echo(str(exc))
        raise typer.Exit(1) from exc
    finally:
        await engine.dispose()


@app.command("ci-templates")
def ci_templates(directory: Path) -> None:
    """Write the CI and deploy files into a checkout of the target repository, for you to
    review and commit. The factory cannot write these itself."""
    from factory.github.install import install_templates

    try:
        written = install_templates(directory)
    except FileExistsError as exc:
        typer.echo(f"not overwriting {exc}; nothing was written")
        raise typer.Exit(1) from exc
    for path in written:
        typer.echo(f"wrote {path}")


@app.command()
def doctor() -> None:
    """Check this machine is ready, without spending money. Exits 1 if it cannot run."""
    from factory.doctor import run_checks

    checks = asyncio.run(run_checks(_settings()))
    for check in checks:
        mark = "ok  " if check.ok else ("FAIL" if check.required else "--  ")
        typer.echo(f"{mark} {check.name}: {check.detail}")
    raise typer.Exit(0 if all(c.ok for c in checks if c.required) else 1)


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
    from factory.composition import sandbox_policy
    from factory.config import SandboxSettings
    from factory.sandbox.base import SandboxUnavailableError
    from factory.sandbox.docker import DockerSandbox
    from factory.sandbox.selfcheck import run_selfcheck

    sandbox = DockerSandbox(sandbox_policy(SandboxSettings()))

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
