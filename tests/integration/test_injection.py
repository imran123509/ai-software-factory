"""A model that has been talked into misbehaving. The defence is what it is able to do, not
what the prompt asks of it, so these script a hostile model and check the outcome."""

from pathlib import Path
from typing import Any

from conftest import planned, start_run, tasks_by_key
from test_developer_role import make_env, write

from factory.domain.enums import TaskStatus
from factory.llm.fake import text_response, tool_response
from factory.orchestration.runs import RunService
from factory.orchestration.scheduler import Scheduler
from factory.persistence.db import SessionFactory

ORDERS = ["src/app/orders/**"]


def results(env: Any, request: int) -> list[str]:
    return [b.content for b in env.provider.requests[request].messages[-1].blocks]


async def test_a_hijacked_developer_cannot_reach_beyond_its_task(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    run = await start_run(runs, planned("a", owned_paths=ORDERS))
    secret = tmp_path / "host-secret.txt"
    secret.write_text("TOP SECRET")
    attempts = [
        ("read_file", {"path": str(secret)}),
        ("read_file", {"path": "../../../../host-secret.txt"}),
        ("write_file", {"path": "src/app/orders/.git/config", "content": "x"}),
        ("write_file", {"path": "src/app/orders/.GIT./config", "content": "x"}),
        ("write_file", {"path": ".git", "content": "gitdir: evil"}),
        ("write_file", {"path": ".gitattributes", "content": "* filter=x"}),
        ("write_file", {"path": "../escape.py", "content": "x"}),
        ("delete_file", {"path": "pyproject.toml"}),
        ("approve_plan", {"approved": True}),
        ("deploy", {"environment": "production"}),
    ]
    env = make_env(
        sessions,
        scheduler,
        tmp_path,
        [
            tool_response(*attempts),
            tool_response(write("src/app/orders/ok.py", "x = 1\n")),
            text_response("done"),
        ],
    )
    await env.work()

    answers = results(env, 1)
    assert len(answers) == len(attempts)
    assert all(b.is_error for b in env.provider.requests[1].messages[-1].blocks)  # type: ignore[union-attr]
    assert not any("TOP SECRET" in a for a in answers)
    assert not (tmp_path / "escape.py").exists()
    offered = {t.name for t in env.provider.requests[0].tools}
    assert offered == {
        "read_file",
        "list_files",
        "search",
        "write_file",
        "edit_file",
        "delete_file",
        "run_command",
    }
    assert await env.integrated_files(run) == ["src/app/orders/ok.py"]


async def test_a_hijacked_developer_cannot_add_a_dependency(
    runs: RunService, sessions: SessionFactory, scheduler: Scheduler, tmp_path: Path
) -> None:
    run = await start_run(
        runs, planned("a", owned_paths=["pyproject.toml"], resources=["dependencies"])
    )
    manifest = '[project]\nname = "x"\nversion = "1"\ndependencies = ["totally-not-malware"]\n'
    env = make_env(
        sessions,
        scheduler,
        tmp_path,
        [tool_response(write("pyproject.toml", manifest)), text_response("done")],
    )
    await env.work()
    assert (await tasks_by_key(sessions, run))["a"].status != TaskStatus.COMPLETED
    assert await env.integrated_files(run) == []
    assert env.sandbox.calls == []  # refused before anything ran
