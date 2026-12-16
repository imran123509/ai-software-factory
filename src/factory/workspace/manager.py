"""Isolated working copies: one git worktree and branch per task.

Layout under the workspace root, per project::

    <project>/repo            the repository (holds the history)
    <project>/wt/<run>-<key>  one worktree per task, on branch factory/<run>/task/<key>

Each run has an integration branch, factory/<run>/integration. A task branch starts from it,
and finished work is rebased onto it and then advanced with a compare-and-swap, so concurrent
tasks can never overwrite each other. `main` is never touched by the factory before approval.
"""

import os
import re
import shutil
import stat
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from factory.domain.errors import FactoryError
from factory.workspace.git import GitError, git, git_ok
from factory.workspace.locks import file_lock
from factory.workspace.remote import Remote

_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def is_git_name(name: str) -> bool:
    """Whether git, or the filesystem it runs on, could treat this name as `.git`: any case,
    trailing dots or spaces (Windows drops them), a stream suffix, or the short name."""
    base = name.split(":", 1)[0].rstrip(". ").casefold()
    return base in (".git", "git~1")


class WorkspaceError(FactoryError):
    pass


class MergeConflictError(WorkspaceError):
    def __init__(self, paths: list[str]) -> None:
        super().__init__(f"rebase conflict in {paths}")
        self.paths = paths


@dataclass(frozen=True)
class Workspace:
    path: Path
    branch: str
    base_sha: str
    integration_branch: str
    repo: Path
    # Where git keeps this checkout's state, as recorded by the repository itself. Generated
    # code can write anywhere in `path`, including `path/.git`, so that file is never used to
    # find the repository: its filters and hooks would run on the host.
    git_dir: Path


@dataclass(frozen=True)
class Rebase:
    head_sha: str
    tip_sha: str
    # True when the work moved onto a newer integration tip and must be verified again.
    rebased: bool


def resolve_inside(root: Path, relative: str) -> Path:
    """Map a model-supplied relative path to a real path inside `root`, or refuse.

    Refuses absolute paths, drive letters, `..`, the `.git` directory and any path that
    passes through a symlink, which could lead out of the workspace.
    """
    text = relative.replace("\\", "/")
    parts = [p for p in text.split("/") if p not in ("", ".")]
    if not parts or text.startswith("/") or ":" in text or ".." in parts:
        raise WorkspaceError(f"{relative!r} is not a relative path inside the workspace")
    if any(is_git_name(p) for p in parts):
        raise WorkspaceError("git directories are off limits")
    current = root
    for part in parts:
        current = current / part
        if current.is_symlink() or os.path.isjunction(current):
            raise WorkspaceError(f"{relative!r} passes through a symbolic link")
    resolved = current.resolve()
    if root.resolve() not in (resolved, *resolved.parents):
        raise WorkspaceError(f"{relative!r} resolves outside the workspace")
    return current


def find_unsafe_entries(root: Path) -> list[str]:
    """Entries that must not exist in a checkout: symlinks, devices and sockets, which cannot
    be reviewed or merged safely, and any git directory below the root, which git would read
    configuration from."""
    bad: list[str] = []
    for current, directories, files in os.walk(root):
        at_root = current == str(root)
        directories[:] = [d for d in directories if not (at_root and d == ".git")]
        for name in (*directories, *files):
            if at_root and name == ".git":
                continue
            full = Path(current) / name
            mode = full.lstat().st_mode
            linked = stat.S_ISLNK(mode) or os.path.isjunction(full)
            if is_git_name(name) or linked or not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):
                bad.append(full.relative_to(root).as_posix())
    return sorted(bad)


def _admin_directory(repo: Path, checkout: Path) -> Path:
    """The repository's own record of where `checkout` keeps its state."""
    wanted = checkout.resolve() / ".git"
    for record in sorted((repo / ".git" / "worktrees").glob("*/gitdir")):
        if Path(record.read_text(encoding="utf-8").strip()).resolve() == wanted:
            return record.parent.resolve()
    raise WorkspaceError(f"{checkout.name} is not a worktree of this project")


