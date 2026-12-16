# Phase 8: Code review

Status: **approved**; the live reviewer evaluation is still outstanding. Date: 2026-12-16.
**No real model has run the reviewer.** Whether it catches the seeded defects is unmeasured: the evaluation exists but has not been run, because it costs money. Read "What is not verified".

## What it does

Every developer and test-author task now passes three further checks before it can merge: a secret scan, a security linter, and a review by a separate agent.

```mermaid
flowchart TB
  commit["work committed to the task branch"] --> own{"only owned paths?"}
  own -- no --> retry
  own -- yes --> secrets{"secret scan of the diff"}
  secrets -- "found" --> retry["retry with the reason<br/>(no value repeated, patch not kept)"]
  secrets -- clean --> gates["syntax, lint, tests, security lint<br/>in the sandbox"]
  gates -- fail --> retry
  gates -- pass --> review["Code Review agent<br/>read-only, structured findings"]
  review --> block{"high severity + changed file<br/>+ quote really there?"}
  block -- no --> merge["rebase and merge<br/>other findings recorded"]
  block -- "yes, first round" --> retry
  block -- "yes, second round" --> human["escalated: a person decides"]
```

### The order matters
Free checks run first, so no money is spent reviewing code that does not pass them. The secret scan runs before anything else, so a leaked credential is not executed, stored as an artifact, or sent to the reviewer.

### Secret scan (`domain/secrets.py`)
Looks only at added lines. Well-known credential shapes (private keys, AWS, GitHub, Slack, Google and `sk-` keys) are flagged everywhere. Literal assignments to secret-sounding names are flagged outside tests. The value is never included in a message or log.

### Security gate
`ruff check --isolated --select S --ignore S101 --ignore-noqa --exclude tests`: Ruff's port of the Bandit rules, already in the sandbox image. `--isolated` and `--ignore-noqa` mean the generated project cannot switch a rule off through its configuration or a comment.

### Review
- The reviewer gets the task, its criteria, the architecture and the diff, and can read (not change or run) the workspace. When it reviews the Test Author, it can read only what the Test Author can, so implementation code does not leak back through the feedback.
- A finding **blocks only if** it is `high`, is about a file the change touched, and quotes text that really is at that line. Everything else is recorded in a `review.completed` event and listed as `review_findings` in the report the merge approval is based on.
- **Two rounds.** The first blocking review sends the task back with the findings. A second one escalates to a person, even if the task has attempts left.
- A saved review is reused only for the exact commit it looked at. Repeating verification after a crash does not pay twice.

### Evaluation
`factory eval run --agent reviewer --budget-usd N` runs five cases: four changes with a planted defect that passes every other gate (missing owner check, off-by-one paging, lost stock update, password in a log) and one correct change that must not be blocked. A defect counts as caught only if a finding that would block in production points at it.

### Supporting changes
- **Transcripts are per agent within an attempt** (migration 0005, `llm_call.agent`), so a developer and its reviewer keep separate conversations and separate per-attempt spending caps.
- `Failure.final` stops further automatic attempts.
- `DeveloperRole` takes the reviewer as a required argument. The worker always passes one; `None` is used only in tests of the other gates.

## Verification performed
- Unit and integration tests (9 integration) for review and the secret scan, with real PostgreSQL and git, a scripted model and a scripted sandbox.
- The real `ruff` ran the security gate command against a project that tries to disable it, with a `# noqa` on the offending line: still reported.
- Migration 0005 was run with data: it backfills the agent name, restores the append-only trigger, and refuses a downgrade that would require deleting model-call records.
- A bug found on the way: the first version of the backfill would have failed on any database holding model calls, because `llm_call` is append-only. Autogeneration and an empty test database did not show it.
- **12 mutation checks, all caught:** secret scan skipped; blocking findings ignored; no limit on review rounds; final failures retried; evidence not checked; unchanged files able to block; `noqa` honoured; project configuration honoured; reviewer sharing the developer's conversation; Test Author's reviewer unrestricted; saved review not tied to the commit; advisory findings hidden from the approver. A check counts only when the selected tests exist and pytest reports a failure.
- The first pass at these had a broken runner that reported every mutation as caught without running a test. Rerun properly, one survived: the security gate test did not actually need `--isolated`. It now uses per-file ignores, which only `--isolated` defeats.
- Full suite: 310 passed, 4 skipped; 10 unit tests added afterwards (unit suite: 178 passed, 2 skipped), with no source change. Ruff, format, mypy and the layering check are clean.

## What is not verified
- **The exit test of this phase ("seeded defects are caught") is not met yet.** It needs the live evaluation above.
- **No real container**, so the security gate has not run inside the image.
- **The secret scan is pattern matching.** It misses unusual or encoded secrets and binary files, and can flag an innocent literal. A developer conversation that wrote a secret still contains it in the database.
- **The security lint has false positives** (for example non-cryptographic use of `random`), and a developer cannot suppress them. Such a task escalates.
- **The reviewer can be wrong both ways.** Only high findings with real quotes block, so a false `high` with a correct quote still blocks for up to two rounds, and a real defect rated `medium` merges with a note.
- **No dependency audit** (`pip-audit` needs network; dependencies are fixed by the sandbox image for now) and no `semgrep` or `gitleaks`. These belong to Phase 10.
- **A rebase does not repeat the review.** The task's own diff is unchanged; only the gates run again on the new base.
