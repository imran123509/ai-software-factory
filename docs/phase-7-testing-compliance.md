# Phase 7: Testing agent, verification, compliance

Status: **approved**. Date: 2026-12-16.
**Nothing here has run against a real model or a real container.** The tests use a scripted model and a scripted sandbox. Read "What is not verified" first.

## What it does

Two additions to the pipeline.

1. A **Test Author** agent (plan role `test_author`) writes the acceptance tests from the criteria and the approved API contract. It is deliberately kept away from the implementation, so the tests say what the specification requires and not what the code happens to do.
2. A **verification stage** runs once every work task is merged. It decides whether the integration branch is what was approved, and only then moves the run to merge approval.

```mermaid
flowchart TB
  merged["last work task merged<br/>run becomes VERIFYING"] --> queue["verifier stage queued<br/>(one attempt only)"]
  queue --> co["disposable detached checkout<br/>of the integration tip"]
  co --> gates["syntax + lint in the sandbox"]
  gates --> tests["full test run with the traceability plugin<br/>zero tests collected = failure<br/>failures re-run once to spot flaky tests"]
  tests --> contract["import the app, export its OpenAPI,<br/>diff against the approved contract"]
  contract --> facts["criteria decided by programs<br/>test criteria: tagged passing tests<br/>contract criteria: no drift"]
  facts --> rest{"criteria left over?<br/>(review, schema, or no app target)"}
  rest -- no --> decide
  rest -- yes --> agent["Compliance agent<br/>read-only tools, structured report"]
  agent --> ev["each 'met' needs a cited file, line and quote<br/>checked against the real file"]
  ev --> decide{"any gate, contract, flaky test<br/>or criterion failed?"}
  decide -- yes --> esc["task escalated: a person decides<br/>(run stays VERIFYING)"]
  decide -- no --> done["verification.completed event with<br/>verified / not verified lists"]
  done --> merge["run AWAITING_MERGE"]
```

### Test Author

- Same machinery as the Developer: its own worktree, ownership of the paths the plan gave it, sandboxed commands, merge by compare-and-swap.
- **It cannot read the application code.** `read_file`, `list_files` and `search` only see the paths it owns, `tests/**`, `docs/**` and project configuration files (`*.toml`, `*.md`, `*.ini`, `*.cfg`). It works from the criteria and the contract in its prompt.
- Its gates are about the tests themselves (it does not have to make them pass, because the implementation may not exist yet): syntax, lint, and two static checks on **the test files this task changed**:
  - `test-quality`: every test asserts something; no `skip`, `skipif`, `xfail`, `importorskip` or `pytest.fail`; every tag names a real criterion.
  - `ac-tagging`: every criterion assigned to the task has at least one test tagged `@pytest.mark.ac("AC-n")`.
- Tests are tied to criteria by a small pytest plugin baked into the sandbox image (`docker/sandbox/factory_trace.py`). It prints one `FACTORY-TRACE` line with every test's outcome and tags.

### Verification stage

| Evidence | Decided by | A criterion counts as verified when |
|---|---|---|
| `test` criteria | the traced test run | at least one tagged test passes and none of its tagged tests failed, errored or was skipped |
| `contract` criteria | OpenAPI diff | the real API has no missing or undocumented operations, operationIds, response codes or required parameters |
| `review`, `schema` (and `contract` when there is no app target) | Compliance agent | verdict `met` **and** its quoted evidence exists in the file at that line |

- A `met` verdict without evidence that checks out becomes **not verified**, never a pass.
- **Failures** (any failing gate, drifted contract, failed criterion, flaky test, or an agent `not_met`) fail the stage. The verifier has one attempt, so it escalates and the run stays in `VERIFYING` for a person. A conflict the agent reports between the specification and the code is escalated as a `spec_conflict`.
- **Not verified** criteria do not block, but they are listed (with the reason) in the `verification.completed` event that the merge approval is based on, together with test count, gates and flaky tests. The report and gate logs are stored as artifacts.
- Zero collected tests is a failure.

