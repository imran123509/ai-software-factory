"""Quality gates for a developer task, run in the sandbox against the committed work.

The commands are fixed here, not chosen by the agent, so the agent cannot weaken them. A gate
that cannot run is an `error`, never a pass. Verification passes only if at least one gate
ran and every gate passed (see `verification_failure`).
"""

from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from factory.domain.compliance import check_test_module
from factory.domain.enums import GateOutcome
from factory.domain.planning import paths_overlap
from factory.domain.results import Validation
from factory.sandbox.base import ExecResult, Sandbox

# Parses every Python file without importing or writing anything.
_SYNTAX_CHECK = (
    "import ast, pathlib, sys\n"
    "bad = []\n"
    "for p in pathlib.Path('.').rglob('*.py'):\n"
    "    if '.git' in p.parts: continue\n"
    "    try: ast.parse(p.read_text(encoding='utf-8'), str(p))\n"
    "    except SyntaxError as e: bad.append(f'{p}:{e.lineno}: {e.msg}')\n"
    "print('\\n'.join(bad))\n"
    "sys.exit(1 if bad else 0)\n"
)

NO_TESTS_COLLECTED = 5  # pytest's exit code when a project has no tests yet


@dataclass(frozen=True)
class Gate:
    name: str
    argv: tuple[str, ...]
    skipped_exit_codes: frozenset[int] = frozenset()


PYTHON_GATES: tuple[Gate, ...] = (
    Gate("syntax", ("python", "-c", _SYNTAX_CHECK)),
    # Not judged: import order (ruff decides what is first-party from the files that exist, so
    # another task adding a package would fail an unchanged file) and executable bits (a
    # Windows host mounts every file as executable, and git there does not record them).
    Gate("lint", ("ruff", "check", "--no-cache", "--extend-ignore", "I001,EXE", ".")),
    Gate(
        "tests",
        (
            "env",
            "PYTHONPATH=src:.",
            "python",
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            # The project's own options could make a run "pass" without running a test.
            "-o",
            "addopts=",
        ),
        frozenset({NO_TESTS_COLLECTED}),
    ),
    # Ruff's port of the Bandit rules. `--isolated` and `--ignore-noqa` so that neither the
    # generated project's configuration nor a comment can switch a rule off.
    Gate(
        "security",
        (
            "ruff",
            "check",
            "--no-cache",
            "--isolated",
            "--select",
            "S",
            "--ignore",
            "S101",
            "--ignore-noqa",
            "--exclude",
            "tests",
            ".",
        ),
    ),
)


# The Testing agent's work is judged on the tests themselves; whether they pass is decided
# later, against the finished implementation (which may not exist yet).
AUTHOR_GATES: tuple[Gate, ...] = PYTHON_GATES[:2]


@dataclass(frozen=True)
class GateRun:
    validation: Validation
    log: str


def classify(gate: Gate, result: ExecResult) -> GateOutcome:
    if result.timed_out:
        return GateOutcome.ERROR
    if result.exit_code == 0:
        return GateOutcome.PASSED
    if result.exit_code in gate.skipped_exit_codes:
        return GateOutcome.SKIPPED
    return GateOutcome.FAILED


async def run_gates(
    sandbox: Sandbox,
    workdir: Path,
    *,
    name_prefix: str,
    timeout_seconds: float,
    gates: Sequence[Gate] = PYTHON_GATES,
) -> list[GateRun]:
    runs: list[GateRun] = []
    for number, gate in enumerate(gates):
        result = await sandbox.run(
            gate.argv,
            workdir=workdir,
            timeout_seconds=timeout_seconds,
            name=f"{name_prefix}-gate{number}",
        )
        outcome = classify(gate, result)
        runs.append(
            GateRun(
                Validation(gate.name, outcome, duration_ms=result.duration_ms),
                f"$ {' '.join(gate.argv[:4])}\nexit {result.exit_code}\n{result.output}",
            )
        )
        if outcome == GateOutcome.ERROR:
            break  # the sandbox itself is in trouble; further gates would tell us nothing
    return runs


def ownership_problems(changed: Sequence[str], owned: Sequence[str]) -> list[str]:
    """Files the task changed that the plan did not give it."""
    return [
        f"{path} is outside the paths this task owns"
        for path in changed
        if not any(paths_overlap(glob, path) for glob in owned)
    ]


def without_tests_for(
    gates: Sequence[Gate], workdir: Path, unfinished: Collection[str]
) -> tuple[Gate, ...]:
    """The gates, leaving out test files tagged with a criterion whose code is not finished.

    Acceptance tests are written alongside the code, so they can be merged before what they
    test exists. They block the task that finishes the criterion, not the ones before it.
    Whole files are left out because such a test usually fails already at import. The
    run-level verification runs every test.
    """
    ignored = []
    for path in sorted(workdir.rglob("*.py")):
        if not (path.name.startswith("test_") or path.name.endswith("_test.py")):
            continue
        relative = path.relative_to(workdir).as_posix()
        tags = check_test_module(
            path.read_text(encoding="utf-8", errors="replace"), relative, set()
        )
        if set(tags.tags) & set(unfinished):
            ignored.append(f"--ignore={relative}")
    return tuple(
        replace(gate, argv=(*gate.argv, *ignored)) if gate.name == "tests" else gate
        for gate in gates
    )
