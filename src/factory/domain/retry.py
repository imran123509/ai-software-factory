"""What happens after a failed attempt. Pure, so every branch is unit-testable."""

from dataclasses import dataclass
from enum import StrEnum

from factory.domain.enums import FailureClass

MAX_INFRA_FAILURES = 3
MAX_TRANSIENT_FAILURES = 5
_BACKOFF_BASE_SECONDS = 5.0
_BACKOFF_CAP_SECONDS = 300.0


class Action(StrEnum):
    RETRY = "retry"
    ESCALATE = "escalate"
    PAUSE_RUN = "pause_run"


@dataclass(frozen=True)
class RetryState:
    """Counters as they were before the failure being decided."""

    failed_attempts: int
    max_attempts: int
    infra_failures: int
    transient_failures: int
    same_fingerprint_failures: int


@dataclass(frozen=True)
class Decision:
    action: Action
    state: RetryState
    delay_seconds: float = 0.0
    fresh_context: bool = False
    reason: str = ""


def _with(state: RetryState, **changes: int) -> RetryState:
    return RetryState(**{**state.__dict__, **changes})


def decide(failure: FailureClass, state: RetryState) -> Decision:
    match failure:
        case FailureClass.BUDGET:
            return Decision(Action.PAUSE_RUN, state, reason="budget exhausted")
        case FailureClass.SPEC_CONFLICT:
            return Decision(Action.ESCALATE, state, reason="specification conflict")
        case FailureClass.CONFIGURATION:
            return Decision(Action.ESCALATE, state, reason="needs operator action")
        case FailureClass.REFUSAL:
            return Decision(Action.ESCALATE, state, reason="model refused the task")
        case FailureClass.TRANSIENT:
            count = state.transient_failures + 1
            after = _with(state, transient_failures=count)
            if count >= MAX_TRANSIENT_FAILURES:
                return Decision(Action.ESCALATE, after, reason="provider kept failing")
            delay = min(_BACKOFF_BASE_SECONDS * 2 ** (count - 1), _BACKOFF_CAP_SECONDS)
            return Decision(Action.RETRY, after, delay_seconds=delay)
        case FailureClass.INFRASTRUCTURE:
            count = state.infra_failures + 1
            after = _with(state, infra_failures=count)
            if count >= MAX_INFRA_FAILURES:
                return Decision(Action.ESCALATE, after, reason="infrastructure kept failing")
            return Decision(Action.RETRY, after)
        case FailureClass.GATE | FailureClass.MERGE_CONFLICT:
            count = state.failed_attempts + 1
            after = _with(state, failed_attempts=count)
            if count >= state.max_attempts:
                return Decision(Action.ESCALATE, after, reason="attempts exhausted")
            if state.same_fingerprint_failures >= 2:
                return Decision(Action.ESCALATE, after, reason="no progress on the same failure")
            return Decision(Action.RETRY, after, fresh_context=state.same_fingerprint_failures == 1)
