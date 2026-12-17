"""Docker backend. Every flag below is a security decision; each is asserted in a test."""

import asyncio
import contextlib
import os
import time
from collections.abc import Sequence
from pathlib import Path

import structlog

from factory.sandbox.base import ExecResult, SandboxPolicy, SandboxUnavailableError

log = structlog.get_logger()

UNPRIVILEGED_USER = "10001:10001"


def container_user() -> str:
    """Who jobs run as. On a Linux host, the factory's own uid, so a job can write the
    checkout it is given; never root. Elsewhere (Docker Desktop maps file ownership itself)
    the image's unprivileged user."""
    getuid = getattr(os, "getuid", None)
    getgid = getattr(os, "getgid", None)
    if getuid is None or getgid is None or getuid() == 0:
        return UNPRIVILEGED_USER
    return f"{getuid()}:{getgid()}"


WORKDIR_IN_CONTAINER = "/work"


def docker_command(
    policy: SandboxPolicy, argv: Sequence[str], *, workdir: Path, name: str
) -> list[str]:
    """The exact `docker run` invocation. Pure, so it can be tested without Docker."""
    if not argv:
        raise ValueError("a command is required")
    source = workdir.resolve()
    mounts = ["--volume", f"{source}:{WORKDIR_IN_CONTAINER}:rw"]
    if (source / ".git").is_file():
        # The pointer to the host repository must not be replaceable from inside. The host
        # also refuses an altered one, which is the defence that does not depend on Docker.
        mounts += ["--volume", f"{source / '.git'}:{WORKDIR_IN_CONTAINER}/.git:ro"]
    runtime = ["--runtime", policy.runtime] if policy.runtime else []
    return [
        "docker",
        "run",
        "--rm",
        "--name",
        name,
        *runtime,
        "--pull",
        "never",  # only the image the operator built, never one fetched on demand
        "--init",  # reap orphaned processes so they cannot pile up against the limit
        "--hostname",
        "sandbox",
        "--ipc",
        "none",
        "--log-driver",
        "none",  # output is read directly; the daemon must not store an unbounded copy
        "--ulimit",
        f"fsize={policy.file_mb * 1024 * 1024}",
        "--ulimit",
        "nofile=1024:1024",
        "--ulimit",
        "core=0",
        "--network",
        "none",  # generated code cannot reach the internet or this machine's services
        "--read-only",  # the image cannot be modified
        "--tmpfs",
        f"/tmp:rw,noexec,nosuid,size={policy.tmp_mb}m",  # noqa: S108 - inside the container
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--pids-limit",
        str(policy.pids),
        "--memory",
        f"{policy.memory_mb}m",
        "--memory-swap",
        f"{policy.memory_mb}m",  # no swap: the memory limit is real
        "--cpus",
        str(policy.cpus),
        "--user",
        container_user(),
        "--env",
        "HOME=/tmp",
        "--env",
        "PYTHONDONTWRITEBYTECODE=1",
        *mounts,
        "--workdir",
        WORKDIR_IN_CONTAINER,
        "--entrypoint",
        "",  # the caller's argv is the whole command, never mixed with an image entrypoint
        policy.image,
        *argv,
    ]


class OutputCapture:
    """Keeps the start and the end of a job's output. The end matters most: a test run's
    summary and the traceability line come last, so dropping the tail would lose them."""

    _MARK = b"\n[... output truncated ...]\n"

    def __init__(self, limit: int) -> None:
        self._head_limit = limit // 2
        self._tail_limit = limit - self._head_limit
        self._head = bytearray()
        self._tail = bytearray()
        self.truncated = False

    def feed(self, chunk: bytes) -> None:
        room = self._head_limit - len(self._head)
        if room > 0:
            self._head.extend(chunk[:room])
            chunk = chunk[room:]
        if chunk:
            self._tail.extend(chunk)
            if len(self._tail) > self._tail_limit:
                del self._tail[: len(self._tail) - self._tail_limit]
                self.truncated = True

    def text(self) -> str:
        data = bytes(self._head) + (self._MARK if self.truncated else b"") + bytes(self._tail)
        return data.decode(errors="replace")


def directory_bytes(root: Path) -> int:
    """Size of the files under `root`, without following links."""
    total = 0
    for current, _, files in os.walk(root):
        for name in files:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(current, name)).st_size
    return total


class DockerSandbox:
    def __init__(self, policy: SandboxPolicy) -> None:
        self._policy = policy

    async def check_available(self) -> None:
        try:
            process = await asyncio.create_subprocess_exec(
                "docker",
                "image",
                "inspect",
                self._policy.image,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(process.communicate(), 30)
        except (FileNotFoundError, TimeoutError) as exc:
            raise SandboxUnavailableError(f"docker is not usable: {exc!r}") from exc
        if process.returncode != 0:
            raise SandboxUnavailableError(
                f"sandbox image {self._policy.image!r} is missing; build it with "
                f"`docker build -t {self._policy.image} docker/sandbox` "
                f"({stderr.decode(errors='replace').strip()[:200]})"
            )

    async def run(
        self, argv: Sequence[str], *, workdir: Path, timeout_seconds: float, name: str
    ) -> ExecResult:
        limit = min(timeout_seconds, self._policy.max_timeout_seconds)
        command = docker_command(self._policy, argv, workdir=workdir, name=name)
        started = time.monotonic()
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
        except FileNotFoundError as exc:
            raise SandboxUnavailableError("docker is not installed") from exc
        capture = OutputCapture(self._policy.max_output_bytes)

        async def drain() -> None:
            stream = process.stdout
            if stream is None:
                raise RuntimeError("the sandbox process has no output pipe")
            while chunk := await stream.read(8192):
                capture.feed(chunk)  # keep reading so the job is never blocked on a full pipe

        timed_out = False
        try:
            async with asyncio.timeout(limit):
                await asyncio.gather(drain(), process.wait())
        except TimeoutError:
            timed_out = True
            await self._kill(name)
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
        except asyncio.CancelledError:
            await self._kill(name)  # a cancelled task must not leave a job running
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            raise
        exit_code = process.returncode if process.returncode is not None else -1
        output = capture.text()
        # Docker cannot cap a bind mount, so the size is checked after the job. Time, file
        # size and memory limits bound how far past it a job can get.
        size = await asyncio.to_thread(directory_bytes, workdir)
        if size > self._policy.workspace_mb * 1024 * 1024:
            exit_code = exit_code or 1
            output += f"\nthe workspace exceeds its {self._policy.workspace_mb} MB limit"
        return ExecResult(
            exit_code=exit_code,
            output=output,
            timed_out=timed_out,
            truncated=capture.truncated,
            duration_ms=int((time.monotonic() - started) * 1000),
        )

    @staticmethod
    async def _kill(name: str) -> None:
        try:
            killer = await asyncio.create_subprocess_exec(
                "docker",
                "kill",
                name,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(killer.wait(), 30)
        except (OSError, TimeoutError):
            log.warning("sandbox.kill_failed", name=name)
