# AI Software Factory: Phase 1 Architecture

Status: **approved** with the section 14 defaults. Amended during [Phase 2](phase-2-core.md) where noted.
Date: 2026-12-11

## 0. Positions that differ from, or sharpen, the brief

| # | Position | Reason |
|---|----------|--------|
| P1 | A modular monolith with two process types (API, worker). No agent microservices. | Agents are I/O-bound role configurations, not deployable units. |
| P2 | An "agent" is data: prompt, tools, output schema, model, budget. One shared runtime executes all of them. | Eight bespoke agent classes would duplicate the loop, retries and logging. |
| P3 | Anything that can be checked by code is not checked by an LLM. Scheduling, state transitions, ownership, merging and most gates are deterministic. | LLM judgement is non-deterministic and can be talked into passing. |
| P4 | The agent that writes the code does not write the tests that accept it. | Self-written tests tend to encode the implementation's mistakes. |
| P5 | PostgreSQL is the queue. Kafka is not used in the control plane. | Throughput is a handful of long tasks per minute. Kafka adds a second source of truth. |
| P6 | A minimal sandbox must move from Phase 10 to Phase 6. | Phases 6 and 7 execute generated code. The brief requires isolation for all of it. |
| P7 | The factory itself needs an evaluation suite, starting in Phase 4. | Without it, a prompt or model change cannot be shown to help or hurt. |
| P8 | One pull request per run to `main`, not one per task. | Twenty small PRs per run turns human review into rubber-stamping. |

## 1. High-level architecture

```mermaid
flowchart TB
  user["Engineer"]
  subgraph CP["Control plane (trusted)"]
    api["API process: FastAPI"]
    subgraph W["Worker process"]
      orch["Orchestrator and scheduler"]
      rt["Agent runtime"]
      gates["Gate runner"]
      git["Workspace and merge manager"]
      sbx["Sandbox manager"]
    end
    pg[("PostgreSQL: source of truth")]
    redis[("Redis: rate limits, wake-ups")]
    store[("Artifact store: files, content-addressed")]
  end
  subgraph EP["Execution plane (untrusted)"]
    c1["Task sandbox: no network, no secrets"]
    c2["Gate sandbox: fresh, from committed tree"]
    deps["Throwaway Postgres, Redis, Kafka for tests"]
  end
  llm["LLM provider API"]
  gh["GitHub and Actions"]

  user --> api
  api --> pg
  orch --> pg
  orch --> redis
  orch --> rt
  orch --> gates
  orch --> git
  rt --> llm
  rt --> sbx
  gates --> sbx
  sbx --> c1
  sbx --> c2
  c2 --- deps
  git --> gh
  rt --> store
  gates --> store
```

The key boundary: **the agent loop runs in the control plane, its tools run in the sandbox.** The API key never enters a container. A sandbox receives files and commands and returns output.

"Execution plane" in the brief lists agents. Here it means the place where untrusted code runs, because that is the boundary that matters for security. The agents are control-plane clients of it.

## 2. Component responsibilities

| Component | Responsibility | Does not |
|-----------|----------------|----------|
| Requirement management | Versioned requirement intake, clarification questions and answers | Interpret them |
| Specification engine | Runs the Requirement Agent, validates the spec schema, assigns acceptance-criterion IDs, versions and hashes | Approve |
| Architecture engine | Runs the Architect Agent, produces OpenAPI, schema DDL, module map, ADRs | Plan tasks |
| Task planner | Runs the Planning Agent, then validates the DAG with code | Schedule |
| Dependency manager | Readiness, critical-path priority, blocked propagation | Call an LLM |
| Agent orchestrator | Leases tasks, enforces concurrency and budgets, drives the state machine | Hold state in memory only |
| Workflow state manager | The only writer of status columns; every transition is validated and logged | Contain business logic of agents |
| Policy and approval engine | Decides what needs a human; binds approvals to content hashes | Execute the approved action |
| Agent runtime | LLM loop, tool dispatch, transcript persistence, token accounting | Know about specific roles |
| Gate runner | Runs quality gates, records evidence | Fix anything |
| Workspace and merge manager | All git operations, ownership checks, serialized integration | Run inside a sandbox |
| Sandbox manager | Container lifecycle, limits, file transfer | Decide what to run |
| Execution monitoring | Structured logs, metrics, traces, cost per run | Act as the audit store (PostgreSQL does) |

