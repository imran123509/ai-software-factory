# Operating the factory

Single operator, one machine. Read the readiness verdict in
[phase-12-end-to-end.md](phase-12-end-to-end.md) first.

## Before the first paid run

```powershell
uv sync
uv run factory db-upgrade
docker build -t factory-sandbox:py313 docker/sandbox
uv run factory sandbox-check      # every probe must pass; do not run agents if one fails
uv run factory llm-check          # three small paid calls
uv run factory eval run --agent reviewer --budget-usd 5
uv run factory doctor
```

## A run

```powershell
uv run factory worker --handler agents     # leave running in its own terminal
uv run factory submit examples/notification-system.md --project notifications --budget 20
uv run factory status RUN                  # what it is doing or waiting for
uv run factory answer RUN "Q-1=Three."     # if it asked questions
uv run factory show APPROVAL               # read, then run the approve command it prints
uv run factory report RUN                  # cost, time, retries, what was verified
```

With a GitHub repository, add `--repo-url` to `submit`, then `publish`, review and merge on
GitHub, and `sync`. See [phase-11-github-ci.md](phase-11-github-ci.md).

## When something stops

| You see | Meaning | Do |
|---------|---------|----|
| `paused (budget ...)` | the spend limit was reached | `resume RUN --budget N` |
| `paused (waiting on escalated tasks)` | a task gave up | read the reason in `status`, fix, `retry TASK` |
| escalated: needs operator action | credential, sandbox or configuration | `doctor`, fix, `retry TASK` |
| escalated: specification conflict | spec and code cannot both hold | change the requirement and start a new run |
| nothing moves | no worker is running | start one; leases of a dead worker expire by themselves |

## Monitoring

`ops/monitoring/compose.yaml` starts Prometheus and Grafana against the API's `/metrics`.
Worker logs are JSON lines carrying `run_id`, `task_id` and `attempt_id`.

## Data

| What | Where | Back up |
|------|-------|---------|
| All workflow state, transcripts, audit events | PostgreSQL | yes, `pg_dump` |
| Project repositories and worktrees | `FACTORY_WORKSPACE_DIR` | yes, until published |
| Evidence (patches, gate logs, reports) | `FACTORY_ARTIFACT_DIR` | yes, together with the database |

Restore the database and both directories from the same moment. Nothing is deleted
automatically, so watch disk space. Transcripts contain requirement text and generated code.

## Upgrading

Stop workers and the API, back up, `uv sync`, `factory db-upgrade`, rebuild the sandbox image,
run `factory sandbox-check`. Do not upgrade with a run in progress: changed prompts or tools
invalidate saved reasoning.
