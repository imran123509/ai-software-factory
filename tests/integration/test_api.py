from collections.abc import AsyncIterator
from decimal import Decimal
from uuid import UUID

import pytest
from conftest import planned, spec_content, start_run
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from factory.api.app import create_app
from factory.config import Settings
from factory.domain.enums import FailureClass, TaskStatus
from factory.domain.results import Failure, StageResult
from factory.orchestration.runs import RunService
from factory.orchestration.scheduler import Scheduler
from factory.persistence.db import SessionFactory

TOKEN = "t" * 40


def settings(database_url: str, token: str | None = TOKEN) -> Settings:
    return Settings(
        _env_file=None,
        database_url=SecretStr(database_url),
        api_token=SecretStr(token) if token else None,
        operator_name="alice",
    )


@pytest.fixture
async def client(database_url: str, sessions: SessionFactory) -> AsyncIterator[AsyncClient]:
    app = create_app(settings(database_url))
    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            headers={"Authorization": f"Bearer {TOKEN}"},
        ) as client,
    ):
        yield client


@pytest.mark.parametrize("token", [None, "short"])
def test_api_refuses_to_start_without_a_strong_token(token: str | None) -> None:
    with pytest.raises(ValueError, match="FACTORY_API_TOKEN"):
        create_app(settings("postgresql+asyncpg://u:p@127.0.0.1:1/x", token))


@pytest.mark.parametrize("authorization", ["", "Bearer wrong"])
async def test_every_v1_route_requires_the_token(client: AsyncClient, authorization: str) -> None:
    app = client._transport.app  # type: ignore[attr-defined]
    paths = app.openapi()["paths"]
    protected = [(m, p) for p, ops in paths.items() if p.startswith("/v1") for m in ops]
    assert len(protected) >= 14
    for method, path in protected:
        url = path.format_map(
            dict.fromkeys(["project_id", "run_id", "task_id", "document_id", "approval_id"],
                          "00000000-0000-0000-0000-000000000000") | {"kind": "spec"}
        )  # fmt: skip
        response = await client.request(method, url, headers={"Authorization": authorization})
        assert response.status_code == 401, f"{method} {path}"


async def test_requirement_to_executing_over_http(client: AsyncClient) -> None:
    project = (await client.post("/v1/projects", json={"name": "demo"})).json()
    requirement = (
        await client.post(
            f"/v1/projects/{project['id']}/requirements", json={"body": "notifications"}
        )
    ).json()
    run = (await client.post("/v1/runs", json={"requirement_id": requirement["id"]})).json()
    assert run["status"] == "analyzing"
    assert Decimal(run["budget_usd"]) == 50
    base = f"/v1/runs/{run['id']}"

    async def submit_and_approve(kind: str, content: dict[str, object]) -> None:
        submitted = await client.post(f"{base}/documents/{kind}", json={"content": content})
        assert submitted.status_code == 201, submitted.text
        if approval := submitted.json()["approval"]:
            decided = await client.post(
                f"/v1/approvals/{approval['id']}/decision",
                json={"approve": True, "subject_hash": approval["subject_hash"]},
            )
            assert decided.json()["decided_by"] == "alice", decided.text

    await submit_and_approve("spec", spec_content("AC-1"))
    await submit_and_approve("architecture", {"title": "A"})
    await submit_and_approve("plan", {"tasks": [planned("a", ac_keys=["AC-1"])]})

    assert (await client.get(base)).json()["status"] == "executing"
    tasks = (await client.get(f"{base}/tasks", params={"kind": "work"})).json()
    assert [(t["key"], t["status"]) for t in tasks] == [("a", "ready")]
    assert (await client.get(f"{base}/events")).json()[0]["type"] == "run.created"
    assert (await client.get(f"/v1/tasks/{tasks[0]['id']}/attempts")).json() == []
    assert 'factory_tasks{status="ready"} 1.0' in (await client.get("/metrics")).text
    assert (await client.get("/readyz")).status_code == 200


async def test_errors_map_to_http_statuses(client: AsyncClient) -> None:
    missing = "00000000-0000-0000-0000-000000000000"
    assert (await client.get(f"/v1/runs/{missing}")).status_code == 404
    assert (await client.post(f"/v1/runs/{missing}/cancel")).status_code == 404
    await client.post("/v1/projects", json={"name": "demo"})
    assert (await client.post("/v1/projects", json={"name": "demo"})).status_code == 409
    assert (await client.post("/v1/projects", json={"name": "x", "y": 1})).status_code == 422


