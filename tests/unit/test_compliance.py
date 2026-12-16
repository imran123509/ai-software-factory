import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from factory.agents.schema import strict_json_schema
from factory.domain.compliance import (
    ComplianceReport,
    Evidence,
    Status,
    Trace,
    Verdict,
    check_test_module,
    criteria_from_agent,
    criteria_from_tests,
    diff_openapi,
    evidence_problem,
    parse_trace,
    valid_asgi_target,
)
from factory.domain.compliance import TestOutcome as Outcome

PLUGIN_DIR = Path(__file__).resolve().parents[2] / "docker" / "sandbox"

CRITERIA = [
    {"key": "AC-1", "verification": "test"},
    {"key": "AC-2", "verification": "test"},
    {"key": "AC-3", "verification": "review"},
]


def trace(*tests: tuple[str, str, tuple[str, ...]]) -> Trace:
    return Trace(len(tests), tuple(Outcome(*t) for t in tests))


def test_the_report_is_a_valid_strict_schema() -> None:
    assert strict_json_schema(ComplianceReport)["type"] == "object"


def test_test_criteria_need_passing_tagged_tests() -> None:
    result = criteria_from_tests(
        CRITERIA, trace(("t::a", "passed", ("AC-1",)), ("t::b", "passed", ()))
    )
    assert result["AC-1"].status == Status.VERIFIED
    assert result["AC-2"].status == Status.FAILED
    assert "no test is tagged" in result["AC-2"].detail
    assert "AC-3" not in result  # not a test-verified criterion


@pytest.mark.parametrize("outcome", ["failed", "error", "skipped"])
def test_one_bad_tagged_test_fails_the_criterion_even_if_others_pass(outcome: str) -> None:
    result = criteria_from_tests(
        CRITERIA[:1], trace(("t::a", "passed", ("AC-1",)), ("t::b", outcome, ("AC-1",)))
    )
    assert result["AC-1"].status == Status.FAILED
    assert f"t::b ({outcome})" in result["AC-1"].detail


def test_no_trace_means_nothing_is_verified() -> None:
    result = criteria_from_tests(CRITERIA, None)
    assert {r.status for r in result.values()} == {Status.FAILED}


def test_the_trace_line_is_parsed_and_garbage_is_ignored() -> None:
    payload = {"collected": 1, "tests": [{"id": "t::a", "outcome": "passed", "acs": ["AC-1"]}]}
    out = f"noise\nFACTORY-TRACE {json.dumps(payload)}\n"
    assert parse_trace(out) == trace(("t::a", "passed", ("AC-1",)))
    assert parse_trace("no trace here") is None
    assert parse_trace("FACTORY-TRACE {not json") is None
    assert parse_trace('FACTORY-TRACE {"collected": 1}') is None


def test_the_real_plugin_reports_every_outcome(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_demo.py").write_text(
        "import pytest\n"
        "@pytest.mark.ac('AC-1')\ndef test_ok(): assert True\n"
        "@pytest.mark.ac('AC-2')\ndef test_bad(): assert False\n"
        "@pytest.mark.ac('AC-3')\n@pytest.mark.skip\ndef test_skipped(): pass\n"
        "def test_untagged(): pass\n"
        "@pytest.fixture\ndef broken(): raise RuntimeError\n"
        "@pytest.mark.ac('AC-4', 'AC-5')\ndef test_setup_error(broken): pass\n"
    )
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "factory_trace", "-p", "no:cacheprovider"],
        cwd=tmp_path,
        env={**__import__("os").environ, "PYTHONPATH": str(PLUGIN_DIR)},
        capture_output=True,
        text=True,
        check=False,
    )
    parsed = parse_trace(done.stdout)
    assert parsed is not None
    assert parsed.collected == 5
    got = {t.id.split("::")[1]: (t.outcome, t.acs) for t in parsed.tests}
    assert got == {
        "test_ok": ("passed", ("AC-1",)),
        "test_bad": ("failed", ("AC-2",)),
        "test_skipped": ("skipped", ("AC-3",)),
        "test_untagged": ("passed", ()),
        "test_setup_error": ("error", ("AC-4", "AC-5")),
    }


def operation(**extra: Any) -> dict[str, Any]:
    return {"operationId": "createThing", "responses": {"201": {}, "422": {}}, **extra}


def api(**paths: Any) -> dict[str, Any]:
    return {"openapi": "3.1.0", "paths": paths}


def test_a_matching_api_has_no_differences() -> None:
    approved = api(**{"/things": {"post": operation(requestBody={"x": 1})}})
    actual = api(**{"/things": {"post": operation(requestBody={"y": 2})}})
    assert diff_openapi(approved, actual) == []


def test_every_kind_of_api_drift_is_found() -> None:
    approved = api(
        **{
            "/things": {"post": operation(requestBody={"x": 1}), "get": operation()},
            "/things/{id}": {
                "get": operation(parameters=[{"name": "id", "in": "path", "required": True}])
            },
        }
    )
    actual = api(
        **{
            "/things": {
                "post": {"operationId": "other", "responses": {"201": {}}},
                "get": operation(requestBody={"x": 1}),
            },
            "/things/{id}": {"get": operation()},
            "/admin": {"get": operation()},
        }
    )
    problems = " | ".join(diff_openapi(approved, actual))
    for expected in (
        "operationId 'other'",
        "response(s) ['422']",
        "whether it takes a body",
        "lacks required parameter(s)",
        "GET /admin is implemented but not in the approved contract",
    ):
        assert expected in problems
    missing = diff_openapi(approved, api())
    assert any("not implemented" in p for p in missing)


