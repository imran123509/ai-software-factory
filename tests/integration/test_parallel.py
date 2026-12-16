"""Many tasks at once: nothing is claimed twice, lost, or sent back because of a neighbour."""

import asyncio
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from uuid import uuid4

from conftest import load_run, planned, start_run, tasks_by_key
from sqlalchemy import select
from test_developer_role import write

from factory.agents.runtime import AgentRuntime
from factory.agents.transcript import TranscriptStore
from factory.artifacts import LocalArtifactStore
from factory.config import LLMSettings
from factory.domain.enums import RunStatus, TaskStatus
from factory.domain.llm import LLMRequest, LLMResponse
from factory.llm.fake import text_response, tool_response
from factory.orchestration.runs import RunService
from factory.orchestration.scheduler import Scheduler
from factory.orchestration.worker import Worker
from factory.persistence.db import SessionFactory
from factory.persistence.models import Attempt, Event
from factory.roles.developer_role import DeveloperRole
from factory.roles.handler import RoleHandler
from factory.sandbox.base import ExecResult, SandboxPolicy, ScriptedSandbox
from factory.workspace.git import git
from factory.workspace.locks import file_lock
from factory.workspace.manager import WorkspaceManager


class ByTaskProvider:
    """Answers from what the request says, because parallel requests arrive in any order:
    first write this task's own file, then finish. No task is answered until `together` of
    them are waiting, which proves they are being worked on at the same time."""

    name = "by-task"

    def __init__(self, together: int) -> None:
        self.together = together
        self.waiting = 0
        self.enough = asyncio.Event()

    async def complete(self, request: LLMRequest) -> LLMResponse:
        key = re.search(r"^key: (\S+)$", request.messages[0].text, re.MULTILINE)
        assert key is not None
        if len(request.messages) > 1:
            return text_response("done")
        self.waiting += 1
        if self.waiting >= self.together:
            self.enough.set()
        async with asyncio.timeout(120):
            await self.enough.wait()
        name = key.group(1)
        return tool_response(write(f"src/app/{name}/code.py", f"NAME = '{name}'\n"))


class SlowSandbox(ScriptedSandbox):
    """Gates that take a while, so that tasks really are in the middle of merging together."""

    async def run(
        self, argv: Sequence[str], *, workdir: Path, timeout_seconds: float, name: str
    ) -> ExecResult:
        await asyncio.sleep(0.05)
        return await super().run(argv, workdir=workdir, timeout_seconds=timeout_seconds, name=name)