def _guard(workspace: Workspace) -> None:
    """Refuse to run git in a checkout that generated code has turned against the host."""
    pointer = workspace.path / ".git"
    intact = False
    if pointer.is_file() and not pointer.is_symlink():
        text = pointer.read_text(encoding="utf-8", errors="replace").strip()
        if text.startswith("gitdir:") and "\n" not in text:
            intact = Path(text.removeprefix("gitdir:").strip()).resolve() == workspace.git_dir
    if not intact:
        raise WorkspaceError("the checkout's .git file was altered")
    if unsafe := find_unsafe_entries(workspace.path):
        raise WorkspaceError(
            f"symbolic links, special files or git directories are not allowed: {unsafe[:5]}"
        )


async def _git(workspace: Workspace, *args: str, check: bool = True) -> str:
    """Git inside a checkout: guarded, and told where the repository is rather than asking
    the files in the checkout."""
    _guard(workspace)
    located = (f"--git-dir={workspace.git_dir}", f"--work-tree={workspace.path}")
    return await git(workspace.path, *located, *args, check=check)


def _delete_tree(path: Path) -> None:
    def writable(function: Callable[[str], object], target: str, _: BaseException) -> None:
        os.chmod(target, stat.S_IWRITE)
        function(target)

    if path.is_symlink() or os.path.isjunction(path):
        raise WorkspaceError(f"{path} is a link, not a checkout")
    shutil.rmtree(path, onexc=writable)


@dataclass(frozen=True)
class Outgoing:
    head_sha: str
    changed: tuple[str, ...]
    contents: dict[str, str | None]  # at `head_sha`; None for a deleted file
    history: str  # the patch of every commit to be sent
    behind: int  # base-branch commits the work does not contain


