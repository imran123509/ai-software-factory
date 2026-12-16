"""Where generated code runs. Nothing an agent writes is ever executed on the host."""

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from factory.domain.errors import FactoryError


class SandboxUnavailableError(FactoryError):
    """No usable isolation backend. Callers must fail closed, never fall back to the host."""


@dataclass(frozen=True)
class SandboxPolicy:
    image: str = "factory-sandbox:py313"
    cpus: float = 1.0
    memory_mb: int = 1024
    pids: int = 256
    tmp_mb: int = 256
    default_timeout_seconds: float = 300
    max_timeout_seconds: float = 900
    max_output_bytes: int = 64_000
    # Total size of the workspace a job may leave behind, and of any one file it writes.
    workspace_mb: int = 512
    file_mb: int = 256
    # An alternative OCI runtime, e.g. "runsc" (gVisor) for a separate kernel.
    runtime: str | None = None
    # Packages a person has approved beyond those the image provides.
    extra_dependencies: tuple[str, ...] = ()


@dataclass(frozen=True)
class ExecResult:
    exit_code: int
    output: str
    timed_out: bool = False
    truncated: bool = False
    duration_ms: int = 0

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


class Sandbox(Protocol):
    async def run(
        self,
        argv: Sequence[str],
        *,
        workdir: Path,
        timeout_seconds: float,
        name: str,
    ) -> ExecResult:
        """Run `argv` (no shell) with `workdir` as the only writable, visible host directory.
        The job has no network. `name` identifies it so it can be killed on timeout."""
        ...

    async def check_available(self) -> None:
        """Raise SandboxUnavailableError unless jobs can really be isolated."""
        ...


class ScriptedSandbox:
    """For tests: answers each command from a function, which may also change the worktree to
    stand in for what the command would have done. It isolates nothing."""

    def __init__(self, behaviour: Callable[[Sequence[str], Path], ExecResult]) -> None:
        self._behaviour = behaviour
        self.calls: list[tuple[tuple[str, ...], Path, float]] = []

    async def run(
        self, argv: Sequence[str], *, workdir: Path, timeout_seconds: float, name: str
    ) -> ExecResult:
        self.calls.append((tuple(argv), workdir, timeout_seconds))
        return self._behaviour(argv, workdir)

    async def check_available(self) -> None:
        return None


class LimitedSandbox:
    """At most `max_parallel` jobs at once, so parallel tasks cannot together claim more
    memory and CPU than the machine has. Waiting does not count against a job's timeout."""

    def __init__(self, inner: Sandbox, max_parallel: int) -> None:
        self._inner = inner
        self._slots = asyncio.Semaphore(max_parallel)

    async def run(
        self, argv: Sequence[str], *, workdir: Path, timeout_seconds: float, name: str
    ) -> ExecResult:
        async with self._slots:
            return await self._inner.run(
                argv, workdir=workdir, timeout_seconds=timeout_seconds, name=name
            )

    async def check_available(self) -> None:
        await self._inner.check_available()