### Agents

| Agent | Input | Output (schema-validated) | Tools |
|-------|-------|---------------------------|-------|
| Requirement | Requirement text, answers | Spec: FR, NFR, business rules, errors, security, acceptance criteria, open questions | none |
| Architect | Approved spec | OpenAPI 3.1, DDL, module map, constraints, ADRs | read repo |
| Planning | Spec and architecture | Task DAG | read repo |
| Developer | One task, relevant spec slice | Diff | read, search, edit, run command (sandbox) |
| Testing | Acceptance criteria and contracts, **not the implementation** | Acceptance and integration tests; failure reports | edit test paths, run command |
| Compliance | Diff, spec slice, deterministic check results | Verdict per criterion with file and line evidence | read only |
| Code Review | Diff, standards | Findings with severity and evidence | read only |
| DevOps | Architecture | Dockerfile, compose, workflow files | edit, run command |

### Why the factory runs its own agent loop

| Option | For | Against |
|--------|-----|---------|
| **Own loop on the Messages API (chosen)** | Provider abstraction; full control of persistence, tool policy and sandboxing | We own context management and loop bugs |
| Claude Agent SDK | Strong coding tools out of the box | Ties the Developer Agent to one vendor; tool execution must be re-homed into our sandbox |
| Claude Managed Agents | Hosted loop and sandbox | Contradicts the self-hosted Docker and provider-independence requirements |

If Developer Agent quality is poor in Phase 6, the Agent SDK is the fallback for that one role. It sits behind the same `AgentExecutor` interface.

## 3. Agent interaction flow

Agents never call each other. They read and write persisted artifacts, and the orchestrator decides what runs next. This makes every handoff inspectable and resumable.

```mermaid
sequenceDiagram
  actor H as Engineer
  participant O as Orchestrator
  participant R as Requirement Agent
  participant A as Architect Agent
  participant P as Planning Agent
  participant T as Testing Agent
  participant D as Developer Agent
  participant G as Gates
  participant M as Merge queue

  H->>O: Submit requirement
  O->>R: Analyze
  R-->>O: Spec draft and open questions
  O->>H: Questions
  H->>O: Answers
  O->>H: Approval 1, spec
  O->>A: Design
  A-->>O: Contracts and schema
  O->>P: Decompose
  P-->>O: Task DAG
  O->>H: Approval 2, architecture and plan
  loop For each ready task
    par Independent of each other
      O->>T: Write tests from the spec
    and
      O->>D: Implement
    end
    O->>G: Verify candidate tree
    alt Gates fail
      G-->>O: Evidence
      O->>D: Repair, bounded
    else Gates pass
      O->>M: Integrate
      M->>G: Re-verify rebased tree
    end
  end
  O->>G: Full-system verification on integration branch
  O->>H: Approval 3, pull request to main
  O->>H: Approval 4, deploy
```

In the DAG, acceptance-test authoring and implementation are separate tasks that both depend on the contract task. The task that **completes** a criterion depends on the test task for it (T10 on T4 in the example in section 5). Until then, those tests are on the integration branch but not blocking. Earlier component tasks are gated by their own unit tests, static checks and review, which is weaker evidence. The Developer cannot edit acceptance tests. If it believes one is wrong, it files a dispute, which goes to a spec change request or a human.

### Run lifecycle

```mermaid
stateDiagram-v2
  [*] --> ANALYZING
  ANALYZING --> AWAITING_INPUT: open questions
  AWAITING_INPUT --> ANALYZING
  ANALYZING --> AWAITING_SPEC_APPROVAL
  AWAITING_SPEC_APPROVAL --> ANALYZING: rejected
  AWAITING_SPEC_APPROVAL --> DESIGNING
  DESIGNING --> PLANNING
  PLANNING --> AWAITING_PLAN_APPROVAL
  AWAITING_PLAN_APPROVAL --> DESIGNING: rejected
  AWAITING_PLAN_APPROVAL --> EXECUTING
  EXECUTING --> PAUSED: budget or escalation
  PAUSED --> EXECUTING: resumed
  EXECUTING --> VERIFYING
  VERIFYING --> EXECUTING: repair tasks
  VERIFYING --> AWAITING_MERGE
  AWAITING_MERGE --> COMPLETED
  COMPLETED --> [*]
```

