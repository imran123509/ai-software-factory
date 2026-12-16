import io
import json
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
import structlog
from httpx import ASGITransport, AsyncClient
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from factory.api.limits import BodyLimit
from factory.domain.change_policy import BASE_DEPENDENCIES, change_problems, normalize
from factory.domain.secrets import redact
from factory.observability import configure_logging
from factory.roles.gates import PYTHON_GATES

# Assembled at run time so this file holds nothing a scanner would flag.
KEY = "sk-" + "ant-" + "q7" * 16


def problems(files: dict[str, str], extra: Sequence[str] = ()) -> list[str]:
    return change_problems(list(files), files.get, extra)


def pyproject(*dependencies: str, extra: str = "") -> str:
    listed = ", ".join(json.dumps(d) for d in dependencies)
    return f'[project]\nname = "x"\nversion = "1"\ndependencies = [{listed}]\n{extra}'


def test_the_packages_in_the_image_may_be_declared() -> None:
    declared = pyproject("fastapi>=0.1", "SQLAlchemy[asyncio]==2.1.10", "pydantic_settings")
    assert problems({"pyproject.toml": declared}) == []
    assert problems({"requirements.txt": "# c\nfastapi==1.0  # pinned\n\nhttpx\n"}) == []


def test_the_allowed_list_covers_what_the_sandbox_image_installs() -> None:
    dockerfile = Path("docker/sandbox/Dockerfile").read_text(encoding="utf-8")
    pinned = {normalize(n) for n in re.findall(r'"([A-Za-z0-9._-]+)==', dockerfile)}
    assert len(pinned) >= 10
    assert pinned <= BASE_DEPENDENCIES


@pytest.mark.parametrize(
    "text",
    [
        pyproject("leftpad"),
        pyproject("fastapl"),  # a misspelling is exactly what must not be installed
        pyproject("fastapi @ https://example.com/f.tar.gz"),
        pyproject("fastapi", extra='[project.optional-dependencies]\ndev = ["evil"]\n'),
        pyproject("fastapi", extra='[dependency-groups]\ndev = ["evil"]\n'),
        pyproject("fastapi", extra='[build-system]\nrequires = ["evil-backend"]\n'),
        pyproject("fastapi", extra='[tool.uv.sources]\nfastapi = { path = "../x" }\n'),
        pyproject("fastapi", extra='[tool.uv]\nindex-url = "https://example.com"\n'),
        pyproject("fastapi", extra='[tool.poetry.dependencies]\nevil = "*"\n'),
        "not = [toml",
    ],
)
def test_unapproved_or_unusual_dependencies_are_refused(text: str) -> None:
    assert problems({"pyproject.toml": text}), text


@pytest.mark.parametrize(
    "line", ["evil", "-r other.txt", "--index-url https://x", "git+https://x/y", "./local"]
)
def test_requirements_files_are_checked_line_by_line(line: str) -> None:
    assert problems({"deploy/requirements-dev.txt": f"fastapi\n{line}\n"}), line


def test_a_person_can_approve_a_dependency() -> None:
    files = {"pyproject.toml": pyproject("Some_Lib>=1")}
    assert problems(files)
    assert problems(files, ["some-lib"]) == []


def test_files_that_steer_tooling_or_run_at_install_are_protected() -> None:
    for path in (".gitattributes", "src/.gitmodules", ".github/workflows/x.yml", "setup.py"):
        assert problems({path: "x"}), path
    assert problems({"src/app/main.py": "x = 1", ".gitignore": "x"}) == []
    assert change_problems(["setup.py"], lambda _: None) == []  # deleting is fine


def test_the_tests_gate_ignores_the_projects_own_pytest_options() -> None:
    [gate] = [g for g in PYTHON_GATES if g.name == "tests"]
    assert gate.argv[-2:] == ("-o", "addopts=")


def test_credentials_are_redacted_from_text() -> None:
    database = "postgresql+asyncpg://factory:hunter2@db:5432/x"
    text = f"key {KEY} url {database} header Bearer abcdefgh12345678"
    cleaned = redact(text)
    assert KEY not in cleaned
    assert "hunter2" not in cleaned
    assert "abcdefgh12345678" not in cleaned
    assert "@db:5432/x" in cleaned  # the rest stays readable
    assert redact("http://localhost:8000/a@b") == "http://localhost:8000/a@b"


def test_log_lines_are_redacted_including_exceptions(monkeypatch: pytest.MonkeyPatch) -> None:
    output = io.StringIO()
    monkeypatch.setattr("sys.stdout", output)
    saved = structlog.get_config()
    try:
        configure_logging()
        log: Any = structlog.get_logger()
        try:
            raise RuntimeError(f"rejected {KEY}")
        except RuntimeError:
            log.exception("failed", api_key="plain-value", nested={"note": KEY}, output_tokens=12)
    finally:
        structlog.configure(**saved)
    line = json.loads(output.getvalue().strip().splitlines()[-1])
    assert KEY not in output.getvalue()
    assert line["api_key"] == "[redacted]"
    assert line["output_tokens"] == 12


async def test_oversized_request_bodies_are_refused_whatever_the_header_says() -> None:
    async def echo(request: Request) -> PlainTextResponse:
        return PlainTextResponse(str(len(await request.body())))

    app = BodyLimit(Starlette(routes=[Route("/", echo, methods=["POST"])]), max_bytes=100)

    async def chunks() -> Any:
        for _ in range(5):
            yield b"x" * 40  # no Content-Length at all

    async with AsyncClient(transport=ASGITransport(app), base_url="http://t") as client:
        assert (await client.post("/", content=b"x" * 100)).text == "100"
        assert (await client.post("/", content=b"x" * 101)).status_code == 413
        assert (await client.post("/", content=chunks())).status_code == 413


def test_a_project_cannot_configure_its_tests_away(tmp_path: Path) -> None:
    """Against real pytest: `addopts = --collect-only` would otherwise pass without running."""
    (tmp_path / "pyproject.toml").write_text('[tool.pytest.ini_options]\naddopts = "--co"\n')
    (tmp_path / "test_x.py").write_text("def test_x():\n    assert False\n")
    [gate] = [g for g in PYTHON_GATES if g.name == "tests"]
    command = [sys.executable, *gate.argv[gate.argv.index("-m") :]]  # drop `env ...`
    unguarded = subprocess.run(command[:-2], cwd=tmp_path, capture_output=True, check=False)
    guarded = subprocess.run(command, cwd=tmp_path, capture_output=True, check=False)
    assert unguarded.returncode == 0  # the trick works without the override
    assert guarded.returncode == 1
