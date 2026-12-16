"""What the Requirement agent produces, and the deterministic checks on it.

The output models are used as strict JSON schemas, so they carry no defaults and no value
constraints; everything the schema cannot express is checked in `check_analysis`.
"""

import re
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict

from factory.domain.enums import VerificationMethod

KEY_PATTERN = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
MAX_QUESTION_ROUNDS = 2


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Priority(StrEnum):
    MUST = "must"
    SHOULD = "should"
    COULD = "could"


class Quality(StrEnum):
    PERFORMANCE = "performance"
    SECURITY = "security"
    RELIABILITY = "reliability"
    SCALABILITY = "scalability"
    USABILITY = "usability"
    COMPLIANCE = "compliance"
    OPERABILITY = "operability"
    OTHER = "other"


class FunctionalRequirement(_Out):
    id: str
    text: str
    priority: Priority


class QualityRequirement(_Out):
    id: str
    quality: Quality
    text: str


class CriterionDraft(_Out):
    key: str
    text: str
    verification: VerificationMethod
    covers: list[str]


class Question(_Out):
    key: str
    text: str
    why_it_matters: str
    blocking: bool
    # What the agent will assume if nobody answers.
    assumed_default: str


class RequirementAnalysis(_Out):
    title: str
    summary: str
    functional_requirements: list[FunctionalRequirement]
    quality_requirements: list[QualityRequirement]
    business_rules: list[str]
    error_handling: list[str]
    security: list[str]
    assumptions: list[str]
    out_of_scope: list[str]
    acceptance_criteria: list[CriterionDraft]
    questions: list[Question]


def blocking_questions(analysis: RequirementAnalysis) -> list[Question]:
    return [q for q in analysis.questions if q.blocking]


def check_analysis(analysis: RequirementAnalysis) -> list[str]:
    """Problems that make the analysis unusable as a specification. Empty means fine."""
    problems: list[str] = []
    if not analysis.title.strip():
        problems.append("title is empty")
    if not analysis.functional_requirements:
        problems.append("there are no functional requirements")
    if not analysis.acceptance_criteria:
        problems.append("there are no acceptance criteria")

    requirement_ids = [r.id for r in analysis.functional_requirements] + [
        r.id for r in analysis.quality_requirements
    ]
    functional_ids = {r.id for r in analysis.functional_requirements}
    problems += _bad_keys(requirement_ids, "requirement id")
    problems += _bad_keys([c.key for c in analysis.acceptance_criteria], "acceptance criterion key")
    problems += _bad_keys([q.key for q in analysis.questions], "question key")

    covered: set[str] = set()
    for criterion in analysis.acceptance_criteria:
        if not criterion.text.strip():
            problems.append(f"criterion {criterion.key} has no text")
        if not criterion.covers:
            problems.append(f"criterion {criterion.key} covers no requirement")
        unknown = sorted(set(criterion.covers) - set(requirement_ids))
        if unknown:
            problems.append(f"criterion {criterion.key} covers unknown requirements {unknown}")
        covered.update(criterion.covers)

    uncovered = sorted(
        r.id
        for r in analysis.functional_requirements
        if r.priority == Priority.MUST and r.id not in covered
    )
    if uncovered:
        problems.append(f"must-have requirements without an acceptance criterion: {uncovered}")
    uncovered_quality = sorted(
        r.id for r in analysis.quality_requirements if r.id not in covered | functional_ids
    )
    if uncovered_quality:
        problems.append(
            f"quality requirements without an acceptance criterion: {uncovered_quality}"
        )
    return problems


def to_spec_content(
    analysis: RequirementAnalysis, *, unanswered: list[Question] | None = None
) -> dict[str, Any]:
    """The stored specification. `unanswered` questions become visible assumptions so the
    human approving the spec sees what was guessed."""
    assumptions = list(analysis.assumptions)
    assumptions += [
        f"UNANSWERED ({q.key}): {q.text} Assumed: {q.assumed_default}" for q in unanswered or []
    ]
    sections = analysis.model_dump(
        mode="json",
        exclude={"title", "acceptance_criteria", "questions", "assumptions"},
    )
    sections["assumptions"] = assumptions
    sections["criteria_coverage"] = {c.key: c.covers for c in analysis.acceptance_criteria}
    return {
        "title": analysis.title,
        "acceptance_criteria": [
            {"key": c.key, "text": c.text, "verification": c.verification.value}
            for c in analysis.acceptance_criteria
        ],
        "sections": sections,
    }


def _bad_keys(keys: list[str], what: str) -> list[str]:
    problems = [
        f"{what} {k!r} is not 1-64 letters, digits, '.', '_' or '-'"
        for k in keys
        if not KEY_PATTERN.match(k)
    ]
    duplicates = sorted({k for k in keys if keys.count(k) > 1})
    if duplicates:
        problems.append(f"duplicate {what}s {duplicates}")
    return problems
