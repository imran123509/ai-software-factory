import os
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from factory.workspace.git import git
from factory.workspace.manager import (
    MergeConflictError,
    WorkspaceError,
    WorkspaceManager,
    find_unsafe_entries,
    resolve_inside,
)

PROJECT, RUN = uuid4(), uuid4()


@pytest.fixture
def manager(tmp_path: Path) -> WorkspaceManager:
    return WorkspaceManager(tmp_path / "ws")


def write(root: Path, name: str, text: str) -> None:
    target = root / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")


async def test_a_task_gets_its_own_branch_and_worktree(manager: WorkspaceManager) -> None:
    ws = await manager.prepare(PROJECT, RUN, "T1", resume=False)
    assert ws.branch == f"factory/{RUN.hex[:12]}/task/T1"
    assert (ws.path / ".git").exists()
    assert ws.path.parent.name == "wt"
    assert len(ws.base_sha) == 40
    other = await manager.prepare(PROJECT, RUN, "T2", resume=False)
    assert other.path != ws.path
    assert other.base_sha == ws.base_sha


async def test_commit_records_only_what_the_task_changed(manager: WorkspaceManager) -> None:
    ws = await manager.prepare(PROJECT, RUN, "T1", resume=False)
    assert await manager.changed_paths(ws) == []
    write(ws.path, "src/app/a.py", "x = 1\n")
    write(ws.path, "README.md", "hi\n")
    head = await manager.commit_all(ws, "work")
    assert head != ws.base_sha
    assert await manager.changed_paths(ws) == ["README.md", "src/app/a.py"]
    assert await manager.commit_all(ws, "again") == head  # nothing new: no empty commit
    assert b"+x = 1" in await manager.patch(ws)


async def test_resume_keeps_work_and_a_fresh_start_discards_it(manager: WorkspaceManager) -> None:
    ws = await manager.prepare(PROJECT, RUN, "T1", resume=False)
    write(ws.path, "partial.py", "half done\n")
    resumed = await manager.prepare(PROJECT, RUN, "T1", resume=True)
    assert (resumed.path / "partial.py").exists()
    fresh = await manager.prepare(PROJECT, RUN, "T1", resume=False)
    assert not (fresh.path / "partial.py").exists()


async def test_a_fresh_start_after_a_commit_drops_the_old_commits(
    manager: WorkspaceManager,
) -> None:
    ws = await manager.prepare(PROJECT, RUN, "T1", resume=False)
    write(ws.path, "old.py", "1\n")
    await manager.commit_all(ws, "first try")
    fresh = await manager.prepare(PROJECT, RUN, "T1", resume=False)
    assert await manager.changed_paths(fresh) == []
    assert not (fresh.path / "old.py").exists()


async def test_hooks_in_the_repository_never_run(manager: WorkspaceManager) -> None:
    ws = await manager.prepare(PROJECT, RUN, "T1", resume=False)
    marker = ws.path.parent / "hook-ran"
    hooks = ws.repo / ".git" / "hooks"
    hooks.mkdir(exist_ok=True)
    hook = hooks / "pre-commit"
    hook.write_text(f"#!/bin/sh\necho ran > '{marker.as_posix()}'\n", newline="\n")
    hook.chmod(0o755)
    write(ws.path, "a.txt", "a\n")
    await manager.commit_all(ws, "work")
    assert not marker.exists()


async def test_independent_tasks_integrate_in_turn(manager: WorkspaceManager) -> None:
    a = await manager.prepare(PROJECT, RUN, "A", resume=False)
    b = await manager.prepare(PROJECT, RUN, "B", resume=False)
    write(a.path, "a.py", "a\n")
    write(b.path, "b.py", "b\n")
    await manager.commit_all(a, "a")
    await manager.commit_all(b, "b")

    first = await manager.rebase_onto_integration(a)
    assert not first.rebased  # integration had not moved
    assert await manager.advance_integration(a, first)
    assert await manager.already_integrated(a)

    second = await manager.rebase_onto_integration(b)
    assert second.rebased  # b moved onto a's work and must be verified again
    assert second.tip_sha == first.head_sha
    assert await manager.advance_integration(b, second)
    tree = await git(a.repo, "ls-tree", "-r", "--name-only", a.integration_branch)
    assert sorted(tree.split()) == ["a.py", "b.py"]
    fresh = await manager.prepare(PROJECT, RUN, "C", resume=False)
    assert await manager.already_integrated(fresh)  # starts at the tip, so nothing is pending


async def test_advancing_with_a_stale_view_is_refused(manager: WorkspaceManager) -> None:
    a = await manager.prepare(PROJECT, RUN, "A", resume=False)
    b = await manager.prepare(PROJECT, RUN, "B", resume=False)
    write(a.path, "a.py", "a\n")
    write(b.path, "b.py", "b\n")
    await manager.commit_all(a, "a")
    await manager.commit_all(b, "b")
    stale = await manager.rebase_onto_integration(b)  # b looks at the tip first
    assert await manager.advance_integration(a, await manager.rebase_onto_integration(a))
    assert not await manager.advance_integration(b, stale)  # the tip moved underneath it
    again = await manager.rebase_onto_integration(b)
    assert await manager.advance_integration(b, again)


