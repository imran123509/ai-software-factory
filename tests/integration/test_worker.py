import asyncio
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from conftest import load_run, planned, start_run, tasks_by_key
from sqlalchemy import select

from factory.domain.enums import AttemptStatus, RunStatus, TaskStatus
from factory.domain.results import StageResult, TaskContext
from factory.orchestration.handlers import SimulatedHandler, TaskHandler
from factory.orchestration.runs import RunService
from factory.orchestration.scheduler import Scheduler
from factory.orchestration.worker import Worker
from factory.persistence.db import SessionFactory
from factory.persistence.models import Attempt


def make_worker(scheduler: Scheduler, handler: TaskHandler, **overrides: float) -> Worker:
    options: dict[str, float] = {
        "heartbeat_seconds": 0.05,
        "poll_seconds": 0.02,
        "stage_timeout_seconds": 10,
        **overrides,
    }
    return Worker(scheduler, handler, worker_id="test", concurrency=3, **options)  # type: ignore[arg-type]


async def until(condition: Callable[[], object], timeout: float = 30) -> None:
    async with asyncio.timeout(timeout):
        while not await condition():  # type: ignore[misc]
            await asyncio.sleep(0.05)


async def run_worker_until(worker: Worker, condition: Callable[[], object]) -> None:
    stop = asyncio.Event()
    job = asyncio.create_task(worker.run(stop))
    try:
        await until(condition)
    finally:
        stop.set()
        await job


async def test_worker_drives_a_dag_to_completion(
    runs: RunService, scheduler: Scheduler, sessions: SessionFactory
) -> None:
    run = await start_run(
        runs, planned("a"), planned("b", "a"), planned("c", "a"), planned("d", "b", "c")
    )

    async def finished() -> bool:
        return (await load_run(sessions, run)).status == RunStatus.VERIFYING

    await run_worker_until(make_worker(scheduler, SimulatedHandler()), finished)


async def test_heartbeat_outlives_a_short_lease(runs: RunService, sessions: SessionFactory) -> None:
    run = await start_run(runs, planned("a"))
    scheduler = Scheduler(sessions, lease_seconds=0.4)

    async def finished() -> bool:
        return (await load_run(sessions, run)).status == RunStatus.VERIFYING

    await run_worker_until(make_worker(scheduler, SimulatedHandler(delay_seconds=1.2)), finished)
    assert (await tasks_by_key(sessions, run))["a"].infra_failures == 0


class _Crashing(SimulatedHandler):
    async def execute(self, context: TaskContext) -> StageResult:
        raise RuntimeError("handler bug")


async def test_handler_crash_is_contained_and_bounded(
    runs: RunService, scheduler: Scheduler, sessions: SessionFactory
) -> None:
    run = await start_run(runs, planned("a"))

    async def escalated() -> bool:
        return (await tasks_by_key(sessions, run))["a"].status == TaskStatus.ESCALATED

    await run_worker_until(make_worker(scheduler, _Crashing()), escalated)
    assert (await tasks_by_key(sessions, run))["a"].infra_failures == 3


async def test_cancel_stops_the_stage_in_progress(
    runs: RunService, scheduler: Scheduler, sessions: SessionFactory
) -> None:
    run = await start_run(runs, planned("a"))
    worker = make_worker(scheduler, SimulatedHandler(delay_seconds=60))
    claim = await scheduler.claim("test")
    assert claim
    job = asyncio.create_task(worker.process(claim))
    await asyncio.sleep(0.1)
    await runs.cancel(run.id)
    async with asyncio.timeout(5):
        await job


def _spawn_worker(database_url: str, delay: float) -> subprocess.Popen[bytes]:
    environment = {
        **os.environ,
        "FACTORY_DATABASE_URL": database_url,
        "FACTORY_LEASE_SECONDS": "2",
        "FACTORY_HEARTBEAT_SECONDS": "0.2",
        "FACTORY_POLL_SECONDS": "0.1",
    }
    return subprocess.Popen(
        [sys.executable, "-m", "factory.cli", "worker", "--handler", "simulated",
         "--delay", str(delay)],
        env=environment,
        cwd=Path(__file__).parent,  # so a developer's .env is not picked up
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )  # fmt: skip


async def test_killed_worker_process_is_recovered_by_another(
    runs: RunService, sessions: SessionFactory, database_url: str
) -> None:
    """The Phase 2 exit test: hard-kill a worker mid-task; a second one finishes the run."""
    run = await start_run(runs, planned("a"), planned("b", "a"))

    async def first_task_running() -> bool:
        return (await tasks_by_key(sessions, run))["a"].status == TaskStatus.RUNNING

    async def finished() -> bool:
        return (await load_run(sessions, run)).status == RunStatus.VERIFYING

    victim = _spawn_worker(database_url, delay=120)
    try:
        await until(first_task_running)
    finally:
        victim.kill()
        victim.wait()

    rescuer = _spawn_worker(database_url, delay=0)
    try:
        await until(finished)
    finally:
        rescuer.kill()
        rescuer.wait()

    task = (await tasks_by_key(sessions, run))["a"]
    async with sessions() as session:
        history = list(
            await session.scalars(
                select(Attempt).where(Attempt.task_id == task.id).order_by(Attempt.number)
            )
        )
    assert [a.status for a in history] == [AttemptStatus.ABANDONED, AttemptStatus.SUCCEEDED]
    assert history[1].resumed_from_id == history[0].id
    assert history[0].worker_id != history[1].worker_id
