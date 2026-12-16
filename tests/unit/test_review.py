import subprocess
import sys
from decimal import Decimal
from pathlib import Path

from factory.config import LLMSettings
from factory.domain.review import Finding, ReviewReport, fingerprint, sort_findings
from factory.domain.secrets import scan_patch
from factory.evals.harness import grade_review, run_review_evals, select_review_cases
from factory.evals.review_cases import REVIEW_CASES
from factory.llm.fake import FakeProvider, text_response
from factory.roles.gates import PYTHON_GATES


def patch(path: str, *lines: str, start: int = 1) -> str:
    added = "\n".join(f"+{line}" for line in lines)
    return (
        f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n"
        f"@@ -0,0 +{start},{len(lines)} @@\n{added}\n"
    )


# Assembled at run time so this file holds nothing a scanner would flag.
AWS = "AKIA" + "ABCDEFGHIJKLMNOP"
GITHUB = "ghp_" + "a1" * 20
MODEL_KEY = "sk-" + "ant-" + "z9" * 16
PEM = "-----BEGIN " + "RSA PRIVATE KEY-----"


def test_well_known_credentials_are_found_anywhere_with_their_line() -> None:
    for secret in (AWS, GITHUB, MODEL_KEY, PEM):
        for path in ("src/app/a.py", "tests/test_a.py", "docs/setup.md"):
            [found] = scan_patch(patch(path, "ok = 1", f"x = '{secret}'", start=10))
            assert (found.path, found.line) == (path, 11)
            assert secret not in str(found)  # the report never repeats the value


def test_literal_assignments_are_flagged_outside_tests() -> None:
    for line in (
        'DB_PASSWORD = "s3cr3t-pa55word"',
        "api_key: str = 'abcd1234efgh5678'",
        '  "client_secret": "qwertyuiop123",',
    ):
        assert [f.rule for f in scan_patch(patch("src/app/c.py", line))] == [
            "hard-coded credential"
        ], line
        assert scan_patch(patch("tests/test_c.py", line)) == []


def test_placeholders_and_references_are_not_credentials() -> None:
    for line in (
        'password = os.environ["DB_PASSWORD"]',
        'password = "${DB_PASSWORD}"',
        'password = "change-me-please"',
        'password = "<your password>"',
        "password_field = form.password",
        'PASSWORD_HEADER = "x y"',
    ):
        assert scan_patch(patch("src/app/c.py", line)) == [], line


def test_only_added_lines_count_and_numbering_follows_context() -> None:
    diff = (
        "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n"
        f"@@ -5,3 +5,3 @@\n context = 1\n-old = '{AWS}'\n+new = 2\n+bad = '{AWS}'\n"
    )
    assert [(f.path, f.line) for f in scan_patch(diff)] == [("src/a.py", 7)]


def finding(**changes: object) -> Finding:
    base = Finding(
        severity="high",
        category="correctness",
        path="src/a.py",
        line=2,
        quote="return 1",
        title="wrong",
        explanation="it is wrong",
        suggestion="fix it",
    )
    return base.model_copy(update=changes)


LINES = {"src/a.py": ["def f():", "    return 1"], "src/b.py": ["x = 1"]}


def test_only_a_high_finding_with_real_evidence_on_changed_code_blocks() -> None:
    findings = [
        finding(),
        finding(severity="medium"),
        finding(path="src/b.py", line=1, quote="x = 1"),  # not part of the change
        finding(quote="return 2"),
        finding(line=40),
        finding(path="src/ghost.py"),
    ]
    found = sort_findings(findings, {"src/a.py", "src/ghost.py"}, LINES.get)
    assert found.blocking == (findings[0],)
    reasons = [why for _, why in found.advisory]
    assert reasons[0] == "medium severity"
    assert "did not touch" in reasons[1]
    assert all("evidence" in r for r in reasons[2:])
    assert len(reasons) == 5


def test_the_fingerprint_ignores_order_and_wording_details() -> None:
    a, b = finding(), finding(title="other")
    assert fingerprint([a, b]) == fingerprint([b, a])
    assert fingerprint([a]) == fingerprint([finding(explanation="said differently", line=1)])
    assert fingerprint([a]) != fingerprint([b])


def test_the_security_gate_cannot_be_switched_off_by_the_project(tmp_path: Path) -> None:
    """Run the real gate command with the real ruff."""
    [gate] = [g for g in PYTHON_GATES if g.name == "security"]
    # `--select` on the command line already beats a plain `ignore`; per-file ignores do not
    # give way to it, so only `--isolated` stops the project using them.
    (tmp_path / "pyproject.toml").write_text(
        '[tool.ruff.lint]\nignore = ["S"]\n[tool.ruff.lint.per-file-ignores]\n"app.py" = ["S"]\n'
    )
    (tmp_path / "app.py").write_text(
        "import subprocess\n\n\ndef run(c: str) -> None:\n"
        "    subprocess.run(c, shell=True)  # noqa\n"
    )
    result = subprocess.run(
        [sys.executable, "-m", *gate.argv], cwd=tmp_path, capture_output=True, text=True
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "S602" in result.stdout


def report(*findings: Finding) -> str:
    return ReviewReport(findings=list(findings), summary="s").model_dump_json()


def test_review_cases_are_graded_as_production_would_judge_them(tmp_path: Path) -> None:
    case = next(c for c in REVIEW_CASES if c.name == "off-by-one-page")
    path = tmp_path / "src/app/catalog/paging.py"
    path.parent.mkdir(parents=True)
    path.write_text(case.files["src/app/catalog/paging.py"])
    hit = finding(path="src/app/catalog/paging.py", line=6, quote="start = page * PAGE_SIZE")

    def passed(*findings: Finding) -> bool:
        parsed = ReviewReport(findings=list(findings), summary="")
        return all(c.passed for c in grade_review(case, parsed, tmp_path))

    assert passed(hit)
    assert not passed()
    assert not passed(hit.model_copy(update={"severity": "medium"}))
    assert not passed(hit.model_copy(update={"quote": "invented"}))

    clean = next(c for c in REVIEW_CASES if c.defect_path is None)
    assert all(
        c.passed for c in grade_review(clean, ReviewReport(findings=[], summary=""), tmp_path)
    )


def test_every_seeded_defect_points_at_lines_that_exist() -> None:
    for case in REVIEW_CASES:
        if case.defect_path:
            total = len(case.files[case.defect_path].splitlines())
            assert case.defect_lines.start >= 1, case.name
            assert case.defect_lines.stop <= total + 1, case.name


async def test_the_review_evaluation_runs_end_to_end_without_a_database() -> None:
    cases = select_review_cases(["off-by-one-page", "clean-change"])
    hit = finding(path="src/app/catalog/paging.py", line=6, quote="start = page * PAGE_SIZE")
    provider = FakeProvider([text_response(report(hit)), text_response(report())])
    result = await run_review_evals(
        provider, LLMSettings(_env_file=None), cases, budget_usd=Decimal(1)
    )
    assert [c.passed for c in result.cases] == [True, True]
    assert result.spent_usd > 0
    assert "+    start = page * PAGE_SIZE" in provider.requests[0].messages[0].text
    assert {t.name for t in provider.requests[0].tools} == {"read_file", "list_files", "search"}
