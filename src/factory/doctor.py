"""Is this machine ready to run the factory? Checks what can be checked without spending
money or changing anything."""

import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection

from factory.composition import sandbox_policy
from factory.config import GitHubSettings, LLMSettings, SandboxSettings, Settings
from factory.persistence.db import create_engine
from factory.sandbox.base import SandboxUnavailableError
from factory.sandbox.docker import DockerSandbox

MIGRATIONS = Path(__file__).parent / "persistence" / "migrations"


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str
    required: bool = True


def _revision(connection: Connection) -> str | None:
    return MigrationContext.configure(connection).get_current_revision()


async def _database(settings: Settings) -> Check:
    engine = create_engine(settings.database_url.get_secret_value())
    try:
        async with engine.connect() as connection:
            current = await connection.run_sync(_revision)
    except Exception as exc:  # any failure means the same thing to the operator
        return Check("database", False, f"cannot connect ({type(exc).__name__})")
    finally:
        await engine.dispose()
    head = ScriptDirectory(str(MIGRATIONS)).get_current_head()
    if current != head:
        return Check("database", False, f"schema at {current}, needs `factory db-upgrade`")
    return Check("database", True, f"connected, schema {head}")


async def _sandbox() -> Check:
    try:
        await DockerSandbox(sandbox_policy(SandboxSettings())).check_available()
    except SandboxUnavailableError as exc:
        return Check("sandbox", False, f"{exc}. No code can be written or run without it")
    return Check("sandbox", True, "image present; prove isolation with `factory sandbox-check`")


async def run_checks(settings: Settings) -> list[Check]:
    token = settings.api_token.get_secret_value() if settings.api_token else ""
    return [
        await _database(settings),
        Check("git", shutil.which("git") is not None, "needed on PATH"),
        await _sandbox(),
        Check("api token", len(token) >= 32, "FACTORY_API_TOKEN, 32+ characters", required=False),
        Check(
            "claude key",
            bool(os.environ.get("ANTHROPIC_API_KEY")),
            "ANTHROPIC_API_KEY (an `ant auth login` profile also works); `factory llm-check` "
            "proves it",
            required=False,
        ),
        Check(
            "github token",
            GitHubSettings().token is not None,
            "FACTORY_GITHUB_TOKEN, only for publishing",
            required=False,
        ),
        Check(
            "shared request limit",
            LLMSettings().redis_url is not None,
            "FACTORY_LLM_REDIS_URL, only with several workers",
            required=False,
        ),
    ]
