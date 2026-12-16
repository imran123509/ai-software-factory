# Phase 9: Parallel execution

Status: **approved**. Date: 2026-12-16.
**Tested on one Windows machine with a scripted model and sandbox, and an in-memory stand-in for Redis.** No real model, container or Redis server has been used.

## What it does

Independent tasks of a run are built at the same time, by one worker or several, and merged one at a time.

```mermaid
flowchart TB
  ready["ready tasks"] --> claim["claim under the run lock<br/>skips tasks whose shared resource is busy"]
  claim --> t1["task A: own worktree"]
  claim --> t2["task B: own worktree"]
  claim --> t3["task C: own worktree"]
  t1 --> q["merge queue: one writer per run"]
  t2 --> q
  t3 --> q
  q --> rebase["rebase on the integration tip"]
  rebase -- "tip had moved" --> gates["run the gates again"]
  gates --> cas["compare-and-swap the branch"]
  rebase -- "unchanged" --> cas
```

## What was wrong before

Running several tasks was allowed (the default worker concurrency was 2) but not safe:

- **Preparing worktrees raced.** Eight tasks starting together in a new project: seven failed, with git unable to lock its configuration or create its files. Every git operation that changes a repository's configuration, branches or worktrees now holds that project's lock.
- **Merging could starve a task.** A task whose siblings kept merging while its gates ran lost the compare-and-swap, and after three rounds was failed as a merge conflict and built again at model cost. Integration is now a queue.

## Decisions

- **Operating-system file locks** (`workspace/locks.py`), not database or Redis locks. The repositories are on local disk, so the lock covers exactly the workers that can touch them, and it is released if a process dies.
- **All workers of one installation must run on one machine** and share `FACTORY_WORKSPACE_DIR`. Workers on different machines would each have their own repository and the integration branch would split. Multi-host execution would need the repositories on a git server, which is not built.
- **The compare-and-swap stays** under the queue, as the last line of defence.
- **Sharing model limits through Redis is optional** (`FACTORY_LLM_REDIS_URL`): a shared cap on requests in flight, and a shared cool-down when the provider answers 429 or overloaded. If Redis is unreachable, requests go ahead under each process's own limit and a warning is logged. Redis never holds workflow state.
- **Containers are capped per worker** (`FACTORY_SANDBOX_MAX_PARALLEL`, default 2), so parallel tasks cannot together exhaust memory.
- **Fairness:** a free slot goes to the run with the fewest tasks in progress, then the oldest.

## Settings

| Variable | Default | Limits |
|---|---|---|
| `FACTORY_WORKER_CONCURRENCY` | 2 | tasks one worker runs at once |
| `FACTORY_LLM_MAX_CONCURRENT_REQUESTS` | 4 | model requests in flight (per process, or shared with Redis) |
| `FACTORY_SANDBOX_MAX_PARALLEL` | 2 | containers per worker |

How wide a run really goes is decided by the plan: tasks sharing the dependency manifest, migrations, wiring or CI run one after another.

## Verification performed

- **Exit test:** eight tasks, two workers with four slots each, a barrier that forces at least six to be in progress together: all eight completed in one attempt each, eight merges, all eight files on the integration branch.
- Also: eight simultaneous worktree preparations in a new project; the merge queue admits one per run and does not block other runs; the file lock held across four processes incrementing one counter; a cancelled waiter; simultaneous claims never hand out a task twice; slots spread across runs; shared limit, expiry of a dead worker's slot, cool-down, Redis outage; container cap.

- **Mutation checks:** 10 safeguards broken one at a time (repository lock, merge queue, file lock, fairness, shared limit, dead-slot expiry, cool-down extension, cool-down on rate limit, Redis outage, container cap). Nine were caught at first; the dead-slot test never exercised the cleanup, was rewritten, and now catches it.
- **Full suite:** 337 passed, 4 skipped. Ruff, format, mypy and the layering check are clean.

## Limitations

- **The budget can be overshot.** Each agent checks the run's spend before a call; calls already in flight are not reserved. The overshoot is at most the calls in flight at the moment the budget is reached.
- **Waiting in the merge queue counts against the stage timeout** (30 minutes). A long queue of slow test suites could time out a task.
- **A worker that lost its lease can still finish a git step** before its heartbeat notices (within one heartbeat interval). Database writes are fenced; the branch is protected by compare-and-swap, but not by the lease.
- **Redis was tested with `fakeredis`,** which runs the same script in memory. Not tested against a real server, and requests-per-minute and token limits are not modelled, only requests in flight.
- **Locking was tested on Windows only.** The Linux branch (`flock`) has not run.
- **Workers poll** the database for work; Redis wake-ups from the Phase 1 design are not built.
