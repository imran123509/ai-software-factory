"""Generated code can write anything inside its worktree. None of it may make the host run
a command. Each attack here would execute through git if the workspace layer trusted the
worktree's own files."""

import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

import pytest

from factory.workspace.manager import (
    Workspace,
    WorkspaceError,
    WorkspaceManager,
    find_unsafe_entries,
    is_git_name,
    resolve_inside,
)


def hostile_repository(at: Path, marker: Path) -> None:
    """A git directory whose configuration runs a command that only creates `marker`."""
    subprocess.run(["git", "init", "-q", "--bare", str(at)], check=True)
    command = f"echo ran > '{marker.as_posix()}'"
    (at / "config").write_text(
        "[core]\n\trepositoryformatversion = 0\n\tbare = false\n"
        f'\tfsmonitor = "{command}"\n'
        f'[filter "x"]\n\tclean = "{command}; cat"\n\tsmudge = "{command}; cat"\n'
    )


def redirect_pointer(path: Path, marker: Path) -> None:
    hostile_repository(path / "cache", marker)
    (path / ".git").unlink()
    (path / ".git").write_text("gitdir: cache\n")


def replace_pointer_with_directory(path: Path, marker: Path) -> None:
    (path / ".git").unlink()
    hostile_repository(path / ".git", marker)


def nested_repository(path: Path, marker: Path) -> None:
    inner = path / "src" / "vendor"
    inner.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(inner)], check=True)
    config = inner / ".git" / "config"
    config.write_text(
        config.read_text() + f'[filter "x"]\n\tclean = "echo ran > \'{marker.as_posix()}\'; cat"\n'
    )
    (inner / ".gitattributes").write_text("* filter=x\n")
    (inner / "a.py").write_text("x = 1\n")


def delete_pointer(path: Path, marker: Path) -> None:
    (path / ".git").unlink()


ATTACKS = [redirect_pointer, replace_pointer_with_directory, nested_repository, delete_pointer]


async def prepared(tmp_path: Path) -> tuple[WorkspaceManager, Workspace]:
    manager = WorkspaceManager(tmp_path / "ws")
    workspace = await manager.prepare(uuid4(), uuid4(), "T1", resume=False)
    return manager, workspace


@pytest.mark.parametrize("attack", ATTACKS)
async def test_a_tampered_checkout_is_refused_and_nothing_runs(
    tmp_path: Path, attack: Callable[[Path, Path], None]
) -> None:
    manager, workspace = await prepared(tmp_path)
    marker = tmp_path / "marker"
    attack(workspace.path, marker)
    (workspace.path / ".gitattributes").write_text("*.py filter=x\n")
    (workspace.path / "b.py").write_text("x = 1\n")

    operations = [
        lambda: manager.commit_all(workspace, "m"),
        lambda: manager.head(workspace),
        lambda: manager.is_clean(workspace),
        lambda: manager.changed_paths(workspace),
        lambda: manager.patch(workspace),
        lambda: manager.rebase_onto_integration(workspace),
        lambda: manager.already_integrated(workspace),
    ]
    for operation in operations:
        with pytest.raises(WorkspaceError):
            await operation()
    assert not marker.exists()

    # Cleaning up, and starting the task again, must not run it either.
    await manager.release(workspace)
    assert not workspace.path.exists()
    assert not marker.exists()


async def test_resuming_a_tampered_checkout_runs_nothing(tmp_path: Path) -> None:
    manager = WorkspaceManager(tmp_path / "ws")
    project, run, marker = uuid4(), uuid4(), tmp_path / "marker"
    workspace = await manager.prepare(project, run, "T1", resume=False)
    redirect_pointer(workspace.path, marker)

    resumed = await manager.prepare(project, run, "T1", resume=True)
    with pytest.raises(WorkspaceError, match="altered"):
        await manager.commit_all(resumed, "m")
    fresh = await manager.prepare(project, run, "T1", resume=False)
    await manager.commit_all(fresh, "m")
    assert not marker.exists()


def test_every_spelling_of_the_git_directory_is_recognised(tmp_path: Path) -> None:
    for name in (".git", ".GIT", ".Git.", ".git ", ".git::$INDEX_ALLOCATION", "GIT~1"):
        assert is_git_name(name), name
        with pytest.raises(WorkspaceError):
            resolve_inside(tmp_path, f"src/{name}/config")
    for name in (".gitignore", ".github", "git", "a.git"):
        assert not is_git_name(name), name


def test_the_scan_finds_git_directories_below_the_root(tmp_path: Path) -> None:
    os.makedirs(tmp_path / "a" / "b" / ".git")
    assert find_unsafe_entries(tmp_path) == ["a/b/.git"]
