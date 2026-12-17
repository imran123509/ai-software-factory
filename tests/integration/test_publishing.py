"""From a verified run to a pull request and back. Git is real, with a local repository
standing in for GitHub's; the REST API is a stand-in."""

import asyncio
import json
import subprocess
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from conftest import load_run, planned, start_run, tasks_by_key
from fastapi import FastAPI
from sqlalchemy import select, update
from test_developer_role import make_env, write

from factory.api.app import create_app
from factory.config import Settings
from factory.domain.enums import RunStatus
from factory.domain.errors import ConflictError
from factory.github.client import GitHubClient
from factory.llm.fake import text_response, tool_response
from factory.orchestration.publishing import Publisher, github_upstream
from factory.orchestration.runs import RunService
from factory.orchestration.scheduler import Scheduler
from factory.persistence.db import SessionFactory
from factory.persistence.models import Event, Project, Run
from factory.workspace.git import GitError, git
from factory.workspace.manager import WorkspaceManager
from factory.workspace.remote import Remote, token_environment

TOKEN = "integration-token"


def sh(cwd: Path, *args: str) -> str:
    command = ["git", "-c", "user.name=t", "-c", "user.email=t@localhost", *args]
    return subprocess.run(command, cwd=cwd, check=True, capture_output=True, text=True).stdout


class Origin:
    """A repository a person made on the hosting service, with a README on main."""

    def __init__(self, root: Path, readme: str = "# demo\n") -> None:
        self.path = root / "origin"
        self.path.mkdir()
        sh(self.path, "init", "-q", "-b", "main")
        self.commit("README.md", readme)

    def commit(self, name: str, content: str) -> None:
        (self.path / name).write_text(content)
        sh(self.path, "add", "-A")
        sh(self.path, "commit", "-q", "-m", name)

    @property
    def remote(self) -> Remote:
        return Remote(str(self.path), protocol="file")

    async def upstream(self, _: UUID) -> Remote:
        return self.remote

    def branches(self) -> list[str]:
        return sh(self.path, "for-each-ref", "--format=%(refname:short)", "refs/heads").split()


class FakeGitHub:
    def __init__(self) -> None:
        self.pulls: list[dict[str, Any]] = []
        self.ci: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/repos/octo/demo")
        if path == "/actions/runs":
            return httpx.Response(200, json={"workflow_runs": self.ci})
        if request.method == "GET" and path == "/pulls":
            return httpx.Response(200, json=[p for p in self.pulls if p["state"] == "open"])
        if request.method == "POST":
            body = json.loads(request.content)
            pull = {
                **body,
                "number": len(self.pulls) + 1,
                "html_url": "https://github.com/octo/demo/pull/1",
                "state": "open",
                "merged": False,
                "head": {"sha": "", "ref": body["head"]},
            }
            self.pulls.append(pull)
            return httpx.Response(201, json=pull)
        pull = self.pulls[int(path.rsplit("/", 1)[1]) - 1]
        if request.method == "PATCH":
            pull.update(json.loads(request.content))
        return httpx.Response(200, json=pull)


class LocalPublisher(Publisher):
    origin: Origin

    def _remote(self, project: Project) -> Remote:
        return self.origin.remote


async def verified_run(
    runs: RunService,
    sessions: SessionFactory,
    scheduler: Scheduler,
    tmp_path: Path,
    content: str = "def place():\n    return 1\n",
) -> tuple[Run, Origin, FakeGitHub, LocalPublisher, WorkspaceManager]:
    origin = Origin(tmp_path)
    run = await start_run(runs, planned("a", owned_paths=["src/app/orders.py"]))
    async with sessions.begin() as session:
        await session.execute(
            update(Project)
            .where(Project.id == run.project_id)
            .values(repo_url="https://github.com/octo/demo")
        )
    env = make_env(
        sessions,
        scheduler,
        tmp_path,
        [tool_response(write("src/app/orders.py", content)), text_response("done")],
        upstream=origin.upstream,
    )
    await env.work()
    stage = (await tasks_by_key(sessions, run, "stage"))["verifier-1"]
    summary = {"criteria": {}, "gates": {"tests": "passed"}, "tests_collected": 1}
    await runs.complete_verification(run.id, summary, by_task_id=stage.id)
    github = FakeGitHub()
    client = GitHubClient(TOKEN, transport=httpx.MockTransport(github))
    publisher = LocalPublisher(sessions, env.workspaces, client, TOKEN)
    publisher.origin = origin
    return run, origin, github, publisher, env.workspaces


