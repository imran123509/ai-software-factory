"""The Testing agent: writes the acceptance tests for the criteria it is given.

It reuses the Developer machinery (worktree, tools, ownership, gates, merge) with three
differences: the code under test is unreadable to its file tools, its gates are about the
tests themselves, and it does not have to make them pass, because the implementation may be
built in parallel. The tests are run against the finished code by the run-level verification.
"""

from sqlalchemy import select

from factory.domain.compliance import check_test_module
from factory.domain.enums import GateOutcome
from factory.domain.results import TaskContext, Validation
from factory.persistence.models import AcceptanceCriterion, Run
from factory.roles.developer_role import DeveloperRole
from factory.roles.gates import AUTHOR_GATES, GateRun, run_gates
from factory.workspace.manager import Workspace

ROLE = "test_author"
# Everything the Testing agent may look at, besides the paths it owns.
READABLE = ("tests/**", "docs/**", "*.toml", "*.md", "*.ini", "*.cfg")


class TestAuthorRole(DeveloperRole):
    __test__ = False  # not a pytest class

    role_name = ROLE

    def _readable(self, context: TaskContext) -> tuple[str, ...]:
        return (*context.owned_paths, *READABLE)

    async def _all_criterion_keys(self, context: TaskContext) -> set[str]:
        async with self._sessions() as session:
            run = await session.get_one(Run, context.run_id)
            keys = await session.scalars(
                select(AcceptanceCriterion.key).where(
                    AcceptanceCriterion.document_id == run.spec_id
                )
            )
            return set(keys)

    async def _gates(self, context: TaskContext, workspace: Workspace) -> list[GateRun]:
        runs = await run_gates(
            self._sandbox,
            workspace.path,
            name_prefix=self._name_prefix(context),
            timeout_seconds=self._policy.default_timeout_seconds,
            gates=AUTHOR_GATES,
        )
        changed = await self._workspaces.changed_paths(workspace)
        known = await self._all_criterion_keys(context)
        return [*runs, *self._static_gates(context, workspace, changed, known)]

    @staticmethod
    def _static_gates(
        context: TaskContext, workspace: Workspace, changed: list[str], known_keys: set[str]
    ) -> list[GateRun]:
        """Checks on this task's own test files; they hold whatever the implementation does."""
        problems: list[str] = []
        tagged: set[str] = set()
        for relative in sorted(changed):
            path = workspace.path / relative
            if not path.name.startswith(("test_", "conftest")) or path.suffix != ".py":
                continue
            if not path.is_file():
                continue  # deleted by this task
            module = check_test_module(path.read_text(encoding="utf-8"), relative, known_keys)
            problems += module.problems
            tagged |= set(module.tags)
        missing = sorted(set(context.ac_keys) - tagged)
        quality = GateOutcome.FAILED if problems else GateOutcome.PASSED
        tagging = GateOutcome.FAILED if missing else GateOutcome.PASSED
        return [
            GateRun(Validation("test-quality", quality), "\n".join(problems) or "ok"),
            GateRun(
                Validation("ac-tagging", tagging),
                f"no test is tagged with: {missing}" if missing else "ok",
            ),
        ]
