"""Checking an implementation against the approved specification.

Evidence is ranked. Contract and test results are facts a program can check; the compliance
agent's judgement is accepted only where it points at real code, and anything left over is
reported as *not verified*, never counted as a pass.
"""

import ast
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from factory.domain.enums import VerificationMethod

TRACE_PREFIX = "FACTORY-TRACE "
OPENAPI_PREFIX = "FACTORY-OPENAPI "
_METHODS = ("get", "put", "post", "delete", "patch", "options", "head")
_ASGI = re.compile(r"^[A-Za-z_][\w.]*:[A-Za-z_]\w*$")

# Run by the sandbox to export the real API of the generated app. `argv[1]` is "module:attr".
OPENAPI_EXPORT = (
    "import importlib, json, sys\n"
    "module, _, attr = sys.argv[1].partition(':')\n"
    "app = getattr(importlib.import_module(module), attr)\n"
    f"print('{OPENAPI_PREFIX}' + json.dumps(app.openapi()))\n"
)


def valid_asgi_target(value: str) -> bool:
    return bool(_ASGI.match(value))


# -- tests tied to criteria --------------------------------------------------------------


@dataclass(frozen=True)
class TestOutcome:
    __test__ = False  # not a pytest class

    id: str
    outcome: str
    acs: tuple[str, ...]


@dataclass(frozen=True)
class Trace:
    collected: int
    tests: tuple[TestOutcome, ...]


def parse_trace(output: str) -> Trace | None:
    """The last FACTORY-TRACE line of a pytest run, or None if the run printed none."""
    for line in reversed(output.splitlines()):
        if line.startswith(TRACE_PREFIX):
            try:
                data = json.loads(line[len(TRACE_PREFIX) :])
                tests = tuple(
                    TestOutcome(t["id"], t["outcome"], tuple(t["acs"])) for t in data["tests"]
                )
                return Trace(int(data["collected"]), tests)
            except (ValueError, KeyError, TypeError):
                return None
    return None


class Basis(StrEnum):
    TESTS = "tests"
    CONTRACT = "contract"
    AGENT = "agent"
    NONE = "none"


class Status(StrEnum):
    VERIFIED = "verified"
    FAILED = "failed"
    NOT_VERIFIED = "not_verified"


@dataclass(frozen=True)
class CriterionStatus:
    key: str
    status: Status
    basis: Basis
    detail: str


def criteria_from_tests(
    criteria: Sequence[Mapping[str, str]], trace: Trace | None
) -> dict[str, CriterionStatus]:
    """Test-verified criteria need at least one passing test tagged with the key, and no
    tagged test that fails, errors or is skipped."""
    result: dict[str, CriterionStatus] = {}
    for c in criteria:
        key = c["key"]
        if c["verification"] != VerificationMethod.TEST:
            continue
        tagged = [t for t in (trace.tests if trace else ()) if key in t.acs]
        bad = [t for t in tagged if t.outcome != "passed"]
        if not tagged:
            result[key] = CriterionStatus(
                key, Status.FAILED, Basis.TESTS, "no test is tagged with it"
            )
        elif bad:
            names = ", ".join(f"{t.id} ({t.outcome})" for t in bad[:3])
            result[key] = CriterionStatus(key, Status.FAILED, Basis.TESTS, f"not passing: {names}")
        else:
            result[key] = CriterionStatus(
                key, Status.VERIFIED, Basis.TESTS, f"{len(tagged)} passing test(s)"
            )
    return result


# -- the approved API against the real one -------------------------------------------------


def _operations(document: Mapping[str, Any]) -> dict[tuple[str, str], Mapping[str, Any]]:
    found: dict[tuple[str, str], Mapping[str, Any]] = {}
    for path, item in (document.get("paths") or {}).items():
        for method in _METHODS:
            if isinstance(item, dict) and isinstance(item.get(method), dict):
                found[(method.upper(), path)] = item[method]
    return found


def diff_openapi(approved: Mapping[str, Any], actual: Mapping[str, Any]) -> list[str]:
    """Differences that make the running app not match the approved contract."""
    want, have = _operations(approved), _operations(actual)
    problems: list[str] = []
    for (method, path), operation in sorted(want.items()):
        label = f"{method} {path}"
        if (method, path) not in have:
            problems.append(f"{label} is in the approved contract but not implemented")
            continue
        real = have[(method, path)]
        if (a := operation.get("operationId")) and real.get("operationId") != a:
            problems.append(f"{label} has operationId {real.get('operationId')!r}, approved {a!r}")
        missing = set(map(str, operation.get("responses", {}))) - set(
            map(str, real.get("responses", {}))
        )
        if missing:
            problems.append(f"{label} does not declare approved response(s) {sorted(missing)}")
        approved_params = {
            (p.get("name"), p.get("in"))
            for p in operation.get("parameters", [])
            if p.get("required")
        }
        actual_params = {(p.get("name"), p.get("in")) for p in real.get("parameters", [])}
        if lost := sorted(map(str, approved_params - actual_params)):
            problems.append(f"{label} lacks required parameter(s) {lost}")
        if bool(operation.get("requestBody")) != bool(real.get("requestBody")):
            problems.append(f"{label} differs from the contract in whether it takes a body")
    problems += [
        f"{m} {p} is implemented but not in the approved contract"
        for (m, p) in sorted(have.keys() - want.keys())
    ]
    return problems


