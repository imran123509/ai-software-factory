import pytest

from factory.artifacts import LocalArtifactStore
from factory.domain.dag import longest_path_lengths
from factory.domain.documents import PlanContent, content_hash, parse_content, validate_plan
from factory.domain.enums import (
    DocumentKind,
    FailureClass,
    GateOutcome,
    RunStatus,
    TaskStatus,
)
from factory.domain.errors import InvalidDocumentError, InvalidTransitionError
from factory.domain.results import Validation, verification_failure
from factory.domain.retry import Action, RetryState, decide
from factory.domain.transitions import ensure_run_transition, ensure_task_transition


def state(**changes: int) -> RetryState:
    base = {
        "failed_attempts": 0,
        "max_attempts": 3,
        "infra_failures": 0,
        "transient_failures": 0,
        "same_fingerprint_failures": 0,
    }
    return RetryState(**{**base, **changes})


def test_longest_path_prioritises_the_critical_chain() -> None:
    lengths = longest_path_lengths({"a": [], "b": ["a"], "c": ["b"], "d": ["a"]})
    assert lengths == {"a": 3, "b": 2, "c": 1, "d": 1}


@pytest.mark.parametrize(
    ("graph", "message"),
    [({"a": ["b"], "b": ["a"]}, "cycle"), ({"a": ["a"]}, "cycle"), ({"a": ["x"]}, "unknown")],
)
def test_invalid_graphs_are_rejected(graph: dict[str, list[str]], message: str) -> None:
    with pytest.raises(InvalidDocumentError, match=message):
        longest_path_lengths(graph)


def _plan(*tasks: tuple[str, list[str]]) -> PlanContent:
    return PlanContent.model_validate(
        {"tasks": [{"key": k, "role": "dev", "title": k, "ac_keys": ac} for k, ac in tasks]}
    )


@pytest.mark.parametrize(
    ("plan", "message"),
    [
        (_plan(("a", ["AC-1"])), "no task covers"),
        (_plan(("a", ["AC-1", "AC-2", "AC-9"])), "unknown acceptance"),
        (_plan(("a", ["AC-1"]), ("a", ["AC-2"])), "duplicate"),
    ],
)
def test_plan_must_match_the_spec(plan: PlanContent, message: str) -> None:
    with pytest.raises(InvalidDocumentError, match=message):
        validate_plan(plan, {"AC-1", "AC-2"})


def test_spec_requires_criteria_and_rejects_unknown_fields() -> None:
    with pytest.raises(InvalidDocumentError):
        parse_content(DocumentKind.SPEC, {"title": "x", "acceptance_criteria": []})
    with pytest.raises(InvalidDocumentError):
        parse_content(DocumentKind.ARCHITECTURE, {"title": "x", "surprise": 1})


def test_content_hash_ignores_key_order() -> None:
    assert content_hash({"a": 1, "b": 2}) == content_hash({"b": 2, "a": 1})
    assert content_hash({"a": 1}) != content_hash({"a": 2})


@pytest.mark.parametrize(
    ("outcomes", "expected"),
    [
        ([], FailureClass.GATE),
        ([GateOutcome.PASSED], None),
        ([GateOutcome.PASSED, GateOutcome.SKIPPED], FailureClass.GATE),
        ([GateOutcome.PASSED, GateOutcome.ERROR], FailureClass.INFRASTRUCTURE),
        ([GateOutcome.ERROR, GateOutcome.FAILED], FailureClass.GATE),
    ],
)
def test_only_ran_and_passed_gates_count(
    outcomes: list[GateOutcome], expected: FailureClass | None
) -> None:
    validations = tuple(Validation(f"g{i}", o) for i, o in enumerate(outcomes))
    failure = verification_failure(validations)
    assert (failure.failure_class if failure else None) == expected


def test_gate_failures_retry_then_escalate() -> None:
    assert decide(FailureClass.GATE, state()).action == Action.RETRY
    assert decide(FailureClass.GATE, state(failed_attempts=2)).action == Action.ESCALATE


def test_repeated_failure_gets_one_fresh_context_then_escalates() -> None:
    second = decide(FailureClass.GATE, state(max_attempts=10, same_fingerprint_failures=1))
    third = decide(FailureClass.GATE, state(max_attempts=10, same_fingerprint_failures=2))
    assert (second.action, second.fresh_context) == (Action.RETRY, True)
    assert third.action == Action.ESCALATE


def test_infrastructure_failures_do_not_consume_task_attempts() -> None:
    decision = decide(FailureClass.INFRASTRUCTURE, state())
    assert (decision.state.failed_attempts, decision.state.infra_failures) == (0, 1)
    assert decide(FailureClass.INFRASTRUCTURE, state(infra_failures=2)).action == Action.ESCALATE


def test_transient_failures_back_off_exponentially() -> None:
    delays = [
        decide(FailureClass.TRANSIENT, state(transient_failures=n)).delay_seconds for n in range(4)
    ]
    assert delays == [5, 10, 20, 40]
    assert decide(FailureClass.TRANSIENT, state(transient_failures=4)).action == Action.ESCALATE


@pytest.mark.parametrize(
    ("failure", "action"),
    [
        (FailureClass.SPEC_CONFLICT, Action.ESCALATE),
        (FailureClass.REFUSAL, Action.ESCALATE),
        (FailureClass.BUDGET, Action.PAUSE_RUN),
    ],
)
def test_failures_that_must_not_retry(failure: FailureClass, action: Action) -> None:
    assert decide(failure, state()).action == action


def test_transition_rules() -> None:
    ensure_run_transition(RunStatus.EXECUTING, RunStatus.CANCELLED)
    for current, target in [
        (RunStatus.CANCELLED, RunStatus.EXECUTING),
        (RunStatus.ANALYZING, RunStatus.EXECUTING),
        (RunStatus.COMPLETED, RunStatus.FAILED),
    ]:
        with pytest.raises(InvalidTransitionError):
            ensure_run_transition(current, target)
    with pytest.raises(InvalidTransitionError):
        ensure_task_transition(TaskStatus.RUNNING, TaskStatus.COMPLETED)


def test_artifact_store_is_content_addressed(tmp_path) -> None:  # type: ignore[no-untyped-def]
    store = LocalArtifactStore(tmp_path)
    first, second = store.put("log", b"hello"), store.put("log", b"hello")
    assert first == second
    assert len([p for p in tmp_path.rglob("*") if p.is_file()]) == 1