### Supporting changes

- The Architect now also states `asgi_app` (`package.module:attribute`) in the design, validated by `check_design`, so verification knows what to import. Empty is allowed only when the API has no operations.
- `settle` queues the verifier stage when the last work task completes (`enqueue_stage` moved from `runs.py` into `state.py`). The stage is claimable only while the run is `VERIFYING`, like the other stage roles.
- `RunService.complete_verification` moves the run to `AWAITING_MERGE`. It is idempotent and refuses to act for a stage that was cancelled or escalated.
- `WorkspaceManager.checkout_integration` makes a detached, disposable checkout. Nothing committed there can reach a branch.
- The sandbox now keeps the **start and the end** of a job's output instead of only the start. Before this, a noisy test run would have lost the traceability line, which comes last.
- `factory worker --handler agents` registers `test_author` and `verifier` next to `developer`, behind the same sandbox check (without Docker, they are disabled and their tasks escalate as a configuration problem).

## Verification performed

- Full suite, ruff, ruff format, mypy and the layering check: see the end of this section.
- 17 verifier scenarios against real PostgreSQL and real git with a scripted sandbox and model: facts decide what they can and the agent sees only the rest; no model call when programs decide everything; zero tests collected; a criterion without a tagged test; a skipped tagged test; a flaky test; contract drift; an app that cannot be imported; no app target; a `met` verdict with fake evidence; `not_met`; spec conflict; idempotent completion; a cancelled or escalated stage cannot complete verification; one queued verifier with one attempt, claimable only while verifying.
- 7 Test Author scenarios: written, checked and merged; the application code is unreadable through `read_file` and `search`; skip, missing tag, unknown criterion and assertion-free tests are rejected and the retry is told why; other tasks' test files do not count against this task.
- The pytest plugin was run in a real pytest process (passed, failed, skipped and errored tests all reported correctly).
- **12 mutation checks, all caught after a correction (see below):** zero tests accepted; flaky tests ignored; failed criteria ignored; contract drift ignored; agent `met` accepted without evidence; a stopped stage able to complete verification; verifier with retries; Test Author able to read the code; Test Author judged on every test file; `skipif` not rejected; output tail dropped; verification checkout not detached.
- **Correction (2026-12-16, after approval):** the mutation results first reported here were invalid. The script launched tests through `cmd.exe`, which could not find the interpreter, so no test ran and every mutation counted as caught. Rerun properly, 11 were caught and one survived: nothing tested rejection of `skipif`, `xfail`, `importorskip` or `pytest.fail`. Tests for every form were added and all 12 are now caught.

## What is not verified

- **No live model.** The Test Author and Compliance prompts are untested; expect to iterate on them. In particular the Compliance reviewer's `met` rate with valid evidence is unknown.
- **No real container.** Everything the sandbox "ran" was scripted. Whether the plugin, `ruff` and `pytest` behave inside the image, and whether the app imports there without a database, is unproven. Docker is still not installed on this machine.
- **Test Author isolation is partial.** File tools enforce the boundary, but `run_command` can still print source files. The prompt forbids it; nothing stops it. Closing this means running its commands in a copy of the workspace without the application code, which is not built.
- **Contract diff needs an importable app.** Creating the application object must not need a database or network. The Architect prompt says so; a generated app that violates it fails verification with the import error.
- **Not built:** database schema diff (those criteria go to the agent), baseline-failure attribution, and repair tasks. A failed verification escalates to a person; it does not generate fixes.
- **A passing verification is not a quality judgement.** Tests the Test Author wrote can still be weak while satisfying the static checks (they assert something, but maybe not the right thing). That is what the merge approval and the Phase 8 code review are for.
- The verifier re-runs the programs in each of its three steps, because it is stateless. That costs sandbox time, not model money; a flaky result could differ between steps, in which case the final step decides.
