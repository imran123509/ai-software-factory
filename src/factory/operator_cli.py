"""The operator's commands for a run: submit, look, decide, measure.

They write through the same `RunService` as the API, so the same rules apply. An approval
needs the hash of what was shown, so nothing can be approved unseen.
"""

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path
from uuid import UUID

import typer
from sqlalchemy import select

from factory.config import Settings
from factory.domain.enums import ApprovalStatus, ApprovalSubject
from factory.domain.errors import ConflictError, FactoryError, NotFoundError
from factory.domain.secrets import redact
from factory.orchestration.report import build_report, render_report
from factory.orchestration.runs import RunService
from factory.persistence.db import SessionFactory, create_engine, create_session_factory
from factory.persistence.models import Approval, Document, Project, Question, Run, Task


def _run[T](action: Callable[[SessionFactory, Settings], Awaitable[T]]) -> T:
    async def go() -> T:
        settings = Settings()
        engine = create_engine(settings.database_url.get_secret_value())
        try:
            return await action(create_session_factory(engine), settings)
        finally:
            await engine.dispose()

    try:
        return asyncio.run(go())
    except FactoryError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


def _printable(value: object) -> str:
    """Model-written text on a terminal: no escape sequences that could rewrite the screen."""
    return "".join(c for c in redact(str(value)) if c.isprintable() or c in "\n\t")


def submit(
    requirement: Path,
    project: str = typer.Option(..., help="Project name; created if it does not exist."),
    repo_url: str | None = typer.Option(None, help="https://github.com/owner/name"),
    budget: str | None = typer.Option(None, help="Model spend limit for the run, in US dollars."),
) -> None:
    """Start a run from a requirement file."""
    body = requirement.read_text(encoding="utf-8")

    async def action(sessions: SessionFactory, settings: Settings) -> Run:
        runs = RunService(sessions)
        async with sessions() as session:
            found = await session.scalar(select(Project).where(Project.name == project))
        if found and repo_url and found.repo_url != repo_url:
            raise ConflictError(f"project {project!r} exists with a different repo_url")
        found = found or await runs.create_project(project, repo_url)
        saved = await runs.add_requirement(found.id, body)
        limit = Decimal(budget) if budget else settings.default_run_budget_usd
        return await runs.create_run(saved.id, limit)

    run = _run(action)
    typer.echo(f"run {run.id} ({run.status}), budget ${run.budget_usd:.2f}")


def status(run_id: UUID) -> None:
    """Where a run is, and what it is waiting for."""

    async def action(sessions: SessionFactory, _: Settings) -> None:
        async with sessions() as session:
            run = await session.get(Run, run_id)
            if run is None:
                raise NotFoundError(f"run {run_id} not found")
            tasks = await session.scalars(
                select(Task).where(Task.run_id == run_id).order_by(Task.created_at, Task.key)
            )
            approvals = await session.scalars(
                select(Approval).where(
                    Approval.run_id == run_id, Approval.status == ApprovalStatus.PENDING
                )
            )
            questions = await session.scalars(
                select(Question).where(Question.run_id == run_id, Question.answer.is_(None))
            )
            reason = f" ({run.pause_reason})" if run.pause_reason else ""
            typer.echo(f"{run.status}{reason}, spent ${run.spent_usd:.2f} of ${run.budget_usd:.2f}")
            for t in tasks:
                why = f": {_printable(t.escalation_reason)}" if t.escalation_reason else ""
                typer.echo(f"  {t.key:<16} {t.status:<12} {t.id}{why}")
            for a in approvals:
                typer.echo(f"waiting for approval of the {a.subject_kind}: {a.id}")
            for q in questions:
                typer.echo(f"question {q.key}: {_printable(q.text)}")

    _run(action)


def show(approval_id: UUID) -> None:
    """Print what an approval would approve, and the command that approves exactly that."""

    async def action(sessions: SessionFactory, _: Settings) -> None:
        async with sessions() as session:
            approval = await session.get(Approval, approval_id)
            if approval is None:
                raise NotFoundError(f"approval {approval_id} not found")
            run = await session.get_one(Run, approval.run_id)
            ids = (
                [run.spec_id]
                if approval.subject_kind == ApprovalSubject.SPEC
                else [run.architecture_id, run.plan_id]
            )
            for document_id in ids:
                document = await session.get_one(Document, document_id)
                typer.echo(f"--- {document.kind} version {document.version}")
                typer.echo(_printable(json.dumps(document.content, indent=2, ensure_ascii=False)))
        typer.echo(f"--- {approval.status}")
        typer.echo(f"factory approve {approval.id} --hash {approval.subject_hash}")

    _run(action)


def _decide(approval_id: UUID, approve: bool, subject_hash: str, comment: str | None) -> None:
    async def action(sessions: SessionFactory, settings: Settings) -> Approval:
        return await RunService(sessions).decide(
            approval_id,
            approve=approve,
            subject_hash=subject_hash,
            decided_by=settings.operator_name,
            comment=comment,
        )

    typer.echo(f"{_run(action).status}")


def approve(approval_id: UUID, subject_hash: str = typer.Option(..., "--hash")) -> None:
    """Approve what `show` printed."""
    _decide(approval_id, True, subject_hash, None)


def reject(
    approval_id: UUID,
    subject_hash: str = typer.Option(..., "--hash"),
    comment: str = typer.Option(..., help="What to change; the agent is given this."),
) -> None:
    """Send it back to be redone."""
    _decide(approval_id, False, subject_hash, comment)


def answer(run_id: UUID, answers: list[str]) -> None:
    """Answer the requirement questions, each as KEY=TEXT."""
    pairs = dict(a.split("=", 1) for a in answers if "=" in a)
    if len(pairs) != len(answers):
        typer.echo("each answer must look like Q-1=your answer", err=True)
        raise typer.Exit(2)

    async def action(sessions: SessionFactory, settings: Settings) -> Run:
        return await RunService(sessions).answer_questions(
            run_id, pairs, answered_by=settings.operator_name
        )

    typer.echo(f"{_run(action).status}")


def resume(run_id: UUID, budget: str | None = typer.Option(None)) -> None:
    """Continue a paused run, optionally with a new budget."""

    async def action(sessions: SessionFactory, _: Settings) -> Run:
        return await RunService(sessions).resume(run_id, Decimal(budget) if budget else None)

    typer.echo(f"{_run(action).status}")


def retry(task_id: UUID) -> None:
    """Give an escalated task another go."""

    async def action(sessions: SessionFactory, _: Settings) -> Task:
        return await RunService(sessions).retry_task(task_id)

    typer.echo(f"{_run(action).status}")


def cancel(run_id: UUID) -> None:
    """Stop a run for good."""

    async def action(sessions: SessionFactory, _: Settings) -> Run:
        return await RunService(sessions).cancel(run_id)

    typer.echo(f"{_run(action).status}")


def report(run_id: UUID, as_json: bool = typer.Option(False, "--json")) -> None:
    """Cost, time, retries and verified criteria of a run."""

    async def action(sessions: SessionFactory, _: Settings) -> str:
        built = await build_report(sessions, run_id)
        if as_json:
            return json.dumps(asdict(built), default=str, indent=2)
        return render_report(built)

    typer.echo(_run(action))


def register(app: typer.Typer) -> None:
    for command in (submit, status, show, approve, reject, answer, resume, retry, cancel, report):
        app.command()(command)
