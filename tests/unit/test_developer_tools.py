import os
from collections.abc import Sequence
from pathlib import Path
from uuid import uuid4

import pytest

from factory.domain.results import TaskContext
from factory.roles.developer_tools import (
    CommandArgs,
    DeleteFile,
    EditArgs,
    EditFile,
    GlobArgs,
    ListFiles,
    PathArgs,
    ReadFile,
    RunCommand,
    Search,
    SearchArgs,
    Workbench,
    WriteArgs,
    WriteFile,
    developer_tools,
)
from factory.sandbox.base import ExecResult, SandboxPolicy, ScriptedSandbox
from factory.workspace.manager import WorkspaceError

CONTEXT = TaskContext(
    run_id=uuid4(), task_id=uuid4(), attempt_id=uuid4(), attempt_number=1,
    key="T1", role="developer", title="t", description="d",
)  # fmt: skip


def bench(tmp_path: Path, owned: tuple[str, ...] = ("src/app/**",)) -> Workbench:
    root = tmp_path / "w"
    root.mkdir(exist_ok=True)
    sandbox = ScriptedSandbox(lambda argv, workdir: ExecResult(0, "ran"))
    return Workbench(root, owned, sandbox, SandboxPolicy(), "factory-x")


async def test_write_read_edit_delete_inside_owned_paths(tmp_path: Path) -> None:
    b = bench(tmp_path)
    await WriteFile(b).run(WriteArgs(path="src/app/a.py", content="x = 1\ny = 2\n"), CONTEXT)
    assert await ReadFile(b).run(PathArgs(path="src/app/a.py"), CONTEXT) == "x = 1\ny = 2\n"
    await EditFile(b).run(
        EditArgs(path="src/app/a.py", old_text="x = 1", new_text="x = 9"), CONTEXT
    )
    assert (b.root / "src/app/a.py").read_text() == "x = 9\ny = 2\n"
    await DeleteFile(b).run(PathArgs(path="src/app/a.py"), CONTEXT)
    assert not (b.root / "src/app/a.py").exists()


async def test_writes_outside_the_owned_paths_are_refused(tmp_path: Path) -> None:
    b = bench(tmp_path)
    for path in ("src/other/a.py", "pyproject.toml", "tests/test_a.py", "src/app2/a.py"):
        with pytest.raises(WorkspaceError, match="not yours"):
            await WriteFile(b).run(WriteArgs(path=path, content="x"), CONTEXT)
        with pytest.raises(WorkspaceError, match="not yours"):
            await DeleteFile(b).run(PathArgs(path=path), CONTEXT)
    assert not (b.root / "pyproject.toml").exists()


async def test_other_files_can_still_be_read(tmp_path: Path) -> None:
    b = bench(tmp_path)
    (b.root / "docs").mkdir()
    (b.root / "docs" / "n.md").write_text("notes")
    assert await ReadFile(b).run(PathArgs(path="docs/n.md"), CONTEXT) == "notes"


@pytest.mark.parametrize(
    "path",
    ["../escape.py", "src/app/../../escape.py", "/etc/passwd", "C:/Windows/x", ".git/config",
     "src/app/*.py", "src/app/{a,b}.py", ""],
)  # fmt: skip
async def test_paths_cannot_escape_or_use_wildcards(tmp_path: Path, path: str) -> None:
    b = bench(tmp_path, owned=("**",))
    with pytest.raises(WorkspaceError):
        await WriteFile(b).run(WriteArgs(path=path, content="x"), CONTEXT)
    with pytest.raises((WorkspaceError, OSError)):  # a wildcard simply names no file
        await ReadFile(b).run(PathArgs(path=path), CONTEXT)
    assert not (tmp_path / "escape.py").exists()