@pytest.mark.parametrize(
    ("value", "ok"),
    [("app.main:app", True), ("main:app", True), ("app.main", False), ("a b:c", False),
     ("app.main:app; rm -rf /", False), ("", False)],
)  # fmt: skip
def test_the_app_entry_point_must_look_like_module_colon_name(value: str, ok: bool) -> None:
    assert valid_asgi_target(value) is ok


def test_test_modules_are_checked_statically() -> None:
    source = (
        "import pytest\n"
        "@pytest.mark.ac('AC-1')\n"
        "def test_a():\n    assert 1\n"
        "@pytest.mark.ac('AC-9')\n"
        "def test_b():\n    assert 1\n"
        "@pytest.mark.skip\n@pytest.mark.ac('AC-2')\n"
        "def test_c():\n    assert 1\n"
        "@pytest.mark.ac('AC-2')\n"
        "def test_d():\n    pytest.skip('later')\n    assert 1\n"
        "@pytest.mark.ac('AC-2')\n"
        "def test_e():\n    pass\n"
        "@pytest.mark.ac('AC-2')\n"
        "async def test_f():\n    with pytest.raises(ValueError):\n        raise ValueError\n"
    )
    result = check_test_module(source, "tests/t.py", {"AC-1", "AC-2"})
    problems = " | ".join(result.problems)
    assert "unknown criterion 'AC-9'" in problems
    assert "pytest.mark.skip disables test_c" in problems
    assert "pytest.skip hides a test" in problems
    assert "test_e asserts nothing" in problems
    assert "test_f" not in problems  # pytest.raises counts as an assertion
    assert set(result.tags) == {"AC-1", "AC-9", "AC-2"}


def test_a_syntax_error_in_a_test_file_is_reported() -> None:
    result = check_test_module("def test_a(:\n", "tests/t.py", set())
    assert result.problems
    assert result.tags == {}


FILE = ["def create():", "    return {'id': 1}  # created", "", "def read(): ..."]


def reader(path: str) -> list[str] | None:
    return FILE if path == "src/a.py" else None


@pytest.mark.parametrize(
    ("evidence", "expected"),
    [
        (Evidence(path="src/a.py", line=2, quote="return {'id': 1}"), None),
        (Evidence(path="src/a.py", line=1, quote="return {'id': 1}"), None),  # neighbouring line
        (Evidence(path="src/missing.py", line=1, quote="x"), "does not exist"),
        (Evidence(path="src/a.py", line=99, quote="x"), "has no line 99"),
        (Evidence(path="src/a.py", line=4, quote="invented code"), "does not contain"),
        (Evidence(path="src/a.py", line=2, quote="   "), "does not contain"),
    ],
)
def test_evidence_must_point_at_real_code(evidence: Evidence, expected: str | None) -> None:
    problem = evidence_problem(evidence, reader)
    assert (problem is None) if expected is None else (expected in (problem or ""))


def test_a_met_verdict_without_valid_evidence_is_not_verified() -> None:
    good = Evidence(path="src/a.py", line=2, quote="return {'id': 1}")
    fake = Evidence(path="src/a.py", line=4, quote="invented")
    report = ComplianceReport(
        verdicts=[
            Verdict(key="A", verdict="met", reasoning="ok", evidence=[good]),
            Verdict(key="B", verdict="met", reasoning="trust me", evidence=[]),
            Verdict(key="C", verdict="met", reasoning="ok", evidence=[good, fake]),
            Verdict(key="D", verdict="not_met", reasoning="missing check", evidence=[]),
            Verdict(key="E", verdict="not_verified", reasoning="unclear", evidence=[]),
        ],
        spec_conflicts=[],
    )
    result = criteria_from_agent(["A", "B", "C", "D", "E", "F"], report, reader)
    assert {k: r.status for k, r in result.items()} == {
        "A": Status.VERIFIED,
        "B": Status.NOT_VERIFIED,
        "C": Status.NOT_VERIFIED,
        "D": Status.FAILED,
        "E": Status.NOT_VERIFIED,
        "F": Status.NOT_VERIFIED,  # the agent said nothing
    }
    assert "no evidence cited" in result["B"].detail
    assert criteria_from_agent(["A"], None, reader)["A"].status == Status.NOT_VERIFIED


@pytest.mark.parametrize(
    "decorator",
    ["pytest.mark.skip", "pytest.mark.skipif(True)", "pytest.mark.xfail",
     "mark.skip", "mark.skipif(True)", "mark.xfail"],
)  # fmt: skip
def test_every_way_of_disabling_a_test_by_marker_is_rejected(decorator: str) -> None:
    source = f"@{decorator}\ndef test_x():\n    assert 1\n"
    problems = check_test_module(source, "tests/test_x.py", set()).problems
    assert any("disables test_x" in p for p in problems), problems


@pytest.mark.parametrize("call", ["skip", "xfail", "importorskip", "fail"])
def test_every_way_of_bailing_out_of_a_test_is_rejected(call: str) -> None:
    source = f"def test_x():\n    pytest.{call}('x')\n    assert 1\n"
    problems = check_test_module(source, "tests/test_x.py", set()).problems
    assert f"pytest.{call} hides a test" in " ".join(problems), problems
