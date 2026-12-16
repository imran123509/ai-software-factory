# Phase 2: Core backend and persistent workflow state

Status: **implemented, awaiting approval**. Date: 2026-12-11.

## Architecture

```mermaid
flowchart LR
  op["Operator"] --> api["api"]
  api --> runs["RunService: documents, approvals, controls"]
  worker["Worker loop"] --> sched["Scheduler: claim, heartbeat, finish, reap"]
  worker --> handler["TaskHandler (simulated for now)"]
  runs --> state["state: the only status writer"]
  sched --> state
  state --> pg[("PostgreSQL")]
```

A run is driven by documents: spec, approval, architecture, plan, approval, execution. The API
submits documents today; the Phase 4 and 5 agents will call the same `submit_document`.

## Components

| Path | Contents |
|------|----------|
| `src/factory/domain/` | State machines, retry policy, DAG checks, document schemas. No I/O |
| `src/factory/persistence/` | Models and Alembic migration, including triggers |
| `src/factory/orchestration/` | `state`, `scheduler`, `runs`, `worker`, `handlers` |
| `src/factory/policy/` | What an approval is bound to |
| `src/factory/api/` | Authenticated operator API, health, metrics |
| `src/factory/artifacts.py` | Content-addressed local store |
| `src/factory/cli.py` | `factory db-upgrade`, `api`, `worker` |
| `tests/` | Unit and PostgreSQL integration tests |

## Engineering decisions

1. **Per-run lock for every state change.** Phase 1 proposed `SKIP LOCKED` on task rows. That does
   not stop two parents completing at once and neither releasing the child, or two workers taking
   tasks that share a resource. All writers now lock the run row first. Claims skip a locked run
   instead of waiting. The cost is serialization within one run, over millisecond transactions.
2. **Fencing token.** `lease_epoch` increases on claim, expiry and cancel. A write with an old
   epoch is rejected.
3. **Database clock for leases**, so worker clock skew is irrelevant.
4. **A stage's evidence and its state change commit together.** No window where gates are recorded
   but the task has not moved.
5. **Invariants in the database:** one active attempt per task, a running task must hold a lease,
   events are append-only, reviewed document content cannot change.
6. **Approvals carry a content hash** that the approver must echo back.
7. **Lost workers do not consume task attempts.** They count against a separate limit of 3. The
   replacement attempt links to the abandoned one (`resumed_from_id`) so Phase 3 can replay its
   transcript.
8. **Verification passes only if at least one gate ran and every gate passed.** The simulator's
   gate is recorded as `simulated`.
9. **No Redis yet.** Workers poll once a second.
10. **Triggers instead of role grants** for append-only tables, so it works without managing
    database roles. A database superuser can still bypass them.

## Verification

Run on Windows 10, Python 3.13.1, with a temporary cluster from the local PostgreSQL 18 binaries.

| Check | Result |
|-------|--------|
| pytest | 61 passed |
| ruff check, ruff format --check | clean |
| mypy --strict (source only) | clean |
| lint-imports | layering contract kept |
| CLI smoke: db-upgrade, api, worker | two-task run reached `verifying` |
| Migration downgrade to base, upgrade again | succeeded |

**Phase exit test:** a worker process is hard-killed mid-task and a second one finishes the run.

**Do the concurrency tests bite?** The run lock in `finish_stage`, the run lock in `claim`, the
fencing check and the lease reaper were each removed in turn. A test failed every time.

Not verified: Linux, Docker, PostgreSQL 17, your own PostgreSQL server, behavior under load, and
recovery from a database outage.

## Known limitations

- No agents. `simulated` does no engineering work.
- A run stops at `verifying`; nothing performs run-level verification until later phases.
- Deferred tables: `llm_call` (added in Phase 3), `agent_definition` (Phase 4), `tool_call`,
  `workspace` and `merge_intent` (Phase 6), `change_request` (Phase 7).
- Plan validation covers cycles, references and criterion coverage. Path-ownership overlap and
  task size limits are Phase 5.
- One static operator token. No users, roles, rate limiting or TLS. The API binds to localhost.
- `/metrics`, `/healthz` and `/readyz` are unauthenticated. Workers expose no metrics yet.
- Write requests are not idempotent: a retried POST can create a second requirement or run.
- Claiming scans executing runs oldest first, so an old, large run can starve newer ones.
- `AWAITING_INPUT` exists in the state machine but nothing enters it until Phase 4.

## Before Phase 3

Phase 3 makes real Claude API calls, which cost money. It needs an API credential on this machine
(`ant auth login`, or `ANTHROPIC_API_KEY`). The workflow itself will be tested with a fake provider.