# -- tests written by the Testing agent ----------------------------------------------------


@dataclass(frozen=True)
class TestModule:
    __test__ = False

    tags: dict[str, list[str]]  # criterion key -> tests tagged with it
    problems: list[str]


def _ac_keys(decorator: ast.expr) -> list[str] | None:
    """Keys of a `@pytest.mark.ac("K", ...)` decorator, or None if it is something else."""
    if not isinstance(decorator, ast.Call):
        return None
    target = ast.unparse(decorator.func)
    if target not in {"pytest.mark.ac", "mark.ac"}:
        return None
    return [
        a.value for a in decorator.args if isinstance(a, ast.Constant) and isinstance(a.value, str)
    ]


_SKIPPING = {
    "pytest.mark.skip",
    "pytest.mark.skipif",
    "pytest.mark.xfail",
    "mark.skip",
    "mark.skipif",
    "mark.xfail",
}
_SKIP_CALLS = {"pytest.skip", "pytest.xfail", "pytest.importorskip", "pytest.fail"}


def check_test_module(source: str, path: str, known_keys: set[str]) -> TestModule:
    """Static checks on a test file that hold whatever the implementation does."""
    problems: list[str] = []
    tags: dict[str, list[str]] = {}
    try:
        tree = ast.parse(source, path)
    except SyntaxError as exc:
        return TestModule({}, [f"{path}:{exc.lineno}: {exc.msg}"])
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and ast.unparse(node.func) in _SKIP_CALLS:
            problems.append(f"{path}:{node.lineno}: {ast.unparse(node.func)} hides a test")
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            for decorator in node.decorator_list:
                name = ast.unparse(decorator.func if isinstance(decorator, ast.Call) else decorator)
                if name in _SKIPPING:
                    problems.append(f"{path}:{decorator.lineno}: {name} disables {node.name}")
            if node.name.startswith("test"):
                keys = [k for d in node.decorator_list for k in (_ac_keys(d) or [])]
                for key in keys:
                    if key not in known_keys:
                        problems.append(
                            f"{path}:{node.lineno}: {node.name} cites unknown criterion {key!r}"
                        )
                    tags.setdefault(key, []).append(node.name)
                assertions = any(
                    isinstance(n, ast.Assert)
                    or (isinstance(n, ast.Call) and "raises" in ast.unparse(n.func))
                    for n in ast.walk(node)
                )
                if not assertions:
                    problems.append(f"{path}:{node.lineno}: {node.name} asserts nothing")
    return TestModule(tags, problems)


# -- the Compliance agent's report -----------------------------------------------------------


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Evidence(_Out):
    path: str
    line: int
    quote: str


class Verdict(_Out):
    key: str
    verdict: Literal["met", "not_met", "not_verified"]
    reasoning: str
    evidence: list[Evidence]


class ComplianceReport(_Out):
    verdicts: list[Verdict]
    # Places where the specification and the code cannot both be right.
    spec_conflicts: list[str]


def evidence_problem(
    evidence: Evidence, read_lines: Callable[[str], list[str] | None]
) -> str | None:
    """Whether the cited line really exists and contains the quoted text."""
    lines = read_lines(evidence.path)
    if lines is None:
        return f"{evidence.path} does not exist"
    if not 1 <= evidence.line <= len(lines):
        return f"{evidence.path} has no line {evidence.line}"
    window = " ".join(lines[max(0, evidence.line - 2) : evidence.line + 1])
    if not evidence.quote.strip() or evidence.quote.strip() not in window:
        return f"line {evidence.line} of {evidence.path} does not contain the quoted text"
    return None


def criteria_from_agent(
    keys: Sequence[str],
    report: ComplianceReport | None,
    read_lines: Callable[[str], list[str] | None],
) -> dict[str, CriterionStatus]:
    """A verdict counts only with evidence that checks out: a 'met' without it is not verified."""
    by_key = {v.key: v for v in (report.verdicts if report else [])}
    result: dict[str, CriterionStatus] = {}
    for key in keys:
        verdict = by_key.get(key)
        if verdict is None or verdict.verdict == "not_verified":
            result[key] = CriterionStatus(key, Status.NOT_VERIFIED, Basis.NONE, "no verdict")
            continue
        if verdict.verdict == "not_met":
            detail = verdict.reasoning[:300]
            result[key] = CriterionStatus(key, Status.FAILED, Basis.AGENT, detail)
            continue
        problems = [p for e in verdict.evidence if (p := evidence_problem(e, read_lines))]
        if not verdict.evidence or problems:
            why = problems[0] if problems else "no evidence cited"
            result[key] = CriterionStatus(
                key, Status.NOT_VERIFIED, Basis.NONE, f"met without valid evidence: {why}"
            )
        else:
            result[key] = CriterionStatus(
                key, Status.VERIFIED, Basis.AGENT, verdict.reasoning[:300]
            )
    return result
