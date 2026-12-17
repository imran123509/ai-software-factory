from decimal import Decimal
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="FACTORY_", env_file=".env", extra="ignore")

    database_url: SecretStr
    api_token: SecretStr | None = None
    operator_name: str = "operator"
    artifact_dir: Path = Path("var/artifacts")
    default_run_budget_usd: Decimal = Decimal("50")

    lease_seconds: float = Field(default=60, gt=0)
    heartbeat_seconds: float = Field(default=15, gt=0)
    poll_seconds: float = Field(default=1, gt=0)
    stage_timeout_seconds: float = Field(default=1800, gt=0)
    worker_concurrency: int = Field(default=2, ge=1)
    workspace_dir: Path = Path("var/workspaces")


class LLMSettings(BaseSettings):
    """Credentials are not here: the SDK finds them (ANTHROPIC_API_KEY, or `ant auth login`)."""

    model_config = SettingsConfigDict(env_prefix="FACTORY_LLM_", env_file=".env", extra="ignore")

    model: str = "claude-opus-5-5"
    # The API default for this model is "medium"; set explicitly so it never changes silently.
    effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    max_tokens: int = Field(default=64_000, gt=0)
    max_turns: int = Field(default=60, gt=0)
    max_attempt_cost_usd: Decimal = Decimal(10)
    # Coding takes many more turns than writing a document.
    developer_max_turns: int = Field(default=150, gt=0)
    max_concurrent_requests: int = Field(default=4, ge=1)
    # Share the limit above, and rate-limit cool-downs, between worker processes. Without it
    # each process applies the limit on its own.
    redis_url: SecretStr | None = None
    request_timeout_seconds: float = Field(default=900, gt=0)
    sdk_max_retries: int = Field(default=2, ge=0)
    strict_tools: bool = True
    # What to do when saved reasoning no longer matches the conversation: "error" fails the
    # request (use in CI), "drop_block" degrades quietly, "off" does not set the control.
    thinking_binding: Literal["error", "drop_block", "off"] = "drop_block"
    server_side_fallbacks: bool = True


class SandboxSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="FACTORY_SANDBOX_", env_file=".env", extra="ignore"
    )

    image: str = "factory-sandbox:py313"
    cpus: float = Field(default=1.0, gt=0)
    memory_mb: int = Field(default=1024, ge=128)
    pids: int = Field(default=256, ge=16)
    # Containers running at once per worker; each may use `cpus` and `memory_mb`.
    max_parallel: int = Field(default=2, ge=1)
    workspace_mb: int = Field(default=512, gt=0)
    file_mb: int = Field(default=256, gt=0)
    # For example "runsc" once gVisor is installed; unset uses Docker's default.
    runtime: str | None = None
    # JSON list of packages approved beyond those in the sandbox image.
    allowed_dependencies: tuple[str, ...] = ()
    default_timeout_seconds: float = Field(default=300, gt=0)
    max_timeout_seconds: float = Field(default=900, gt=0)
    max_output_bytes: int = Field(default=64_000, ge=1000)


class GitHubSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="FACTORY_GITHUB_", env_file=".env", extra="ignore")

    # A fine-grained token limited to the target repositories: Contents and Pull requests
    # read and write, Actions read. Deliberately not Workflows.
    token: SecretStr | None = None
