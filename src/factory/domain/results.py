"""The contract between the worker and whatever performs a task stage."""

from dataclasses import dataclass, field
from decimal import Decimal
from uuid import UUID

from factory.domain.enums import FailureClass, GateOutcome
from factory.domain.errors import (
    AgentLoopError,
    BudgetExceededError,
    ConfigurationError,
    RefusalError,
    TransientProviderError,
)


@dataclass(frozen=True)
class Failure:
    failure_class: FailureClass
    detail: str
    # Stable identifier of *what* failed, used to detect lack of progress.
    fingerprint: str | None = None
    # No further automatic attempt: a person decides.
    final: bool = False


@dataclass(frozen=True)
class Validation:
    gate: str
    outcome: GateOutcome
    duration_ms: int = 0
    tree_sha: str | None = None


@dataclass(frozen=True)
class ArtifactRef:
    kind: str
    sha256: str
    size: int
    uri: str


@dataclass(frozen=True)
class StageResult:
    failure: Failure | None = None
    validations: tuple[Validation, ...] = ()
    artifacts: tuple[ArtifactRef, ...] = ()
    cost_usd: Decimal = Decimal(0)
    # Gates that are allowed to have had nothing to check.
    may_skip: frozenset[str] = frozenset()


@dataclass(frozen=True)
class TaskContext:
    run_id: UUID
    task_id: UUID
    attempt_id: UUID
    attempt_number: int
    key: str
    role: str
    title: str
    description: str
    owned_paths: tuple[str, ...] = ()
    ac_keys: tuple[str, ...] = ()
    previous_failure: str | None = None
    fresh_context: bool = False
    resumed_from_attempt_id: UUID | None = None
    kind: str = "work"


@dataclass(frozen=True)
class Claim:
    """A leased task. `lease_epoch` is the fencing token for every later write."""

    context: TaskContext
    worker_id: str
    lease_epoch: int = field(default=0)


def verification_failure(
    validations: tuple[Validation, ...], *, may_skip: frozenset[str] = frozenset()
) -> Failure | None:
    """Verification passes only if at least one gate ran and every gate passed, except that
    a gate named in `may_skip` may have had nothing to check."""
    if not validations:
        return Failure(FailureClass.GATE, "no quality gate ran", "gates:none")
    bad = [
        v
        for v in validations
        if v.outcome != GateOutcome.PASSED
        and not (v.outcome == GateOutcome.SKIPPED and v.gate in may_skip)
    ]
    if not bad:
        return None
    only_errors = all(v.outcome == GateOutcome.ERROR for v in bad)
    failure_class = FailureClass.INFRASTRUCTURE if only_errors else FailureClass.GATE
    names = sorted(f"{v.gate}:{v.outcome}" for v in bad)
    return Failure(failure_class, f"gates did not pass: {', '.join(names)}", ",".join(names))


def failure_from_exception(exc: BaseException) -> Failure | None:
    """Classify an agent-loop exception. None means it is not one we recognise."""
    match exc:
        case TransientProviderError():
            return Failure(FailureClass.TRANSIENT, str(exc))
        case ConfigurationError():
            return Failure(FailureClass.CONFIGURATION, str(exc))
        case BudgetExceededError():
            return Failure(FailureClass.BUDGET, str(exc))
        case RefusalError():
            return Failure(FailureClass.REFUSAL, str(exc))
        case AgentLoopError():
            return Failure(FailureClass.GATE, str(exc), exc.fingerprint)
        case _:
            return None
