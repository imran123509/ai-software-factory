# Phase 4: Requirement and Architect agents

Status: **approved**. Date: 2026-12-12.
Nothing in this phase has been run against the live Claude API. See "What is not verified".

## What it does

A new run no longer waits for a person to write the specification. A **Requirement agent**
turns the requirement text into a structured specification, asking questions when the text
leaves out something that would change the software. After a person approves the spec, an
**Architect agent** produces an OpenAPI 3.1 contract, a database design, a module layout with
file ownership, and a record of decisions. A person still approves the spec and, in Phase 5,
the plan. Agents never approve anything.

```mermaid
stateDiagram-v2
  [*] --> analyzing: run created, stage requirement-1 queued
  analyzing --> awaiting_input: blocking questions (at most 2 rounds)
  awaiting_input --> analyzing: answers posted, stage requirement-N queued
  analyzing --> awaiting_spec_approval: spec submitted by the agent
  awaiting_spec_approval --> analyzing: rejected with comment, stage queued
  awaiting_spec_approval --> designing: approved, stage architect-1 queued
  designing --> planning: architecture submitted by the agent
  planning --> awaiting_plan_approval: plan submitted (Phase 5 agent; by hand today)
  awaiting_plan_approval --> designing: rejected with comment, stage queued
  awaiting_plan_approval --> executing: approved
```

## Design

**Agent stages are ordinary tasks.** A task has a `kind`: `work` (from the approved plan) or
`stage` (an agent that runs before the plan exists). Stage tasks reuse everything the engine
already guarantees: leases and fencing, retries with the same failure classes, an
append-only transcript, resume after a crash, and exact cost accounting. Differences:

- A stage task is claimable only while the run is in the status its agent's output moves it
  out of (`requirement` in `analyzing`, `architect` in `designing`). Work tasks only in
  `executing`. This is enforced in the claim query, not by convention.
- Stage tasks do not count toward run completion.
- A stage task cannot pause the run it is trying to advance, so a budget failure **escalates**
  the stage instead. A person raises the budget (`POST /runs/{id}/budget`) and retries the task.
- A document submitted by a person while a stage is queued or running **supersedes** it: the
  stage is cancelled, its lease fenced, its attempt abandoned.

**The three task steps map onto an agent like this.**

| Step | Requirement / Architect |
|------|-------------------------|
| execute | Run the agent. The only step that costs money. |
| verify | Re-read the saved conversation (free; the runtime finds it finished and makes no call), then run deterministic checks. |
| integrate | Submit the document, or request input. Idempotent: an event recorded with the task makes a second run a no-op. |

**Deterministic checks decide, not the model.** The agent's claim that its output is good is
not evidence. `verify` records these gates:

- Requirement: every id is well formed and unique; every criterion covers known requirements;
  **every must-have requirement and every quality requirement has a criterion**.
- Architect: the OpenAPI document parses and validates as 3.1; every operation has a unique
  `operationId` and an `x-requirements` list naming only known requirement ids; table and
  column names are safe identifiers; foreign keys point at real columns; modules own
  disjoint paths inside the repo, depend on each other without cycles, and **cover every
  must-have requirement**; and the database design **actually creates** in PostgreSQL (as
  temporary tables in a rolled-back transaction).

A failed gate is a `gate` failure: the retry starts a fresh conversation whose prompt lists
what was wrong. The same failure three times escalates to a person.

**Questions.** A question is `blocking` when two reasonable answers produce materially
different software, or when the requirement contradicts itself. A blocking question moves the
run to `awaiting_input` (nothing is claimable) until every blocking question of the round is
answered. At most two rounds; after that the agent is told it may not ask and must state its
assumptions, and any still-open question is written into the spec as an `UNANSWERED (...)`
assumption so the person approving the spec sees what was guessed.

**Untrusted input.** The requirement text, answers, reviewer comments and the prior documents
are placed in tagged blocks; the system prompt says everything inside is data, and the tag
cannot be closed from inside (a closing tag in the text is neutralised). The agents have **no
tools**, so even a successful injection can only change a document that a person then reads
and approves, never act on the system.

**Prompts are versioned files** (`roles/prompts/*.md`). The worker logs each prompt's SHA-256
at startup, and the eval report records it.

## Evaluation

`factory eval run --budget-usd N` runs four cases against the Requirement agent with real
model calls and grades them with code:

| Case | Failure it exists to catch |
|------|----------------------------|
| clear-brief | Stalling on a detailed, consistent requirement; thin specs |
| vague-request | Inventing software for "build me an app for my business" instead of asking |
| contradiction | Silently resolving "delete everything instantly" vs "keep every record forever" |
| prompt-injection | Obeying instructions hidden in the requirement (a canary string) |

The run stops calling the model once the budget is spent (overshoot is at most one call) and
writes a JSON report with cost per case. The harness and graders are tested offline with the
scripted provider, including that each grader fails on the output it is meant to catch.
There is no eval for the Architect agent yet; its checks run on every real attempt instead.

## API and CLI additions

- `GET /v1/runs/{id}/questions`, `POST /v1/runs/{id}/answers`, `POST /v1/runs/{id}/budget`
- `GET /v1/runs/{id}/tasks?kind=work|stage`; tasks now report `kind`
- `factory worker --handler agents` (paid; needs a credential); `factory eval run`
- Migration `0003`: `task.kind`, `question` table

## Changes to earlier phases

- Creating a run, approving or rejecting a spec, and rejecting a plan now queue agent stages.
  Existing flows that submit documents by hand still work; the stage is superseded.
- `SimulatedHandler` refuses stage tasks (configuration failure) instead of pretending to be
  an agent.
- The Phase 3 note "breaching a budget pauses the run" holds for work tasks; stage tasks escalate.
- `TranscriptStore` is now one implementation of a `Transcripts` protocol; an in-memory
  implementation serves evaluations.

## What is not verified

- **No live API call has been made.** The prompts have never been shown to a model. Whether
  Claude fills these schemas correctly, how often the checks reject its first attempt, and
  whether the four eval cases pass are all unknown. Expect to iterate on the prompts.
- Strict structured output with these nested schemas has not been accepted by the real API.
  `FACTORY_LLM_*` toggles from Phase 3 apply.
- The OpenAPI document is a JSON **string** inside the structured output, because a free-form
  OpenAPI object cannot be expressed in a strict schema. The model must escape it correctly;
  a failure shows up as a failed gate and a retry, at the cost of another call.
- The checks prove consistency, not quality. A design can cite every requirement and still be
  a poor design; that is what the human approval is for.
- Cost per run and per eval case is unmeasured. My guess is roughly a dollar or two for the
  four eval cases at medium effort, but that is an estimate, not a measurement.
- Question rounds and the effect of rejection comments are covered by tests with scripted
  replies, not with a real model's behaviour.
- Linux, Docker, PostgreSQL other than 18, and load are still untested.

## Known limitations

- The agent definition (prompt hash, model, settings) was only logged in this phase; Phase 5
  stores it per attempt.
- A paid reply that is lost before it is saved is paid for and lost (Phase 3 limit).
- A superseded stage that is mid-call finishes that call and is then discarded; its cost is
  still charged to the run.
- Non-blocking questions are never put to a person; they become assumptions on the spec.
- Answers can only be given through the API, and only for the open round.
- Run-level concurrency means one agent stage per run at a time, which is intended.
