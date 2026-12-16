"""What the Developer agent can do: read the workspace, change files it owns, run commands
in the sandbox. Every path is confined to the workspace; writes are confined to the paths the
plan gave this task."""

import itertools
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from factory.domain.planning import paths_overlap
from factory.domain.results import TaskContext
from factory.sandbox.base import Sandbox, SandboxPolicy
from factory.workspace.manager import WorkspaceError, resolve_inside

MAX_FILE_BYTES = 200_000
MAX_LISTED = 400
MAX_MATCHES = 100
_WILDCARDS = re.compile(r"[*?\[\]{}]")


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PathArgs(_Args):
    path: str


class WriteArgs(_Args):
    path: str
    content: str


class EditArgs(_Args):
    path: str
    old_text: str
    new_text: str


class GlobArgs(_Args):
    glob: str


class SearchArgs(_Args):
    pattern: str
    glob: str


class CommandArgs(_Args):
    argv: list[str]
    timeout_seconds: int


def line_reader(root: Path) -> Callable[[str], list[str] | None]:
    """Lines of a file inside `root`, or None. Used to check the evidence agents cite."""

    def read_lines(relative: str) -> list[str] | None:
        try:
            target = resolve_inside(root, relative)
            return target.read_text(encoding="utf-8").splitlines()
        except (WorkspaceError, OSError, UnicodeDecodeError):
            return None

    return read_lines


@dataclass
class Workbench:
    """The state the tools share for one attempt."""

    root: Path
    owned_paths: tuple[str, ...]
    sandbox: Sandbox
    policy: SandboxPolicy
    container_prefix: str
    # None means every file may be read. The Testing agent may not read the code under test.
    readable_paths: tuple[str, ...] | None = None
    commands_run: int = 0
    _counter: Any = field(default_factory=itertools.count, repr=False)

    def next_container_name(self) -> str:
        return f"{self.container_prefix}-{next(self._counter)}"

    def relative(self, path: str) -> str:
        return resolve_inside(self.root, path).relative_to(self.root).as_posix()

    def may_read(self, relative: str) -> bool:
        if self.readable_paths is None:
            return True
        return any(paths_overlap(allowed, relative) for allowed in self.readable_paths)

    def readable(self, path: str) -> Path:
        """The real path, if this agent may read it."""
        target = resolve_inside(self.root, path)
        relative = target.relative_to(self.root).as_posix()
        if not self.may_read(relative):
            raise WorkspaceError(f"{relative} is not available to you")
        return target

    def writable(self, path: str) -> Path:
        """The real path, if this task may change it."""
        if _WILDCARDS.search(path):
            raise WorkspaceError("a file path cannot contain wildcards")
        target = resolve_inside(self.root, path)
        relative = target.relative_to(self.root).as_posix()
        if not any(paths_overlap(owned, relative) for owned in self.owned_paths):
            raise WorkspaceError(
                f"{relative} is not yours to change. This task owns: {list(self.owned_paths)}"
            )
        return target


def _text(path: Path) -> str:
    data = path.read_bytes()
    if len(data) > MAX_FILE_BYTES:
        raise WorkspaceError(f"{path.name} is larger than {MAX_FILE_BYTES} bytes")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise WorkspaceError(f"{path.name} is not UTF-8 text") from exc


def _files(root: Path) -> list[str]:
    found: list[str] = []
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if relative.parts[0] == ".git" or not path.is_file() or path.is_symlink():
            continue
        found.append(relative.as_posix())
    return found


class ReadFile:
    name = "read_file"
    description = "Read a UTF-8 text file in the workspace. Any file may be read."
    input_model = PathArgs

    def __init__(self, bench: Workbench) -> None:
        self._bench = bench

    async def run(self, args: PathArgs, context: TaskContext) -> str:
        return _text(self._bench.readable(args.path))


class ListFiles:
    name = "list_files"
    description = (
        "List files in the workspace matching a glob such as `src/**/*.py` (use `**` for all). "
        f"At most {MAX_LISTED} are shown."
    )
    input_model = GlobArgs

    def __init__(self, bench: Workbench) -> None:
        self._bench = bench

    async def run(self, args: GlobArgs, context: TaskContext) -> str:
        matches = [
            f
            for f in _files(self._bench.root)
            if paths_overlap(args.glob, f) and self._bench.may_read(f)
        ]
        shown = matches[:MAX_LISTED]
        more = (
            f"\n[{len(matches) - MAX_LISTED} more not shown]" if len(matches) > MAX_LISTED else ""
        )
        return "\n".join(shown) + more if shown else "no files match"


