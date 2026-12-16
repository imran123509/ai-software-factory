from factory.domain.enums import RunStatus, TaskStatus
from factory.domain.errors import InvalidTransitionError

R = RunStatus
T = TaskStatus

TERMINAL_RUN_STATUSES = frozenset({R.COMPLETED, R.FAILED, R.CANCELLED})

_RUN: dict[RunStatus, set[RunStatus]] = {
    R.ANALYZING: {R.AWAITING_INPUT, R.AWAITING_SPEC_APPROVAL},
    R.AWAITING_INPUT: {R.ANALYZING},
    R.AWAITING_SPEC_APPROVAL: {R.ANALYZING, R.DESIGNING},
    R.DESIGNING: {R.PLANNING},
    R.PLANNING: {R.AWAITING_PLAN_APPROVAL},
    R.AWAITING_PLAN_APPROVAL: {R.DESIGNING, R.EXECUTING},
    R.EXECUTING: {R.PAUSED, R.VERIFYING},
    R.PAUSED: {R.EXECUTING},
    R.VERIFYING: {R.EXECUTING, R.AWAITING_MERGE},
    R.AWAITING_MERGE: {R.COMPLETED},
}

_TASK: dict[TaskStatus, set[TaskStatus]] = {
    T.PENDING: {T.READY, T.CANCELLED},
    T.READY: {T.RUNNING, T.CANCELLED},
    T.RUNNING: {T.VERIFYING, T.READY, T.ESCALATED, T.CANCELLED},
    T.VERIFYING: {T.INTEGRATING, T.READY, T.ESCALATED, T.CANCELLED},
    T.INTEGRATING: {T.COMPLETED, T.READY, T.ESCALATED, T.CANCELLED},
    T.ESCALATED: {T.READY, T.CANCELLED},
}


def ensure_run_transition(current: RunStatus, target: RunStatus) -> None:
    if current not in TERMINAL_RUN_STATUSES and target in {R.FAILED, R.CANCELLED}:
        return
    if target not in _RUN.get(current, set()):
        raise InvalidTransitionError(f"run cannot move from {current} to {target}")


def ensure_task_transition(current: TaskStatus, target: TaskStatus) -> None:
    if target not in _TASK.get(current, set()):
        raise InvalidTransitionError(f"task cannot move from {current} to {target}")
