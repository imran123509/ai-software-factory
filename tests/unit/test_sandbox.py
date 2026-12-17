import asyncio
import shutil
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from factory.sandbox.base import ExecResult, SandboxPolicy, ScriptedSandbox
from factory.sandbox.docker import (
    UNPRIVILEGED_USER,
    DockerSandbox,
    container_user,
    directory_bytes,
    docker_command,
)
from factory.sandbox.selfcheck import PROBES, run_selfcheck

POLICY = SandboxPolicy(image="img:1", cpus=1.5, memory_mb=512, pids=100, tmp_mb=64)


def command(argv: Sequence[str] = ("python", "-V"), workdir: Path = Path(".")) -> list[str]:
    return docker_command(POLICY, argv, workdir=workdir, name="job-1")


def flag(args: list[str], name: str) -> str:
    return args[args.index(name) + 1]


def test_every_isolation_flag_is_present_and_correct() -> None:
    args = command()
    assert flag(args, "--network") == "none"
    assert "--read-only" in args
    assert flag(args, "--cap-drop") == "ALL"
    assert flag(args, "--security-opt") == "no-new-privileges"
    assert flag(args, "--pids-limit") == "100"
    assert flag(args, "--memory") == "512m"
    assert flag(args, "--memory-swap") == "512m"  # equal to memory: no swap
    assert flag(args, "--cpus") == "1.5"
    assert flag(args, "--user") == container_user()
    assert not flag(args, "--user").startswith("0:")
    assert flag(args, "--name") == "job-1"
    assert "--rm" in args
    assert flag(args, "--tmpfs").startswith("/tmp:rw,noexec,nosuid,size=64m")  # noqa: S108


def test_nothing_dangerous_is_requested() -> None:
    args = command()
    for forbidden in ("--privileged", "--pid", "--device", "--cap-add", "--uts"):
        assert forbidden not in args
    assert not any(a.startswith(("--pid=", "--ipc=", "--network=host")) for a in args)
    assert not any("docker.sock" in a for a in args)
    assert flag(args, "--network") != "host"
    assert flag(args, "--ipc") == "none"
    assert "seccomp" not in " ".join(args)  # Docker's default filter stays on
    # Exactly one volume: the workspace.
    assert args.count("--volume") == 1


def test_the_workspace_is_the_only_mount_and_the_command_is_never_a_shell_string() -> None:
    args = command(("python", "-c", "print('a b; rm -rf /')"), workdir=Path("some/dir"))
    volume = flag(args, "--volume")
    assert volume.endswith(":/work:rw")
    assert str(Path("some/dir").resolve()) in volume
    image_at = args.index("img:1")
    assert args[image_at + 1 :] == ["python", "-c", "print('a b; rm -rf /')"]
    assert args[args.index("--entrypoint") + 1] == ""


def test_an_empty_command_is_refused() -> None:
    with pytest.raises(ValueError, match="command"):
        command(())


async def test_selfcheck_passes_a_sandbox_that_isolates() -> None:
    def perfect(argv: Sequence[str], workdir: Path) -> ExecResult:
        for probe in PROBES:
            if tuple(argv) != probe.argv:
                continue
            if probe.expect_timeout:
                return ExecResult(-1, "", timed_out=True)
            if argv[:2] == ("touch", "/work/probe-created"):
                (workdir / "probe-created").write_text("")
            if probe.should_succeed:
                return ExecResult(0, probe.expect_output or "")
        return ExecResult(1, "denied")

    results = await run_selfcheck(ScriptedSandbox(perfect))
    assert all(r.passed for r in results), [r for r in results if not r.passed]
    assert len(results) == len(PROBES) + 2  # plus the two checks made from the host


async def test_selfcheck_catches_a_leaky_sandbox() -> None:
    def leaky(argv: Sequence[str], workdir: Path) -> ExecResult:
        return ExecResult(
            0, "REACHED ALLOCATED UNLIMITED WRITTEN root"
        )  # everything works, including what must not

    results = await run_selfcheck(ScriptedSandbox(leaky))
    failed = {r.name for r in results if not r.passed}
    assert {
        "runs as an unprivileged user",
        "has no network",
        "cannot modify the image",
        "cannot see host drives",
        "memory is limited",
        "a runaway job is killed",
        "process creation is limited",
        "file size is limited",
        "holds no capabilities, cannot gain any, and system calls are filtered",
        "cannot run programs from /tmp",
    } <= failed