class Search:
    name = "search"
    description = (
        "Search files matching a glob for a regular expression. Returns `path:line: text` "
        f"for at most {MAX_MATCHES} matches."
    )
    input_model = SearchArgs

    def __init__(self, bench: Workbench) -> None:
        self._bench = bench

    async def run(self, args: SearchArgs, context: TaskContext) -> str:
        try:
            pattern = re.compile(args.pattern)
        except re.error as exc:
            raise WorkspaceError(f"invalid regular expression: {exc}") from exc
        hits: list[str] = []
        for relative in _files(self._bench.root):
            if not paths_overlap(args.glob, relative) or not self._bench.may_read(relative):
                continue
            try:
                text = _text(self._bench.root / relative)
            except WorkspaceError:
                continue
            for number, line in enumerate(text.splitlines(), 1):
                if pattern.search(line):
                    hits.append(f"{relative}:{number}: {line.strip()[:200]}")
                    if len(hits) >= MAX_MATCHES:
                        return "\n".join(hits) + "\n[stopped at the match limit]"
        return "\n".join(hits) if hits else "no matches"


class WriteFile:
    name = "write_file"
    description = "Create or overwrite a text file this task owns. Parent directories are created."
    input_model = WriteArgs

    def __init__(self, bench: Workbench) -> None:
        self._bench = bench

    async def run(self, args: WriteArgs, context: TaskContext) -> str:
        if len(args.content.encode()) > MAX_FILE_BYTES:
            raise WorkspaceError(f"content is larger than {MAX_FILE_BYTES} bytes")
        target = self._bench.writable(args.path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(args.content, encoding="utf-8", newline="\n")
        return f"wrote {self._bench.relative(args.path)} ({len(args.content)} characters)"


class EditFile:
    name = "edit_file"
    description = (
        "Replace one exact occurrence of `old_text` with `new_text` in a file this task owns. "
        "`old_text` must appear exactly once; include enough surrounding text to make it unique."
    )
    input_model = EditArgs

    def __init__(self, bench: Workbench) -> None:
        self._bench = bench

    async def run(self, args: EditArgs, context: TaskContext) -> str:
        target = self._bench.writable(args.path)
        text = _text(target)
        count = text.count(args.old_text)
        if args.old_text == "" or count != 1:
            raise WorkspaceError(f"old_text must appear exactly once; it appears {count} times")
        target.write_text(
            text.replace(args.old_text, args.new_text), encoding="utf-8", newline="\n"
        )
        return f"edited {self._bench.relative(args.path)}"


class DeleteFile:
    name = "delete_file"
    description = "Delete a file this task owns."
    input_model = PathArgs

    def __init__(self, bench: Workbench) -> None:
        self._bench = bench

    async def run(self, args: PathArgs, context: TaskContext) -> str:
        target = self._bench.writable(args.path)
        if not target.is_file():
            raise WorkspaceError(f"{args.path} is not a file")
        target.unlink()
        return f"deleted {self._bench.relative(args.path)}"


class RunCommand:
    name = "run_command"
    description = (
        "Run a command in an isolated container with no network and the workspace mounted at "
        "/work. `argv` is the program and its arguments (there is no shell: use "
        '["python", "-m", "pytest", "-q"]). Python 3.13, pytest, ruff, mypy, FastAPI, '
        "SQLAlchemy and httpx are installed; nothing else can be installed. Files the command "
        "creates are part of your work and must be inside the paths you own."
    )
    input_model = CommandArgs

    def __init__(self, bench: Workbench) -> None:
        self._bench = bench

    async def run(self, args: CommandArgs, context: TaskContext) -> str:
        if not args.argv or not all(args.argv):
            raise WorkspaceError("argv must be a non-empty list of non-empty strings")
        policy = self._bench.policy
        timeout = max(1, min(args.timeout_seconds, int(policy.max_timeout_seconds)))
        name = self._bench.next_container_name()
        result = await self._bench.sandbox.run(
            args.argv, workdir=self._bench.root, timeout_seconds=timeout, name=name
        )
        self._bench.commands_run += 1
        status = "TIMED OUT" if result.timed_out else f"exit code {result.exit_code}"
        note = "\n[output truncated]" if result.truncated else ""
        return f"{status} after {result.duration_ms} ms\n{result.output}{note}"


def developer_tools(
    bench: Workbench, *, can_run: bool = True, can_write: bool = True
) -> tuple[Any, ...]:
    tools: list[Any] = [ReadFile(bench), ListFiles(bench), Search(bench)]
    if can_write:
        tools += [WriteFile(bench), EditFile(bench), DeleteFile(bench)]
    if can_run:
        tools.append(RunCommand(bench))
    return tuple(tools)
