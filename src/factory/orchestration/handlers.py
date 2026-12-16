"""What performs a task. Real agents arrive in Phases 6 to 8."""

import asyncio
from typing import Protocol

from factory.domain.enums import TASK_KIND_WORK, FailureClass, GateOutcome
from factory.domain.results import Failure, StageResult, TaskContext, Validation


class TaskHandler(Protocol):
    """Implementations must be async-friendly: blocking the loop stops heartbeats."""

    async def execute(self, context: TaskContext) -> StageResult: ...

    async def verify(self, context: TaskContext) -> StageResult: ...

    async def integrate(self, context: TaskContext) -> StageResult: ...


class SimulatedHandler:
    """Does no engineering work. For exercising the workflow engine only.

    Its only gate is recorded as "simulated" so it cannot be mistaken for real evidence.
    """

    def __init__(self, delay_seconds: float = 0.0) -> None:
        self._delay = delay_seconds

    async def execute(self, context: TaskContext) -> StageResult:
        if context.kind != TASK_KIND_WORK:
            # Pretending to be an agent would approve work nobody did.
            detail = f"the simulated handler cannot run the {context.role!r} agent"
            return StageResult(failure=Failure(FailureClass.CONFIGURATION, detail))
        await asyncio.sleep(self._delay)
        return StageResult()

    async def verify(self, context: TaskContext) -> StageResult:
        return StageResult(validations=(Validation("simulated", GateOutcome.PASSED),))

    async def integrate(self, context: TaskContext) -> StageResult:
        return StageResult()