`FAILED` and `CANCELLED` are reachable from any non-terminal state. Deployment is a separate state machine attached to a merged commit, so a failed deploy does not reopen the build.

### Specification compliance

Layered, strongest evidence first:

1. **Contract diff.** OpenAPI exported from the running app against the approved document.
2. **Schema diff.** Apply migrations to an empty database, introspect, compare with the approved DDL.
3. **Criterion traceability.** Every criterion has an ID (`AC-007`) and a declared verification method. Test-verified criteria need at least one passing test tagged with that ID.
4. **LLM judgement** only for criteria left over. A "met" verdict without file and line evidence counts as "not verified".

Anything not verified is listed in the PR. It is never silently counted as a pass.

## 4. Database design

```mermaid
erDiagram
  PROJECT ||--o{ REQUIREMENT : has
  PROJECT ||--o{ DOCUMENT : versions
  DOCUMENT ||--o{ ACCEPTANCE_CRITERION : defines
  PROJECT ||--o{ RUN : executes
  RUN }o--|{ DOCUMENT : pins
  RUN ||--o{ TASK : contains
  TASK ||--o{ TASK_DEPENDENCY : needs
  TASK ||--o{ ATTEMPT : tried_by
  AGENT_DEFINITION ||--o{ ATTEMPT : performs
  ATTEMPT ||--o| WORKSPACE : uses
  ATTEMPT ||--o{ LLM_CALL : makes
  ATTEMPT ||--o{ TOOL_CALL : makes
  ATTEMPT ||--o{ ARTIFACT : produces
  ATTEMPT ||--o{ VALIDATION_RESULT : receives
  TASK ||--o{ MERGE_INTENT : integrates
  RUN ||--o{ APPROVAL : requires
  RUN ||--o{ EVENT : logs
  RUN ||--o{ CHANGE_REQUEST : raises
```

| Table | Key columns |
|-------|-------------|
| `project` | id, name, repo_url, default_branch, stack_profile |
| `requirement` | id, project_id, version, body, answers jsonb |
| `document` | id, project_id, kind (spec, architecture, plan), version, content jsonb, content_hash, status |
| `acceptance_criterion` | id, document_id, key, text, verification (test, contract, schema, review) |
| `run` | id, project_id, spec_id, architecture_id, plan_id, status, base_sha, integration_branch, budget_usd, spent_usd, row_version |
| `task` | id, run_id, key, role, status, priority, owned_paths[], resources[], ac_keys[], max_attempts, available_at, lease_owner, lease_epoch, lease_expires_at, row_version |
| `task_dependency` | task_id, depends_on_id, kind (contract, code, resource) |
| `agent_definition` | id, role, provider, model, effort, prompt_hash, tool_policy jsonb |
| `attempt` | id, task_id, number, agent_definition_id, status, base_sha, head_sha, failure_class, failure_fingerprint, started_at, ended_at |
| `workspace` | id, attempt_id, branch, path, status |
| `llm_call` | id, attempt_id, seq, model, request_hash, response jsonb, stop_reason, token counts, cost_usd |
| `tool_call` | id, attempt_id, seq, tool, input jsonb, exit_code, output_artifact_id |
| `artifact` | id, attempt_id, kind, sha256, size, uri |
| `validation_result` | id, attempt_id, gate, outcome (passed, failed, error, skipped), tree_sha, evidence_artifact_id, duration_ms |
| `approval` | id, run_id, subject_kind, subject_hash, status, decided_by, decided_at, expires_at |
| `merge_intent` | id, task_id, expected_head_sha, candidate_sha, status |
| `change_request` | id, run_id, task_id, reason, proposed_change, status |
| `event` | id bigserial, run_id, task_id, attempt_id, type, payload jsonb, created_at |

Invariants enforced by the database, not by convention:

