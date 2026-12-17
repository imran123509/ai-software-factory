import secrets
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from prometheus_client import CONTENT_TYPE_LATEST, CollectorRegistry, Gauge, generate_latest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from factory.api import schemas as s
from factory.api.limits import BodyLimit
from factory.config import GitHubSettings, SandboxSettings, Settings
from factory.domain.documents import PlanContent
from factory.domain.enums import DocumentKind, FailureClass, RunStatus, TaskStatus
from factory.domain.errors import (
    ConflictError,
    FactoryError,
    InvalidDocumentError,
    NotFoundError,
)
from factory.domain.planning import analyze_plan
from factory.github.client import GitHubClient
from factory.orchestration.publishing import Publisher
from factory.orchestration.runs import RunService
from factory.persistence.db import SessionFactory, create_engine, create_session_factory
from factory.persistence.models import (
    Approval,
    Attempt,
    Base,
    Document,
    Event,
    LLMCall,
    Question,
    Run,
    Task,
    ValidationResult,
)
from factory.workspace.manager import WorkspaceManager

MIN_TOKEN_LENGTH = 32
# Larger than any real document; stops a request from filling memory.
MAX_BODY_BYTES = 1_000_000
_ERROR_STATUS: dict[type[FactoryError], int] = {
    NotFoundError: 404,
    ConflictError: 409,
    InvalidDocumentError: 422,
}
_bearer = HTTPBearer(auto_error=False)


async def _work_metrics(session: AsyncSession, registry: CollectorRegistry) -> None:
    """Spend, tokens, retries and gate results. Labels are small fixed sets, never ids."""
    calls, cost, read, written, cached = (
        await session.execute(
            select(
                func.count(),
                func.sum(LLMCall.cost_usd),
                func.sum(LLMCall.input_tokens),
                func.sum(LLMCall.output_tokens),
                func.sum(LLMCall.cache_read_tokens),
            )
        )
    ).one()
    Gauge("factory_llm_calls", "Model calls", registry=registry).set(calls)
    Gauge("factory_llm_cost_usd", "Model spend", registry=registry).set(float(cost or 0))
    tokens = Gauge("factory_llm_tokens", "Model tokens", ["kind"], registry=registry)
    for kind, value in (("input", read), ("output", written), ("cache_read", cached)):
        tokens.labels(kind).set(value or 0)

    failures = Gauge("factory_failed_attempts", "Failed attempts", ["class"], registry=registry)
    rows = await session.execute(
        select(Attempt.failure_class, func.count()).group_by(Attempt.failure_class)
    )
    counts = {failure: count for failure, count in rows}
    for failure in FailureClass:
        failures.labels(failure.value).set(counts.get(failure, 0))

    gates = Gauge("factory_gate_results", "Gate results", ["gate", "outcome"], registry=registry)
    results = await session.execute(
        select(ValidationResult.gate, ValidationResult.outcome, func.count()).group_by(
            ValidationResult.gate, ValidationResult.outcome
        )
    )
    for gate, outcome, count in results:
        gates.labels(gate, outcome.value).set(count)