async def test_run_controls_and_task_retry_over_http(
    client: AsyncClient, runs: RunService, scheduler: Scheduler
) -> None:
    run = await start_run(runs, planned("a"))
    base = f"/v1/runs/{run.id}"
    claim = await scheduler.claim("w")
    assert claim
    failure = Failure(FailureClass.SPEC_CONFLICT, "contradiction")
    await scheduler.finish_stage(claim, TaskStatus.RUNNING, StageResult(failure=failure))

    retried = await client.post(f"/v1/tasks/{claim.context.task_id}/retry")
    assert retried.json()["status"] == "ready", retried.text
    assert (await client.post(f"{base}/pause")).json()["status"] == "paused"
    resumed = await client.post(f"{base}/resume", json={"budget_usd": "75"})
    assert resumed.json()["status"] == "executing", resumed.text
    assert (await client.post(f"{base}/resume", json={})).status_code == 409
    assert (await client.post(f"{base}/cancel")).json()["status"] == "cancelled"
    attempts = (await client.get(f"/v1/tasks/{claim.context.task_id}/attempts")).json()
    assert attempts[0]["failure_class"] == "spec_conflict"
    assert len((await client.get(f"{base}/approvals")).json()) == 2


async def test_questions_are_answered_over_http(
    client: AsyncClient, sessions: SessionFactory
) -> None:
    from factory.orchestration.runs import RunService

    project = (await client.post("/v1/projects", json={"name": "q"})).json()
    requirement = (
        await client.post(f"/v1/projects/{project['id']}/requirements", json={"body": "b"})
    ).json()
    run = (await client.post("/v1/runs", json={"requirement_id": requirement["id"]})).json()
    stages = (await client.get(f"/v1/runs/{run['id']}/tasks", params={"kind": "stage"})).json()
    assert [(t["key"], t["kind"]) for t in stages] == [("requirement-1", "stage")]

    ask = {
        "key": "Q-1",
        "text": "Which channels?",
        "why_it_matters": "providers",
        "blocking": True,
        "assumed_default": "email",
    }
    await RunService(sessions).request_input(UUID(run["id"]), [ask])
    questions = (await client.get(f"/v1/runs/{run['id']}/questions")).json()
    assert [(q["key"], q["round"], q["answer"]) for q in questions] == [("Q-1", 1, None)]

    bad = await client.post(f"/v1/runs/{run['id']}/answers", json={"answers": {"Q-2": "x"}})
    assert bad.status_code == 409
    ok = await client.post(f"/v1/runs/{run['id']}/answers", json={"answers": {"Q-1": "email"}})
    assert ok.json()["status"] == "analyzing"
    answered = (await client.get(f"/v1/runs/{run['id']}/questions")).json()
    assert answered[0]["answer"] == "email"

    budget = await client.post(f"/v1/runs/{run['id']}/budget", json={"budget_usd": "7"})
    assert Decimal(budget.json()["budget_usd"]) == 7
    assert (
        await client.post(f"/v1/runs/{run['id']}/budget", json={"budget_usd": "0"})
    ).status_code == 422


async def test_plan_analysis_over_http(client: AsyncClient) -> None:
    project = (await client.post("/v1/projects", json={"name": "an"})).json()
    requirement = (
        await client.post(f"/v1/projects/{project['id']}/requirements", json={"body": "b"})
    ).json()
    run = (await client.post("/v1/runs", json={"requirement_id": requirement["id"]})).json()
    base = f"/v1/runs/{run['id']}"
    assert (await client.get(f"{base}/plan/analysis")).status_code == 404
    for kind, content in (
        ("spec", spec_content("AC-1")),
        ("architecture", {"title": "A"}),
        ("plan", {"tasks": [planned("a", ac_keys=["AC-1"]), planned("b", "a"), planned("c", "a")]}),
    ):
        submitted = (
            await client.post(f"{base}/documents/{kind}", json={"content": content})
        ).json()
        if approval := submitted["approval"]:
            await client.post(
                f"/v1/approvals/{approval['id']}/decision",
                json={"approve": True, "subject_hash": approval["subject_hash"]},
            )
    analysis = (await client.get(f"{base}/plan/analysis")).json()
    assert analysis["waves"] == [["a"], ["b", "c"]]
    assert analysis["max_width"] == 2
    assert analysis["critical_path"][0] == "a"