- Unique `(run_id, key)` on tasks and `(task_id, number)` on attempts.
- Partial unique index: at most one active attempt per task.
- Approved documents are immutable. A change is a new version.
- An approval is valid only while `subject_hash` matches. Changing the plan voids it.
- `event` is append-only and document content is immutable, enforced by triggers (amended in Phase 2).

Design choices:

- **Current state plus event log, not event sourcing.** Status columns are queried directly; events give audit and debugging. Full event sourcing buys replay we do not need.
- **Large blobs** (logs, diffs, test reports) go to a content-addressed store behind an interface: local disk first, S3-compatible later. Rows keep hash and URI.
- **`llm_call` stores complete provider content blocks.** A crashed attempt resumes without paying for finished turns, and current Claude models require thinking blocks to be replayed unaltered in an unaltered history. Transcripts are therefore append-only.

## 5. Task dependency model

A run's plan is a DAG. An edge `B depends on A` means B starts only after A is **merged into the integration branch**, not merely after A passes its own gates.

```mermaid
flowchart LR
  s["T1 scaffold, lockfile, CI"] --> c["T2 API contracts and domain types"]
  s --> m["T3 DB schema and migrations"]
  c --> tt["T4 acceptance tests"]
  m --> repo["T5 repository layer"]
  c --> repo
  c --> idem["T6 Redis idempotency"]
  c --> prod["T7 Kafka producer"]
  repo --> svc["T8 notification service and REST"]
  idem --> svc
  prod --> svc
  c --> worker["T9 consumer, retry, dead letter"]
  repo --> worker
  svc --> wire["T10 wiring and end-to-end"]
  worker --> wire
  tt --> wire
```

**Task fields:** role, description, spec references, acceptance-criterion keys, `owned_paths` globs, exclusive `resources`, dependencies, attempt and cost limits.

**Plan validation (code, before a human sees it).** A plan is rejected back to the planner if:

- there is a cycle or a dangling reference;
- an acceptance criterion is not covered by any task;
- two tasks with no ordering path between them have overlapping `owned_paths` or share a resource;
- a task exceeds size limits (files or criteria).

**Shared hot spots** (dependency manifest and lockfile, migration chain, app composition root, CI config) are named resources. Only one task holds each at a time. This is the main limit on parallelism, so expect an effective width of 2 to 4 for a typical service, not 10.

**Scheduling.** A task is READY when all dependencies are COMPLETED, its resources are free, and `available_at` has passed. Every state change locks the run row first; claims use `FOR UPDATE SKIP LOCKED` on that row and take tasks ordered by longest remaining path (amended in Phase 2). Concurrency is the minimum of: configured slots, LLM rate-limit headroom, sandbox CPU and memory.

**Plans change.** Re-planning creates a new plan version. Completed tasks are immutable; new work is added after them. A material change returns to approval.

### Task lifecycle

```mermaid
stateDiagram-v2
  [*] --> PENDING
  PENDING --> READY: dependencies merged
  READY --> RUNNING: leased
  RUNNING --> READY: lease expired or crash
  VERIFYING --> READY: lease expired
  INTEGRATING --> READY: lease expired
  RUNNING --> VERIFYING
  VERIFYING --> READY: failed, retries left
  VERIFYING --> ESCALATED: retries exhausted
  VERIFYING --> INTEGRATING: passed
  INTEGRATING --> READY: conflict or post-merge failure
  INTEGRATING --> COMPLETED
  RUNNING --> ESCALATED: spec dispute
  ESCALATED --> READY: human unblocks
  ESCALATED --> CANCELLED
  COMPLETED --> [*]
```

Dependents of an escalated task show as blocked. Unrelated branches of the DAG keep running.

## 6. Git workspace strategy

```mermaid
flowchart LR
  main["main (protected)"] --> integ["factory/run/integration"]
  integ --> t1["factory/run/T5-a1 worktree"]
  integ --> t2["factory/run/T6-a1 worktree"]
  t1 --> q["Merge queue, one writer per run"]
  t2 --> q
  q --> verify["Rebase, then run gates"]
  verify --> integ
  integ --> pr["Pull request, human merge"]
  pr --> main
```