@pytest.mark.skipif(shutil.which("docker") is None, reason="Docker is not installed here")
async def test_the_real_docker_sandbox_isolates() -> None:
    """Runs only where Docker and the image exist. This is the test that matters."""
    sandbox = DockerSandbox(SandboxPolicy(memory_mb=512))
    await sandbox.check_available()
    results = await run_selfcheck(sandbox)
    assert all(r.passed for r in results), [r for r in results if not r.passed]


def test_output_capture_keeps_the_start_and_the_end() -> None:
    from factory.sandbox.docker import OutputCapture

    capture = OutputCapture(100)
    for chunk in (b"HEAD" + b"x" * 200, b"y" * 200, b"TAIL-SUMMARY"):
        capture.feed(chunk)
    text = capture.text()
    assert capture.truncated
    assert text.startswith("HEAD")
    assert text.endswith("TAIL-SUMMARY")  # a test run's summary and trace come last
    assert "truncated" in text
    assert len(text) < 200


def test_output_capture_leaves_short_output_alone() -> None:
    from factory.sandbox.docker import OutputCapture

    capture = OutputCapture(100)
    capture.feed(b"a" * 30)
    capture.feed(b"b" * 30)
    assert capture.text() == "a" * 30 + "b" * 30
    assert not capture.truncated


def test_resource_limits_and_no_image_pulls() -> None:
    args = command()
    assert flag(args, "--pull") == "never"
    assert "--init" in args
    assert flag(args, "--log-driver") == "none"
    limits = [args[i + 1] for i, a in enumerate(args) if a == "--ulimit"]
    assert f"fsize={256 * 1024 * 1024}" in limits
    assert "core=0" in limits
    assert "--runtime" not in args


def test_an_alternative_runtime_is_used_when_configured() -> None:
    policy = SandboxPolicy(runtime="runsc")
    args = docker_command(policy, ["true"], workdir=Path("."), name="j")
    assert flag(args, "--runtime") == "runsc"


def test_a_worktree_pointer_is_mounted_read_only(tmp_path: Path) -> None:
    (tmp_path / ".git").write_text("gitdir: elsewhere")
    args = command(workdir=tmp_path)
    volumes = [args[i + 1] for i, a in enumerate(args) if a == "--volume"]
    assert volumes[0].endswith(":/work:rw")
    assert volumes[1].endswith(":/work/.git:ro")
    assert len(volumes) == 2


def test_directory_size_counts_files_and_ignores_missing_ones(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "x").write_bytes(b"1" * 100)
    (tmp_path / "y").write_bytes(b"1" * 50)
    assert directory_bytes(tmp_path) == 150


async def test_a_job_that_overfills_the_workspace_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_exec = asyncio.create_subprocess_exec

    async def stand_in(*command: str, **options: Any) -> Any:
        return await real_exec(sys.executable, "-c", "print('done')", **options)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", stand_in)
    sandbox = DockerSandbox(SandboxPolicy(workspace_mb=1))

    async def job() -> ExecResult:
        return await sandbox.run(["true"], workdir=tmp_path, timeout_seconds=30, name="j")

    assert (await job()).exit_code == 0
    (tmp_path / "big").write_bytes(b"0" * (1024 * 1024 + 1))
    over = await job()
    assert over.exit_code != 0
    assert "exceeds its 1 MB limit" in over.output


def test_a_probe_that_fails_cannot_look_like_an_escape() -> None:
    """A Python traceback quotes the probe's source, which once made two blocked probes
    report that they had got through."""
    for probe in PROBES:
        source = " ".join(probe.argv)
        for marker in ("REACHED", "ALLOCATED", "UNLIMITED", "WRITTEN"):
            assert marker not in source, probe.name


def test_jobs_never_run_as_root(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    monkeypatch.setattr(os, "getuid", lambda: 0, raising=False)
    monkeypatch.setattr(os, "getgid", lambda: 0, raising=False)
    assert container_user() == UNPRIVILEGED_USER
    monkeypatch.setattr(os, "getuid", lambda: 1001, raising=False)
    monkeypatch.setattr(os, "getgid", lambda: 118, raising=False)
    assert container_user() == "1001:118"  # a Linux host: the factory's own user
    monkeypatch.delattr(os, "getuid", raising=False)
    monkeypatch.delattr(os, "getgid", raising=False)
    assert container_user() == UNPRIVILEGED_USER  # Windows
