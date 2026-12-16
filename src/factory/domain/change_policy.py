"""Changes a program must not wave through: new dependencies and files that steer tooling.

Generated projects run in an image with a fixed set of packages and no network, so a
dependency outside that set cannot work there, and adding one is a supply-chain decision
(a misspelled or malicious package runs code when installed) that belongs to a person, who
approves it by adding the name to the allowed list.
"""

import re
import tomllib
from collections.abc import Callable, Collection, Iterable, Sequence
from typing import Any

# What docker/sandbox/Dockerfile installs, plus what those packages bring that a project may
# reasonably declare, and the common build backends.
BASE_DEPENDENCIES = frozenset(
    {
        "fastapi",
        "uvicorn",
        "pydantic",
        "pydantic-settings",
        "sqlalchemy",
        "asyncpg",
        "alembic",
        "httpx",
        "pytest",
        "pytest-asyncio",
        "ruff",
        "mypy",
        "redis",
        "aiokafka",
        "prometheus-client",
        "fakeredis",
        "aiosqlite",
        "starlette",
        "anyio",
        "greenlet",
        "hatchling",
        "setuptools",
        "wheel",
    }
)

_REQUIREMENT = re.compile(
    r"^([A-Za-z0-9][A-Za-z0-9._-]*)\s*(\[[A-Za-z0-9,._\s-]*\])?\s*([<>=!~(][^@/\\]*)?(;.*)?$"
)
_REQUIREMENTS_FILE = re.compile(r"(^|/)requirements[^/]*\.(txt|in)$")
_PROTECTED_NAMES = (".gitattributes", ".gitmodules")
_INSTALL_SCRIPTS = ("setup.py", "setup.cfg")


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _protected(path: str) -> str | None:
    lower = path.lower()
    name = lower.rsplit("/", 1)[-1]
    if name in _PROTECTED_NAMES or lower.startswith((".github/", "deploy/")):
        return f"{path} steers git, CI or deployment and may only be changed by a person"
    if name in _INSTALL_SCRIPTS:
        return f"{path} runs code when the project is installed; use pyproject.toml"
    return None


def _check_requirements(
    path: str, entries: Iterable[object], allowed: Collection[str]
) -> list[str]:
    problems = []
    for entry in entries:
        if not isinstance(entry, str):
            problems.append(f"{path}: {entry!r} is not a requirement string")
            continue
        match = _REQUIREMENT.match(entry.strip())
        if not match:
            problems.append(
                f"{path}: {entry.strip()[:80]!r} is not a plain package requirement; URLs, "
                "paths and installer options are not allowed"
            )
        elif normalize(match.group(1)) not in allowed:
            problems.append(
                f"{path}: dependency {match.group(1)!r} is not available and needs a person's "
                "approval; use what the sandbox provides"
            )
    return problems


def _table(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _check_pyproject(path: str, text: str, allowed: Collection[str]) -> list[str]:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        return [f"{path} is not valid TOML: {exc}"]
    project = _table(data.get("project"))
    tool = _table(data.get("tool"))
    entries: list[object] = list(project.get("dependencies") or [])
    groups = [
        *_table(project.get("optional-dependencies")).values(),
        *_table(data.get("dependency-groups")).values(),
        _table(data.get("build-system")).get("requires") or [],
        _table(tool.get("uv")).get("dev-dependencies") or [],
    ]
    for group in groups:
        entries += list(group)
    problems = _check_requirements(path, entries, allowed)
    uv = _table(tool.get("uv"))
    if "poetry" in tool:
        problems.append(f"{path}: declare dependencies under [project], not [tool.poetry]")
    if any(key in uv for key in ("sources", "index", "index-url", "extra-index-url")):
        problems.append(f"{path}: custom package sources and indexes are not allowed")
    return problems


def change_problems(
    changed: Sequence[str],
    read: Callable[[str], str | None],
    extra_dependencies: Collection[str] = (),
) -> list[str]:
    """Problems with the files a task changed. `read` returns None for a deleted file."""
    allowed = BASE_DEPENDENCIES | {normalize(n) for n in extra_dependencies}
    problems: list[str] = []
    for path in changed:
        text = read(path)
        if text is None:
            continue
        if reason := _protected(path):
            problems.append(reason)
        elif path.rsplit("/", 1)[-1] == "pyproject.toml":
            problems += _check_pyproject(path, text, allowed)
        elif _REQUIREMENTS_FILE.search(path):
            lines = (line.split(" #")[0].strip() for line in text.splitlines())
            entries = [line for line in lines if line and not line.startswith("#")]
            problems += _check_requirements(path, entries, allowed)
    return problems
