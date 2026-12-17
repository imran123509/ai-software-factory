import json
import re
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from factory.domain.change_policy import change_problems
from factory.domain.errors import InvalidDocumentError
from factory.domain.github import (
    MAX_BODY,
    PullReport,
    TaskLine,
    neutralize,
    parse_repo_url,
    pull_body,
    pull_title,
)
from factory.github.client import GitHubClient, GitHubError
from factory.github.install import FILES, install_templates
from factory.orchestration.publishing import ci_state
from factory.roles.gates import PYTHON_GATES

TOKEN = "test-token-value"
REPO = parse_repo_url("https://github.com/octo/demo")


@pytest.mark.parametrize(
    "url",
    ["https://github.com/octo/demo", "https://github.com/octo/demo.git",
     "https://github.com/octo/demo/"],
)  # fmt: skip
def test_github_repository_urls(url: str) -> None:
    assert parse_repo_url(url).clone_url == "https://github.com/octo/demo.git"


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/o/r",
        "https://github.com.evil.example/o/r",
        "https://evil.example/o/r",
        "https://user:pw@github.com/o/r",
        "https://github.com/o/r/../x",
        "https://github.com/o/..",
        "https://github.com/o/r?x=1",
        "git@github.com:o/r.git",
        "file:///tmp/r",
        "https://github.com/o/r\nhttps://evil.example",
    ],
)
def test_the_token_is_only_ever_aimed_at_a_github_repository(url: str) -> None:
    with pytest.raises(InvalidDocumentError):
        parse_repo_url(url)


def test_text_from_models_cannot_act_on_github() -> None:
    hostile = (
        "@octocat fixes #1 and GH-2 ![x](https://evil.example/?q=1) <img src=x> www.evil.example\n"
        "## Approved"
    )
    safe = neutralize(hostile)
    for trigger in ("@o", "#1", "GH-2", "![", "](", "://", "<", "www.e", "\n"):
        assert trigger not in safe


def report(**changes: Any) -> PullReport:
    values: dict[str, Any] = {
        "run_id": "r1",
        "requirement": "\n# Orders for @everyone\nmore",
        "tasks": [TaskLine("T1", "Build it", {"tests": "passed"})],
        "verification": {
            "criteria": {
                "verified": [{"key": "AC-1", "basis": "test", "detail": "1 passed"}],
                "not_verified": [{"key": "AC-2", "basis": "none", "detail": "no evidence"}],
            },
            "gates": {"tests": "passed"},
            "tests_collected": 3,
            "review_findings": [{"severity": "minor", "path": "a.py", "problem": "slow"}],
        },
        "spent_usd": Decimal("1.5"),
        "budget_usd": Decimal(50),
    }
    return PullReport(**{**values, **changes})


def test_the_pull_request_leads_with_what_was_not_verified() -> None:
    body = pull_body(report())
    assert body.index("AC-2") < body.index("AC-1")
    assert "Nothing here has been reviewed by a person" in body
    assert "slow" in body
    assert "tests passed" in body
    assert "$1.50" in body
    assert "newer commit" not in body
    assert "2 newer commit" in pull_body(report(behind=2))
    assert "@e" not in pull_title(report())


def test_an_enormous_report_still_fits() -> None:
    tasks = [TaskLine(f"T{i}", "x" * 200) for i in range(1000)]
    body = pull_body(report(tasks=tasks))
    assert len(body) <= MAX_BODY
    assert "Truncated" in body
    assert body.endswith("$50.00.")


def client(handler: Any) -> GitHubClient:
    return GitHubClient(TOKEN, transport=httpx.MockTransport(handler))


async def test_requests_go_to_the_api_with_the_token() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=[])

    assert await client(handler).find_open_pull(REPO, "factory/x/integration") is None
    [request] = seen
    assert request.url.host == "api.github.com"
    assert request.url.path == "/repos/octo/demo/pulls"
    assert request.url.params["head"] == "octo:factory/x/integration"
    assert request.headers["authorization"] == f"Bearer {TOKEN}"


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(422, json={"message": "Validation Failed", "errors": [{"message": "no"}]}),
        httpx.Response(500, text="<html>"),
        httpx.Response(301, headers={"location": "https://evil.example/"}),
    ],
)
async def test_refusals_are_reported_without_the_token(response: httpx.Response) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return response

    with pytest.raises(GitHubError) as caught:
        await client(handler).get_pull(REPO, 1)
    assert caught.value.status == response.status_code
    assert TOKEN not in str(caught.value)
    assert len(calls) == 1  # redirects are not followed


async def test_network_failures_are_github_errors() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    with pytest.raises(GitHubError, match="unreachable"):
        await client(handler).get_pull(REPO, 1)


def test_ci_is_only_passed_when_everything_succeeded() -> None:
    from factory.github.client import WorkflowRun

    ok = WorkflowRun("ci", "completed", "success")
    assert ci_state([]) == "none"
    assert ci_state([ok]) == "passed"
    assert ci_state([ok, WorkflowRun("a", "in_progress", None)]) == "pending"
    for conclusion in ("failure", "cancelled", "timed_out", "action_required", None):
        assert ci_state([ok, WorkflowRun("a", "completed", conclusion)]) == "failed"


def installed(tmp_path: Path) -> dict[str, str]:
    install_templates(tmp_path)
    return {name: (tmp_path / where).read_text(encoding="utf-8") for name, where in FILES.items()}


def test_templates_are_installed_once(tmp_path: Path) -> None:
    (tmp_path / "deploy").mkdir()
    (tmp_path / "deploy" / "compose.yaml").write_text("mine")
    with pytest.raises(FileExistsError):
        install_templates(tmp_path)
    assert not (tmp_path / ".github").exists()  # nothing was half written
    assert (tmp_path / "deploy" / "compose.yaml").read_text() == "mine"


def test_no_task_can_change_what_the_templates_install() -> None:
    for where in FILES.values():
        assert change_problems([where], lambda _: "x"), where


def test_ci_runs_the_gates_the_factory_ran(tmp_path: Path) -> None:
    files = installed(tmp_path)
    ci = files["ci.yml"]
    for gate in PYTHON_GATES:
        if gate.name != "syntax":
            argv = gate.argv[gate.argv.index("-m") - 1 :] if "-m" in gate.argv else gate.argv
            assert " ".join(argv) in ci, gate.name
    pins = lambda text: set(re.findall(r"[a-z0-9-]+==[0-9.]+", text))  # noqa: E731
    sandbox = pins(Path("docker/sandbox/Dockerfile").read_text(encoding="utf-8"))
    assert pins(files["requirements.txt"]) == sandbox
    assert pins(files["Dockerfile"]) <= sandbox


def test_unreviewed_code_gets_no_credentials_and_actions_are_pinned(tmp_path: Path) -> None:
    files = installed(tmp_path)
    ours = Path(".github/workflows/ci.yml").read_text(encoding="utf-8")
    for text in (files["ci.yml"], files["deploy.yml"], ours):
        assert "pull_request_target" not in text
        assert "contents: read" in text and ": write" not in text
        used = re.findall(r"uses: (\S+)", text)
        assert used and all(re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", u) for u in used)
    assert "secrets." not in files["ci.yml"] and "secrets." not in ours
    deploy = files["deploy.yml"]
    assert "pull_request" not in deploy and "push:" not in deploy
    assert "environment: production" in deploy
    script = deploy.split("run: |")[1]
    assert "${{" not in script  # secrets reach the shell as variables, never as code
    assert json.dumps(script).count("StrictHostKeyChecking=yes") == 1
