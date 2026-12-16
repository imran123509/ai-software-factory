"""What a code review reports, and which of it is allowed to block a merge.

A reviewer is a model and can be wrong, so a finding blocks only when it is high severity,
is about a file this change touched, and quotes a line that really exists there. Everything
else is recorded for the person who approves the merge.
"""

import hashlib
from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict

from factory.domain.compliance import Evidence, evidence_problem

# How many times a task may be sent back by review before a person decides.
MAX_REVIEW_ROUNDS = 2
FINGERPRINT_PREFIX = "review:"


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Finding(_Out):
    severity: Literal["high", "medium", "low"]
    category: Literal["correctness", "security", "maintainability", "performance"]
    path: str
    line: int
    # Copied exactly from that line or the one after it; checked against the file.
    quote: str
    title: str
    explanation: str
    suggestion: str


class ReviewReport(_Out):
    findings: list[Finding]
    summary: str


@dataclass(frozen=True)
class Sorted:
    blocking: tuple[Finding, ...]
    # Recorded, never blocking. The reason says why a high finding was demoted.
    advisory: tuple[tuple[Finding, str], ...]


def sort_findings(
    findings: Sequence[Finding],
    changed: Collection[str],
    read_lines: Callable[[str], list[str] | None],
) -> Sorted:
    blocking: list[Finding] = []
    advisory: list[tuple[Finding, str]] = []
    for finding in findings:
        if finding.severity != "high":
            advisory.append((finding, f"{finding.severity} severity"))
            continue
        if finding.path not in changed:
            advisory.append((finding, "about a file this change did not touch"))
            continue
        problem = evidence_problem(
            Evidence(path=finding.path, line=finding.line, quote=finding.quote), read_lines
        )
        if problem:
            advisory.append((finding, f"evidence did not check out: {problem}"))
        else:
            blocking.append(finding)
    return Sorted(tuple(blocking), tuple(advisory))


def describe(finding: Finding) -> str:
    return (
        f"[{finding.category}] {finding.path}:{finding.line} {finding.title}\n"
        f"  {finding.explanation}\n  Suggested: {finding.suggestion}"
    )


def fingerprint(blocking: Sequence[Finding]) -> str:
    text = "\n".join(sorted(f"{f.path}:{f.category}:{f.title}" for f in blocking))
    return FINGERPRINT_PREFIX + hashlib.sha256(text.encode()).hexdigest()[:16]