- One factory-managed bare clone per project. One worktree and branch per **attempt**, so a retry never inherits a half-edited tree unless the repair step chooses to start from the previous head.
- **Sandboxes never see `.git`.** The manager exports the tree into the container and imports the resulting changes after validating paths and rejecting symlinks that escape. A linked worktree mounted into a container would let generated code plant hooks or config that run on the host.
- **Ownership is checked on the diff.** Changed files outside `owned_paths` fail the first gate. Prompts are not an enforcement mechanism.
- **Protected paths** (`.github/**`, deployment manifests, gate configuration, acceptance tests) are writable only by the designated role, and workflow changes need human approval.
- **Merge queue:** rebase the candidate on the integration head, run gates on the rebased tree, then `git update-ref <ref> <new> <expected-old>`. A textually clean merge can still be semantically broken, so gates run after the rebase.
- **Git and PostgreSQL cannot commit atomically.** Write a `merge_intent` first, update the ref with compare-and-swap, then mark done. On startup, reconcile open intents against the actual ref.
- **Pull requests** carry the task list, per-gate results, criterion traceability, unverified items, review findings and cost.
- If `main` moves during a run, the integration branch is updated and re-verified before the PR is marked ready.
- Windows hosts: force `core.autocrlf=false` and LF via `.gitattributes`, so Linux containers see the same bytes.

## 7. Failure and retry strategy

Retrying blindly wastes money. Classify first.

| Class | Examples | Response | Budget consumed |
|-------|----------|----------|-----------------|
| Transient provider | 429, 5xx, overloaded, network | Backoff with jitter, honor `retry-after` | none (separate cap) |
| Infrastructure | Container crash, OOM, lease expiry | Re-run in a fresh sandbox, max 3 | infra counter |
| Output invalid | Schema mismatch, truncated output | Return the validation error to the model, max 2 | turn budget |
| Gate failure | Compile, test, lint, security, compliance, review | Repair attempt with evidence, max 3 | task attempts |
| No progress | Same failure fingerprint twice | One attempt with fresh context, then escalate | task attempts |
| Spec conflict | Criteria contradict or cannot be met | Change request to a human. No retry | none |
| Merge conflict | Rebase fails | New attempt from the new integration head; flag the plan's ownership error | task attempts |
| Model refusal | `stop_reason: refusal` | Provider fallback model, else escalate | none |
| Budget exhausted | Run cost, turns or wall clock | Pause the run, ask | n/a |

Reliability mechanics:

- **Leases with fencing.** Workers heartbeat. Every state write checks `lease_epoch`, so a stalled worker that wakes up cannot overwrite its replacement.
- **Idempotent side effects.** Branch names are deterministic; PR creation looks up an existing PR first; LLM turns are replayed from `llm_call`.
- **Gate outcomes are four-valued.** `error` (the gate could not run) is not `failed`, and neither it nor `skipped` is `passed`. Zero tests collected is a failure.
- **Flaky tests:** one rerun in a fresh container. A pass on rerun is recorded as flaky and shown in the PR.
- **Baseline:** a check already failing on the base commit is attributed to the base, not to the task.
- **Review loops are bounded.** Only high-severity findings with evidence block. Two review rounds, then a human decides.

Gate order, cheapest first: diff policy and secret scan, compile and type check, lint, unit, integration, security, deterministic compliance, LLM compliance, LLM review.

## 8. Security model

**Assumption:** all model output, generated code, repository content, dependency code and test output is hostile. Requirement text and files can carry prompt injection.

| Zone | Holds | May reach |
|------|-------|-----------|
| Control plane | LLM key, GitHub token, database | LLM API, GitHub |
| Sandbox | A copy of the source, nothing else | Its own throwaway test services |
| CI and deploy | Deploy credentials, in GitHub Environments | Target environment |

**Sandbox profile:** non-root, read-only root filesystem, tmpfs and a size-capped workspace, `--cap-drop=ALL`, `no-new-privileges`, default seccomp, CPU, memory and PID limits, wall-clock timeout, output size cap, no Docker socket, no host mounts, no network except a per-attempt internal network for test services, destroyed after use.

