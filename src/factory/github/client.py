"""The few GitHub REST calls the factory makes. It can open and read pull requests; it has
no call that merges, approves, or changes a repository's settings."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from factory.domain.errors import FactoryError
from factory.domain.github import RepoRef

API_URL = "https://api.github.com"
API_VERSION = "2026-03-10"


class GitHubError(FactoryError):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class PullRequest:
    number: int
    url: str
    state: str  # "open" or "closed"
    merged: bool
    draft: bool
    head_sha: str


@dataclass(frozen=True)
class WorkflowRun:
    name: str
    status: str
    conclusion: str | None


def _pull(data: Mapping[str, Any]) -> PullRequest:
    return PullRequest(
        number=data["number"],
        url=data["html_url"],
        state=data["state"],
        merged=bool(data.get("merged") or data.get("merged_at")),
        draft=bool(data.get("draft")),
        head_sha=data["head"]["sha"],
    )


class GitHubClient:
    def __init__(self, token: str, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._token = token
        self._transport = transport

    async def _request(
        self,
        method: str,
        repo: RepoRef,
        path: str,
        *,
        params: Mapping[str, str | int] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> Any:
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self._token}",
            "User-Agent": "software-factory",
            "X-GitHub-Api-Version": API_VERSION,
        }
        try:
            async with httpx.AsyncClient(
                base_url=API_URL, headers=headers, transport=self._transport, timeout=30
            ) as client:
                response = await client.request(
                    method, f"/repos/{repo.owner}/{repo.name}{path}", params=params, json=body
                )
        except httpx.HTTPError as exc:
            raise GitHubError(f"GitHub is unreachable: {type(exc).__name__}") from exc
        if not response.is_success:
            # Only GitHub's own explanation: never the request, which holds the token.
            try:
                detail = response.json()
                reasons = [e.get("message", "") for e in detail.get("errors", [])]
                message = " ".join([str(detail.get("message", "")), *reasons]).strip()
            except (ValueError, AttributeError):
                message = ""
            raise GitHubError(
                f"GitHub refused {method} {path or '/'} ({response.status_code}): {message[:300]}",
                response.status_code,
            )
        return response.json()

    async def find_open_pull(self, repo: RepoRef, branch: str) -> PullRequest | None:
        params: dict[str, str | int] = {"head": f"{repo.owner}:{branch}", "state": "open"}
        found = await self._request("GET", repo, "/pulls", params=params)
        return _pull(found[0]) if found else None

    async def create_pull(
        self, repo: RepoRef, *, title: str, body: str, head: str, base: str, draft: bool
    ) -> PullRequest:
        payload = {"title": title, "body": body, "head": head, "base": base, "draft": draft}
        return _pull(await self._request("POST", repo, "/pulls", body=payload))

    async def update_pull(
        self, repo: RepoRef, number: int, *, title: str, body: str
    ) -> PullRequest:
        payload = {"title": title, "body": body}
        return _pull(await self._request("PATCH", repo, f"/pulls/{number}", body=payload))

    async def get_pull(self, repo: RepoRef, number: int) -> PullRequest:
        return _pull(await self._request("GET", repo, f"/pulls/{number}"))

    async def workflow_runs(self, repo: RepoRef, sha: str) -> list[WorkflowRun]:
        """CI results for a commit. (The Actions API: fine-grained tokens can read it.)"""
        params: dict[str, str | int] = {"head_sha": sha, "per_page": 100}
        data = await self._request("GET", repo, "/actions/runs", params=params)
        return [
            WorkflowRun(r.get("name") or "", r["status"], r.get("conclusion"))
            for r in data["workflow_runs"]
        ]
