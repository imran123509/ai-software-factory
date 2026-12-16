"""Git, run safely on the host.

Agents influence the *contents* of a repository, so every command here is run without a
shell, without hooks, without a fsmonitor and without reading user or system configuration.
"""

import asyncio
import os
from collections.abc import Mapping, Sequence
from pathlib import Path

from factory.domain.errors import FactoryError

_SAFE_CONFIG = (
    "core.hooksPath=/dev/null",
    "core.fsmonitor=false",
    "core.autocrlf=false",
    "core.quotepath=false",
    "protocol.allow=never",
    "commit.gpgsign=false",
    "user.name=software-factory",
    "user.email=factory@localhost",
    "advice.detachedHead=false",
    "init.defaultBranch=main",
    # Automatic repacking could start while other tasks are using the same repository.
    "gc.auto=0",
    "safe.bareRepository=explicit",
    "submodule.recurse=false",
    "diff.ignoreSubmodules=all",
    "core.protectNTFS=true",
    "core.protectHFS=true",
    "maintenance.auto=false",
)


class GitError(FactoryError):
    def __init__(self, args: Sequence[str], code: int, output: str) -> None:
        super().__init__(f"git {' '.join(args[:3])} failed ({code}): {output.strip()[:500]}")
        self.code = code
        self.output = output


def _environment() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_OPTIONAL_LOCKS="0",
    )
    return env


async def git(
    cwd: Path,
    *args: str,
    check: bool = True,
    timeout: float = 120,  # noqa: ASYNC109
    env: Mapping[str, str] | None = None,
    allow_protocol: str | None = None,
) -> str:
    """`env` and `allow_protocol` are for `workspace.remote`; no other command may reach a
    remote."""
    config = list(_SAFE_CONFIG)
    if allow_protocol:
        config.append(f"protocol.{allow_protocol}.allow=always")
    command = ["git", *(f for c in config for f in ("-c", c)), *args]
    process = await asyncio.create_subprocess_exec(
        *command,
        cwd=cwd,
        env={**_environment(), **(env or {})},
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        async with asyncio.timeout(timeout):
            stdout, _ = await process.communicate()
    except BaseException:
        process.kill()
        await process.wait()
        raise
    output = stdout.decode(errors="replace")
    code = process.returncode if process.returncode is not None else -1
    if check and code != 0:
        raise GitError(args, code, output)
    return output if code == 0 else f"\0{code}\0{output}"


async def git_ok(cwd: Path, *args: str) -> bool:
    """Run a yes/no git command (for example `merge-base --is-ancestor`)."""
    return not (await git(cwd, *args, check=False)).startswith("\0")