def create_app(settings: Settings, publisher: Publisher | None = None) -> FastAPI:
    token = settings.api_token.get_secret_value() if settings.api_token else ""
    if len(token) < MIN_TOKEN_LENGTH:
        raise ValueError(f"FACTORY_API_TOKEN must be at least {MIN_TOKEN_LENGTH} characters")

    engine = create_engine(settings.database_url.get_secret_value())
    sessions: SessionFactory = create_session_factory(engine)
    runs = RunService(sessions)
    github = GitHubSettings()
    if publisher is None and github.token:
        secret = github.token.get_secret_value()
        publisher = Publisher(
            sessions,
            WorkspaceManager(settings.workspace_dir),
            GitHubClient(secret),
            secret,
            extra_dependencies=SandboxSettings().allowed_dependencies,
        )

    def require_publisher() -> Publisher:
        if publisher is None:
            raise ConflictError("GitHub is not configured: set FACTORY_GITHUB_TOKEN")
        return publisher

    def require_operator(
        credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    ) -> str:
        supplied = credentials.credentials if credentials else ""
        if not secrets.compare_digest(supplied.encode(), token.encode()):
            raise HTTPException(401, "invalid or missing bearer token")
        return settings.operator_name

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        await engine.dispose()

    app = FastAPI(title="AI Software Factory", lifespan=lifespan)
    app.add_middleware(BodyLimit, max_bytes=MAX_BODY_BYTES)

    @app.exception_handler(FactoryError)
    async def factory_error(_: Request, exc: FactoryError) -> JSONResponse:
        status = next((code for kind, code in _ERROR_STATUS.items() if isinstance(exc, kind)), 400)
        return JSONResponse({"detail": str(exc)}, status_code=status)

    async def get[M: Base](model: type[M], id_: UUID) -> M:
        async with sessions() as session:
            found = await session.get(model, id_)
        if found is None:
            raise NotFoundError(f"{model.__tablename__} {id_} not found")
        return found

    api = APIRouter(prefix="/v1", dependencies=[Depends(require_operator)])

    @api.post("/projects", status_code=201, response_model=s.ProjectOut)
    async def create_project(body: s.ProjectIn) -> object:
        return await runs.create_project(body.name, body.repo_url)

    @api.post(
        "/projects/{project_id}/requirements",
        status_code=201,
        response_model=s.RequirementOut,
    )
    async def add_requirement(project_id: UUID, body: s.RequirementIn) -> object:
        return await runs.add_requirement(project_id, body.body)

    @api.post("/runs", status_code=201, response_model=s.RunOut)
    async def create_run(body: s.RunIn) -> object:
        budget = body.budget_usd or settings.default_run_budget_usd
        return await runs.create_run(body.requirement_id, budget)

    @api.get("/runs/{run_id}", response_model=s.RunOut)
    async def read_run(run_id: UUID) -> object:
        return await get(Run, run_id)

    @api.post("/runs/{run_id}/documents/{kind}", status_code=201, response_model=s.SubmittedOut)
    async def submit_document(run_id: UUID, kind: DocumentKind, body: s.DocumentIn) -> object:
        document, approval = await runs.submit_document(run_id, kind, body.content)
        return s.SubmittedOut(
            document=s.DocumentOut.model_validate(document),
            approval=s.ApprovalOut.model_validate(approval) if approval else None,
        )

    @api.get("/documents/{document_id}", response_model=s.DocumentOut)
    async def read_document(document_id: UUID) -> object:
        return await get(Document, document_id)

    @api.get("/runs/{run_id}/approvals", response_model=list[s.ApprovalOut])
    async def list_approvals(run_id: UUID) -> Sequence[object]:
        await get(Run, run_id)
        async with sessions() as session:
            query = select(Approval).where(Approval.run_id == run_id)
            return list(await session.scalars(query.order_by(Approval.created_at)))

    @api.post("/approvals/{approval_id}/decision", response_model=s.ApprovalOut)
    async def decide(
        approval_id: UUID,
        body: s.DecisionIn,
        operator: Annotated[str, Depends(require_operator)],
    ) -> object:
        return await runs.decide(
            approval_id,
            approve=body.approve,
            subject_hash=body.subject_hash,
            decided_by=operator,
            comment=body.comment,
        )

    @api.post("/runs/{run_id}/pause", response_model=s.RunOut)
    async def pause(run_id: UUID) -> object:
        return await runs.pause(run_id)

    @api.post("/runs/{run_id}/resume", response_model=s.RunOut)
    async def resume(run_id: UUID, body: s.ResumeIn) -> object:
        return await runs.resume(run_id, body.budget_usd)

    @api.post("/runs/{run_id}/cancel", response_model=s.RunOut)
    async def cancel(run_id: UUID) -> object:
        return await runs.cancel(run_id)

    @api.post("/runs/{run_id}/publish", response_model=s.PublishedOut)
    async def publish(run_id: UUID) -> object:
        return await require_publisher().publish(run_id)

    @api.post("/runs/{run_id}/sync", response_model=s.SyncOut)
    async def sync(run_id: UUID) -> object:
        return await require_publisher().sync(run_id)

    @api.get("/runs/{run_id}/tasks", response_model=list[s.TaskOut])
    async def list_tasks(run_id: UUID, kind: str | None = Query(None)) -> Sequence[object]:
        """All tasks, or only "work" (the plan) or "stage" (the agents before it)."""
        await get(Run, run_id)
        async with sessions() as session:
            query = select(Task).where(Task.run_id == run_id)
            if kind:
                query = query.where(Task.kind == kind)
            return list(await session.scalars(query.order_by(Task.priority.desc(), Task.key)))

    @api.get("/runs/{run_id}/questions", response_model=list[s.QuestionOut])
    async def list_questions(run_id: UUID) -> Sequence[object]:
        await get(Run, run_id)
        async with sessions() as session:
            query = select(Question).where(Question.run_id == run_id)
            return list(await session.scalars(query.order_by(Question.round, Question.key)))

    @api.post("/runs/{run_id}/answers", response_model=s.RunOut)
    async def answer_questions(
        run_id: UUID, body: s.AnswersIn, operator: Annotated[str, Depends(require_operator)]
    ) -> object:
        return await runs.answer_questions(run_id, body.answers, answered_by=operator)

    @api.post("/runs/{run_id}/budget", response_model=s.RunOut)
    async def set_budget(run_id: UUID, body: s.BudgetIn) -> object:
        return await runs.set_budget(run_id, body.budget_usd)

    @api.get("/runs/{run_id}/plan/analysis", response_model=s.PlanAnalysisOut)
    async def plan_analysis(run_id: UUID) -> object:
        run = await get(Run, run_id)
        if run.plan_id is None:
            raise NotFoundError("the run has no plan yet")
        document = await get(Document, run.plan_id)
        return asdict(analyze_plan(PlanContent.model_validate(document.content)))

    @api.get("/runs/{run_id}/events", response_model=list[s.EventOut])
    async def list_events(
        run_id: UUID,
        after: int = Query(0, ge=0),
        limit: int = Query(200, ge=1, le=1000),
    ) -> Sequence[object]:
        await get(Run, run_id)
        async with sessions() as session:
            query = select(Event).where(Event.run_id == run_id, Event.id > after)
            return list(await session.scalars(query.order_by(Event.id).limit(limit)))

    @api.get("/tasks/{task_id}/attempts", response_model=list[s.AttemptOut])
    async def list_attempts(task_id: UUID) -> Sequence[object]:
        await get(Task, task_id)
        async with sessions() as session:
            query = select(Attempt).where(Attempt.task_id == task_id)
            return list(await session.scalars(query.order_by(Attempt.number)))

    @api.post("/tasks/{task_id}/retry", response_model=s.TaskOut)
    async def retry_task(task_id: UUID) -> object:
        return await runs.retry_task(task_id)

    app.include_router(api)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz() -> JSONResponse:
        try:
            async with sessions() as session:
                await session.execute(text("SELECT 1"))
        except Exception:
            return JSONResponse({"status": "database unavailable"}, status_code=503)
        return JSONResponse({"status": "ready"})

    @app.get("/metrics")
    async def metrics() -> Response:
        """Counts only, derived from the database at scrape time."""
        registry = CollectorRegistry()
        run_gauge = Gauge("factory_runs", "Runs by status", ["status"], registry=registry)
        task_gauge = Gauge("factory_tasks", "Tasks by status", ["status"], registry=registry)
        async with sessions() as session:
            for model, gauge, statuses in (
                (Run, run_gauge, RunStatus),
                (Task, task_gauge, TaskStatus),
            ):
                rows = await session.execute(
                    select(model.status, func.count()).group_by(model.status)
                )
                counts = {str(status): count for status, count in rows}
                for status in statuses:
                    gauge.labels(status.value).set(counts.get(status.value, 0))
            await _work_metrics(session, registry)
        return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)

    return app
