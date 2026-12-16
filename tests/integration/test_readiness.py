"""The gate rules the end-to-end run depends on, and the operator's tools."""

import json
import re
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import planned, start_run
from samples import design, openapi
from typer.testing import CliRunner

from factory.api.app import create_app
from factory.cli import app as cli
from factory.composition import build_handler
from factory.config import LLMSettings, Settings
from factory.doctor import run_checks
from factory.domain.design import check_design
from factory.domain.enums import FailureClass, GateOutcome
from factory.domain.results import Validation, verification_failure
from factory.llm.fake import FakeProvider
from factory.operator_cli import _printable
from factory.orchestration.runs import RunService
from factory.persistence.db import SessionFactory
from factory.roles.gates import PYTHON_GATES, without_tests_for
from factory.sandbox.base import SandboxPolicy, ScriptedSandbox


def test_only_a_named_gate_may_have_had_nothing_to_check() -> None:
    skipped = (Validation("tests", GateOutcome.SKIPPED),)
    assert verification_failure(skipped, may_skip=frozenset({"tests"})) is None
    for allowed in (frozenset(), frozenset({"lint"})):
        failure = verification_failure(skipped, may_skip=allowed)
        assert failure and failure.failure_class == FailureClass.GATE
    failed = (Validation("tests", GateOutcome.FAILED),)
    assert verification_failure(failed, may_skip=frozenset({"tests"}))
    # A sandbox that broke is still an infrastructure failure, whatever was also skipped.
    broken = (*skipped, Validation("lint", GateOutcome.ERROR))
    failure = verification_failure(broken, may_skip=frozenset({"tests"}))
    assert failure and failure.failure_class == FailureClass.INFRASTRUCTURE


def test_acceptance_tests_wait_for_the_code_they_test(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    header = "import pytest\n\n\n"
    tagged = '@pytest.mark.ac("{}")\ndef test_it() -> None:\n    assert True\n'
    (tmp_path / "tests" / "test_later.py").write_text(header + tagged.format("AC-2"))
    (tmp_path / "tests" / "test_now.py").write_text(header + tagged.format("AC-1"))
    (tmp_path / "tests" / "test_unit.py").write_text("def test_x() -> None:\n    assert True\n")

    gates = without_tests_for(PYTHON_GATES, tmp_path, {"AC-2"})
    [tests] = [g for g in gates if g.name == "tests"]
    assert [a for a in tests.argv if a.startswith("--ignore=")] == ["--ignore=tests/test_later.py"]
    others = [g for g in gates if g.name != "tests"]
    assert others == [g for g in PYTHON_GATES if g.name != "tests"]
    assert without_tests_for(PYTHON_GATES, tmp_path, set()) == PYTHON_GATES


@pytest.mark.parametrize("missing", ["/health", "/metrics"])
def test_a_design_without_monitoring_endpoints_is_refused(missing: str) -> None:
    document = openapi()
    del document["paths"][missing]
    problems = check_design(
        design(openapi_json=json.dumps(document)), {"FR-1", "FR-2", "NFR-1"}, {"FR-1"}
    )
    assert any(missing in p for p in problems)


def test_without_a_sandbox_no_agent_that_touches_code_exists(
    sessions: SessionFactory, database_url: str
) -> None:
    settings = Settings(database_url=database_url, _env_file=None)
    llm = LLMSettings(_env_file=None)

    def roles(sandbox: Any) -> set[str]:
        handler = build_handler(sessions, settings, llm, FakeProvider([]), sandbox, SandboxPolicy())
        return set(handler._roles)

    assert roles(None) == {"requirement", "architect", "planner"}
    assert roles(ScriptedSandbox(lambda *_: None)) - roles(None) == {  # type: ignore[arg-type,return-value]
        "developer",
        "test_author",
        "verifier",
    }


async def test_metrics_report_spend_and_outcomes_without_ids(
    runs: RunService, database_url: str, sessions: SessionFactory
) -> None:
    run = await start_run(runs, planned("a"))
    settings = Settings(database_url=database_url, api_token="t" * 40, _env_file=None)
    transport = httpx.ASGITransport(create_app(settings))
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        text = (await client.get("/metrics")).text
    for name in (
        "factory_llm_cost_usd 0.0",
        'factory_llm_tokens{kind="input"}',
        'factory_failed_attempts{class="gate"}',
        'factory_runs{status="executing"} 1.0',
    ):
        assert name in text
    assert str(run.id) not in text


async def test_the_doctor_names_what_is_missing(
    database_url: str, sessions: SessionFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    checks = {
        c.name: c for c in await run_checks(Settings(database_url=database_url, _env_file=None))
    }
    assert checks["database"].ok, checks["database"].detail
    assert not checks["claude key"].ok and not checks["claude key"].required
    unreachable = "postgresql+asyncpg://x:secret-password@127.0.0.1:1/x"
    [database, *_] = await run_checks(Settings(database_url=unreachable, _env_file=None))
    assert not database.ok and database.required
    assert "secret-password" not in database.detail


def test_a_run_can_be_started_and_approved_from_the_command_line(
    sessions: SessionFactory,
    database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FACTORY_DATABASE_URL", database_url)
    monkeypatch.chdir(tmp_path)
    requirement = tmp_path / "req.md"
    requirement.write_text("Build \x1b[2Ja thing.", encoding="utf-8")
    runner = CliRunner()

    def run(*args: str, exit_code: int = 0) -> str:
        result = runner.invoke(cli, list(args))
        assert result.exit_code == exit_code, (result.output, result.exception)
        return result.output

    out = run("submit", str(requirement), "--project", "demo", "--budget", "3")
    run_id = re.search(r"run ([0-9a-f-]{36})", out)
    assert run_id and "analyzing" in out and "$3.00" in out
    assert "requirement-1" in run("status", run_id[1])
    report = json.loads(run("report", run_id[1], "--json"))
    assert Decimal(report["budget_usd"]) == 3 and report["criteria"] is None
    assert "not verified yet" in run("report", run_id[1])
    run("approve", run_id[1], "--hash", "nonsense", exit_code=1)  # not an approval
    run("answer", run_id[1], "no-equals-sign", exit_code=2)
    assert "cancelled" in run("cancel", run_id[1])


def test_model_text_cannot_drive_the_terminal() -> None:
    shown = _printable("ok\x1b[2J\x07 sk-" + "ant-" + "a1" * 16 + "\nnext")
    assert "\x1b" not in shown and "\x07" not in shown
    assert "a1a1" not in shown and shown.endswith("\nnext")