**Dependencies** need network, which sandboxes do not have. A separate build step installs from the lockfile through a package proxy and produces an image. Adding or changing a dependency requires human approval, which covers typosquatting and install-script attacks.

**Tools:** typed schemas, path canonicalization under the workspace root, commands run only inside the sandbox, per-role allowlist (reviewers cannot write).

**Injection:** the defense is capability limits, not prompt wording. An injected Developer Agent still has no network, no secrets, no write outside its paths, and cannot approve anything.

**Gate integrity:** gates run in a fresh container from the committed tree, with gate configuration and acceptance tests taken from a trusted ref. Tests that import the code share its process and could forge results, so acceptance tests run black-box over HTTP from a separate container where possible.

**Human approval is required for:** spec, plan, new dependencies, protected-path changes, merge to `main`, deploy. The factory holds no production credentials; deploy is a GitHub Actions workflow behind a protected environment. The approval API needs authentication from Phase 2, and no agent tool can call it.

**Secrets:** environment variables or Docker secrets, `SecretStr` in settings, log redaction, secret scan on every diff and before anything is sent to GitHub.

**Residual risk:** Docker shares the host kernel. That is acceptable for a single trusted operator on a dedicated machine or VM. Multi-tenant use requires gVisor, Kata or Firecracker; the sandbox interface allows the swap.

## 9. Technology and library choices

Latest PyPI releases as of 2026-12-11. A `pip --dry-run` on Python 3.13 / Windows resolved the runtime and test set together (all rows except the security scanners). Nothing was installed or exercised.

| Concern | Choice | Version | Note |
|---------|--------|---------|------|
| Language | CPython | 3.13 | Present locally (3.13.1) |
| Env and lock | uv | pin at Phase 2 | Not installed yet |
| API | FastAPI, uvicorn | 0.167.0, 0.56.0 | |
| Validation | pydantic, pydantic-settings | 2.14.4, 2.16.4 | |
| Database | PostgreSQL, SQLAlchemy async, asyncpg, Alembic | PG 17+, 2.1.10, 0.32.0, 1.20.1 | |
| Redis | redis-py | 8.2.0 | |
| LLM | anthropic | 2.20.0 | |
| Kafka | aiokafka | 0.15.0 | Generated apps only |
| Sandbox | docker SDK | 7.2.0 | |
| GitHub | githubkit, git CLI | 0.17.1 | Typed, async |
| CLI | typer | 0.29.3 | Operator interface before any UI |
| Logs, metrics, traces | structlog, prometheus-client, opentelemetry-sdk | 26.1.0, 0.26.0, 1.46.1 | |
| Tests | pytest, pytest-asyncio, testcontainers | 9.2.0, 1.5.0, 4.15.0 | |
| Quality | ruff, mypy | 0.17.7, 2.4.1 | |
| Security gates | bandit, semgrep, pip-audit, gitleaks | pin in sandbox image | Not in the factory's own environment |

Several releases are only days old. The Phase 2 lockfile should take the previous patch where a release is under a week old and has a known regression.

**Rejected:**

| Option | Why not now | Revisit when |
|--------|-------------|--------------|
| Temporal | Excellent durable execution, but another cluster, and we still need queryable state in PostgreSQL | Many workers across hosts, or timers and signals get complicated |
| Celery, arq | A broker queue duplicates task state | Never for orchestration |
| LangGraph, CrewAI | Our graph is data produced at runtime and must be persisted and governed our way | Unlikely |
| Kafka in the control plane | See P5 | External consumers need the event stream (add a transactional outbox) |
| networkx | Cycle detection and longest path are about 40 lines | Richer graph analysis is needed |

Redis is mandated for coordination. With one worker, PostgreSQL `LISTEN/NOTIFY` would be enough, so Redis arrives in Phase 9 for shared rate limiting. **Losing Redis must never lose or corrupt work.**

### LLM provider abstraction

A narrow `LLMProvider.complete(request) -> response` with normalized messages, tool calls, structured output, usage and stop reason, plus capability flags and an opaque provider payload kept for replay. Do not switch provider inside one attempt. A `FakeProvider` with scripted responses lets the whole workflow be tested without spending money.

