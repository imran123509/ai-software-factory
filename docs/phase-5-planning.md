# Phase 5: Planning and dependency management

Status: **approved**. Date: 2026-12-12.
Like Phase 4, nothing here has run against a live model. See "What is not verified".

## What it does

After the Architect agent submits the architecture, a **Planner agent** breaks it into tasks
with an explicit dependency graph, file ownership and shared-file resources. Code then checks
the plan before a person sees it, and a **dependency analysis** shows the person how much
parallelism the plan really has. A person approves the plan; approval creates the work tasks
the scheduler runs in Phase 6 onward.

```mermaid
flowchart LR
  arch["Architect submits architecture"] --> q["planner stage queued<br/>(run is planning)"]
  q --> agent["Planner agent<br/>(PlanDraft)"]
  agent --> gates{"verify: plan rules"}
  gates -- "problems" --> retry["retry with the list of problems"]
  retry --> agent
  gates -- "clean" --> doc["plan submitted<br/>approval requested"]
  doc --> human{"person decides"}
  human -- "approve" --> tasks["work tasks created<br/>priority = longest remaining chain"]
  human -- "reject + comment" --> design["back to designing:<br/>architect, then planner, see the comment"]
  design --> arch
  hand["plan written by hand"] --> gates2{"same rules<br/>at submission"}
  gates2 --> doc
```

## The rules code enforces

Every plan, whether from the agent or written by hand (the API applies them at submission):

| Rule | Why |
|------|-----|
| No cycles, no unknown dependencies, unique keys (Phase 2) | A graph that can be scheduled |
| Every acceptance criterion covered by some task (Phase 2) | Nothing in the spec is silently dropped |
| **Tasks that can run at the same time may not own overlapping paths** | Two agents editing the same file is a merge conflict by design. Ordered tasks (directly or transitively) may share paths |
| **A task that owns a shared file must declare its resource** (`dependencies`, `migrations`, `wiring`, `ci`) | The scheduler lets one task hold a resource at a time; undeclared, the clash goes unnoticed until merge |
| **Every task path lies inside an architecture module** (or `tests/`, `docs/`, or a shared file) | The plan cannot invent structure the approved architecture lacks |
| Size limits: 12 paths, 6 criteria, 8 dependencies per task; no duplicate dependency | A task must fit one agent session |
| Paths are relative and stay inside the repository | No `..`, absolute or drive paths |

For the agent's plan only: roles must be `developer` or `test_author`, each task and the plan
need a description. Hand-written plans may use any role.

**Path overlap** compares globs by segment: two globs overlap if some file could match both
(`src/app/**` and `src/app/api/*.py` do; `src/a/*.py` and `src/b/*.py` do not). When the check
cannot tell, it says they overlap, which costs the planner some splitting and never hides a
clash. A package-wide glob such as `src/app/**` is therefore treated as touching the shared
`wiring` and `migrations` files, which pushes planners toward narrower ownership.

**Shared resources** serialise tasks rather than invalidating the plan. The Phase 1 design said
to reject unordered tasks that share a resource; that contradicts having resources at all, since
the scheduler already makes them take turns. They are reported instead (below).

## Dependency analysis

`GET /v1/runs/{id}/plan/analysis` returns, for the plan under review:

- `waves`: tasks grouped by how many steps they sit from the start; tasks in a wave could run together
- `max_width`: the largest wave, an upper bound on parallelism
- `critical_path`: the longest chain, the floor on elapsed time
- `contention` and `unordered_pairs_sharing_resources`: tasks that could run together but must take
  turns because they share a resource; this is what keeps real width below `max_width`

Scheduling order is unchanged from Phase 2: ready tasks are claimed longest-remaining-chain first.

## Other changes

- **`agent_definition` table** (deferred from Phase 4): each agent attempt now records the
  role, model, effort and SHA-256 of the prompt it ran with (`attempt.agent_definition_id`).
- `PlanContent` gained an optional `summary`.
- Migration `0004`.
- The Planner is registered by `factory worker --handler agents`.

## What is not verified

- **No live model call.** The Planner prompt is untested against a real model, so how often
  plans pass the rules on the first try is unknown. Eval cases for the Planner are not written;
  the Requirement evals from Phase 4 are the only ones.
- **Test/code separation is requested, not enforced.** The prompt tells the planner to cover
  `test`-verified criteria with a `test_author` task separate from the `developer` task. No
  rule checks this yet; Phase 7 is where it can be made real.
- Plan *quality* (are the tasks sensibly sized, is the order efficient) is judged by the
  person approving, aided by the analysis. The rules guarantee only that a plan is consistent
  and schedulable.
- Hot-spot patterns (`pyproject.toml`, `uv.lock`, `src/*/main.py`, `src/*/migrations/**`,
  `.github/**`, ...) fit the Python/FastAPI layout the factory generates. Other layouts need
  their own list.
- Glob overlap handles `*`, `?`, `[..]` and `**` segment by segment; it does not understand
  brace expansion (`{a,b}`) and treats such segments as ordinary text.
- Re-planning mid-execution (changing a plan after tasks have run) is not built; a rejected
  plan restarts from design.
- Linux, Docker, PostgreSQL other than 18, and load remain untested.
