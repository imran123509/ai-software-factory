import asyncio
import contextlib
from dataclasses import dataclass, field, replace

import structlog

from factory.domain.enums import ACTIVE_TASK_STATUSES, FailureClass, TaskStatus
from factory.domain.errors import LeaseLostError
from factory.domain.results import Claim, Failure, StageResult, verification_failure
from factory.orchestration.handlers import TaskHandler
from factory.orchestration.scheduler import Scheduler

log = structlog.get_logger()


@dataclass
class _Lease:
    """Keeps heartbeats from overlapping with the write that releases the lease."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    released: asyncio.Event = field(default_factory=asyncio.Event)


class Worker:
    def __init__(
        self,
        scheduler: Scheduler,
        handler: TaskHandler,
        *,
        worker_id: str,
        concurrency: int,
        heartbeat_seconds: float,
        poll_seconds: float,
        stage_timeout_seconds: float,
    ) -> None:
        self._scheduler = scheduler
        self._handler = handler
        self._worker_id = worker_id
        self._concurrency = concurrency
        self._heartbeat = heartbeat_seconds
        self._poll = poll_seconds
        self._stage_timeout = stage_timeout_seconds

    async def run(self, stop: asyncio.Event) -> None:
        """Claim and process tasks until `stop` is set, then drain what is in flight."""
        running: set[asyncio.Task[None]] = set()
        log.info("worker.started", worker_id=self._worker_id)
        while not stop.is_set():
            try:
                await self._scheduler.reap_expired()
                while len(running) < self._concurrency:
                    claim = await self._scheduler.claim(self._worker_id)
                    if claim is None:
                        break
                    job = asyncio.create_task(self.process(claim))
                    running.add(job)
                    job.add_done_callback(running.discard)
            except Exception:
                # A database outage must not kill the worker.
                log.exception("worker.poll_failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), self._poll)
        if running:
            await asyncio.wait(running)
        log.info("worker.stopped", worker_id=self._worker_id)

    async def process(self, claim: Claim) -> None:
        context = claim.context
        with structlog.contextvars.bound_contextvars(
            run_id=str(context.run_id),
            task_id=str(context.task_id),
            attempt_id=str(context.attempt_id),
            task_key=context.key,
        ):
            lease = _Lease()
            stages = asyncio.create_task(self._run_stages(claim, lease))
            heartbeat = asyncio.create_task(self._keep_alive(claim, lease, stages))
            try:
                await stages
            except LeaseLostError:
                log.warning("task.lease_lost")
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():  # type: ignore[union-attr]
                    raise  # the worker itself is being cancelled
                log.warning("task.lease_lost")  # the heartbeat cancelled the stages
            except Exception:
                # Recording failed. The lease will expire and the task will be reclaimed.
                log.exception("task.processing_failed")
            finally:
                lease.released.set()
                await heartbeat

    async def _run_stages(self, claim: Claim, lease: _Lease) -> None:
        stages = (
            (TaskStatus.RUNNING, self._handler.execute),
            (TaskStatus.VERIFYING, self._handler.verify),
            (TaskStatus.INTEGRATING, self._handler.integrate),
        )
        for stage, perform in stages:
            try:
                async with asyncio.timeout(self._stage_timeout):
                    result = await perform(claim.context)
            except Exception as exc:
                log.exception("task.stage_crashed", stage=stage)
                result = StageResult(
                    failure=Failure(
                        FailureClass.INFRASTRUCTURE, f"{stage} raised {type(exc).__name__}: {exc}"
                    )
                )
            if stage == TaskStatus.VERIFYING and result.failure is None:
                failure = verification_failure(result.validations, may_skip=result.may_skip)
                result = replace(result, failure=failure)
            async with lease.lock:
                status = await self._scheduler.finish_stage(claim, stage, result)
                if status not in ACTIVE_TASK_STATUSES:
                    lease.released.set()
            log.info("task.stage_finished", stage=stage, status=status)
            if result.failure:
                return

    async def _keep_alive(self, claim: Claim, lease: _Lease, stages: asyncio.Task[None]) -> None:
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(lease.released.wait(), self._heartbeat)
            async with lease.lock:
                if lease.released.is_set():
                    return
                try:
                    alive = await self._scheduler.heartbeat(claim)
                except Exception:
                    log.exception("task.heartbeat_failed")
                    continue
            if not alive:
                stages.cancel()
                return