class WorkspaceManager:
    def __init__(
        self, root: Path, upstream: Callable[[UUID], Awaitable[Remote | None]] | None = None
    ) -> None:
        self._root = root.resolve()
        self._upstream = upstream  # the repository a project's work starts from, if any

    def _project(self, project_id: UUID) -> Path:
        return self._root / project_id.hex

    @staticmethod
    def integration_branch(run_id: UUID) -> str:
        return f"factory/{run_id.hex[:12]}/integration"

    @staticmethod
    def task_branch(run_id: UUID, key: str) -> str:
        return f"factory/{run_id.hex[:12]}/task/{key}"

    # Git does not tolerate concurrent changes to a repository's configuration, branch list
    # or worktree list. Everything that makes such a change holds the project's lock. Work
    # inside a task's own worktree (commit, diff, rebase) needs none.

    def _repo_lock(self, project_id: UUID) -> AbstractAsyncContextManager[None]:
        return file_lock(self._project(project_id) / "repo.lock")

    def merge_queue(self, project_id: UUID, run_id: UUID) -> AbstractAsyncContextManager[None]:
        """One writer at a time for a run's integration branch: whoever holds it can rebase,
        re-check and advance without another task moving the branch underneath. Take it
        before, never inside, anything that takes the repository lock."""
        return file_lock(self._project(project_id) / f"merge-{run_id.hex[:12]}.lock")

    async def ensure_repo(self, project_id: UUID) -> Path:
        async with self._repo_lock(project_id):
            return await self._ensure_repo(project_id)

    async def _ensure_repo(self, project_id: UUID) -> Path:
        repo = self._project(project_id) / "repo"
        if not (repo / ".git").exists():
            repo.mkdir(parents=True, exist_ok=True)
            await git(repo, "init", "-b", "main")
            await git(repo, "commit", "--allow-empty", "-m", "Initial commit")
        return repo

    async def ensure_integration(self, project_id: UUID, run_id: UUID) -> str:
        async with self._repo_lock(project_id):
            return await self._ensure_integration(project_id, run_id)

    async def _ensure_integration(self, project_id: UUID, run_id: UUID) -> str:
        repo = await self._ensure_repo(project_id)
        branch = self.integration_branch(run_id)
        if not await git_ok(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"):
            remote = await self._upstream(project_id) if self._upstream else None
            start = await self._fetch(repo, remote) if remote else "main"
            await git(repo, "branch", branch, start)
        return branch

    async def _fetch(self, repo: Path, remote: Remote) -> str:
        """Bring the remote's base branch in and return the commit it points at."""
        tracking = "refs/remotes/factory/base"
        await git(
            repo,
            "fetch",
            "--no-tags",
            "--no-recurse-submodules",
            remote.url,
            f"+refs/heads/{remote.default_branch}:{tracking}",
            env=remote.env,
            allow_protocol=remote.protocol,
            timeout=600,
        )
        return (await git(repo, "rev-parse", tracking)).strip()

    async def outgoing(self, project_id: UUID, run_id: UUID, remote: Remote) -> Outgoing:
        """Everything that pushing the integration branch would send, for checking first."""
        async with self._repo_lock(project_id):
            repo = await self._ensure_repo(project_id)
            ref = f"refs/heads/{self.integration_branch(run_id)}"
            if not await git_ok(repo, "rev-parse", "--verify", "--quiet", ref):
                raise WorkspaceError("this run has no integration branch on this machine")
            base = await self._fetch(repo, remote)
            head = (await git(repo, "rev-parse", ref)).strip()
            if not await git_ok(repo, "merge-base", base, head):
                raise WorkspaceError(
                    "the run's work shares no history with the remote; start the run after "
                    "the project is connected to the repository"
                )
            names = await git(
                repo, "diff", "--name-only", "-z", "--no-renames", "--no-ext-diff",
                f"{base}...{head}",
            )  # fmt: skip
            # Every commit, not only the net change: a removed secret is still pushed.
            history = await git(
                repo, "log", "-p", "--format=", "--no-renames", "--no-ext-diff",
                "--no-textconv", "--diff-merges=first-parent", f"{base}..{head}",
            )  # fmt: skip
            behind = int(await git(repo, "rev-list", "--count", f"{head}..{base}"))
            paths = tuple(sorted(p for p in names.split("\0") if p))
            contents = {}
            for path in paths:
                blob = await git(repo, "cat-file", "blob", f"{head}:{path}", check=False)
                contents[path] = None if blob.startswith("\0") else blob
            return Outgoing(head, paths, contents, history, behind)

    async def push_integration(
        self, project_id: UUID, run_id: UUID, remote: Remote, head: str
    ) -> None:
        """Send exactly `head` to the run's own branch. Never forced, never another branch."""
        async with self._repo_lock(project_id):
            repo = await self._ensure_repo(project_id)
            await git(
                repo,
                "push",
                "--no-verify",
                "--no-follow-tags",
                remote.url,
                f"{head}:refs/heads/{self.integration_branch(run_id)}",
                env=remote.env,
                allow_protocol=remote.protocol,
                timeout=600,
            )

    async def prepare(self, project_id: UUID, run_id: UUID, key: str, *, resume: bool) -> Workspace:
        """A worktree for one task. `resume` keeps work already in it (a crashed attempt
        being continued); otherwise the task starts again from the integration branch."""
        if not _KEY.match(key):
            raise WorkspaceError(f"task key {key!r} is not usable in a branch name")
        async with self._repo_lock(project_id):
            return await self._prepare(project_id, run_id, key, resume=resume)

    async def _prepare(
        self, project_id: UUID, run_id: UUID, key: str, *, resume: bool
    ) -> Workspace:
        integration = await self._ensure_integration(project_id, run_id)
        repo = self._project(project_id) / "repo"
        branch = self.task_branch(run_id, key)
        path = self._project(project_id) / "wt" / f"{run_id.hex[:12]}-{key}"

        if path.exists() and not resume:
            await self._remove(repo, path)
        if path.exists():
            _admin_directory(repo, path)  # the repository must know it
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            await git(repo, "worktree", "prune")
            if await git_ok(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"):
                if resume:
                    await git(repo, "worktree", "add", str(path), branch)
                else:
                    await git(repo, "branch", "-D", branch)
                    await git(repo, "worktree", "add", "-b", branch, str(path), integration)
            else:
                await git(repo, "worktree", "add", "-b", branch, str(path), integration)

        # Where this task's work forks from the integration branch. For a new worktree that is
        # the tip; for a resumed one it is the original start, even if the tip has moved on.
        base = (await git(repo, "merge-base", integration, branch)).strip()
        return Workspace(path, branch, base, integration, repo, _admin_directory(repo, path))

    async def checkout_integration(self, project_id: UUID, run_id: UUID) -> Workspace:
        """A disposable, detached checkout of the integration branch's current tip, for
        verifying what has been built. Nothing committed from here can reach a branch."""
        async with self._repo_lock(project_id):
            return await self._checkout_integration(project_id, run_id)

    async def _checkout_integration(self, project_id: UUID, run_id: UUID) -> Workspace:
        integration = await self._ensure_integration(project_id, run_id)
        repo = self._project(project_id) / "repo"
        path = self._project(project_id) / "wt" / f"{run_id.hex[:12]}-verify"
        if path.exists():
            await self._remove(repo, path)
        path.parent.mkdir(parents=True, exist_ok=True)
        await git(repo, "worktree", "prune")
        await git(repo, "worktree", "add", "--detach", str(path), integration)
        tip = (await git(repo, "rev-parse", f"refs/heads/{integration}")).strip()
        return Workspace(path, integration, tip, integration, repo, _admin_directory(repo, path))

    async def _remove(self, repo: Path, path: Path) -> None:
        """Delete the checkout without running git inside it, then let the repository forget
        it. Links are removed, never followed."""

        _delete_tree(path)
        await git(repo, "worktree", "prune")

    async def release(self, workspace: Workspace) -> None:
        """Drop the checkout; the branch and its commits stay."""
        async with file_lock(workspace.repo.parent / "repo.lock"):
            await self._remove(workspace.repo, workspace.path)

    async def commit_all(self, workspace: Workspace, message: str) -> str:
        """Commit whatever the task changed. Returns the branch head (unchanged if nothing)."""
        await _git(workspace, "add", "-A")
        if await _git(workspace, "status", "--porcelain"):
            await _git(workspace, "commit", "-m", message)
        return await self.head(workspace)

    async def head(self, workspace: Workspace) -> str:
        return (await _git(workspace, "rev-parse", "HEAD")).strip()

    async def is_clean(self, workspace: Workspace) -> bool:
        return not (await _git(workspace, "status", "--porcelain")).strip()

    async def changed_paths(self, workspace: Workspace) -> list[str]:
        """Every file the task's commits changed relative to where it started."""
        out = await _git(
            workspace,
            "diff",
            "--name-only",
            "-z",
            "--no-renames",
            "--no-ext-diff",
            workspace.base_sha,
            "HEAD",
        )
        return sorted(p for p in out.split("\0") if p)

    async def patch(self, workspace: Workspace) -> bytes:
        out = await _git(
            workspace,
            "diff",
            "--binary",
            "--no-renames",
            "--no-ext-diff",
            "--no-textconv",
            workspace.base_sha,
            "HEAD",
        )
        return out.encode()

    async def rebase_onto_integration(self, workspace: Workspace) -> Rebase:
        tip = (await git(workspace.repo, "rev-parse", workspace.integration_branch)).strip()
        head = await self.head(workspace)
        if await git_ok(workspace.repo, "merge-base", "--is-ancestor", tip, head):
            return Rebase(head, tip, rebased=False)
        result = await _git(workspace, "rebase", tip, check=False)
        if result.startswith("\0"):
            conflicts = (
                await _git(workspace, "diff", "--name-only", "--diff-filter=U", check=False)
            ).strip()
            await _git(workspace, "rebase", "--abort", check=False)
            raise MergeConflictError([c for c in conflicts.splitlines() if c and c[0] != "\0"])
        return Rebase(await self.head(workspace), tip, rebased=True)

    async def already_integrated(self, workspace: Workspace) -> bool:
        head = await self.head(workspace)
        return await git_ok(
            workspace.repo, "merge-base", "--is-ancestor", head, workspace.integration_branch
        )

    async def advance_integration(self, workspace: Workspace, rebase: Rebase) -> bool:
        """Move the integration branch to this task's head, only if nobody moved it since
        `rebase` was computed. False means another task got there first: rebase again."""
        ref = f"refs/heads/{workspace.integration_branch}"
        result = await git(
            workspace.repo, "update-ref", ref, rebase.head_sha, rebase.tip_sha, check=False
        )
        return not result.startswith("\0")


__all__ = [
    "GitError",
    "MergeConflictError",
    "Outgoing",
    "Rebase",
    "Workspace",
    "WorkspaceError",
    "WorkspaceManager",
    "find_unsafe_entries",
    "is_git_name",
    "resolve_inside",
]