async def test_writing_through_a_symlink_is_refused(tmp_path: Path) -> None:
    b = bench(tmp_path, owned=("**",))
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        os.symlink(outside, b.root / "link", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this account may not create symbolic links")
    with pytest.raises(WorkspaceError, match="symbolic link"):
        await WriteFile(b).run(WriteArgs(path="link/x.py", content="x"), CONTEXT)
    assert not (outside / "x.py").exists()


async def test_edit_requires_exactly_one_match(tmp_path: Path) -> None:
    b = bench(tmp_path)
    await WriteFile(b).run(WriteArgs(path="src/app/a.py", content="a\na\n"), CONTEXT)
    for old in ("a", "missing", ""):
        with pytest.raises(WorkspaceError, match="exactly once"):
            await EditFile(b).run(
                EditArgs(path="src/app/a.py", old_text=old, new_text="b"), CONTEXT
            )
    assert (b.root / "src/app/a.py").read_text() == "a\na\n"


async def test_size_and_encoding_limits(tmp_path: Path) -> None:
    b = bench(tmp_path)
    with pytest.raises(WorkspaceError, match="larger"):
        await WriteFile(b).run(WriteArgs(path="src/app/big.py", content="x" * 300_000), CONTEXT)
    (b.root / "bin.dat").write_bytes(b"\xff\xfe\x00")
    with pytest.raises(WorkspaceError, match="UTF-8"):
        await ReadFile(b).run(PathArgs(path="bin.dat"), CONTEXT)


async def test_listing_and_searching(tmp_path: Path) -> None:
    b = bench(tmp_path)
    for name, text in (("src/app/a.py", "def alpha(): ...\n"), ("src/app/b.py", "beta = 1\n")):
        await WriteFile(b).run(WriteArgs(path=name, content=text), CONTEXT)
    (b.root / ".git").mkdir()
    (b.root / ".git" / "HEAD").write_text("ref")
    listing = await ListFiles(b).run(GlobArgs(glob="**"), CONTEXT)
    assert listing.splitlines() == ["src/app/a.py", "src/app/b.py"]
    assert await ListFiles(b).run(GlobArgs(glob="docs/**"), CONTEXT) == "no files match"
    hits = await Search(b).run(SearchArgs(pattern=r"def \w+", glob="src/**"), CONTEXT)
    assert hits == "src/app/a.py:1: def alpha(): ..."
    assert await Search(b).run(SearchArgs(pattern="zzz", glob="**"), CONTEXT) == "no matches"
    with pytest.raises(WorkspaceError, match="regular expression"):
        await Search(b).run(SearchArgs(pattern="(", glob="**"), CONTEXT)


async def test_commands_run_in_the_sandbox_with_bounded_timeouts(tmp_path: Path) -> None:
    def behaviour(argv: Sequence[str], workdir: Path) -> ExecResult:
        return ExecResult(3, "boom", duration_ms=12)

    box = ScriptedSandbox(behaviour)
    b = Workbench(tmp_path, ("**",), box, SandboxPolicy(max_timeout_seconds=100), "factory-x")
    tool = RunCommand(b)
    out = await tool.run(CommandArgs(argv=["pytest", "-q"], timeout_seconds=100_000), CONTEXT)
    assert out.startswith("exit code 3 after 12 ms")
    assert "boom" in out
    assert box.calls[0][0] == ("pytest", "-q")
    assert box.calls[0][1] == tmp_path
    assert box.calls[0][2] == 100  # clamped to the policy, whatever the model asked for
    await tool.run(CommandArgs(argv=["a"], timeout_seconds=-5), CONTEXT)
    assert box.calls[1][2] == 1
    assert b.commands_run == 2
    for bad in ([], [""], ["ok", ""]):
        with pytest.raises(WorkspaceError):
            await tool.run(CommandArgs(argv=bad, timeout_seconds=5), CONTEXT)


async def test_timeouts_are_reported_to_the_model(tmp_path: Path) -> None:
    box = ScriptedSandbox(lambda argv, workdir: ExecResult(-1, "", timed_out=True))
    b = Workbench(tmp_path, ("**",), box, SandboxPolicy(), "factory-x")
    out = await RunCommand(b).run(CommandArgs(argv=["sleep", "9"], timeout_seconds=5), CONTEXT)
    assert out.startswith("TIMED OUT")


def test_container_names_are_unique_per_command(tmp_path: Path) -> None:
    b = bench(tmp_path)
    names = {b.next_container_name() for _ in range(5)}
    assert len(names) == 5
    assert all(n.startswith("factory-x-") for n in names)


def test_the_run_command_tool_can_be_withheld(tmp_path: Path) -> None:
    b = bench(tmp_path)
    assert "run_command" in {t.name for t in developer_tools(b)}
    assert "run_command" not in {t.name for t in developer_tools(b, can_run=False)}


async def test_a_restricted_reader_sees_only_what_it_may(tmp_path: Path) -> None:
    root = tmp_path / "w"
    for path in ("src/app/secret.py", "tests/test_a.py", "docs/api.md", "pyproject.toml"):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(b"needle = 1\n")
    sandbox = ScriptedSandbox(lambda argv, workdir: ExecResult(0, ""))
    b = Workbench(
        root, ("tests/**",), sandbox, SandboxPolicy(), "factory-x",
        readable_paths=("tests/**", "docs/**", "*.toml"),
    )  # fmt: skip

    assert await ReadFile(b).run(PathArgs(path="tests/test_a.py"), CONTEXT) == "needle = 1\n"
    assert await ReadFile(b).run(PathArgs(path="pyproject.toml"), CONTEXT) == "needle = 1\n"
    with pytest.raises(WorkspaceError, match="not available"):
        await ReadFile(b).run(PathArgs(path="src/app/secret.py"), CONTEXT)

    listing = await ListFiles(b).run(GlobArgs(glob="**/*"), CONTEXT)
    assert "src/app/secret.py" not in listing
    assert "tests/test_a.py" in listing
    found = await Search(b).run(SearchArgs(pattern="needle", glob="**/*"), CONTEXT)
    assert "secret.py" not in found
    assert "tests/test_a.py" in found


def test_the_compliance_reviewer_gets_read_only_tools(tmp_path: Path) -> None:
    names = {t.name for t in developer_tools(bench(tmp_path), can_run=False, can_write=False)}
    assert names == {"read_file", "list_files", "search"}
