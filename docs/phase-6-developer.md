# Phase 6: Developer agent, isolated Git workspaces, minimal sandbox

Status: **approved**. Date: 2026-12-13.
**The sandbox has never run a real container**: Docker is not installed on this machine and WSL2
fails to start. Read "What is not verified" before trusting any of it.

## What it does

When the plan is approved, the scheduler hands each task to a **Developer agent**. The agent
works in its own git worktree, changes only the files the plan gave it, runs commands inside a
locked-down container, and its work is merged into the run's integration branch only after fixed
quality gates pass. `main` is never touched.

```mermaid
flowchart TB
  claim["scheduler claims a work task"] --> prep["worktree + branch from<br/>the integration branch"]
  prep --> loop["Developer agent loop<br/>read / write / edit / search / run_command"]
  loop -->|"write_file, edit_file, delete_file"| own{"path inside<br/>owned_paths?"}
  own -- no --> refuse["refused; the model is told"]
  own -- yes --> fs["host worktree"]
  loop -->|"run_command"| box["Docker sandbox<br/>no network, read-only image,<br/>non-root, CPU / memory / pid limits"]
  box --> fs
  loop --> commit["commit to the task branch<br/>(links and special files refused)"]
  commit --> verify{"verify: ownership,<br/>syntax, lint, tests"}
  verify -- "fail: output goes to the next attempt<br/>(fresh worktree)" --> claim
  verify -- pass --> rebase["rebase onto integration tip"]
  rebase -- "conflict" --> claim
  rebase -- "tip had moved" --> verify
  rebase -- "unchanged" --> cas["advance integration branch<br/>(compare-and-swap)"]
  cas -- "lost the race" --> rebase
  cas -- won --> done["task COMPLETED, worktree released"]
```

## Components

| Path | Contents |
|------|----------|
| `workspace/git.py` | Git without a shell, hooks, fsmonitor or user/system config |
| `workspace/manager.py` | Worktrees, commits, rebase, compare-and-swap advance, path confinement |
| `sandbox/base.py` | `Sandbox` protocol, policy, `ScriptedSandbox` for tests |
| `sandbox/docker.py` | `docker run` with every isolation flag; kills the job on timeout or cancel |
| `sandbox/selfcheck.py` | Seven probes that prove the isolation with real jobs |
| `roles/developer_tools.py` | The agent's tools |
| `roles/gates.py` | Fixed quality gates and the ownership check |
| `roles/developer_role.py` | execute / verify / integrate |
| `roles/prompts/developer.md` | The agent's instructions |
| `docker/sandbox/Dockerfile` | The image generated code runs in |

## Isolation, layer by layer

1. **Where code runs.** Nothing an agent writes executes on the host. Commands go through
   `DockerSandbox`: `--network none`, `--read-only` image, `--cap-drop ALL`,
   `no-new-privileges`, non-root uid 10001, memory (no swap), CPU and pid limits, a 256 MB
   `noexec` tmpfs, and exactly one bind mount: the task's worktree. No shell is involved: the
   command is an argument list. A timed-out or cancelled job is killed by name. If Docker or
   the image is missing, the developer role is **not registered** and tasks escalate as a
   configuration problem; there is no fallback to the host.
2. **What the agent can touch.** Reads: anything in the worktree. Writes: only paths matching
   the task's `owned_paths`. Every path is resolved and refused if absolute, drive-lettered,
   containing `..`, inside `.git`, wildcarded, or passing through a symlink or Windows
   junction.
3. **What a command can touch.** A command can write anywhere in the mounted worktree, so
   ownership is also checked **after the fact**: `verify` diffs the commit against where the
   task started and fails if any changed file is outside `owned_paths`. Symlinks, junctions
   and special files make the commit itself fail.
4. **Host git.** The repository's contents are agent-controlled, so git runs with hooks
   disabled, no fsmonitor, protocols disallowed and no global config. A test plants a
   pre-commit hook and checks it never runs.
5. **Gates the agent cannot weaken.** `syntax` (parse every `.py`, executing nothing), `lint`
   (`ruff`), `tests` (`pytest`; "no tests collected" counts as skipped), plus `ownership`
   and a check that running the gates left the worktree clean. A gate that times out is an
   `error`, never a pass; a task that changed nothing fails.

## Merging

Each run has an integration branch. A finished task is rebased onto its tip; **if the tip had
moved, the gates run again on the rebased tree**, because what was verified is no longer what
would be merged. The branch is then advanced with `git update-ref` and the old value, so two
tasks finishing together cannot overwrite each other: the loser rebases and re-verifies. A
rebase conflict is a `merge_conflict` failure, retried from a fresh copy that includes the other
task's work. Re-running `integrate` after a crash is safe: already-merged work is detected.

## Recovery and cost

An attempt that fails for a transient, infrastructure or budget reason **resumes**: same
conversation, same worktree contents. A gate failure starts again from a clean worktree, with
the gate output and the reasons in its prompt; the same failure three times escalates.
Cost is charged per model call as before; `developer_max_turns` (150) and the per-attempt cost
cap bound a runaway agent.

## What is not verified

- **No container has ever run.** `docker_command` is tested by asserting the exact flags, and
  `factory sandbox-check` exists to prove the isolation with real jobs, but neither has run
  against a real Docker. The one test that does (`test_the_real_docker_sandbox_isolates`) is
  skipped here. After installing Docker Desktop: build the image
  (`docker build -t factory-sandbox:py313 docker/sandbox`), then run
  `uv run factory sandbox-check`. Do not let the developer role touch anything you care about
  before it passes. Docker Desktop on Windows runs containers in a VM, so bind-mount
  permissions and symlink behaviour may differ from Linux; the check will show it.
- **The tests here use a scripted sandbox.** They prove the surrounding logic (ownership,
  gates, retries, merging, crash recovery) but not that a command is really contained.
- **No live model.** The developer prompt is untested. Whether an agent can complete a task
  within 150 turns and pass the gates is unknown.
- **Two symlink tests are skipped** because this account may not create symlinks. Windows
  junctions, which need no privilege, are tested and refused.
- **The sandbox has no network**, so generated code cannot install packages: whatever it
  imports must be in the image (FastAPI, SQLAlchemy, Alembic, httpx, pytest, ruff, mypy).
  Installing project dependencies safely is Phase 10.
- **Containers share the host kernel** (via Docker's VM). This is not a defence against a
  determined kernel exploit; Phase 10 hardening considers gVisor or similar.
- **Gates are minimal**: syntax, lint, tests. No type check, security scan or coverage yet;
  Phase 7 adds compliance checks. The `test_author` role is allowed by the planner but has no
  agent yet, so a plan containing such tasks escalates them until Phase 7.
- **Workspaces are never garbage-collected** beyond releasing a task's worktree after merge.
- Linux, concurrent workers on one repository, PostgreSQL other than 18, and load are untested.
  Concurrent merges are safe by construction (compare-and-swap) but were exercised only
  sequentially.

## Differences from the Phase 1 design

- No `workspace` table: the branch name is derived from run and task, and the commit and
  merge events carry the shas. Add the table if Phase 9's parallel workers need to inspect it.
- No `merge_intent` table: the compare-and-swap on the branch is the intent.
