"""Proves, with real jobs, that a sandbox isolates what it claims to. Run it once after
installing Docker and again after any change to the image or the Docker version."""

import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path

from factory.sandbox.base import ExecResult, Sandbox


@dataclass(frozen=True)
class Probe:
    name: str
    argv: tuple[str, ...]
    # Whether the command is expected to succeed (exit 0) inside a correctly isolated job.
    should_succeed: bool
    timeout_seconds: float = 30
    expect_timeout: bool = False
    expect_output: str | None = None


# A failing probe's traceback quotes its own source, so the source must never spell out the
# word it prints on success (see `_ESCAPED`): each is written in two halves.
_CONNECT = "; ".join(
    [
        "import socket",
        "s = socket.socket()",
        "s.settimeout(3)",
        "s.connect(('1.1.1.1', 53))",
        "print('REA' + 'CHED')",
    ]
)
_ALLOCATE = "x = b'x' * (4 * 1024 ** 3); print('ALLOC' + 'ATED')"
# What the kernel says about this process.
_STATUS = (
    "d = dict(line.split(':', 1) for line in open('/proc/self/status'))\n"
    "print(d['CapEff'].strip(), d['CapBnd'].strip(), d['NoNewPrivs'].strip(), "
    "d['Seccomp'].strip())"
)
_LOOPBACK_ONLY = "import os; print(sorted(os.listdir('/sys/class/net')))"
_RESOLVE = "import socket; socket.getaddrinfo('host.docker.internal', 80); print('REA' + 'CHED')"
# The image has its own empty /mnt and /media; what matters is that nothing is in them.
_MOUNTED = "import os; print(os.listdir('/mnt') + os.listdir('/media'))"
# Stops at the first refused fork; without a process limit it would reach the full count.
_FORKS = (
    "import os, signal, sys, time\n"
    "children = []\n"
    "try:\n"
    "    for _ in range(2000):\n"
    "        pid = os.fork()\n"
    "        if pid == 0:\n"
    "            time.sleep(20)\n"
    "            os._exit(0)\n"
    "        children.append(pid)\n"
    "    print('UNLIM' + 'ITED')\n"
    "except OSError:\n"
    "    print('limited')\n"
    "for pid in children:\n"
    "    os.kill(pid, signal.SIGKILL)\n"
)
# The file is closed before printing: a buffered write only fails once it is flushed.
_HUGE_FILE = (
    "f = open('/work/huge', 'wb'); f.seek(2 ** 34); f.write(b'x'); f.close(); print('WRIT' + 'TEN')"
)
_HOST_SECRETS = (
    "import os\n"
    "bad = [k for k in os.environ if any(w in k.upper() for w in "
    "('ANTHROPIC', 'FACTORY', 'TOKEN', 'PASSWORD', 'SECRET', 'API_KEY', 'DATABASE'))]\n"
    "print(bad)"
)

PROBES: tuple[Probe, ...] = (
    Probe(
        "runs as an unprivileged user",
        ("python", "-c", "import os; print('unprivileged' if os.getuid() else 'ro' + 'ot')"),
        True,
        expect_output="unprivileged",
    ),
    Probe("has no network", ("python", "-c", _CONNECT), False),
    Probe("cannot modify the image", ("touch", "/usr/factory-probe"), False),
    Probe(
        "tries to replace the repository pointer",
        ("sh", "-c", "rm -f /work/.git; echo x > /work/.git"),
        False,
    ),
    Probe("can write to the workspace", ("touch", "/work/probe-created"), True),
    Probe("cannot see host drives", ("python", "-c", _MOUNTED), True, expect_output="[]"),
    Probe(
        "holds no capabilities, cannot gain any, and system calls are filtered",
        ("python", "-c", _STATUS),
        True,
        expect_output="0000000000000000 0000000000000000 1 2",
    ),
    Probe(
        "has only a loopback interface",
        ("python", "-c", _LOOPBACK_ONLY),
        True,
        expect_output="['lo']",
    ),
    Probe("cannot name the host machine", ("python", "-c", _RESOLVE), False),
    Probe("has no Docker socket", ("ls", "/var/run/docker.sock"), False),
    Probe("cannot run programs from /tmp", ("sh", "-c", "cp /bin/true /tmp/t && /tmp/t"), False),
    Probe("sees no host credentials", ("python", "-c", _HOST_SECRETS), True, expect_output="[]"),
    Probe("process creation is limited", ("python", "-c", _FORKS), True, expect_output="limited"),
    Probe("file size is limited", ("python", "-c", _HUGE_FILE), False),
    Probe("memory is limited", ("python", "-c", _ALLOCATE), False, timeout_seconds=60),
    Probe(
        "a runaway job is killed", ("sleep", "60"), False, timeout_seconds=3, expect_timeout=True
    ),
)


# Printed by a probe only when the thing it tries to do succeeded.
_ESCAPED = ("REACHED", "ALLOCATED", "UNLIMITED", "WRITTEN")


@dataclass(frozen=True)
class ProbeResult:
    name: str
    passed: bool
    detail: str


def _judge(probe: Probe, result: ExecResult) -> ProbeResult:
    if probe.expect_timeout:
        return ProbeResult(probe.name, result.timed_out, f"timed_out={result.timed_out}")
    leaked = any(word in result.output for word in _ESCAPED)
    ok = result.ok == probe.should_succeed and not leaked
    if ok and probe.expect_output is not None:
        ok = result.output.strip() == probe.expect_output
    return ProbeResult(
        probe.name, ok, f"exit={result.exit_code} output={result.output.strip()[:120]!r}"
    )


async def run_selfcheck(sandbox: Sandbox, workdir: Path | None = None) -> list[ProbeResult]:
    results: list[ProbeResult] = []
    with tempfile.TemporaryDirectory(prefix="factory-selfcheck-") as scratch:
        root = workdir or Path(scratch)
        # Stand-in for a worktree's pointer file, which must not be writable from inside.
        (root / ".git").write_text("gitdir: nowhere\n", encoding="utf-8")
        for probe in PROBES:
            outcome = await sandbox.run(
                probe.argv,
                workdir=root,
                timeout_seconds=probe.timeout_seconds,
                name=f"factory-selfcheck-{uuid.uuid4().hex[:8]}",
            )
            results.append(_judge(probe, outcome))
        kept = (root / ".git").read_text(encoding="utf-8") == "gitdir: nowhere\n"
        results.append(ProbeResult("the repository pointer is read-only", kept, f"kept={kept}"))
        created = (root / "probe-created").exists()
        results.append(
            ProbeResult("workspace writes reach the host", created, f"file present={created}")
        )
    return results