async def events(sessions: SessionFactory, run: Run, type_: str) -> list[Event]:
    async with sessions() as session:
        query = select(Event).where(Event.run_id == run.id, Event.type == type_)
        return list(await session.scalars(query.order_by(Event.id)))


async def test_a_verified_run_becomes_a_pull_request_and_a_merge_completes_it(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    run, origin, github, publisher, _ = await verified_run(runs, sessions, scheduler, tmp_path)
    main_before = sh(origin.path, "rev-parse", "main")

    first = await publisher.publish(run.id)
    branch = WorkspaceManager.integration_branch(run.id)
    assert sorted(origin.branches()) == sorted([branch, "main"])
    assert sh(origin.path, "rev-parse", "main") == main_before  # main is never written
    assert sh(origin.path, "rev-parse", branch).strip() == first.head_sha
    assert sh(origin.path, "ls-tree", "-r", "--name-only", branch).split() == [
        "README.md",
        "src/app/orders.py",
    ]  # built on the repository's own main
    [pull] = github.pulls
    assert (pull["base"], pull["head"]["ref"], pull["draft"]) == ("main", branch, False)
    assert "tests passed" in pull["body"]

    again = await publisher.publish(run.id)  # safe to repeat
    assert again.number == first.number and len(github.pulls) == 1

    pull["head"]["sha"] = first.head_sha
    github.ci = [{"name": "ci", "status": "completed", "conclusion": "success"}]
    state = await publisher.sync(run.id)
    assert (state.pull_request, state.ci, state.run_status) == (
        "open",
        "passed",
        RunStatus.AWAITING_MERGE,
    )

    pull.update(state="closed", merged=True)  # a person merges it
    for _ in range(2):
        state = await publisher.sync(run.id)
    assert (state.pull_request, state.run_status) == ("merged", RunStatus.COMPLETED)
    assert (await load_run(sessions, run)).status == RunStatus.COMPLETED
    [merged] = await events(sessions, run, "pull_request.merged")
    assert merged.payload["changed_after_publish"] is False


async def test_closing_without_merging_does_not_complete_the_run(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    run, _, github, publisher, _ = await verified_run(runs, sessions, scheduler, tmp_path)
    published = await publisher.publish(run.id)
    github.pulls[0]["head"]["sha"] = published.head_sha
    github.pulls[0]["state"] = "closed"
    for _ in range(2):
        state = await publisher.sync(run.id)
    assert (state.pull_request, state.run_status) == ("closed", RunStatus.AWAITING_MERGE)
    assert len(await events(sessions, run, "pull_request.closed")) == 1


async def test_a_moved_base_branch_makes_the_pull_request_a_draft(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    run, origin, github, publisher, _ = await verified_run(runs, sessions, scheduler, tmp_path)
    origin.commit("later.txt", "x\n")
    assert (await publisher.publish(run.id)).draft
    assert "1 newer commit" in github.pulls[0]["body"]


@pytest.mark.parametrize(
    ("name", "content", "reason"),
    [
        (".github/workflows/x.yml", "on: push\n", "may only be changed by a person"),
        ("config.txt", "sk-" + "ant-" + "z9" * 16 + "\n", "credential"),
    ],
)
async def test_nothing_is_pushed_if_the_branch_holds_what_it_should_not(
    runs: RunService,
    sessions: SessionFactory,
    scheduler: Scheduler,
    tmp_path: Path,
    name: str,
    content: str,
    reason: str,
) -> None:
    run, origin, github, publisher, workspaces = await verified_run(
        runs, sessions, scheduler, tmp_path
    )
    # As if it had got past the task gates: commit it straight to the integration branch,
    # then delete it again, so only the history still holds it.
    checkout = await workspaces.checkout_integration(run.project_id, run.id)
    target = checkout.path / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    await workspaces.commit_all(checkout, "sneaked in")
    if reason == "credential":
        target.unlink()
        await workspaces.commit_all(checkout, "removed")
    head = await workspaces.head(checkout)
    await git(checkout.repo, "update-ref", f"refs/heads/{checkout.integration_branch}", head)

    with pytest.raises(ConflictError, match=reason):
        await publisher.publish(run.id)
    assert origin.branches() == ["main"]
    assert github.pulls == []


async def test_work_that_shares_no_history_with_the_remote_is_not_pushed(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    run, _, _, publisher, _ = await verified_run(runs, sessions, scheduler, tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    # Different content: two identical first commits made in the same second are the same
    # commit, and would share history after all.
    publisher.origin = Origin(other, readme="# another project\n")
    with pytest.raises(Exception, match="shares no history"):
        await publisher.publish(run.id)


async def test_only_a_verified_run_can_be_published(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    run, origin, _, publisher, _ = await verified_run(runs, sessions, scheduler, tmp_path)
    await runs.cancel(run.id)
    with pytest.raises(ConflictError, match="only a verified run"):
        await publisher.publish(run.id)
    assert origin.branches() == ["main"]


async def test_a_connected_project_without_a_token_does_not_start_from_nothing(
    runs: RunService, sessions: SessionFactory
) -> None:
    project = await runs.create_project("p-x", "https://github.com/octo/demo")
    with pytest.raises(Exception, match="FACTORY_GITHUB_TOKEN"):
        await github_upstream(sessions, None)(project.id)
    remote = await github_upstream(sessions, TOKEN)(project.id)
    assert remote and remote.url == "https://github.com/octo/demo.git"
    assert TOKEN not in remote.url and TOKEN not in repr(remote)


class Recorder(BaseHTTPRequestHandler):
    seen: list[str | None]
    redirect_to: str | None = None

    def do_GET(self) -> None:
        type(self).seen.append(self.headers.get("Authorization"))
        if self.redirect_to:
            self.send_response(302)
            self.send_header("Location", self.redirect_to + self.path)
        else:
            self.send_response(404)
        self.end_headers()

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture
def servers() -> Iterator[list[tuple[str, type[Recorder]]]]:
    started = []
    for _ in range(2):
        handler = type("H", (Recorder,), {"seen": [], "redirect_to": None})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        started.append((server, handler))
    yield [(f"http://127.0.0.1:{s.server_port}/", h) for s, h in started]
    for server, _ in started:
        server.shutdown()
        server.server_close()


async def fetch(cwd: Path, url: str, env: dict[str, str]) -> None:
    with pytest.raises(GitError) as caught:
        await git(cwd, "fetch", url, env=env, allow_protocol="http", timeout=30)
    assert TOKEN not in str(caught.value)


async def test_git_sends_the_token_to_its_origin_only_and_stores_it_nowhere(
    tmp_path: Path, servers: list[tuple[str, type[Recorder]]]
) -> None:
    (ours, mine), (theirs, other) = servers
    await asyncio.to_thread(sh, tmp_path, "init", "-q")
    env = token_environment(TOKEN, origin=ours)

    await fetch(tmp_path, ours + "r.git", env)
    assert mine.seen and mine.seen[-1] and mine.seen[-1].startswith("basic ")
    await fetch(tmp_path, theirs + "r.git", env)
    assert other.seen == [None]

    mine.redirect_to = theirs.rstrip("/")
    other.seen.clear()
    await fetch(tmp_path, ours + "r.git", env)
    assert other.seen == []  # not followed
    config = (tmp_path / ".git" / "config").read_text()
    assert "extraheader" not in config and TOKEN not in config


async def test_no_other_git_command_can_reach_a_network(
    tmp_path: Path, servers: list[tuple[str, type[Recorder]]]
) -> None:
    (ours, mine), _ = servers
    await asyncio.to_thread(sh, tmp_path, "init", "-q")
    with pytest.raises(GitError, match="not allowed"):
        await git(tmp_path, "fetch", ours + "r.git")
    assert mine.seen == []


async def test_publishing_over_http(
    runs: RunService,
    sessions: SessionFactory,
    scheduler: Scheduler,
    tmp_path: Path,
    database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FACTORY_GITHUB_TOKEN", raising=False)
    monkeypatch.chdir(tmp_path)  # no .env here
    run, _, github, publisher, _ = await verified_run(runs, sessions, scheduler, tmp_path)
    token = "t" * 40
    settings = Settings(database_url=database_url, api_token=token, _env_file=None)
    headers = {"Authorization": f"Bearer {token}"}

    async def post(app: FastAPI, action: str, **kwargs: Any) -> httpx.Response:
        transport = httpx.ASGITransport(app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
            return await http.post(f"/v1/runs/{run.id}/{action}", **kwargs)

    configured = create_app(settings, publisher)
    assert (await post(configured, "publish")).status_code == 401
    assert github.pulls == []
    published = await post(configured, "publish", headers=headers)
    assert published.json()["number"] == 1
    github.pulls[0]["head"]["sha"] = published.json()["head_sha"]
    assert (await post(configured, "sync", headers=headers)).json()["pull_request"] == "open"
    refused = await post(create_app(settings), "publish", headers=headers)
    assert refused.status_code == 409 and "not configured" in refused.text
