"""Finding credentials in a change, before it is merged or sent anywhere.

Pattern matching only: it catches well-known credential shapes and obvious literal
assignments, not every secret. The value found is never returned, so it cannot leak into a
log, a prompt or an error message.
"""

import re
from collections.abc import Iterator
from dataclasses import dataclass

# Shapes that are credentials wherever they appear, including in tests and documentation.
_KNOWN: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private key", re.compile(r"-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----")),
    ("AWS access key id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{50,})")),
    ("Anthropic or OpenAI style key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}")),
    ("Slack token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}")),
)
# A literal assigned to a secret-sounding name. Skipped in tests, which use made-up values.
_ASSIGNED = re.compile(
    r"""(?ix)\b\w*(?:password|passwd|secret|api_?key|access_?token|auth_?token)\w*
        ["']?\s*(?::\s*\w+\s*)?[=:]\s*["']([^"'\s]{8,})["']"""
)
_PLACEHOLDER = re.compile(
    r"(?i)^(?:\$|\{|<|%)|change[-_]?me|example|dummy|placeholder|x{4,}|\*{4,}"
)
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


@dataclass(frozen=True)
class SecretFinding:
    path: str
    line: int
    rule: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: looks like a {self.rule}"


def _added_lines(patch: str) -> Iterator[tuple[str, int, str]]:
    path, number, in_hunk = "", 0, False
    for line in patch.split("\n"):
        if line.startswith("diff --git "):
            in_hunk = False
        elif not in_hunk and line.startswith("+++ "):
            path = line[4:].removeprefix("b/").rstrip("\t\r")
        elif match := _HUNK.match(line):
            number, in_hunk = int(match.group(1)), True
        elif in_hunk and line.startswith("+"):
            yield path, number, line[1:]
            number += 1
        elif in_hunk and line.startswith(" "):
            number += 1


def _is_test(path: str) -> bool:
    parts = path.split("/")
    return parts[0] == "tests" or parts[-1].startswith(("test_", "conftest"))


def scan_patch(patch: str) -> list[SecretFinding]:
    """Credentials introduced by a unified diff. Only added lines are looked at."""
    found: list[SecretFinding] = []
    for path, number, text in _added_lines(patch):
        rule = next((name for name, pattern in _KNOWN if pattern.search(text)), None)
        if rule is None and not _is_test(path):
            assigned = _ASSIGNED.search(text)
            if assigned and not _PLACEHOLDER.search(assigned.group(1)):
                rule = "hard-coded credential"
        if rule:
            found.append(SecretFinding(path, number, rule))
    return found


# `scheme://user:password@host`, as in database and broker URLs.
_URL_PASSWORD = re.compile(r"(://[^/\s:@]*:)[^/\s@]+(@)")
_BEARER = re.compile(r"(?i)(\bbearer\s+)[A-Za-z0-9._~+/-]{8,}=*")


def redact(text: str) -> str:
    """`text` with recognisable credentials replaced."""
    for _, pattern in _KNOWN:
        text = pattern.sub("[redacted]", text)
    text = _URL_PASSWORD.sub(r"\1[redacted]\2", text)
    return _BEARER.sub(r"\1[redacted]", text)
