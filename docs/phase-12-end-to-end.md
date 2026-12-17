# Phase 12: End-to-end integration and production readiness

Status: **approved** (the verdict below stands). Date: 2026-12-16.

## Verdict: not production ready

The workflow is complete and holds together. It has **never built anything with a real model, run
a real container, or talked to GitHub**. The Phase 12 exit test, the notification system built
and measured, has not been run.

| Claim | Evidence |
|-------|----------|
| Requirement to merged pull request works as a workflow | one test, scripted model, stand-in GitHub, real git, database and gates |
| Generated code is isolated | Docker flags asserted in tests; **no container has run** |
| Agents can build software | **none** |
| Cost and duration | **unmeasured** |
| Publishing to GitHub | git real against local repositories; REST is a stand-in |
| CI, deploy and monitoring files | parsed only; **never run** |

## The end-to-end test

`tests/integration/test_end_to_end.py` drives the notification requirement through the same
wiring as the worker: a clarifying question, two approvals, acceptance tests and code by separate
tasks, one review rejection, one test failure, verification of six criteria, publication and
merge. The gates really run pytest, ruff and the contract comparison, on files from this
repository (never on model output).

```mermaid
flowchart LR
  r["requirement"] --> q["question"] --> s["spec approval"] --> p["plan approval"]
  p --> t["acceptance tests"] --> w
  p --> svc["service: review rejects, fixed"] --> w["wiring: tests fail, fixed"]
  w --> v["verification"] --> pr["pull request"] --> m["merge"]
```

## Defects it found

Each would have stopped the first real run.

1. **A task without tests of its own could never pass.** Acceptance tests are written by a
   separate agent, so the first code task in a new project had none.
2. **Acceptance tests merged early broke unrelated tasks**, which the Phase 1 design said they
   would not.
3. **The stack in the requirement was refused**: Redis, Kafka and metrics packages were neither in
   the sandbox image nor allowed.
4. **Lint depended on merge order**: import sorting changed as other tasks added packages.

## Changed gate rules

- A developer task with no tests to run now records `tests: skipped` and may merge. It is shown
  as skipped, not passed. The run still fails verification if it collects no tests or a
  test-verified criterion lacks a passing test.
- A developer task does not run test files tagged with a criterion another developer task has
  still to finish. Verification runs everything.
- Import order (I001) is not linted.

## Also added

- Operator commands: `submit`, `status`, `show`, `approve`, `reject`, `answer`, `resume`,
  `retry`, `cancel`, `report`, and `doctor`.
- Metrics for spend, tokens, failures and gate results; Prometheus and Grafana files.
- `GET /health` and `GET /metrics` required of every HTTP design; the deploy check uses `/health`.
- An operations guide: [operations.md](operations.md).

## Limitations

- **No service integration testing.** The sandbox has no PostgreSQL, Redis or Kafka. Generated
  tests use fakes, so a passing criterion says nothing about a real broker or database. Reports
  and pull requests say so.
- Health monitoring of deployed applications stops at endpoints and a container health check.
  The factory does not scrape or alert on them.
- There is no DevOps agent: deployment files are fixed templates.
- One test file is skipped whole if any of its criteria is unfinished. A shared `conftest.py`
  that imports unbuilt code would still fail earlier tasks.
- No tracing, retention or cleanup of workspaces, or multi-user access control.
- Earlier limitations still apply, above all those in
  [phase-10-hardening.md](phase-10-hardening.md).

## To reach a real verdict

1. Install Docker, build the image, pass `factory sandbox-check`.
2. Pass `factory llm-check` and the reviewer eval.
3. Run the notification requirement with a $20 budget and record `factory report`.
4. Publish it to a scratch repository and let CI run.

Expect failures at step 3: no prompt has met a real model.