async def test_conflicting_work_is_reported_and_the_worktree_is_left_usable(
    manager: WorkspaceManager,
) -> None:
    a = await manager.prepare(PROJECT, RUN, "A", resume=False)
    b = await manager.prepare(PROJECT, RUN, "B", resume=False)
    write(a.path, "shared.py", "from a\n")
    write(b.path, "shared.py", "from b\n")
    await manager.commit_all(a, "a")
    head_b = await manager.commit_all(b, "b")
    assert await manager.advance_integration(a, await manager.rebase_onto_integration(a))
    with pytest.raises(MergeConflictError) as raised:
        await manager.rebase_onto_integration(b)
    assert raised.value.paths == ["shared.py"]
    assert await manager.head(b) == head_b
    assert await manager.is_clean(b)


async def test_task_keys_cannot_inject_into_git(manager: WorkspaceManager) -> None:
    for key in ("--upload-pack=x", "../x", "a b", ".hidden", ""):
        with pytest.raises(WorkspaceError):
            await manager.prepare(PROJECT, RUN, key, resume=False)


def test_paths_are_confined_to_the_workspace(tmp_path: Path) -> None:
    root = tmp_path / "w"
    (root / "src").mkdir(parents=True)
    assert resolve_inside(root, "src/a.py") == root / "src" / "a.py"
    assert resolve_inside(root, "./src//a.py") == root / "src" / "a.py"
    for bad in (
        "../x",
        "src/../../x",
        "/etc/passwd",
        "C:/x",
        "C:\\x",
        ".git/config",
        ".GIT/hooks",
        "",
    ):
        with pytest.raises(WorkspaceError):
            resolve_inside(root, bad)


def test_symbolic_links_are_found_and_refused(tmp_path: Path) -> None:
    root = tmp_path / "w"
    root.mkdir()
    (root / "ok.txt").write_text("x")
    outside = tmp_path / "secret.txt"
    outside.write_text("secret")
    try:
        os.symlink(outside, root / "link.txt")
    except (OSError, NotImplementedError):
        pytest.skip("this account may not create symbolic links")
    assert find_unsafe_entries(root) == ["link.txt"]
    with pytest.raises(WorkspaceError, match="symbolic link"):
        resolve_inside(root, "link.txt")
    (root / "real").mkdir()
    os.symlink(tmp_path, root / "real" / "up")
    with pytest.raises(WorkspaceError):
        resolve_inside(root, "real/up/secret.txt")


async def test_a_symlink_in_a_worktree_blocks_the_commit(
    manager: WorkspaceManager, tmp_path: Path
) -> None:
    ws = await manager.prepare(PROJECT, RUN, "T1", resume=False)
    try:
        os.symlink(tmp_path, ws.path / "escape")
    except (OSError, NotImplementedError):
        pytest.skip("this account may not create symbolic links")
    with pytest.raises(WorkspaceError, match="symbolic links"):
        await manager.commit_all(ws, "sneaky")
    assert (await git(ws.path, "log", "--oneline")).strip()


@pytest.mark.skipif(sys.platform != "win32", reason="junctions exist only on Windows")
async def test_directory_junctions_count_as_links(
    manager: WorkspaceManager, tmp_path: Path
) -> None:
    """A junction needs no privilege on Windows and, like a symlink, leads out of the tree."""
    ws = await manager.prepare(PROJECT, RUN, "T1", resume=False)
    target = tmp_path / "outside"
    target.mkdir()
    (target / "secret.txt").write_text("secret")
    made = subprocess.run(  # noqa: ASYNC221 - a one-off fixture
        ["cmd", "/c", "mklink", "/J", str(ws.path / "portal"), str(target)],
        capture_output=True,
        check=False,
    )
    assert made.returncode == 0, made.stdout
    assert find_unsafe_entries(ws.path) == ["portal"]
    with pytest.raises(WorkspaceError):
        resolve_inside(ws.path, "portal/secret.txt")
    with pytest.raises(WorkspaceError, match="symbolic links"):
        await manager.commit_all(ws, "sneaky")


async def test_verification_gets_a_detached_checkout_of_the_integration_tip(
    manager: WorkspaceManager,
) -> None:
    ws = await manager.prepare(PROJECT, RUN, "T1", resume=False)
    write(ws.path, "src/app/a.py", "x = 1\n")
    await manager.commit_all(ws, "work")
    assert await manager.advance_integration(ws, await manager.rebase_onto_integration(ws))
    await manager.release(ws)

    checkout = await manager.checkout_integration(PROJECT, RUN)
    assert (checkout.path / "src/app/a.py").read_text() == "x = 1\n"
    assert checkout.path.name.endswith("-verify")
    # Detached: nothing committed here can move a branch.
    branch = (await git(checkout.path, "rev-parse", "--abbrev-ref", "HEAD")).strip()
    assert branch == "HEAD"
    tip = (await git(checkout.repo, "rev-parse", checkout.integration_branch)).strip()
    assert checkout.base_sha == tip

    write(checkout.path, "junk.txt", "scratch\n")
    again = await manager.checkout_integration(PROJECT, RUN)  # a repeat starts clean
    assert not (again.path / "junk.txt").exists()
    await manager.release(again)
    assert not again.path.exists()
    assert (await git(checkout.repo, "rev-parse", checkout.integration_branch)).strip() == tip
