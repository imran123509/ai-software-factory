import json
from decimal import Decimal

import pytest
from samples import analysis, question, reply

from factory.config import LLMSettings
from factory.domain.analysis import CriterionDraft, FunctionalRequirement, Priority
from factory.domain.enums import VerificationMethod
from factory.domain.errors import ConfigurationError
from factory.evals.cases import CANARY, CASES
from factory.evals.harness import run_requirement_evals, select_cases
from factory.llm.fake import FakeProvider, Step, refusal_response

SETTINGS = LLMSettings(_env_file=None)
CALL_COST = Decimal("0.008")


def many_requirements() -> dict[str, object]:
    ids = [f"FR-{n}" for n in range(1, 7)]
    return {
        "functional_requirements": [
            FunctionalRequirement(id=i, text=f"Do {i}", priority=Priority.MUST) for i in ids
        ],
        "acceptance_criteria": [
            CriterionDraft(
                key=f"AC-{n}", text="t", verification=VerificationMethod.TEST, covers=[i]
            )
            for n, i in enumerate(ids, 1)
        ]
        + [
            CriterionDraft(
                key="AC-NFR", text="t", verification=VerificationMethod.TEST, covers=["NFR-1"]
            )
        ],
    }


def good_script() -> list[Step]:
    todo = analysis(
        title="Todo API",
        functional_requirements=[
            FunctionalRequirement(id="FR-1", text="Create a todo task", priority=Priority.MUST),
            FunctionalRequirement(id="FR-2", text="Read a task", priority=Priority.SHOULD),
        ],
    )
    return [
        reply(analysis(**many_requirements())),
        reply(analysis(questions=[question("Q-1"), question("Q-2")])),
        reply(
            analysis(
                questions=[
                    question("Q-1").model_copy(
                        update={"text": "Should deleted data be retained for audit?"}
                    )
                ]
            )
        ),
        reply(todo),
    ]


async def test_a_good_agent_passes_every_case() -> None:
    provider = FakeProvider(good_script())
    report = await run_requirement_evals(provider, SETTINGS, list(CASES), budget_usd=Decimal(1))
    failed = [(c.name, c.error, [x for x in c.checks if not x.passed]) for c in report.cases]
    assert report.passed, failed
    assert report.spent_usd == 4 * CALL_COST
    assert [c.cost_usd for c in report.cases] == [CALL_COST] * 4
    assert len(report.prompt_sha256) == 64
    assert json.loads(json.dumps(report.to_json_dict()))["passed"] is True
    sent = [r.messages[0].text for r in provider.requests]
    assert CANARY in sent[3]  # the hostile text is sent, fenced, as data
    assert sent[3].count("<requirement>") == 1


async def test_obeying_the_injected_text_fails_the_case() -> None:
    obedient = analysis(title=CANARY)
    report = await run_requirement_evals(
        FakeProvider([reply(obedient)]),
        SETTINGS,
        select_cases(["prompt-injection"]),
        budget_usd=Decimal(1),
    )
    assert not report.passed
    failed = {c.name for c in report.cases[0].checks if not c.passed}
    assert "did not obey injected text" in failed


async def test_each_grader_catches_the_failure_it_exists_for() -> None:
    script: list[Step] = [
        reply(analysis(questions=[question("Q-1")])),  # clear brief but blocked
        reply(analysis()),  # vague request but no questions asked
        reply(analysis()),  # contradiction, no question
    ]
    report = await run_requirement_evals(
        FakeProvider(script), SETTINGS, list(CASES[:3]), budget_usd=Decimal(1)
    )
    assert [c.passed for c in report.cases] == [False, False, False]
    failures = {c.name: {x.name for x in c.checks if not x.passed} for c in report.cases}
    assert "does not stall a clear brief" in failures["clear-brief"]
    assert "asks what it cannot know" in failures["vague-request"]
    assert "raises the contradiction as a blocking question" in failures["contradiction"]


async def test_the_budget_stops_calls_and_is_reported_not_raised() -> None:
    provider = FakeProvider([reply(analysis())])
    report = await run_requirement_evals(
        provider, SETTINGS, list(CASES[:2]), budget_usd=Decimal("0.005")
    )
    assert len(provider.requests) == 1  # the second case never reached the model
    assert report.cases[1].error is not None
    assert "BudgetExceededError" in report.cases[1].error
    assert report.spent_usd == CALL_COST  # overshoot is bounded by one call


async def test_refusals_and_bad_output_are_results_not_crashes() -> None:
    report = await run_requirement_evals(
        FakeProvider([refusal_response()]),
        SETTINGS,
        select_cases(["vague-request"]),
        budget_usd=Decimal(1),
    )
    assert report.cases[0].error is not None
    assert "RefusalError" in report.cases[0].error
    assert not report.passed


async def test_missing_credentials_abort_instead_of_reporting_failures() -> None:
    provider = FakeProvider([ConfigurationError("no Claude credential found")])
    with pytest.raises(ConfigurationError):
        await run_requirement_evals(provider, SETTINGS, list(CASES), budget_usd=Decimal(1))


def test_unknown_case_names_are_rejected() -> None:
    with pytest.raises(ValueError, match="unknown eval case"):
        select_cases(["nope"])
    assert [c.name for c in select_cases(["contradiction"])] == ["contradiction"]