async def test_parallel_tasks_from_two_workers_all_land_exactly_once(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    names = [f"m{i}" for i in range(8)]
    run = await start_run(runs, *(planned(n, owned_paths=[f"src/app/{n}/**"]) for n in names))
    provider = ByTaskProvider(together=6)  # more than one worker's four slots
    sandbox = SlowSandbox(lambda argv, workdir: ExecResult(0, "ok"))

    def worker(worker_id: str) -> Worker:
        # Separate role and workspace objects: the two share only the disk and the database.
        role = DeveloperRole(
            sessions,
            AgentRuntime(provider, TranscriptStore(sessions)),
            WorkspaceManager(tmp_path / "ws"),
            sandbox,
            SandboxPolicy(),
            LocalArtifactStore(tmp_path / "artifacts"),
            LLMSettings(_env_file=None),
            None,
        )
        return Worker(
            scheduler,
            RoleHandler({"developer": role}),
            worker_id=worker_id,
            concurrency=4,
            heartbeat_seconds=0.2,
            poll_seconds=0.02,
            stage_timeout_seconds=300,
        )

    stop = asyncio.Event()
    jobs = [asyncio.create_task(worker(w).run(stop)) for w in ("w1", "w2")]
    try:
        async with asyncio.timeout(400):
            while (await load_run(sessions, run)).status != RunStatus.VERIFYING:
                assert (await load_run(sessions, run)).status == RunStatus.EXECUTING
                await asyncio.sleep(0.1)
    finally:
        stop.set()
        await asyncio.gather(*jobs)

    assert provider.enough.is_set()  # they really did overlap, across both workers
    tasks = await tasks_by_key(sessions, run)
    assert {t.status for t in tasks.values()} == {TaskStatus.COMPLETED}
    async with sessions() as session:
        attempts = list(await session.scalars(select(Attempt)))
        merged = [
            e for e in await session.scalars(select(Event)) if e.type == "workspace.integrated"
        ]
    per_task = Counter(a.task_id for a in attempts)
    assert {per_task[t.id] for t in tasks.values()} == {1}  # nobody was sent back
    assert len({e.task_id for e in merged}) == len(merged) == 8
    manager = WorkspaceManager(tmp_path / "ws")
    repo = await manager.ensure_repo(run.project_id)
    branch = manager.integration_branch(run.id)
    files = (await git(repo, "ls-tree", "-r", "--name-only", branch)).split()
    assert sorted(files) == [f"src/app/{n}/code.py" for n in names]


async def test_many_tasks_can_start_at_once_in_a_brand_new_project(tmp_path: Path) -> None:
    manager = WorkspaceManager(tmp_path / "ws")
    project, run = uuid4(), uuid4()
    spaces = await asyncio.gather(
        *(manager.prepare(project, run, f"T{i}", resume=False) for i in range(8))
    )
    assert len({w.path for w in spaces}) == 8
    assert len({w.base_sha for w in spaces}) == 1  # one initial commit, not one per racer
    await asyncio.gather(*(manager.release(w) for w in spaces))


async def test_the_merge_queue_admits_one_at_a_time_per_run(tmp_path: Path) -> None:
    project, run, other = uuid4(), uuid4(), uuid4()
    inside: list[str] = []
    peak = Counter[str]()

    async def merge(label: str, run_id: object) -> None:
        manager = WorkspaceManager(tmp_path / "ws")
        async with manager.merge_queue(project, run_id):  # type: ignore[arg-type]
            inside.append(label)
            peak[label] = max(peak[label], inside.count(label))
            peak["all"] = max(peak["all"], len(inside))
            await asyncio.sleep(0.05)
            inside.remove(label)

    await asyncio.gather(*(merge("a", run) for _ in range(3)), merge("b", other))
    assert peak["a"] == 1
    assert peak["all"] == 2  # another run has its own queue


_COUNT = """
import asyncio, sys, time
from pathlib import Path
from factory.workspace.locks import file_lock

async def main(lock, counter):
    for _ in range(5):
        async with file_lock(lock):
            value = int(counter.read_text())
            time.sleep(0.02)
            counter.write_text(str(value + 1))

asyncio.run(main(Path(sys.argv[1]), Path(sys.argv[2])))
"""


def test_the_lock_holds_between_processes(tmp_path: Path) -> None:
    counter = tmp_path / "counter"
    counter.write_text("0")
    command = [sys.executable, "-c", _COUNT, str(tmp_path / "x.lock"), str(counter)]
    processes = [subprocess.Popen(command) for _ in range(4)]
    assert [p.wait(timeout=120) for p in processes] == [0, 0, 0, 0]
    assert counter.read_text() == "20"  # no increment was lost


async def test_a_cancelled_waiter_leaves_the_lock_usable(tmp_path: Path) -> None:
    path = tmp_path / "x.lock"

    async def take() -> None:
        async with file_lock(path):
            pass

    async with file_lock(path):
        waiter = asyncio.create_task(take())
        await asyncio.sleep(0.15)
        assert not waiter.done()
        waiter.cancel()
        await asyncio.gather(waiter, return_exceptions=True)
    async with asyncio.timeout(5):
        await take()


async def test_simultaneous_claims_never_hand_out_a_task_twice(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler
) -> None:
    await start_run(runs, *(planned(f"t{i}") for i in range(5)))
    claimed: list[str] = []
    for _ in range(5):
        found = await asyncio.gather(*(scheduler.claim(f"w{i}") for i in range(6)))
        claimed += [c.context.key for c in found if c is not None]
    assert sorted(claimed) == [f"t{i}" for i in range(5)]


async def test_worker_slots_are_spread_across_runs(runs: RunService, scheduler: Scheduler) -> None:
    first = await start_run(runs, *(planned(f"a{i}") for i in range(3)))
    second = await start_run(runs, *(planned(f"b{i}") for i in range(3)))
    order = []
    for _ in range(4):
        claim = await scheduler.claim("w")
        assert claim is not None
        order.append(claim.context.run_id)
    assert order == [first.id, second.id, first.id, second.id]
