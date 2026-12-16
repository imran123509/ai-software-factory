# AI Software Factory

An engineering platform that turns software requirements into tested, reviewed, deployable
applications. Design: [docs/phase-1-architecture.md](docs/phase-1-architecture.md).

**Current state: Phase 12, not production ready.** The whole workflow, from requirement to
merged pull request, is built and tested end to end with a scripted model. It has never built
anything with a real model, run a real container (Docker is not installed on the development
machine) or talked to GitHub. See the verdict in
[docs/phase-12-end-to-end.md](docs/phase-12-end-to-end.md) and how to run it in
[docs/operations.md](docs/operations.md).

## Setup

Requires Python 3.13, PostgreSQL 17 or newer, and uv (`pip install uv`).

```powershell
uv sync
```

Create a database (run in `psql` as a superuser, with your own password):

```sql
CREATE ROLE factory LOGIN PASSWORD 'CHANGE_ME';
CREATE DATABASE factory OWNER factory;
```

Copy `.env.example` to `.env`, fill in the database URL and an API token, then:

```powershell
uv run factory db-upgrade
uv run factory api                        # http://127.0.0.1:8000/docs
uv run factory worker --handler simulated # second terminal
```

## Claude

Authenticate with `ant auth login` (a Claude Console account) or set `ANTHROPIC_API_KEY`, then
confirm the integration with a few cents' worth of calls:

```powershell
uv run factory llm-check
```

Model, effort and limits are the `FACTORY_LLM_*` settings in `.env.example`.

## Agents

`uv run factory worker --handler agents` runs all the agents (paid calls). Start and follow a run
with `factory submit`, `status`, `show` and `approve`, or through the API; see
[docs/operations.md](docs/operations.md).

To measure the Requirement agent against known cases, with a hard spending
limit:

```powershell
uv run factory eval run --budget-usd 5
uv run factory eval run --agent reviewer --budget-usd 5   # planted defects for the reviewer
```

## Sandbox

Developer agents write code and run commands, so they need Docker. Install Docker Desktop, then:

```powershell
docker build -t factory-sandbox:py313 docker/sandbox
uv run factory sandbox-check     # proves isolation with real containers; must pass
uv run factory worker --handler agents
```

Without Docker the worker still runs the Requirement, Architect and Planner agents; developer
tasks are escalated rather than run unsafely.

## Checks

```powershell
uv run pytest
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run lint-imports
```

Integration tests start their own temporary PostgreSQL cluster from the installed binaries, on a
random port, and delete it afterwards. They do not touch an existing server. Set `PG_BIN` if the
binaries are not found. To use a server you provide instead, set `FACTORY_TEST_DATABASE_URL`; the
database name must end in `_test`, because the tests erase it.
