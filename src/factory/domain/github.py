"""What the factory is willing to say to GitHub. Pure functions, no network.

Titles, criteria and findings are written by models, from input the factory does not trust,
and are shown to people in a tool that acts on what it reads: an `@name` notifies someone,
`fixes #1` closes an issue on merge, and a remote image is fetched by whoever views it.
"""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from factory.domain.errors import InvalidDocumentError
from factory.domain.secrets import redact

MAX_BODY = 60_000  # GitHub refuses more than 65536 characters
MAX_TITLE = 200
_ZWSP = "​"
_REPO_URL = re.compile(
    r"https://github\.com/([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9._-]{1,100}?)(?:\.git)?/?"
)


@dataclass(frozen=True)
class RepoRef:
    owner: str
    name: str

    @property
    def clone_url(self) -> str:
        return f"https://github.com/{self.owner}/{self.name}.git"


def parse_repo_url(url: str) -> RepoRef:
    """Only a plain github.com repository: the token is sent to whatever this names."""
    match = _REPO_URL.fullmatch(url)
    if not match or match.group(2) in (".", ".."):
        raise InvalidDocumentError("repo_url must look like https://github.com/owner/repository")
    return RepoRef(match.group(1), match.group(2))


def neutralize(text: object, limit: int = 500) -> str:
    """One line of inert Markdown."""
    line = " ".join(redact(str(text)).split())
    line = "".join(c for c in line if c.isprintable())
    if len(line) > limit:
        line = line[: limit - 1] + "…"
    line = line.replace("&", "&amp;").replace("<", "&lt;")
    line = line.replace("@", "@" + _ZWSP).replace("#", "#" + _ZWSP)
    line = re.sub(r"(?i)\bGH-(?=\d)", lambda m: m.group(0)[:2] + _ZWSP + "-", line)
    line = line.replace("://", ":" + _ZWSP + "//").replace("www.", "www" + _ZWSP + ".")
    return line.replace("![", "!" + _ZWSP + "[").replace("](", "]" + _ZWSP + "(")


@dataclass(frozen=True)
class TaskLine:
    key: str
    title: str
    gates: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class PullReport:
    run_id: str
    requirement: str
    tasks: Sequence[TaskLine]
    verification: Mapping[str, Any]
    spent_usd: Decimal
    budget_usd: Decimal
    behind: int = 0  # commits on the base branch that the verified code does not contain


def pull_title(report: PullReport) -> str:
    first = next((line for line in report.requirement.splitlines() if line.strip()), "")
    return neutralize(f"Factory: {first.lstrip('# ')}", MAX_TITLE)


def _criteria(verification: Mapping[str, Any]) -> list[str]:
    criteria = verification.get("criteria", {})
    lines: list[str] = []
    for status, heading in (
        ("not_verified", "Not verified: check these yourself"),
        ("failed", "Failed"),
        ("verified", "Verified"),
    ):
        if entries := criteria.get(status):
            lines += ["", f"### {heading}", ""]
            lines += [
                f"- **{neutralize(c['key'], 80)}** ({neutralize(c['basis'], 40)}): "
                f"{neutralize(c['detail'])}"
                for c in entries
            ]
    return lines


def pull_body(report: PullReport) -> str:
    verification = report.verification
    lines = [
        "Built by the AI software factory. **Nothing here has been reviewed by a person.**",
    ]
    if report.behind:
        lines += [
            "",
            f"> **The base branch has {report.behind} newer commit(s)** that verification did "
            "not include. This pull request is a draft for that reason.",
        ]
    lines += ["", "## Acceptance criteria", *_criteria(verification)]
    if findings := verification.get("review_findings"):
        lines += ["", "## Review findings left open", ""]
        lines += [
            f"- {neutralize(f.get('severity', ''), 20)}: {neutralize(f.get('path', ''), 200)}: "
            f"{neutralize(f.get('problem', f))}"
            for f in findings
        ]
    lines += ["", "## Run-level checks", ""]
    lines += [
        f"- {neutralize(g, 40)}: {neutralize(o, 20)}"
        for g, o in verification.get("gates", {}).items()
    ]
    lines += [
        "- tests ran without real PostgreSQL, Redis or Kafka servers",
        f"- tests collected: {int(verification.get('tests_collected', 0))}",
        f"- API contract compared: {'yes' if verification.get('contract_checked') else 'no'}",
    ]
    if flaky := verification.get("flaky"):
        lines.append(f"- flaky: {neutralize(flaky)}")
    lines += ["", "## Tasks", ""]
    for task in report.tasks:
        gates = ", ".join(f"{neutralize(g, 40)} {neutralize(o, 20)}" for g, o in task.gates.items())
        lines.append(f"- **{neutralize(task.key, 64)}** {neutralize(task.title, 200)} — {gates}")
    footer = (
        f"\n\nRun `{report.run_id}`, model cost ${report.spent_usd:.2f} "
        f"of ${report.budget_usd:.2f}."
    )
    body = "\n".join(lines)
    if len(body) + len(footer) > MAX_BODY:
        cut = "\n\n**Truncated. The full report is in the factory's run events.**"
        body = body[: MAX_BODY - len(footer) - len(cut)] + cut
    return body + footer