Claude specifics for Phase 3:

- Default model `claude-opus-5-5` ($4 / $20 per million input / output tokens), configurable per role. Moving cheap roles to a smaller model is a decision to make from eval data.
- Set `effort` explicitly per role.
- Use structured outputs and strict tools; this model does not accept forced tool choice.
- Handle `refusal` and `max_tokens` stop reasons before reading content or running tools. Enable server-side refusal fallbacks.
- Prompt caching: stable system prompt and tool list first.

**Cost, illustrative and unmeasured:** if one developer attempt uses 200k uncached input and 20k output tokens, it costs about $1.20. Twenty tasks at 1.5 attempts is about $36 before planning, testing and review. Real agent loops can use far more input, which is why per-run budgets exist from Phase 3.

## 10. Observability

Every log line and span carries `run_id`, `task_id`, `attempt_id`. Metrics: queue depth, task duration, gate pass rate, attempts per task, escalation rate, tokens and cost per run, provider errors, sandbox failures. Keep high-cardinality IDs out of Prometheus labels.

Health monitoring of **generated** applications (brief item 13) is Phase 12: they ship `/health` and `/metrics`, and the factory configures Prometheus scraping.

## 11. Proposed code layout

```text
src/factory/
  api/            HTTP routes, auth
  domain/         entities, state machines (no I/O)
  persistence/    SQLAlchemy models, repositories, migrations
  orchestration/  scheduler, leases, dependency manager
  agents/         runtime, role definitions, prompts
  llm/            provider protocol, claude, fake
  workspace/      git, merge queue
  sandbox/        docker runner
  gates/          one module per gate
  policy/         approvals, protected paths
  observability/
tests/{unit,integration,e2e}/
evals/            requirement cases with hidden acceptance tests
```

`domain` imports nothing from the other packages. This is enforced with an import-linter rule.

## 12. Revised phase plan

| Phase | Change from the brief | Exit test |
|-------|----------------------|-----------|
| 2 Core and state | Includes leases, state machines, approvals | Kill a worker mid-task; it resumes |
| 3 LLM | Includes budgets and FakeProvider | Replayed transcript costs nothing |
| 4 Requirement, Architect | Adds first eval cases (P7) | Eval score recorded |
| 5 Planning | | Invalid DAGs rejected |
| 6 Developer, git | **Adds minimal sandbox** (P6) | Generated code never runs on the host |
| 7 Testing, compliance | | One task end to end, sequential |
| 8 Review | | Seeded defects are caught |
| 9 Parallelism | | Concurrent tasks, no lost updates |
| 10 | Becomes sandbox and security **hardening** | Escape and injection test suite |
| 11 GitHub, CI | | Real PR on a scratch repo |
| 12 End to end | | Notification-system requirement, measured |

## 13. Known limitations and risks

- Quality is capped by the spec. A wrong but approved spec yields a well-tested wrong system.
- Non-functional requirements (throughput, latency, availability) are mostly **not** verified automatically. They will be listed as unverified unless a load test is specified.
- One stack profile at first (Python, FastAPI, PostgreSQL, Redis, Kafka). Each new stack needs its own images and gates.
- Greenfield repositories first. Working in a large existing codebase needs code indexing and is not designed here.
- Single operator, no multi-tenancy, no web UI.
- Task ownership by path is coarse; semantic conflicts are only caught by post-rebase gates.

## 14. Decisions needed before Phase 2

| # | Question | Proposed default |
|---|----------|------------------|
| D1 | Who uses it? | Single operator, self-hosted |
| D2 | One PR per run, or per task? | Per run (P8) |
| D3 | Generated stack | Python / FastAPI only at first |
| D4 | Accept the revised phase plan (sandbox in Phase 6)? | Yes |
| D5 | Model and spend | `claude-opus-5-5` for all roles, $50 default cap per run |
| D6 | Where does it run? | Linux containers via Docker Desktop with WSL2 |
| D7 | Deployment target for generated apps | Docker Compose on one host; decide cloud in Phase 11 |

Environment gaps on this machine: Docker, `gh` and `uv` were not found on PATH, and the folder is not a git repository. Docker is needed for Phase 2 integration tests.
